from __future__ import annotations

from dataclasses import dataclass
from typing import Set

from .config import AccountsConfig
from .db import FinanceDB
from .models import AccountType, DedupStatus, Direction, SourceType, Transaction

WECHAT_BANK_HINTS = ("财付通", "微信", "tenpay", "wechat")
ALIPAY_BANK_HINTS = ("支付宝", "alipay", "蚂蚁", "网联")
CMB_PAYMENT_HINTS = ("招商银行", "招行", "cmb")

REFUND_HINTS = (
    "退款",
    "退还",
    "退回",
    "退货",
    "撤单",
    "冲正",
    "refund",
    "reversal",
    "已退",
)
EXPLICIT_FULL_REFUND_HINTS = (
    "已全额退款",
    "全额退款",
    "对方已退还",
    "转账已退还",
    "已退还",
    "退款成功",
)
PARTIAL_REFUND_HINTS = ("部分退款",)


@dataclass
class DedupResult:
    reconciled_notifications: int = 0
    merged_cross_channel: int = 0
    refund_offset_pairs: int = 0
    refund_offset_records: int = 0


def _is_wallet_account(account: AccountType) -> bool:
    return account in (AccountType.WECHAT, AccountType.ALIPAY)


def _is_cmb_account(account: AccountType) -> bool:
    return account in (AccountType.CMB_DEBIT, AccountType.CMB_UNIONPAY, AccountType.CMB_VISA)


def _wallet_explicitly_uses_cmb(tx: Transaction, accounts: AccountsConfig) -> bool:
    pm_l = (tx.payment_method or "").lower()
    if any(h in pm_l for h in CMB_PAYMENT_HINTS):
        return True
    cmb_last4s = {
        x for x in (accounts.cmb_debit_last4, accounts.cmb_unionpay_last4, accounts.cmb_visa_last4) if x
    }
    return bool(tx.card_last4 and tx.card_last4 in cmb_last4s)


def _cmb_matches_wallet_channel(cmb_tx: Transaction, wallet_tx: Transaction) -> bool:
    text = f"{cmb_tx.merchant} {cmb_tx.description}".lower()
    hints = WECHAT_BANK_HINTS if wallet_tx.account == AccountType.WECHAT else ALIPAY_BANK_HINTS
    if any(h in text for h in hints):
        return True
    wallet_merchant = (wallet_tx.merchant or "").strip().lower()
    if len(wallet_merchant) >= 2 and wallet_merchant in text:
        return True
    return False


def _tx_full_text(tx: Transaction) -> str:
    return f"{tx.merchant} {tx.description} {tx.raw_text}".lower()


def _is_refund_income(tx: Transaction) -> bool:
    if tx.direction != Direction.INCOME:
        return False
    text = _tx_full_text(tx)
    if any(p in text for p in PARTIAL_REFUND_HINTS):
        return False
    return any(h in text for h in REFUND_HINTS)


def _is_explicit_full_refund(tx: Transaction) -> bool:
    text = _tx_full_text(tx)
    if any(p in text for p in PARTIAL_REFUND_HINTS):
        return False
    return any(h in text for h in EXPLICIT_FULL_REFUND_HINTS)


def _merchant_related(exp_tx: Transaction, ref_tx: Transaction) -> bool:
    m1 = (exp_tx.merchant or "").strip().lower()
    m2 = (ref_tx.merchant or "").strip().lower()
    if m1 and m2 and (m1 == m2 or (len(m1) >= 2 and m1 in m2) or (len(m2) >= 2 and m2 in m1)):
        return True
    t1 = _tx_full_text(exp_tx)
    t2 = _tx_full_text(ref_tx)
    # 微信转账退款配对
    if "转账" in t1 and "转账" in t2:
        return True
    # 退款描述中包含原商户名
    if len(m1) >= 2 and m1 in t2:
        return True
    return False


