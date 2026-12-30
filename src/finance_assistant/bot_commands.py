from __future__ import annotations

import calendar
import re
from datetime import date, datetime, timedelta
from typing import Optional
from urllib.parse import quote

from .config import AppConfig
from .db import FinanceDB
from .imap_sync import sync_cmb_emails_detailed
from .models import AccountType, Direction
from .reporter import (
    build_dashboard_data,
    build_dashboard_url,
    build_summary,
    render_brief_notification,
)

ACCOUNT_ALIASES = {
    "微信": AccountType.WECHAT.value,
    "微信支付": AccountType.WECHAT.value,
    "wechat": AccountType.WECHAT.value,
    "支付宝": AccountType.ALIPAY.value,
    "alipay": AccountType.ALIPAY.value,
    "储蓄卡": AccountType.CMB_DEBIT.value,
    "招行储蓄卡": AccountType.CMB_DEBIT.value,
    "一卡通": AccountType.CMB_DEBIT.value,
    "银联": AccountType.CMB_UNIONPAY.value,
    "银联卡": AccountType.CMB_UNIONPAY.value,
    "招行银联": AccountType.CMB_UNIONPAY.value,
    "招行银联卡": AccountType.CMB_UNIONPAY.value,
    "visa": AccountType.CMB_VISA.value,
    "visa卡": AccountType.CMB_VISA.value,
    "招行visa": AccountType.CMB_VISA.value,
    "外币卡": AccountType.CMB_VISA.value,
}

HELP_TEXT = """📊 财务助手自助查账指令：
• 今天 / 昨天 / 本周 / 上周 / 本月 / 上月
• 11月 或 2026-11（查任意月份）
• 查 餐饮 / 查 支付宝 / 查 Visa / 查 星巴克（按分类/渠道/商户查本月）
• 明细 或 明细 15（看最近有效流水）
• 同步（立即拉取 QQ 邮箱招行新账单并校准）
• 分享 或 分享 30（生成限时只读公网分享链接，默认 60 分钟自动关闭）
• 停止分享（立即关闭所有临时分享链接与端口）
• 看板（直接获取多维看板链接）"""


def _prev_month(ref: date) -> date:
    first = ref.replace(day=1)
    return first - timedelta(days=1)


def _format_plain_brief(cfg: AppConfig, db: FinanceDB, period: str, ref: date) -> str:
    summary = build_summary(db, period, ref)
    url = build_dashboard_url(cfg.server.public_url, period, ref, cfg.server.dashboard_token)
    md = render_brief_notification(summary, url)
    return md.replace("## ", "").replace("**", "").replace("\n- ", "\n• ")


def _handle_search(cfg: AppConfig, db: FinanceDB, keyword: str, today: date) -> str:
    kw = keyword.strip()
    if not kw:
        return "请输入查询关键词，例如：查 餐饮、查 支付宝、查 Visa、查 星巴克"

    kw_lower = kw.lower()
    account_filter = ACCOUNT_ALIASES.get(kw_lower, "")

    # 先拉本月全量以判断关键词是否是分类名
    base_data = build_dashboard_data(db, "monthly", today)
    cats = base_data["filter_options"]["categories"]
    cat_filter = ""
    for c in cats:
        if kw == c or (len(kw) >= 2 and kw in c):
            cat_filter = c
            break

    q_filter = "" if (account_filter or cat_filter) else kw
    data = build_dashboard_data(
        db=db,
        period="monthly",
        ref_date=today,
        account=account_filter,
        category=cat_filter,
        query=q_filter,
    )
    k = data["kpis"]
    txs = data["transactions"]

    url = build_dashboard_url(cfg.server.public_url, "monthly", today, cfg.server.dashboard_token)
    if account_filter:
        url += f"&account={quote(account_filter)}"
    if cat_filter:
        url += f"&category={quote(cat_filter)}"
    if q_filter:
        url += f"&q={quote(q_filter)}"

    lines = [
        f"🔍 本月「{kw}」查询结果（{today.strftime('%Y年%m月')}）",
        f"• 支出：¥{k['total_expense']:,.2f}（{k['expense_count']} 笔）",
    ]
    if k["income_count"] > 0:
        lines.append(f"• 收入：¥{k['total_income']:,.2f}（{k['income_count']} 笔）")

    if txs:
        lines.append("")
        lines.append("最近记录：")
        for t in txs[:8]:
            sign = "-" if t["direction"] == "expense" else "+"
            lines.append(
                f"  {t['tx_time'][5:16]} | {t['merchant']} | {sign}¥{t['amount_cny']:,.2f} ({t['account_label']})"
            )
    else:
        lines.append("本月暂无匹配记录。")

    lines.append("")
    lines.append(f"👉 详细筛选视图：{url}")
    return "\n".join(lines)


def _handle_recent(cfg: AppConfig, db: FinanceDB, limit: int, today: date) -> str:
    limit = max(1, min(limit, 30))
    all_active = [
        t for t in db.list_transactions(only_active=True) if not t.is_internal_transfer
    ]
    recent = list(reversed(all_active))[:limit]
    url = build_dashboard_url(cfg.server.public_url, "monthly", today, cfg.server.dashboard_token)
    if not recent:
        return f"暂无有效流水记录。\n👉 看板：{url}"

    lines = [f"🧾 最近 {len(recent)} 笔有效流水："]
    for t in recent:
        sign = "-" if t.direction == Direction.EXPENSE else "+"
        fx_note = f" [{t.original_currency} {t.original_amount:g}]" if t.original_currency != "CNY" else ""
        lines.append(
            f"• {t.tx_time.strftime('%m-%d %H:%M')} | {t.merchant} | "
            f"{sign}¥{t.amount_cny:,.2f}{fx_note} | {t.category} | {t.account.label}"
        )
    lines.append("")
    lines.append(f"👉 完整看板：{url}")
    return "\n".join(lines)


