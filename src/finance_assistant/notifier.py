from __future__ import annotations

from typing import List, Tuple

import requests

from .config import NotifyConfig, WeComConfig


def _split_markdown(text: str, max_bytes: int = 3800) -> List[str]:
    """按字节上限分片，兼容企业微信 4096 字节限制。"""
    chunks: List[str] = []
    current_lines: List[str] = []
    current_bytes = 0

    for line in text.splitlines():
        line_bytes = len((line + "\n").encode("utf-8"))
        if current_lines and current_bytes + line_bytes > max_bytes:
            chunks.append("\n".join(current_lines))
            current_lines = [line]
            current_bytes = line_bytes
        else:
            current_lines.append(line)
            current_bytes += line_bytes

    if current_lines:
        chunks.append("\n".join(current_lines))
    return chunks


def _markdown_to_plain(md: str) -> str:
    return md.replace("**", "").replace("### ", "【").replace("## ", "【").replace("\n- ", "\n• ")


def send_wecom_markdown(wecom_cfg: WeComConfig, content: str, dry_run: bool = False) -> List[dict]:
    chunks = _split_markdown(content)
    results: List[dict] = []
    if dry_run:
        for i, chunk in enumerate(chunks, 1):
            results.append({"chunk": i, "dry_run": True, "bytes": len(chunk.encode("utf-8")), "preview": chunk})
        return results
    if not wecom_cfg.webhook_url:
        raise ValueError("未配置 wecom.webhook_url")

    for i, chunk in enumerate(chunks, 1):
        resp = requests.post(
            wecom_cfg.webhook_url,
            json={"msgtype": "markdown", "markdown": {"content": chunk}},
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("errcode") != 0:
            raise RuntimeError(f"企业微信推送失败 (分片 {i}): {data}")
        results.append({"chunk": i, "dry_run": False, "response": data})
    return results


def send_notification(
    notify_cfg: NotifyConfig, title: str, content: str, dry_run: bool = False
) -> Tuple[bool, str]:
    """统一多渠道通知入口（qq_onebot / qq_official / pushplus / serverchan / wecom）。"""
    channel = (notify_cfg.channel or "wecom").lower()
    if dry_run:
        return True, f"[DRY-RUN:{channel}] {title} ({len(content)} 字符)"

    if channel == "wecom":
        res = send_wecom_markdown(notify_cfg.wecom, content, dry_run=False)
        return True, f"企业微信推送成功（{len(res)} 条）"

    if channel == "qq_onebot":
        cfg = notify_cfg.qq_onebot
        if not cfg.api_base or not cfg.target_id:
            raise ValueError("未配置 notify.qq_onebot.api_base 或 target_id")
        headers = {"Authorization": f"Bearer {cfg.access_token}"} if cfg.access_token else {}
        endpoint = "/send_group_msg" if cfg.target_type == "group" else "/send_private_msg"
        id_key = "group_id" if cfg.target_type == "group" else "user_id"
        payload = {id_key: int(cfg.target_id), "message": _markdown_to_plain(content)}
        resp = requests.post(f"{cfg.api_base.rstrip('/')}{endpoint}", json=payload, headers=headers, timeout=10)
        resp.raise_for_status()
        return True, f"QQ OneBot ({cfg.target_type}:{cfg.target_id}) 推送成功"

    if channel == "qq_official":
        cfg = notify_cfg.qq_official
        if not cfg.app_id or not cfg.client_secret or not cfg.target_id:
            raise ValueError("未配置 notify.qq_official 完整参数")
        token_resp = requests.post(
            "https://bots.qq.com/app/getAppAccessToken",
            json={"appId": cfg.app_id, "clientSecret": cfg.client_secret},
            timeout=10,
        )
        token_resp.raise_for_status()
        access_token = token_resp.json()["access_token"]
        base = "https://sandbox.api.sgroup.qq.com" if cfg.sandbox else "https://api.sgroup.qq.com"
        path = (
            f"/v2/groups/{cfg.target_id}/messages"
            if cfg.target_type == "group"
            else f"/v2/users/{cfg.target_id}/messages"
        )
        resp = requests.post(
            f"{base}{path}",
            headers={"Authorization": f"QQBot {access_token}"},
            json={"content": _markdown_to_plain(content), "msg_type": 0},
            timeout=10,
        )
        resp.raise_for_status()
        return True, f"QQ 官方机器人推送成功"

    if channel == "pushplus":
        token = notify_cfg.pushplus.token
        if not token:
            raise ValueError("未配置 notify.pushplus.token")
        resp = requests.post(
            "https://www.pushplus.plus/send",
            json={"token": token, "title": title, "content": content, "template": "markdown"},
            timeout=10,
        )
        resp.raise_for_status()
        return True, "PushPlus 推送成功"

    if channel == "serverchan":
        sendkey = notify_cfg.serverchan.sendkey
        if not sendkey:
            raise ValueError("未配置 notify.serverchan.sendkey")
        resp = requests.post(
            f"https://sctapi.ftqq.com/{sendkey}.send",
            data={"title": title, "desp": content},
            timeout=10,
        )
        resp.raise_for_status()
        return True, "Server酱推送成功"

    raise ValueError(f"不支持的通知渠道: {channel}")
