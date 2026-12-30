from __future__ import annotations

from pathlib import Path
from typing import List, Tuple

from ..config import AccountsConfig
from ..models import Transaction
from .alipay import parse_alipay_bill
from .cmb_credit import parse_cmb_credit_bill
from .cmb_debit import parse_cmb_debit_bill
from .wechat import parse_wechat_bill


def detect_bill_type(path: str | Path) -> str:
    """根据文件名与前 25 行内容自动识别账单类型。"""
    file_path = Path(path)
    name_l = file_path.name.lower()

    if any(k in name_l for k in ("wechat", "wx", "微信")):
        return "wechat"
    if any(k in name_l for k in ("alipay", "zfb", "支付宝")):
        return "alipay"
    if any(k in name_l for k in ("credit", "visa", "unionpay", "信用卡")):
        return "cmb_credit"
    if any(k in name_l for k in ("debit", "储蓄卡", "一卡通")):
        return "cmb_debit"

    if file_path.suffix.lower() in (".csv", ".txt"):
        sample = ""
        for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
            try:
                sample = "\n".join(file_path.read_text(encoding=enc).splitlines()[:25])
                break
            except UnicodeDecodeError:
                continue
        if "微信支付账单" in sample or ("交易单号" in sample and "商户单号" in sample):
            return "wechat"
        if "支付宝" in sample or ("交易订单号" in sample and "商家订单号" in sample):
            return "alipay"
        if "卡号末四位" in sample or "人民币金额" in sample or "原币金额" in sample:
            return "cmb_credit"
        if "联机余额" in sample or "交易摘要" in sample:
            return "cmb_debit"

    raise ValueError(
        f"无法自动识别账单类型，请通过 --source 指定 (wechat / alipay / cmb_debit / cmb_credit): {file_path}"
    )


def parse_bill_file(
    path: str | Path, accounts: AccountsConfig, source_hint: str = "auto"
) -> Tuple[str, List[Transaction]]:
    bill_type = detect_bill_type(path) if source_hint == "auto" else source_hint
    if bill_type == "wechat":
        return bill_type, parse_wechat_bill(path, accounts)
    if bill_type == "alipay":
        return bill_type, parse_alipay_bill(path, accounts)
    if bill_type == "cmb_debit":
        return bill_type, parse_cmb_debit_bill(path, accounts)
    if bill_type == "cmb_credit":
        return bill_type, parse_cmb_credit_bill(path, accounts)
    raise ValueError(f"不支持的账单类型: {bill_type}")
