from __future__ import annotations

import calendar
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

from .db import FinanceDB
from .models import AccountType, DedupStatus, Direction, Transaction


@dataclass
class PeriodSummary:
    period: str
    title: str
    start_dt: datetime
    end_dt: datetime
    total_expense: float
    total_income: float
    net_flow: float
    expense_count: int
    income_count: int
    by_category: List[Tuple[str, float, int]]
    by_account: List[Tuple[str, float, int]]
    fx_transactions: List[Transaction]
    top_expenses: List[Transaction]
    internal_transfers: List[Transaction]
    dedup_merged_count: int
    reconciled_count: int
    refund_offset_count: int = 0


def resolve_period_range(
    period: str,
    ref_date: date,
    start_str: Optional[str] = None,
    end_str: Optional[str] = None,
) -> Tuple[Optional[datetime], Optional[datetime], str]:
    p = period.lower()
    if p == "all":
        return None, None, "全部历史账单"
    if p == "custom" and start_str and end_str:
        s_d = datetime.strptime(start_str, "%Y-%m-%d").date()
        e_d = datetime.strptime(end_str, "%Y-%m-%d").date()
        return (
            datetime.combine(s_d, datetime.min.time()),
            datetime.combine(e_d, datetime.max.time().replace(microsecond=0)),
            f"自定义账单（{s_d.strftime('%Y-%m-%d')} ~ {e_d.strftime('%Y-%m-%d')}）",
        )
    if p == "daily":
        start = datetime.combine(ref_date, datetime.min.time())
        end = datetime.combine(ref_date, datetime.max.time().replace(microsecond=0))
        title = f"每日财务账单（{ref_date.strftime('%Y-%m-%d')}）"
        return start, end, title
    if p == "weekly":
        monday = ref_date - timedelta(days=ref_date.weekday())
        sunday = monday + timedelta(days=6)
        start = datetime.combine(monday, datetime.min.time())
        end = datetime.combine(sunday, datetime.max.time().replace(microsecond=0))
        title = f"每周财务账单（{monday.strftime('%Y-%m-%d')} ~ {sunday.strftime('%Y-%m-%d')}）"
        return start, end, title
    if p == "monthly":
        first = ref_date.replace(day=1)
        last_day = calendar.monthrange(ref_date.year, ref_date.month)[1]
        last = ref_date.replace(day=last_day)
        start = datetime.combine(first, datetime.min.time())
        end = datetime.combine(last, datetime.max.time().replace(microsecond=0))
        title = f"月度财务账单（{ref_date.strftime('%Y年%m月')}）"
        return start, end, title
    raise ValueError(f"不支持的周期类型: {period}，可选 daily / weekly / monthly / all / custom")


