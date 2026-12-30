from __future__ import annotations

import gzip
import hmac
import json
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from .config import AppConfig
from .db import FinanceDB
from .reporter import build_dashboard_data

DASHBOARD_HTML_PATH = Path(__file__).resolve().parent / "web" / "dashboard.html"

SHARE_DENIED_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>分享链接无效或已过期</title>
  <style>
    body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
      background:#f4f6fb; font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif; }
    .box { background:#fff; padding:28px 24px; border-radius:14px; width:min(380px,92vw);
      box-shadow:0 4px 20px rgba(15,23,42,.08); border:1px solid #e5e7eb; text-align:center; }
    h2 { margin:0 0 8px; font-size:18px; color:#111827; }
    p { margin:0; font-size:13px; color:#6b7280; }
  </style>
</head>
<body>
  <div class="box">
    <h2>🔒 分享链接无效或已过期</h2>
    <p>该只读账单分享已失效或已被主动关闭，请联系分享人重新生成。</p>
  </div>
</body>
</html>
"""


@dataclass
class ShareSession:
    token: str
    created_at: datetime
    expires_at: datetime
    period: str
    ref_date: str
    lock_period: bool = False


class _ShareRateLimiter:
    def __init__(self, max_failures: int = 5, window_sec: int = 900, lock_sec: int = 900):
        self.max_failures = max_failures
        self.window_sec = window_sec
        self.lock_sec = lock_sec
        self._lock = threading.Lock()
        self._failures: Dict[str, List[float]] = {}
        self._locked_until: Dict[str, float] = {}

    def is_locked(self, ip: str) -> Tuple[bool, int]:
        now = time.monotonic()
        with self._lock:
            until = self._locked_until.get(ip, 0.0)
            if until > now:
                return True, int(until - now)
            return False, 0

    def record_failure(self, ip: str) -> None:
        now = time.monotonic()
        with self._lock:
            arr = [t for t in self._failures.get(ip, []) if now - t <= self.window_sec]
            arr.append(now)
            self._failures[ip] = arr
            if len(arr) >= self.max_failures:
                self._locked_until[ip] = now + self.lock_sec
                self._failures[ip] = []

    def clear(self, ip: str) -> None:
        with self._lock:
            self._failures.pop(ip, None)
            self._locked_until.pop(ip, None)


class EphemeralShareManager:
    """
    按需启停的独立限时只读分享服务：
    - 平时无活跃分享时，完全不监听公网分享端口（0 暴露）。
    - 创建分享时自动启动独立只读 HTTP 服务（仅提供 / 与只读 /api/dashboard，不含任何写接口/管理员接口/Webhook）。
    - 所有分享过期或被撤销时，自动关闭只读 HTTP 服务，恢复 0 暴露。
    """

    def __init__(self, cfg: AppConfig):
        self.cfg = cfg
        self._lock = threading.Lock()
        self._sessions: Dict[str, ShareSession] = {}
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self._limiter = _ShareRateLimiter()
        self._reaper_stop = threading.Event()
        self._reaper_thread = threading.Thread(target=self._reaper_loop, daemon=True)
        self._reaper_thread.start()

    def _reaper_loop(self) -> None:
        while not self._reaper_stop.wait(15):
            with self._lock:
                self._purge_expired_locked()
                if not self._sessions and self._server is not None:
                    self._stop_server_locked()

    def _purge_expired_locked(self) -> None:
        now = datetime.now()
        expired = [tok for tok, s in self._sessions.items() if s.expires_at <= now]
        for tok in expired:
            self._sessions.pop(tok, None)

    def _validate_token(self, token: str) -> Optional[ShareSession]:
        if not token:
            return None
        with self._lock:
            self._purge_expired_locked()
            for tok, sess in self._sessions.items():
                if hmac.compare_digest(tok, token):
                    return sess
            return None

    def _build_handler(self):
        mgr = self
        cfg = self.cfg
        shared_db = FinanceDB(cfg.db_path)
        db_lock = threading.Lock()
        self._shared_db = shared_db

        class ReadOnlyShareHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 15

            def _client_ip(self) -> str:
                xff = self.headers.get("X-Forwarded-For", "")
                if xff:
                    return xff.split(",")[0].strip()
                return self.client_address[0] if self.client_address else "unknown"

            def handle(self) -> None:
                try:
                    super().handle()
                except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError, TimeoutError):
                    pass

            def _send_compressed(self, code: int, content_type: str, raw: bytes, set_cookie: str = "") -> None:
                ae = (self.headers.get("Accept-Encoding") or "").lower()
                use_gzip = "gzip" in ae and len(raw) >= 1024
                body = gzip.compress(raw, compresslevel=6) if use_gzip else raw
                want_close = (self.headers.get("Connection") or "").lower() == "close"
                self.close_connection = want_close
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                if use_gzip:
                    self.send_header("Content-Encoding", "gzip")
                    self.send_header("Vary", "Accept-Encoding")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close" if want_close else "keep-alive")
                if set_cookie:
                    self.send_header("Set-Cookie", set_cookie)
                self.end_headers()
                self.wfile.write(body)

            def _send_json(self, code: int, data: dict) -> None:
                raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                self._send_compressed(code, "application/json; charset=utf-8", raw)

            def _send_html(self, code: int, data: bytes, set_cookie: str = "") -> None:
                self._send_compressed(code, "text/html; charset=utf-8", data, set_cookie=set_cookie)

            def _auth_share(self, qs: dict) -> Tuple[Optional[ShareSession], str, bool]:
                q_tok = (qs.get("share") or [""])[0]
                if q_tok:
                    sess = mgr._validate_token(q_tok)
                    if sess:
                        max_age = max(60, int((sess.expires_at - datetime.now()).total_seconds()))
                        cookie = f"fa_share_token={sess.token}; HttpOnly; SameSite=Lax; Max-Age={max_age}; Path=/"
                        return sess, cookie, False
                    return None, "", True

                h_tok = self.headers.get("X-Share-Token", "")
                if h_tok:
                    sess = mgr._validate_token(h_tok)
                    return (sess, "", False) if sess else (None, "", True)

                raw_cookie = self.headers.get("Cookie", "")
                if raw_cookie:
                    c = SimpleCookie()
                    c.load(raw_cookie)
                    if "fa_share_token" in c:
                        sess = mgr._validate_token(c["fa_share_token"].value)
                        if sess:
                            return sess, "", False

                return None, "", False

            def do_GET(self) -> None:
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                ip = self._client_ip()

                locked, remain = mgr._limiter.is_locked(ip)
                if locked:
                    self._send_json(429, {"error": f"访问过于频繁，请 {remain} 秒后重试"})
                    return

                if parsed.path in ("/", "/dashboard"):
                    sess, set_cookie, bad = self._auth_share(qs)
                    if not sess:
                        if bad:
                            mgr._limiter.record_failure(ip)
                        self._send_html(401, SHARE_DENIED_HTML.encode("utf-8"))
                        return
                    mgr._limiter.clear(ip)
                    if DASHBOARD_HTML_PATH.exists():
                        self._send_html(200, DASHBOARD_HTML_PATH.read_bytes(), set_cookie=set_cookie)
                    else:
                        self._send_json(500, {"error": "dashboard.html missing"})
                    return

                if parsed.path == "/api/dashboard":
                    sess, _, bad = self._auth_share(qs)
                    if not sess:
                        if bad:
                            mgr._limiter.record_failure(ip)
                        self._send_json(401, {"error": "分享链接无效或已过期"})
                        return
                    mgr._limiter.clear(ip)

                    period = sess.period if sess.lock_period else (qs.get("period") or [sess.period])[0]
                    date_str = sess.ref_date if sess.lock_period else (qs.get("date") or [sess.ref_date])[0]
                    try:
                        ref = datetime.strptime(date_str, "%Y-%m-%d").date()
                    except ValueError:
                        ref = date.today()

                    with db_lock:
                        data = build_dashboard_data(
                            db=shared_db,
                            period=period,
                            ref_date=ref,
                            account=(qs.get("account") or [""])[0],
                            direction=(qs.get("direction") or [""])[0],
                            category=(qs.get("category") or [""])[0],
                            query=(qs.get("q") or [""])[0],
                        )

                    # 只读分享隔离：不暴露隐私审计（已去重/全额退款原始记录），标记 read_only
                    data["excluded_records"] = []
                    data["read_only"] = True
                    data["share_meta"] = {
                        "expires_at": sess.expires_at.strftime("%Y-%m-%d %H:%M"),
                        "lock_period": sess.lock_period,
                    }
                    self._send_json(200, data)
                    return

                # 明确屏蔽所有其他路径
                self._send_json(404, {"error": "Not Found"})

            def do_POST(self) -> None:
                # 纯只读分享服务：彻底禁止任何 POST 写操作
                self._send_json(403, {"error": "Forbidden: read-only share endpoint"})

            def log_message(self, format: str, *args) -> None:
                return

        return ReadOnlyShareHandler

    def _start_server_locked(self) -> int:
        if self._server is not None:
            return self._server.server_address[1]
        bind_host = self.cfg.server.share_bind_host
        bind_port = self.cfg.server.share_port
        srv = ThreadingHTTPServer((bind_host, bind_port), self._build_handler())
        srv.daemon_threads = True
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        self._server = srv
        self._thread = th
        actual_port = srv.server_address[1]
        print(f"[限时只读分享服务已启动] {bind_host}:{actual_port}", flush=True)
        return actual_port

    def _stop_server_locked(self) -> None:
        if self._server is not None:
            srv = self._server
            self._server = None
            self._thread = None
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
            shared_db = getattr(self, "_shared_db", None)
            if shared_db is not None:
                self._shared_db = None
                try:
                    shared_db.close()
                except Exception:
                    pass
            print("[限时只读分享服务已自动关闭，端口恢复 0 暴露]", flush=True)

    def create_share(
        self,
        ttl_minutes: int = 60,
        period: str = "monthly",
        ref_date: Optional[str] = None,
        lock_period: bool = False,
    ) -> dict:
        ttl = max(5, min(int(ttl_minutes), 24 * 60))
        now = datetime.now()
        exp = now + timedelta(minutes=ttl)
        ref = ref_date or now.strftime("%Y-%m-%d")
        token = "sh_" + secrets.token_urlsafe(18)

        with self._lock:
            self._purge_expired_locked()
            actual_port = self._start_server_locked()
            sess = ShareSession(
                token=token,
                created_at=now,
                expires_at=exp,
                period=period,
                ref_date=ref,
                lock_period=lock_period,
            )
            self._sessions[token] = sess

        base_url = self.cfg.server.share_public_url.rstrip("/")
        if not base_url:
            base_url = f"http://127.0.0.1:{actual_port}"
        elif base_url.endswith(":0"):
            base_url = base_url[:-2] + f":{actual_port}"

        share_url = f"{base_url}/?period={period}&date={ref}&share={token}"
        return {
            "status": "ok",
            "share_url": share_url,
            "port": actual_port,
            "ttl_minutes": ttl,
            "expires_at": exp.strftime("%Y-%m-%d %H:%M:%S"),
            "period": period,
            "date": ref,
            "lock_period": lock_period,
            "active_count": len(self._sessions),
        }

    def get_status(self) -> dict:
        with self._lock:
            self._purge_expired_locked()
            if not self._sessions and self._server is not None:
                self._stop_server_locked()
            running = self._server is not None
            port = self._server.server_address[1] if self._server is not None else self.cfg.server.share_port
            base_url = self.cfg.server.share_public_url.rstrip("/") or f"http://127.0.0.1:{port}"
            items = [
                {
                    "share_url": f"{base_url}/?period={s.period}&date={s.ref_date}&share={s.token}",
                    "period": s.period,
                    "date": s.ref_date,
                    "lock_period": s.lock_period,
                    "expires_at": s.expires_at.strftime("%Y-%m-%d %H:%M:%S"),
                    "remaining_minutes": max(0, int((s.expires_at - datetime.now()).total_seconds() // 60)),
                }
                for s in self._sessions.values()
            ]
            return {
                "running": running,
                "port": port,
                "active_count": len(items),
                "shares": items,
            }

    def revoke_all(self) -> dict:
        with self._lock:
            count = len(self._sessions)
            self._sessions.clear()
            self._stop_server_locked()
            return {"status": "ok", "revoked_count": count, "running": False}

    def shutdown(self) -> None:
        self._reaper_stop.set()
        self.revoke_all()
