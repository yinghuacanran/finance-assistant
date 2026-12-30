from __future__ import annotations

import base64
import gzip
import hmac
import json
import tempfile
import threading
import time
import uuid
from collections import defaultdict
from datetime import date, datetime
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, List, Tuple
from urllib.parse import parse_qs, urlparse

from .bot_commands import handle_bot_command
from .categorizer import Categorizer
from .config import AppConfig
from .db import FinanceDB
from .dedup import run_dedup_and_reconcile
from .fx import FxConverter
from .imap_sync import sync_cmb_emails_detailed
from .models import AccountType, Direction, SourceType, Transaction
from .notifier import send_notification
from .parsers import parse_bill_file
from .parsers.notification import parse_android_notification
from .reporter import build_dashboard_data, build_summary, render_markdown_report
from .share import EphemeralShareManager

DASHBOARD_HTML_PATH = Path(__file__).resolve().parent / "web" / "dashboard.html"

LOGIN_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>财务看板访问验证</title>
  <style>
    body { margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
      background:#f4f6fb; font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif; }
    .box { background:#fff; padding:28px 24px; border-radius:14px; width:min(360px,92vw);
      box-shadow:0 4px 20px rgba(15,23,42,.08); border:1px solid #e5e7eb; }
    h2 { margin:0 0 8px; font-size:18px; color:#111827; }
    p { margin:0 0 16px; font-size:13px; color:#6b7280; }
    input { width:100%; box-sizing:border-box; padding:10px 12px; border:1px solid #d1d5db;
      border-radius:8px; font-size:14px; margin-bottom:12px; }
    button { width:100%; padding:10px; border:none; border-radius:8px; background:#2563eb;
      color:#fff; font-size:14px; font-weight:600; cursor:pointer; }
    .err { color:#ef4444; font-size:12px; margin-bottom:10px; }
  </style>
</head>
<body>
  <div class="box">
    <h2>🔒 个人财务看板</h2>
    <p>请输入访问密钥（或直接点击推送消息中的免密链接）</p>
    __ERR__
    <form method="GET" action="/">
      <input type="password" name="token" placeholder="输入 dashboard_token" required autofocus />
      <button type="submit">验证并进入</button>
    </form>
  </div>
</body>
</html>
"""


class AuthRateLimiter:
    """防公网爆破限流器：同一 IP 在窗口内连续鉴权失败达到上限后自动锁定。"""

    def __init__(self, max_failures: int = 5, window_sec: int = 900, lock_sec: int = 900):
        self.max_failures = max_failures
        self.window_sec = window_sec
        self.lock_sec = lock_sec
        self._lock = threading.Lock()
        self._failures: Dict[str, List[float]] = defaultdict(list)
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
            arr = [t for t in self._failures[ip] if now - t <= self.window_sec]
            arr.append(now)
            self._failures[ip] = arr
            if len(arr) >= self.max_failures:
                self._locked_until[ip] = now + self.lock_sec
                self._failures[ip] = []

    def clear(self, ip: str) -> None:
        with self._lock:
            self._failures.pop(ip, None)
            self._locked_until.pop(ip, None)


def process_notification_payload(
    payload: dict,
    cfg: AppConfig,
    db: FinanceDB,
    fx: FxConverter,
    categorizer: Categorizer,
) -> Tuple[int, dict]:
    app = str(payload.get("app", "") or "")
    title = str(payload.get("title", "") or "")
    text = str(payload.get("text", "") or "")
    ts_raw = payload.get("timestamp")
    ts = None
    if ts_raw:
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                ts = datetime.strptime(str(ts_raw)[:19], fmt)
                break
            except ValueError:
                pass

    tx = parse_android_notification(app=app, title=title, text=text, accounts=cfg.accounts, timestamp=ts)
    if tx is None:
        return 200, {"status": "ignored", "reason": "非交易类通知或未提取到金额"}

    fx.enrich(tx)
    categorizer.classify(tx)
    row_id, inserted = db.insert_transaction(tx)
    dedup_res = run_dedup_and_reconcile(db, cfg.accounts)

    return 200, {
        "status": "inserted" if inserted else "duplicate_skipped",
        "id": row_id,
        "account": tx.account.value,
        "direction": tx.direction.value,
        "amount_cny": tx.amount_cny,
        "original_currency": tx.original_currency,
        "original_amount": tx.original_amount,
        "fx_is_estimated": tx.fx_is_estimated,
        "category": tx.category,
        "merchant": tx.merchant,
        "dedup_merged": dedup_res.merged_cross_channel,
        "reconciled": dedup_res.reconciled_notifications,
        "refund_offset": dedup_res.refund_offset_records,
    }


def _extract_onebot_text(event: dict) -> str:
    msg = event.get("message")
    if isinstance(msg, list):
        parts = []
        for seg in msg:
            if isinstance(seg, dict) and seg.get("type") == "text":
                parts.append(str((seg.get("data") or {}).get("text", "")))
        joined = "".join(parts).strip()
        if joined:
            return joined
    raw = str(event.get("raw_message") or "")
    # 去掉 CQ 码
    if raw:
        import re

        return re.sub(r"\[CQ:[^\]]+\]", "", raw).strip()
    return ""


def create_server(cfg: AppConfig, host: str | None = None, port: int | None = None) -> ThreadingHTTPServer:
    db = FinanceDB(cfg.db_path)
    fx = FxConverter(cfg.fx)
    categorizer = Categorizer(cfg.categories_path)
    limiter = AuthRateLimiter(max_failures=5, window_sec=900, lock_sec=900)
    share_mgr = EphemeralShareManager(cfg)

    class Handler(BaseHTTPRequestHandler):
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

        def _send_compressed(self, status_code: int, content_type: str, raw: bytes, set_cookie: str = "") -> None:
            ae = (self.headers.get("Accept-Encoding") or "").lower()
            use_gzip = "gzip" in ae and len(raw) >= 1024
            body = gzip.compress(raw, compresslevel=6) if use_gzip else raw
            want_close = (self.headers.get("Connection") or "").lower() == "close"
            self.close_connection = want_close
            self.send_response(status_code)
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

        def _send_json(self, status_code: int, data: dict) -> None:
            raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self._send_compressed(status_code, "application/json; charset=utf-8", raw)

        def _send_html(self, status_code: int, html_bytes: bytes, set_cookie: str = "") -> None:
            self._send_compressed(status_code, "text/html; charset=utf-8", html_bytes, set_cookie=set_cookie)

        def _check_dashboard_auth(self, qs: dict) -> Tuple[bool, str, bool]:
            expected = cfg.server.dashboard_token
            if not expected:
                return True, "", False

            q_token = (qs.get("token") or [""])[0]
            if q_token:
                if hmac.compare_digest(q_token, expected):
                    cookie_val = f"fa_dash_token={expected}; HttpOnly; SameSite=Lax; Max-Age=2592000; Path=/"
                    return True, cookie_val, False
                return False, "", True

            h_token = self.headers.get("X-Dashboard-Token", "")
            if h_token:
                if hmac.compare_digest(h_token, expected):
                    return True, "", False
                return False, "", True

            raw_cookie = self.headers.get("Cookie", "")
            if raw_cookie:
                c = SimpleCookie()
                c.load(raw_cookie)
                if "fa_dash_token" in c and hmac.compare_digest(c["fa_dash_token"].value, expected):
                    return True, "", False

            return False, "", False

        def _read_json_body(self, max_bytes: int = 20 * 1024 * 1024) -> Tuple[dict | None, str]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length > max_bytes:
                return None, f"Payload too large (max {max_bytes} bytes)"
            raw_body = self.rfile.read(length)
            try:
                return json.loads(raw_body.decode("utf-8") or "{}"), ""
            except Exception as exc:
                return None, f"Invalid JSON: {exc}"

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)

            if parsed.path == "/health":
                self._send_json(200, {"status": "ok"})
                return

            ip = self._client_ip()
            locked, remain = limiter.is_locked(ip)
            if locked:
                self._send_json(429, {"error": f"尝试次数过多，已锁定，请 {remain} 秒后再试"})
                return

            if parsed.path in ("/", "/dashboard"):
                authed, set_cookie, bad_attempt = self._check_dashboard_auth(qs)
                if not authed:
                    if bad_attempt:
                        limiter.record_failure(ip)
                        err_html = '<div class="err">访问密钥错误，请重试（连续错误 5 次将锁定 15 分钟）</div>'
                    else:
                        err_html = ""
                    self._send_html(401, LOGIN_HTML.replace("__ERR__", err_html).encode("utf-8"))
                    return
                limiter.clear(ip)
                if DASHBOARD_HTML_PATH.exists():
                    self._send_html(200, DASHBOARD_HTML_PATH.read_bytes(), set_cookie=set_cookie)
                else:
                    self._send_json(500, {"error": "dashboard.html missing"})
                return

            if parsed.path in ("/api/dashboard", "/api/summary", "/api/actions/share-status"):
                authed, _, bad_attempt = self._check_dashboard_auth(qs)
                if not authed:
                    if bad_attempt:
                        limiter.record_failure(ip)
                    self._send_json(401, {"error": "Unauthorized: dashboard_token required"})
                    return
                limiter.clear(ip)

            if parsed.path == "/api/actions/share-status":
                self._send_json(200, share_mgr.get_status())
                return

            if parsed.path == "/api/dashboard":
                period = (qs.get("period") or ["monthly"])[0]
                date_str = (qs.get("date") or [date.today().strftime("%Y-%m-%d")])[0]
                try:
                    ref = datetime.strptime(date_str, "%Y-%m-%d").date()
                except ValueError:
                    ref = date.today()
                data = build_dashboard_data(
                    db=db,
                    period=period,
                    ref_date=ref,
                    account=(qs.get("account") or [""])[0],
                    direction=(qs.get("direction") or [""])[0],
                    category=(qs.get("category") or [""])[0],
                    query=(qs.get("q") or [""])[0],
                    start_str=(qs.get("start") or [None])[0],
                    end_str=(qs.get("end") or [None])[0],
                )
                self._send_json(200, data)
                return

            if parsed.path == "/api/summary":
                period = (qs.get("period") or ["daily"])[0]
                date_str = (qs.get("date") or [date.today().strftime("%Y-%m-%d")])[0]
                ref = datetime.strptime(date_str, "%Y-%m-%d").date()
                summary = build_summary(db, period, ref)
                md = render_markdown_report(summary)
                self._send_json(
                    200,
                    {
                        "period": period,
                        "title": summary.title,
                        "total_expense": summary.total_expense,
                        "total_income": summary.total_income,
                        "net_flow": summary.net_flow,
                        "markdown": md,
                    },
                )
                return
            self._send_json(404, {"error": "Not Found"})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            ip = self._client_ip()

            # --- 1. NapCatQQ OneBot v11 事件回调（实时自助查账） ---
            if parsed.path == "/api/onebot/event":
                valid_tokens = [
                    t
                    for t in (cfg.notify.qq_onebot.access_token, cfg.server.ingest_token)
                    if t
                ]
                if valid_tokens:
                    auth_hdr = self.headers.get("Authorization", "")
                    bearer = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else auth_hdr.strip()
                    provided = (qs.get("token") or [""])[0] or self.headers.get("X-OneBot-Token", "") or bearer
                    if not any(hmac.compare_digest(provided, t) for t in valid_tokens):
                        self._send_json(401, {"error": "Unauthorized OneBot event"})
                        return

                event, err = self._read_json_body(max_bytes=2 * 1024 * 1024)
                if err or event is None:
                    self._send_json(400, {"error": err})
                    return

                # 仅处理来自白名单主 QQ 的私聊消息，忽略群聊/心跳/自身消息
                if event.get("post_type") != "message" or event.get("message_type") != "private":
                    self._send_json(200, {"status": "ignored"})
                    return

                user_id = str(event.get("user_id", "") or "")
                self_id = str(event.get("self_id", "") or "")
                allowed_uid = str(cfg.notify.qq_onebot.target_id or "")
                if not user_id or user_id == self_id or (allowed_uid and user_id != allowed_uid):
                    self._send_json(200, {"status": "ignored_sender"})
                    return

                text = _extract_onebot_text(event)
                if not text:
                    self._send_json(200, {"status": "ignored_empty"})
                    return

                # 支持 ?sync=1 用于本地测试同步拿回复；线上默认异步回发避免邮箱同步阻塞 NapCat 超时
                if (qs.get("sync") or [""])[0] == "1":
                    reply = handle_bot_command(cfg, text, share_mgr=share_mgr)
                    self._send_json(200, {"status": "ok", "reply": reply})
                    return

                def _reply_async() -> None:
                    try:
                        reply = handle_bot_command(cfg, text, share_mgr=share_mgr)
                        send_notification(cfg.notify, "自助查账回复", reply, dry_run=False)
                    except Exception as exc:
                        print(f"[OneBot自助查账异常] {exc}", flush=True)

                threading.Thread(target=_reply_async, daemon=True).start()
                self._send_json(200, {"status": "accepted"})
                return

            locked, remain = limiter.is_locked(ip)
            if locked:
                self._send_json(429, {"error": f"Too Many Requests, retry after {remain}s"})
                return

            # --- 2. Android MacroDroid 实时通知入库 ---
            if parsed.path == "/api/ingest/notification":
                token = self.headers.get("X-Ingest-Token", "")
                if cfg.server.ingest_token and not hmac.compare_digest(token, cfg.server.ingest_token):
                    limiter.record_failure(ip)
                    self._send_json(401, {"error": "Unauthorized: invalid X-Ingest-Token"})
                    return
                limiter.clear(ip)

                payload, err = self._read_json_body(max_bytes=1024 * 1024)
                if err or payload is None:
                    self._send_json(400, {"error": err})
                    return

                code, result = process_notification_payload(payload, cfg, db, fx, categorizer)
                self._send_json(code, result)
                return

            # --- 3. 网页自助工作台接口（均需 dashboard_token 鉴权） ---
            if parsed.path.startswith("/api/actions/"):
                authed, _, bad_attempt = self._check_dashboard_auth(qs)
                if not authed:
                    if bad_attempt:
                        limiter.record_failure(ip)
                    self._send_json(401, {"error": "Unauthorized: dashboard_token required"})
                    return
                limiter.clear(ip)

                if parsed.path == "/api/actions/share-create":
                    payload, err = self._read_json_body(max_bytes=64 * 1024)
                    if err or payload is None:
                        self._send_json(400, {"error": err})
                        return
                    try:
                        res = share_mgr.create_share(
                            ttl_minutes=int(payload.get("ttl_minutes") or 60),
                            period=str(payload.get("period") or "monthly"),
                            ref_date=str(payload.get("date") or date.today().strftime("%Y-%m-%d")),
                            lock_period=bool(payload.get("lock_period", False)),
                        )
                        self._send_json(200, res)
                    except Exception as exc:
                        self._send_json(500, {"error": f"创建限时分享失败: {exc}"})
                    return

                if parsed.path == "/api/actions/share-revoke":
                    self._send_json(200, share_mgr.revoke_all())
                    return

                if parsed.path == "/api/actions/sync-mail":
                    try:
                        res = sync_cmb_emails_detailed(cfg, days=45, only_unseen_keys=False)
                        self._send_json(
                            200,
                            {
                                "status": "ok",
                                "message": res.message,
                                "scanned_mails": res.scanned_mails,
                                "new_bill_mails": res.new_bill_mails,
                                "total_inserted": res.total_inserted,
                                "merged_cross_channel": res.dedup_res.merged_cross_channel,
                                "reconciled": res.dedup_res.reconciled_notifications,
                                "refund_offset": res.dedup_res.refund_offset_records,
                            },
                        )
                    except Exception as exc:
                        self._send_json(500, {"error": f"同步邮箱失败: {exc}"})
                    return

                if parsed.path == "/api/actions/manual-tx":
                    payload, err = self._read_json_body(max_bytes=1024 * 1024)
                    if err or payload is None:
                        self._send_json(400, {"error": err})
                        return
                    try:
                        acc = AccountType(str(payload.get("account") or "wechat"))
                        direction = Direction(str(payload.get("direction") or "expense"))
                        orig_amt = abs(float(payload.get("original_amount") or 0))
                        if orig_amt <= 0:
                            self._send_json(400, {"error": "金额必须大于 0"})
                            return
                        orig_cur = str(payload.get("original_currency") or "CNY").upper()
                        ts_str = str(payload.get("tx_time") or "").replace("T", " ").strip()
                        tx_time = datetime.now()
                        if ts_str:
                            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
                                try:
                                    tx_time = datetime.strptime(ts_str[:19], fmt)
                                    break
                                except ValueError:
                                    pass
                        merchant = str(payload.get("merchant") or "").strip() or "手动记账"
                        desc = str(payload.get("description") or "").strip()
                        manual_cat = str(payload.get("category") or "").strip()

                        tx = Transaction(
                            tx_time=tx_time,
                            account=acc,
                            direction=direction,
                            amount_cny=orig_amt if orig_cur == "CNY" else 0.0,
                            original_amount=orig_amt,
                            original_currency=orig_cur,
                            fx_rate=1.0 if orig_cur == "CNY" else 0.0,
                            fx_is_estimated=(orig_cur != "CNY"),
                            merchant=merchant,
                            description=desc or "网页自助补记",
                            payment_method=acc.label,
                            external_id=f"manual:{uuid.uuid4().hex[:12]}",
                            source_type=SourceType.FILE,
                            source_file="web_manual",
                            raw_text=f"manual:{merchant}:{orig_cur}{orig_amt}",
                        )
                        fx.enrich(tx)
                        categorizer.classify(tx)
                        if manual_cat:
                            tx.category = manual_cat
                            tx.is_internal_transfer = manual_cat == "内部转账/还款"
                        row_id, inserted = db.insert_transaction(tx)
                        dedup_res = run_dedup_and_reconcile(db, cfg.accounts)
                        self._send_json(
                            200,
                            {
                                "status": "ok" if inserted else "duplicate",
                                "id": row_id,
                                "amount_cny": tx.amount_cny,
                                "category": tx.category,
                                "dedup_merged": dedup_res.merged_cross_channel,
                                "refund_offset": dedup_res.refund_offset_records,
                            },
                        )
                    except Exception as exc:
                        self._send_json(400, {"error": f"补记失败: {exc}"})
                    return

                if parsed.path == "/api/actions/import-file":
                    payload, err = self._read_json_body(max_bytes=20 * 1024 * 1024)
                    if err or payload is None:
                        self._send_json(400, {"error": err})
                        return
                    filename = Path(str(payload.get("filename") or "bill.csv")).name
                    b64 = str(payload.get("content_base64") or "")
                    source_hint = str(payload.get("source_hint") or "auto")
                    if not b64:
                        self._send_json(400, {"error": "文件内容为空"})
                        return
                    try:
                        raw_bytes = base64.b64decode(b64)
                        with tempfile.TemporaryDirectory() as td:
                            tmp_path = Path(td) / filename
                            tmp_path.write_bytes(raw_bytes)
                            parser_type, txs = parse_bill_file(tmp_path, cfg.accounts, source_hint=source_hint)
                        ins = 0
                        skp = 0
                        for tx in txs:
                            fx.enrich(tx)
                            categorizer.classify(tx)
                            _, ok = db.insert_transaction(tx)
                            if ok:
                                ins += 1
                            else:
                                skp += 1
                        db.log_import(filename, parser_type, len(txs), ins, skp)
                        dedup_res = run_dedup_and_reconcile(db, cfg.accounts)
                        self._send_json(
                            200,
                            {
                                "status": "ok",
                                "filename": filename,
                                "parser_type": parser_type,
                                "parsed": len(txs),
                                "inserted": ins,
                                "skipped": skp,
                                "merged_cross_channel": dedup_res.merged_cross_channel,
                                "reconciled": dedup_res.reconciled_notifications,
                                "refund_offset": dedup_res.refund_offset_records,
                            },
                        )
                    except Exception as exc:
                        self._send_json(400, {"error": f"导入解析失败: {exc}"})
                    return

            self._send_json(404, {"error": "Not Found"})

        def log_message(self, format: str, *args) -> None:
            return

    bind_host = host or cfg.server.host
    bind_port = port if port is not None else cfg.server.port
    srv = ThreadingHTTPServer((bind_host, bind_port), Handler)
    srv.daemon_threads = True
    srv.finance_db = db  # type: ignore[attr-defined]
    srv._finance_db = db  # type: ignore[attr-defined]
    srv.share_mgr = share_mgr  # type: ignore[attr-defined]
    return srv
