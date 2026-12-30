from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Optional


class AccountType(str, Enum):
    WECHAT = "wechat"
    ALIPAY = "alipay"
    CMB_DEBIT = "cmb_debit"
    CMB_UNIONPAY = "cmb_unionpay"
    CMB_VISA = "cmb_visa"

    @property
    def label(self) -> str:
        return {
            AccountType.WECHAT: "微信支付",
            AccountType.ALIPAY: "支付宝",
            AccountType.CMB_DEBIT: "招行储蓄卡",
            AccountType.CMB_UNIONPAY: "招行银联卡",
            AccountType.CMB_VISA: "招行Visa卡",
        }[self]


class Direction(str, Enum):
    EXPENSE = "expense"
    INCOME = "income"
    NEUTRAL = "neutral"


class SourceType(str, Enum):
    FILE = "file"
    NOTIFICATION = "notification"


class DedupStatus(str, Enum):
    ACTIVE = "active"
    MERGED_DUPLICATE = "merged_duplicate"          # 跨渠道去重（如微信/支付宝绑招行卡，招行侧标记为合并重复）
    RECONCILED_BY_FILE = "reconciled_by_file"      # 实时通知被月末官方账单校准替代
    REFUND_OFFSET = "refund_offset"                # 全额退款抵消（原支出与退款均不体现在账单中）


@dataclass
class Transaction:
    tx_time: datetime
    account: AccountType
    direction: Direction
    amount_cny: float
    original_amount: float
    original_currency: str = "CNY"
    fx_rate: float = 1.0
    fx_is_estimated: bool = False
    merchant: str = ""
    description: str = ""
    payment_method: str = ""
    card_last4: str = ""
    external_id: str = ""
    category: str = ""
    is_internal_transfer: bool = False
    source_type: SourceType = SourceType.FILE
    source_file: str = ""
    dedup_status: DedupStatus = DedupStatus.ACTIVE
    merged_into_id: Optional[int] = None
    linked_account: str = ""
    raw_text: str = ""
    fingerprint: str = ""
    id: Optional[int] = None
    extra: dict = field(default_factory=dict)