def build_summary(db: FinanceDB, period: str, ref_date: date) -> PeriodSummary:
    start_dt, end_dt, title = resolve_period_range(period, ref_date)
    all_txs = db.list_transactions(start_dt=start_dt, end_dt=end_dt, only_active=False)

    dedup_merged_count = sum(1 for t in all_txs if t.dedup_status == DedupStatus.MERGED_DUPLICATE)
    reconciled_count = sum(1 for t in all_txs if t.dedup_status == DedupStatus.RECONCILED_BY_FILE)
    refund_offset_count = sum(1 for t in all_txs if t.dedup_status == DedupStatus.REFUND_OFFSET)

    active_txs = [t for t in all_txs if t.dedup_status == DedupStatus.ACTIVE]
    internal_transfers = [t for t in active_txs if t.is_internal_transfer]
    real_txs = [t for t in active_txs if not t.is_internal_transfer]

    expenses = [t for t in real_txs if t.direction == Direction.EXPENSE]
    incomes = [t for t in real_txs if t.direction == Direction.INCOME]

    total_expense = round(sum(t.amount_cny for t in expenses), 2)
    total_income = round(sum(t.amount_cny for t in incomes), 2)
    net_flow = round(total_income - total_expense, 2)

    cat_sum: Dict[str, float] = defaultdict(float)
    cat_cnt: Dict[str, int] = defaultdict(int)
    acc_sum: Dict[str, float] = defaultdict(float)
    acc_cnt: Dict[str, int] = defaultdict(int)

    for tx in expenses:
        cat = tx.category or "其他支出"
        cat_sum[cat] += tx.amount_cny
        cat_cnt[cat] += 1

        acc_label = tx.account.label
        if tx.linked_account:
            try:
                linked_label = AccountType(tx.linked_account).label
                acc_label = f"{acc_label}（扣{linked_label}）"
            except ValueError:
                pass
        acc_sum[acc_label] += tx.amount_cny
        acc_cnt[acc_label] += 1

    by_category = sorted(
        [(k, round(v, 2), cat_cnt[k]) for k, v in cat_sum.items()],
        key=lambda x: x[1],
        reverse=True,
    )
    by_account = sorted(
        [(k, round(v, 2), acc_cnt[k]) for k, v in acc_sum.items()],
        key=lambda x: x[1],
        reverse=True,
    )

    fx_txs = [t for t in real_txs if t.original_currency.upper() != "CNY"]
    top_expenses = sorted(expenses, key=lambda t: t.amount_cny, reverse=True)[:5]

    return PeriodSummary(
        period=period,
        title=title,
        start_dt=start_dt or datetime.min,
        end_dt=end_dt or datetime.max,
        total_expense=total_expense,
        total_income=total_income,
        net_flow=net_flow,
        expense_count=len(expenses),
        income_count=len(incomes),
        by_category=by_category,
        by_account=by_account,
        fx_transactions=fx_txs,
        top_expenses=top_expenses,
        internal_transfers=internal_transfers,
        dedup_merged_count=dedup_merged_count,
        reconciled_count=reconciled_count,
        refund_offset_count=refund_offset_count,
    )


def build_dashboard_url(
    public_url: str, period: str, ref_date: date, dashboard_token: str = ""
) -> str:
    base = (public_url or "http://127.0.0.1:8765").rstrip("/")
    url = f"{base}/?period={period}&date={ref_date.strftime('%Y-%m-%d')}"
    if dashboard_token:
        url += f"&token={dashboard_token}"
    return url


def render_brief_notification(summary: PeriodSummary, dashboard_url: str) -> str:
    """精简版推送消息：核心收支汇总 + TOP 3 支出分类 + 看板直达链接。"""
    lines: List[str] = [
        f"## {summary.title}",
        "",
        f"- **总支出**：¥{summary.total_expense:,.2f}（{summary.expense_count} 笔）",
        f"- **总收入**：¥{summary.total_income:,.2f}（{summary.income_count} 笔）",
        f"- **净结余**：¥{summary.net_flow:+,.2f}",
    ]

    if summary.by_category:
        top3 = []
        for cat, amt, _ in summary.by_category[:3]:
            pct = (amt / summary.total_expense * 100) if summary.total_expense > 0 else 0.0
            top3.append(f"{cat} ¥{amt:,.2f}({pct:.0f}%)")
        lines.append(f"- **主要支出**：{' · '.join(top3)}")

    notes = []
    if summary.dedup_merged_count:
        notes.append(f"跨渠道去重 {summary.dedup_merged_count} 笔")
    if summary.reconciled_count:
        notes.append(f"账单校准 {summary.reconciled_count} 笔")
    if summary.refund_offset_count:
        notes.append(f"全额退款已隐藏 {summary.refund_offset_count} 条")
    if notes:
        lines.append(f"- **智能处理**：{' · '.join(notes)}")

    lines.extend(["", f"👉 **查看多维图表与明细**：{dashboard_url}"])
    return "\n".join(lines)