def _offset_full_refunds(db: FinanceDB, result: DedupResult) -> None:
    """
    步骤 3：全额退款自动抵消（微信转账退款 + 支付宝/微信/招行等其他应用全额退款）。
    - 成对抵消：找到与退款收入金额完全一致的原支出（90 天内），双边均标记为 refund_offset，不体现在账单中。
    - 单边显式全额退款：若账单状态已明确写明“已全额退款 / 对方已退还 / 全额退款”，同样标记为 refund_offset。
    - 部分退款因金额不等不会被误隐藏。
    """
    active_txs = db.list_transactions(only_active=True)
    refund_incomes = [t for t in active_txs if _is_refund_income(t)]
    expenses = [t for t in active_txs if t.direction == Direction.EXPENSE and not t.is_internal_transfer]

    used_expense_ids: Set[int] = set()
    used_refund_ids: Set[int] = set()

    for ref_tx in refund_incomes:
        if ref_tx.id is None:
            continue
        best_exp = None
        best_score = -1

        for exp_tx in expenses:
            if exp_tx.id is None or exp_tx.id in used_expense_ids:
                continue

            # 金额必须全额一致（支持外币同币种原额一致或人民币一致）
            same_cny = abs(exp_tx.amount_cny - ref_tx.amount_cny) <= 0.01
            same_fx = (
                exp_tx.original_currency != "CNY"
                and exp_tx.original_currency == ref_tx.original_currency
                and abs(exp_tx.original_amount - ref_tx.original_amount) <= 0.01
            )
            if not (same_cny or same_fx):
                continue

            # 时间合理性：退款通常在原支出之后（允许 24 小时内时钟/记账日误差），且不超过 90 天
            delta_sec = (ref_tx.tx_time - exp_tx.tx_time).total_seconds()
            if delta_sec < -24 * 3600 or delta_sec > 90 * 24 * 3600:
                continue

            same_account = (
                exp_tx.account == ref_tx.account
                or (exp_tx.linked_account and exp_tx.linked_account == ref_tx.account.value)
            )
            related_merchant = _merchant_related(exp_tx, ref_tx)
            if not (same_account or related_merchant):
                continue

            # 打分选最精准匹配：同渠道 + 商户匹配 + 时间最近
            score = (100 if same_account else 0) + (50 if related_merchant else 0) - int(abs(delta_sec) / 3600)
            if score > best_score:
                best_score = score
                best_exp = exp_tx

        if best_exp is not None and best_exp.id is not None:
            db.mark_dedup(best_exp.id, ref_tx.id, DedupStatus.REFUND_OFFSET)
            db.mark_dedup(ref_tx.id, best_exp.id, DedupStatus.REFUND_OFFSET)
            used_expense_ids.add(best_exp.id)
            used_refund_ids.add(ref_tx.id)
            result.refund_offset_pairs += 1
            result.refund_offset_records += 2

    # 兜底：处理单边明确标为“已全额退款 / 对方已退还 / 全额退款”的记录（例如跨期仅导入一侧时）
    remaining_active = db.list_transactions(only_active=True)
    for tx in remaining_active:
        if tx.id is None or tx.id in used_expense_ids or tx.id in used_refund_ids:
            continue
        if _is_explicit_full_refund(tx):
            db.mark_dedup(tx.id, tx.id, DedupStatus.REFUND_OFFSET)
            result.refund_offset_records += 1


