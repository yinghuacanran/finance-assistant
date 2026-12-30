from __future__ import annotations

import calendar
import threading
import time
from datetime import date, datetime, timedelta
from typing import Dict, List, Tuple

from .config import AppConfig
from .db import FinanceDB
from .imap_sync import SyncMailResult, sync_cmb_emails_detailed
from .notifier import send_notification
from .recurring import ensure_recurring_for_month
from .reporter import (
    build_dashboard_url,
    build_summary,
    render_brief_notification,
    render_markdown_report,
)
from .server import create_server


def _hhmm_reached(now: datetime, target_hhmm: str) -> bool:
    return now.strftime("%H:%M") == target_hhmm


def _previous_month_anchor(today: date) -> date:
    first_of_this_month = today.replace(day=1)
    return first_of_this_month - timedelta(days=1)


def push_month_reports_on_new_mail(
    cfg: AppConfig, sync_res: SyncMailResult, now: datetime, dry_run: bool = False
) -> List[str]:
    """
    当邮箱收到新的账单邮件时，立即计算并推送一份截止当前的本月账单
    （若新账单还更新了上月未出账数据，也一并推送更新后的上月完整月账单）。
    """
    target_yms: List[Tuple[int, int]] = sorted(
        set(sync_res.affected_months) | {(now.year, now.month)}
    )
    # 最多推送最近 2 个相关月份（如跨月账单同时涉及上月+本月），避免一次补发很多旧账单刷屏
    target_yms = [ym for ym in target_yms if (ym[0], ym[1]) >= (now.year - 1, 1)][-2:]

    pushed_msgs: List[str] = []
    db = FinanceDB(cfg.db_path)
    try:
        for y, m in target_yms:
            if (y, m) == (now.year, now.month):
                anchor = now.date()
                header = (
                    f"📬 邮箱收到新账单已自动入库（新增 {sync_res.total_inserted} 笔，"
                    f"去重 {sync_res.dedup_res.merged_cross_channel} 笔，"
                    f"汇率校准 {sync_res.dedup_res.reconciled_notifications} 笔）\n"
                    f"以下为截止 {now.strftime('%Y-%m-%d %H:%M')} 的最新本月账单：\n\n"
                )
            else:
                last_day = calendar.monthrange(y, m)[1]
                anchor = date(y, m, last_day)
                header = (
                    f"📬 邮箱新账单补齐/更新了 {y:04d}-{m:02d} 账期数据（新增 {sync_res.total_inserted} 笔，"
                    f"去重 {sync_res.dedup_res.merged_cross_channel} 笔），以下为更新后的月账单：\n\n"
                )
            summary = build_summary(db, "monthly", anchor)
            dash_url = build_dashboard_url(cfg.server.public_url, "monthly", anchor, cfg.server.dashboard_token)
            body = (
                render_brief_notification(summary, dash_url)
                if cfg.notify.brief_push
                else render_markdown_report(summary, dash_url)
            )
            md = header + body
            _, msg = send_notification(cfg.notify, summary.title, md, dry_run=dry_run)
            pushed_msgs.append(f"{y:04d}-{m:02d}: {msg}")
    finally:
        db.close()
    return pushed_msgs


def check_and_run_scheduled_tasks(
    cfg: AppConfig, now: datetime, last_runs: Dict[str, str], dry_run: bool = False
) -> Dict[str, str]:
    """
    检查当前时间是否到达每日/每周/每月推送或固定订阅入账时间点。
    last_runs 按任务名记录上次触发日期 YYYY-MM-DD，防止同一分钟重复触发。
    """
    today_key = now.strftime("%Y-%m-%d")
    triggered: Dict[str, str] = {}
    sched = cfg.schedule

    # 1. 每日例行检查固定订阅 + 兜底邮箱同步
    if _hhmm_reached(now, sched.imap_sync_time) and last_runs.get("imap_sync") != today_key:
        last_runs["imap_sync"] = today_key
        rec_added = ensure_recurring_for_month(cfg, now.year, now.month)
        sync_res = sync_cmb_emails_detailed(cfg, days=45, only_unseen_keys=True)
        triggered["imap_sync"] = f"{sync_res.message} (固定订阅新增 {rec_added} 笔)"
        if sync_res.new_bill_mails > 0:
            pushed = push_month_reports_on_new_mail(cfg, sync_res, now, dry_run=dry_run)
            triggered["imap_new_bill_push"] = " | ".join(pushed)

    # 2. 每日账单推送（默认仅当日有真实消费才推，无消费静默跳过）
    if _hhmm_reached(now, sched.daily_time) and last_runs.get("daily") != today_key:
        last_runs["daily"] = today_key
        ensure_recurring_for_month(cfg, now.year, now.month)
        db = FinanceDB(cfg.db_path)
        try:
            summary = build_summary(db, "daily", now.date())
            if sched.daily_only_if_expense and summary.expense_count == 0 and summary.total_expense <= 0:
                triggered["daily"] = "今日无消费，跳过日报推送"
            else:
                dash_url = build_dashboard_url(cfg.server.public_url, "daily", now.date(), cfg.server.dashboard_token)
                md = (
                    render_brief_notification(summary, dash_url)
                    if cfg.notify.brief_push
                    else render_markdown_report(summary, dash_url)
                )
                _, msg = send_notification(cfg.notify, summary.title, md, dry_run=dry_run)
                triggered["daily"] = msg
        finally:
            db.close()

    # 3. 每周账单推送（默认周日 21:40）
    if (
        now.weekday() == sched.weekly_weekday
        and _hhmm_reached(now, sched.weekly_time)
        and last_runs.get("weekly") != today_key
    ):
        last_runs["weekly"] = today_key
        db = FinanceDB(cfg.db_path)
        try:
            summary = build_summary(db, "weekly", now.date())
            dash_url = build_dashboard_url(cfg.server.public_url, "weekly", now.date(), cfg.server.dashboard_token)
            md = (
                render_brief_notification(summary, dash_url)
                if cfg.notify.brief_push
                else render_markdown_report(summary, dash_url)
            )
            _, msg = send_notification(cfg.notify, summary.title, md, dry_run=dry_run)
            triggered["weekly"] = msg
        finally:
            db.close()

    # 4. 每月账单推送（默认每月 1 日 09:00，汇总上个月完整账单）
    if (
        now.day == sched.monthly_day
        and _hhmm_reached(now, sched.monthly_time)
        and last_runs.get("monthly") != today_key
    ):
        last_runs["monthly"] = today_key
        anchor = _previous_month_anchor(now.date())
        db = FinanceDB(cfg.db_path)
        try:
            summary = build_summary(db, "monthly", anchor)
            dash_url = build_dashboard_url(cfg.server.public_url, "monthly", anchor, cfg.server.dashboard_token)
            md = (
                render_brief_notification(summary, dash_url)
                if cfg.notify.brief_push
                else render_markdown_report(summary, dash_url)
            )
            _, msg = send_notification(cfg.notify, summary.title, md, dry_run=dry_run)
            triggered["monthly"] = msg
        finally:
            db.close()

    return triggered