def render_markdown_report(summary: PeriodSummary, dashboard_url: str = "") -> str:
    lines: List[str] = [
        f"## {summary.title}",
        "",
        "### 收支总览",
        f"- **总支出**：¥{summary.total_expense:,.2f}（{summary.expense_count} 笔）",
        f"- **总收入**：¥{summary.total_income:,.2f}（{summary.income_count} 笔）",
        f"- **净结余**：¥{summary.net_flow:+,.2f}",
    ]

    if summary.dedup_merged_count or summary.reconciled_count:
        lines.append(
            f"- **智能去重/校准**：已合并跨渠道重复扣款 {summary.dedup_merged_count} 笔，"
            f"官方账单校准实时通知 {summary.reconciled_count} 笔"
        )

    if summary.by_category:
        lines.extend(["", "### 支出分类统计"])
        for cat, amt, cnt in summary.by_category:
            pct = (amt / summary.total_expense * 100) if summary.total_expense > 0 else 0.0
            lines.append(f"- **{cat}**：¥{amt:,.2f}（{pct:.1f}%，{cnt} 笔）")

    if summary.by_account:
        lines.extend(["", "### 支付渠道分布"])
        for acc, amt, cnt in summary.by_account:
            pct = (amt / summary.total_expense * 100) if summary.total_expense > 0 else 0.0
            lines.append(f"- **{acc}**：¥{amt:,.2f}（{pct:.1f}%，{cnt} 笔）")

    if summary.fx_transactions:
        lines.extend(["", "### Visa / 外币消费折算明细"])
        for tx in summary.fx_transactions:
            tag = "估算汇率" if tx.fx_is_estimated else "账单实入账"
            lines.append(
                f"- {tx.tx_time.strftime('%m-%d')} {tx.merchant}："
                f"{tx.original_currency} {tx.original_amount:,.2f} ≈ **¥{tx.amount_cny:,.2f}**"
                f"（汇率 {tx.fx_rate:.4f}，{tag}）"
            )

    if summary.top_expenses:
        lines.extend(["", "### 大额支出 TOP 5"])
        for idx, tx in enumerate(summary.top_expenses, 1):
            lines.append(
                f"{idx}. {tx.tx_time.strftime('%m-%d %H:%M')} | {tx.merchant} | "
                f"**¥{tx.amount_cny:,.2f}** | {tx.category} | {tx.account.label}"
            )

    if summary.internal_transfers:
        total_int = sum(t.amount_cny for t in summary.internal_transfers)
        lines.extend(
            [
                "",
                "### 内部转账 / 信用卡还款（不计入消费支出）",
                f"- 共 {len(summary.internal_transfers)} 笔，合计 ¥{total_int:,.2f}",
            ]
        )

    if dashboard_url:
        lines.extend(["", f"👉 **在线查看多维图表与明细**：{dashboard_url}"])

    return "\n".join(lines)


def _serialize_tx(tx: Transaction) -> dict:
    linked_label = ""
    if tx.linked_account:
        try:
            linked_label = AccountType(tx.linked_account).label
        except ValueError:
            linked_label = tx.linked_account
    return {
        "id": tx.id,
        "tx_time": tx.tx_time.strftime("%Y-%m-%d %H:%M:%S"),
        "date": tx.tx_time.strftime("%Y-%m-%d"),
        "account": tx.account.value,
        "account_label": tx.account.label,
        "linked_account": tx.linked_account,
        "linked_account_label": linked_label,
        "direction": tx.direction.value,
        "amount_cny": round(tx.amount_cny, 2),
        "original_amount": round(tx.original_amount, 2),
        "original_currency": tx.original_currency,
        "fx_rate": tx.fx_rate,
        "fx_is_estimated": tx.fx_is_estimated,
        "merchant": tx.merchant,
        "description": tx.description,
        "payment_method": tx.payment_method,
        "card_last4": tx.card_last4,
        "category": tx.category or ("其他支出" if tx.direction == Direction.EXPENSE else "其他收入"),
        "is_internal_transfer": tx.is_internal_transfer,
        "source_type": tx.source_type.value,
        "dedup_status": tx.dedup_status.value,
    }