def handle_bot_command(
    cfg: AppConfig, raw_text: str, now: Optional[datetime] = None, share_mgr=None
) -> str:
    """解析用户发给 QQ 机器人的自助查账消息并返回回复文本。"""
    cur_dt = now or datetime.now()
    today = cur_dt.date()
    text = (raw_text or "").strip()
    if not text:
        return HELP_TEXT

    # 去掉常见前缀（如 "/" 或 "查账"）
    text_clean = re.sub(r"^[/!！\s]+", "", text).strip()
    low = text_clean.lower()

    if low in ("帮助", "菜单", "help", "?", "？", "指令"):
        return HELP_TEXT

    if low in ("停止分享", "关闭分享", "取消分享", "unshare"):
        if share_mgr is None:
            return "当前服务未启用分享管理器。"
        res = share_mgr.revoke_all()
        return f"🛑 已立即撤销 {res['revoked_count']} 个分享链接并关闭公网只读端口，恢复 0 暴露。"

    m_share = re.match(r"^(?:分享|share)(?:\s*(\d+))?$", text_clean, re.I)
    if m_share:
        if share_mgr is None:
            return "当前服务未启用分享管理器。"
        ttl = int(m_share.group(1)) if m_share.group(1) else 60
        res = share_mgr.create_share(
            ttl_minutes=ttl,
            period="monthly",
            ref_date=today.strftime("%Y-%m-%d"),
            lock_period=False,
        )
        return (
            f"🔗 限时只读分享链接已生成（仅可查看图表与明细，无法修改数据）：\n"
            f"{res['share_url']}\n\n"
            f"⏱️ 有效期：{res['ttl_minutes']} 分钟（至 {res['expires_at']} 自动关闭端口）\n"
            f"💡 如需提前关闭，回复「停止分享」即可。"
        )

    if low in ("看板", "网址", "链接", "网站", "dashboard"):
        url = build_dashboard_url(cfg.server.public_url, "monthly", today, cfg.server.dashboard_token)
        return f"🌐 个人财务多维看板（30天免密）：\n{url}"

    if low in ("同步", "同步邮箱", "拉账单", "拉取账单", "对账", "sync"):
        res = sync_cmb_emails_detailed(cfg, days=45, only_unseen_keys=False)
        url = build_dashboard_url(cfg.server.public_url, "monthly", today, cfg.server.dashboard_token)
        return (
            f"📬 邮箱同步完成：\n"
            f"• {res.message}\n"
            f"• 跨渠道去重 {res.dedup_res.merged_cross_channel} 笔 · "
            f"汇率校准 {res.dedup_res.reconciled_notifications} 笔 · "
            f"全额退款隐藏 {res.dedup_res.refund_offset_records} 条\n\n"
            f"👉 查看最新看板：{url}"
        )

    db = FinanceDB(cfg.db_path)
    try:
        if low in ("今天", "今日", "日报", "今日账单", "今天账单", "今天花了多少", "today", "daily"):
            return _format_plain_brief(cfg, db, "daily", today)

        if low in ("昨天", "昨日", "昨日账单", "昨天账单", "yesterday"):
            return _format_plain_brief(cfg, db, "daily", today - timedelta(days=1))

        if low in ("本周", "这周", "周报", "本周账单", "weekly", "week"):
            return _format_plain_brief(cfg, db, "weekly", today)

        if low in ("上周", "上周账单"):
            return _format_plain_brief(cfg, db, "weekly", today - timedelta(days=7))

        if low in ("本月", "这个月", "月报", "账单", "本月账单", "monthly", "month"):
            return _format_plain_brief(cfg, db, "monthly", today)

        if low in ("上月", "上个月", "上月账单"):
            return _format_plain_brief(cfg, db, "monthly", _prev_month(today))

        # 明细 [N]
        m_rec = re.match(r"^(?:明细|最近|最近流水|流水)(?:\s*(\d+))?$", text_clean)
        if m_rec:
            n = int(m_rec.group(1)) if m_rec.group(1) else 10
            return _handle_recent(cfg, db, n, today)

        # 指定年月：2026-11 / 2026年11月 / 11月
        m_ym = re.match(r"^(?:(\d{4})\s*[-年/.]\s*)?(\d{1,2})\s*月?(?:账单)?$", text_clean)
        if m_ym:
            year = int(m_ym.group(1)) if m_ym.group(1) else today.year
            month = int(m_ym.group(2))
            if 1 <= month <= 12:
                # 若未写年份且所查月份大于当前月，自动回溯到去年
                if not m_ym.group(1) and month > today.month:
                    year -= 1
                last_day = calendar.monthrange(year, month)[1]
                return _format_plain_brief(cfg, db, "monthly", date(year, month, min(today.day, last_day)))

        # 指定单日：2026-12-28
        m_day = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", text_clean)
        if m_day:
            ref_d = date(int(m_day.group(1)), int(m_day.group(2)), int(m_day.group(3)))
            return _format_plain_brief(cfg, db, "daily", ref_d)

        # 查 <关键词> / 搜索 <关键词>
        m_q = re.match(r"^(?:查|查询|搜|搜索)\s*(.+)$", text_clean)
        if m_q:
            return _handle_search(cfg, db, m_q.group(1), today)

        # 直接发渠道名（如直接发 "支付宝" / "Visa"）也可直接查
        if low in ACCOUNT_ALIASES:
            return _handle_search(cfg, db, text_clean, today)

        return f"未识别指令「{text_clean}」。\n\n{HELP_TEXT}"
    finally:
        db.close()