def run_daemon(cfg: AppConfig, dry_run: bool = False) -> None:
    """
    一体化全自动常驻服务：
    - 实时监听 Android MacroDroid 推送的微信/招行通知（HTTP Webhook）
    - 每 3 分钟轻量监听 QQ 邮箱新到的招行信用卡账单邮件，一旦到达立即入库并推送截止月账单
    - 每日 / 每周 / 每月自动生成账单并推送到 QQ 机器人 / 微信
    """
    srv = create_server(cfg)
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()

    poll_sec = max(60, cfg.schedule.imap_poll_seconds)
    print("=" * 60, flush=True)
    print("🚀 财务管理助手全自动常驻服务已启动", flush=True)
    print(f"  1. 财务可视化看板网站: {cfg.server.public_url}/", flush=True)
    print(f"  2. Android 实时通知入口: http://{cfg.server.host}:{cfg.server.port}/api/ingest/notification", flush=True)
    print(
        f"  2. QQ 邮箱新账单实时监听: {'已启用' if cfg.imap.enabled and cfg.imap.auth_code else '待填写授权码'} "
        f"({cfg.imap.username}, 每 {poll_sec}s 检查一次，新账单到达立即推月账单)",
        flush=True,
    )
    print(
        f"  3. 自动推送计划 ({cfg.notify.channel}): "
        f"每日 {cfg.schedule.daily_time} | 每周日 {cfg.schedule.weekly_time} | 每月{cfg.schedule.monthly_day}日 {cfg.schedule.monthly_time}",
        flush=True,
    )
    print("按 Ctrl+C 停止服务。", flush=True)
    print("=" * 60, flush=True)

    # 启动时先将邮箱内已有历史账单邮件标记到 synced_emails，避免重启容器时把旧邮件当新邮件重复推送
    try:
        sync_cmb_emails_detailed(cfg, days=60, seed_only=True)
    except Exception as exc:
        print(f"[启动初始化] 邮箱历史标记警告: {exc}", flush=True)

    last_runs: Dict[str, str] = {}
    last_imap_poll = time.monotonic()

    try:
        while True:
            now = datetime.now()
            triggered = check_and_run_scheduled_tasks(cfg, now, last_runs, dry_run=dry_run)
            for name, msg in triggered.items():
                print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] [定时任务:{name}] {msg}", flush=True)

            # 每 poll_sec 秒（默认 3 分钟）轻量轮询一次近 7 天新到的招行账单邮件
            if time.monotonic() - last_imap_poll >= poll_sec:
                last_imap_poll = time.monotonic()
                try:
                    sync_res = sync_cmb_emails_detailed(cfg, days=7, only_unseen_keys=True)
                    if sync_res.new_bill_mails > 0:
                        pushed = push_month_reports_on_new_mail(cfg, sync_res, now, dry_run=dry_run)
                        print(
                            f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] [新账单邮件触发] "
                            f"{sync_res.message} -> 已立即推送月账单: {' | '.join(pushed)}",
                            flush=True,
                        )
                except Exception as exc:
                    print(f"[{now.strftime('%Y-%m-%d %H:%M:%S')}] [邮箱轮询异常] {exc}", flush=True)

            time.sleep(20)
    except KeyboardInterrupt:
        print("\n正在关闭服务...")
    finally:
        if hasattr(srv, "share_mgr"):
            srv.share_mgr.shutdown()  # type: ignore[attr-defined]
        srv.shutdown()
        srv.server_close()
        srv._finance_db.close()  # type: ignore[attr-defined]