def build_dashboard_data(
    db: FinanceDB,
    period: str,
    ref_date: date,
    account: str = "",
    direction: str = "",
    category: str = "",
    query: str = "",
    start_str: Optional[str] = None,
    end_str: Optional[str] = None,
) -> dict:
    """为前端多维财务看板网站提供结构化 JSON 数据。"""
    start_dt, end_dt, title = resolve_period_range(period, ref_date, start_str=start_str, end_str=end_str)
    all_txs = db.list_transactions(start_dt=start_dt, end_dt=end_dt, only_active=False)

    dedup_merged_count = sum(1 for t in all_txs if t.dedup_status == DedupStatus.MERGED_DUPLICATE)
    reconciled_count = sum(1 for t in all_txs if t.dedup_status == DedupStatus.RECONCILED_BY_FILE)
    refund_offset_count = sum(1 for t in all_txs if t.dedup_status == DedupStatus.REFUND_OFFSET)

    active_txs = [t for t in all_txs if t.dedup_status == DedupStatus.ACTIVE]
    internal_transfers = [t for t in active_txs if t.is_internal_transfer]
    real_all = [t for t in active_txs if not t.is_internal_transfer]
    excluded_records = [t for t in all_txs if t.dedup_status != DedupStatus.ACTIVE]

    # 可选过滤项（基于本期所有有效交易）
    available_categories = sorted(
        {t.category or ("其他支出" if t.direction == Direction.EXPENSE else "其他收入") for t in real_all}
    )

    # 应用前端筛选条件
    q_l = (query or "").strip().lower()
    filtered: List[Transaction] = []
    for tx in real_all:
        if account and tx.account.value != account and tx.linked_account != account:
            continue
        if direction and tx.direction.value != direction:
            continue
        tx_cat = tx.category or ("其他支出" if tx.direction == Direction.EXPENSE else "其他收入")
        if category and tx_cat != category:
            continue
        if q_l:
            hay = f"{tx.merchant} {tx.description} {tx.payment_method} {tx_cat}".lower()
            if q_l not in hay:
                continue
        filtered.append(tx)

    expenses = [t for t in filtered if t.direction == Direction.EXPENSE]
    incomes = [t for t in filtered if t.direction == Direction.INCOME]

    total_expense = round(sum(t.amount_cny for t in expenses), 2)
    total_income = round(sum(t.amount_cny for t in incomes), 2)
    net_flow = round(total_income - total_expense, 2)

    # 支出分类统计
    exp_cat_sum: Dict[str, float] = defaultdict(float)
    exp_cat_cnt: Dict[str, int] = defaultdict(int)
    for tx in expenses:
        c = tx.category or "其他支出"
        exp_cat_sum[c] += tx.amount_cny
        exp_cat_cnt[c] += 1
    expense_by_category = [
        {
            "name": k,
            "amount": round(v, 2),
            "count": exp_cat_cnt[k],
            "pct": round(v / total_expense * 100, 1) if total_expense > 0 else 0.0,
        }
        for k, v in sorted(exp_cat_sum.items(), key=lambda x: x[1], reverse=True)
    ]

    # 收入分类统计
    inc_cat_sum: Dict[str, float] = defaultdict(float)
    inc_cat_cnt: Dict[str, int] = defaultdict(int)
    for tx in incomes:
        c = tx.category or "其他收入"
        inc_cat_sum[c] += tx.amount_cny
        inc_cat_cnt[c] += 1
    income_by_category = [
        {
            "name": k,
            "amount": round(v, 2),
            "count": inc_cat_cnt[k],
            "pct": round(v / total_income * 100, 1) if total_income > 0 else 0.0,
        }
        for k, v in sorted(inc_cat_sum.items(), key=lambda x: x[1], reverse=True)
    ]

    # 支付渠道分布（支出）
    acc_sum: Dict[str, float] = defaultdict(float)
    acc_cnt: Dict[str, int] = defaultdict(int)
    acc_key_map: Dict[str, str] = {}
    for tx in expenses:
        label = tx.account.label
        if tx.linked_account:
            try:
                label = f"{label}（扣{AccountType(tx.linked_account).label}）"
            except ValueError:
                pass
        acc_sum[label] += tx.amount_cny
        acc_cnt[label] += 1
        acc_key_map[label] = tx.account.value
    expense_by_account = [
        {
            "key": acc_key_map[k],
            "name": k,
            "amount": round(v, 2),
            "count": acc_cnt[k],
            "pct": round(v / total_expense * 100, 1) if total_expense > 0 else 0.0,
        }
        for k, v in sorted(acc_sum.items(), key=lambda x: x[1], reverse=True)
    ]

    # 每日收支趋势
    day_exp: Dict[str, float] = defaultdict(float)
    day_inc: Dict[str, float] = defaultdict(float)
    for tx in filtered:
        d_key = tx.tx_time.strftime("%Y-%m-%d")
        if tx.direction == Direction.EXPENSE:
            day_exp[d_key] += tx.amount_cny
        elif tx.direction == Direction.INCOME:
            day_inc[d_key] += tx.amount_cny

    if start_dt and end_dt and (end_dt.date() - start_dt.date()).days <= 62:
        trend_days = []
        cur_d = start_dt.date()
        while cur_d <= end_dt.date():
            dk = cur_d.strftime("%Y-%m-%d")
            trend_days.append(
                {
                    "date": dk,
                    "label": cur_d.strftime("%m-%d"),
                    "expense": round(day_exp.get(dk, 0.0), 2),
                    "income": round(day_inc.get(dk, 0.0), 2),
                }
            )
            cur_d += timedelta(days=1)
    else:
        all_days = sorted(set(day_exp.keys()) | set(day_inc.keys()))
        trend_days = [
            {
                "date": dk,
                "label": dk[5:],
                "expense": round(day_exp.get(dk, 0.0), 2),
                "income": round(day_inc.get(dk, 0.0), 2),
            }
            for dk in all_days
        ]

    fx_txs = [_serialize_tx(t) for t in filtered if t.original_currency.upper() != "CNY"]
    top_expenses = [_serialize_tx(t) for t in sorted(expenses, key=lambda x: x.amount_cny, reverse=True)[:5]]

    return {
        "period": period,
        "title": title,
        "ref_date": ref_date.strftime("%Y-%m-%d"),
        "start_date": start_dt.strftime("%Y-%m-%d") if start_dt else "",
        "end_date": end_dt.strftime("%Y-%m-%d") if end_dt else "",
        "kpis": {
            "total_expense": total_expense,
            "total_income": total_income,
            "net_flow": net_flow,
            "expense_count": len(expenses),
            "income_count": len(incomes),
            "dedup_merged_count": dedup_merged_count,
            "reconciled_count": reconciled_count,
            "refund_offset_count": refund_offset_count,
            "internal_transfer_total": round(sum(t.amount_cny for t in internal_transfers), 2),
            "internal_transfer_count": len(internal_transfers),
        },
        "expense_by_category": expense_by_category,
        "income_by_category": income_by_category,
        "expense_by_account": expense_by_account,
        "daily_trend": trend_days,
        "fx_transactions": fx_txs,
        "top_expenses": top_expenses,
        "transactions": [_serialize_tx(t) for t in reversed(filtered)],
        "internal_transfers": [_serialize_tx(t) for t in reversed(internal_transfers)],
        "excluded_records": [_serialize_tx(t) for t in reversed(excluded_records)],
        "filter_options": {
            "accounts": [
                {"value": a.value, "label": a.label}
                for a in (
                    AccountType.WECHAT,
                    AccountType.ALIPAY,
                    AccountType.CMB_DEBIT,
                    AccountType.CMB_UNIONPAY,
                    AccountType.CMB_VISA,
                )
            ],
            "categories": available_categories,
        },
    }