def run_dedup_and_reconcile(db: FinanceDB, accounts: AccountsConfig) -> DedupResult:
    """
    执行三步去重、校准与全额退款抵消：
    1. 实时通知 vs 官方账单校准（同一笔消费月末导入官方文件后，以官方账单金额/汇率为准）
    2. 跨渠道去重（微信 / 支付宝 绑招行储蓄卡或信用卡消费）：
       - 保留信息更丰富的钱包侧（微信 / 支付宝）记录为主记录
       - 将招行侧记录标记为 merged_duplicate，并在主记录写入 linked_account 保留真实扣款卡来源
    3. 全额退款抵消（微信转账全额退款及其他应用全额退款）：
       - 原支出与全额退款双边抵消，标记为 refund_offset，不体现在账单中
    """
    result = DedupResult()
    active_txs = db.list_transactions(only_active=True)

    # --- Step 1: 官方账单校准实时通知 ---
    file_txs = [t for t in active_txs if t.source_type == SourceType.FILE]
    notif_txs = [t for t in active_txs if t.source_type == SourceType.NOTIFICATION]
    used_notif_ids: Set[int] = set()

    for f_tx in file_txs:
        if f_tx.id is None:
            continue
        for n_tx in notif_txs:
            if n_tx.id is None or n_tx.id in used_notif_ids:
                continue
            if n_tx.account != f_tx.account or n_tx.direction != f_tx.direction:
                continue
            diff_sec = abs((f_tx.tx_time - n_tx.tx_time).total_seconds())
            if diff_sec > 48 * 3600:
                continue

            same_orig = (
                n_tx.original_currency == f_tx.original_currency
                and abs(n_tx.original_amount - f_tx.original_amount) <= 0.01
            )
            same_cny = abs(n_tx.amount_cny - f_tx.amount_cny) <= 0.01
            if same_orig or same_cny:
                db.mark_dedup(n_tx.id, f_tx.id, DedupStatus.RECONCILED_BY_FILE)
                used_notif_ids.add(n_tx.id)
                result.reconciled_notifications += 1
                break

    # --- Step 2: 微信 / 支付宝 绑招行卡跨渠道去重 ---
    active_txs = db.list_transactions(only_active=True)
    wallet_candidates = [t for t in active_txs if _is_wallet_account(t.account)]
    cmb_candidates = [t for t in active_txs if _is_cmb_account(t.account)]
    used_cmb_ids: Set[int] = set()

    for w_tx in wallet_candidates:
        if w_tx.id is None:
            continue
        explicit_cmb = _wallet_explicitly_uses_cmb(w_tx, accounts)
        if w_tx.source_type == SourceType.FILE and not explicit_cmb:
            continue

        best_match = None
        best_time_diff = float("inf")

        for cmb_tx in cmb_candidates:
            if cmb_tx.id is None or cmb_tx.id in used_cmb_ids:
                continue
            if cmb_tx.direction != w_tx.direction:
                continue
            if abs(cmb_tx.amount_cny - w_tx.amount_cny) > 0.01:
                continue
            if w_tx.card_last4 and cmb_tx.card_last4 and w_tx.card_last4 != cmb_tx.card_last4:
                continue

            diff_sec = abs((cmb_tx.tx_time - w_tx.tx_time).total_seconds())
            if not _cmb_matches_wallet_channel(cmb_tx, w_tx):
                continue

            if explicit_cmb:
                if diff_sec > 48 * 3600:
                    continue
            else:
                w_merch = (w_tx.merchant or "").strip().lower()
                cmb_text = f"{cmb_tx.merchant} {cmb_tx.description}".lower()
                merchant_hit = len(w_merch) >= 2 and w_merch in cmb_text
                if diff_sec > 600 and not (merchant_hit and diff_sec <= 48 * 3600):
                    continue

            if diff_sec < best_time_diff:
                best_time_diff = diff_sec
                best_match = cmb_tx

        if best_match is not None and best_match.id is not None:
            db.mark_dedup(
                duplicate_id=best_match.id,
                primary_id=w_tx.id,
                status=DedupStatus.MERGED_DUPLICATE,
                linked_account=best_match.account.value,
            )
            used_cmb_ids.add(best_match.id)
            result.merged_cross_channel += 1

    # --- Step 3: 微信转账全额退款及其他应用全额退款抵消 ---
    _offset_full_refunds(db, result)

    return result
