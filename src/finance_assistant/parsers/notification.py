from __future__ import annotations

import re
from datetime import datetime
from typing import Optional

from ..config import AccountsConfig
from ..models import AccountType, Direction, SourceType, Transaction


def parse_android_notification(
    app: str,
    title: str,
    text: str,
    accounts: AccountsConfig,
    timestamp: Optional[datetime] = None,
) -> Optional[Transaction]:
    """
    解析 Android MacroDroid / Tasker 推送的微信支付、支付宝与招行通知/短信文本。
    支持示例：
    - 微信支付: "向星巴克付款48.50元" / "微信支付凭证：付款金额￥35.00" / "微信支付收款12.00元"
    - 支付宝:   "支付宝付款成功：向美团外卖付款38.50元" / "你已成功付款29.90元，收款方：盒马鲜生" / "支付宝收款15.00元"
    - 招行信用卡: "您尾号6688的招行信用卡于12月28日消费人民币128.00元"
    - 招行Visa外币: "您尾号8899的招行信用卡消费USD 20.00，商户OPENAI *CHATGPT"
    - 招行储蓄卡: "您账户1234于12月28日银联消费人民币56.00元" / "财付通扣款人民币48.50元"
    """
    tx_time = timestamp or datetime.now()
    app_l = (app or "").lower()
    combined = f"{title} {text}".strip()

    # 1. 微信支付通知
    if "wechat" in app_l or "micromessenger" in app_l or "微信" in app_l or "微信支付" in combined:
        m_amt = re.search(r"(?:付款|支付|消费|收款|到账|金额)[：:\s]*[¥￥]?\s*(\d+(?:\.\d{1,2})?)", combined)
        if not m_amt:
            m_amt = re.search(r"[¥￥]\s*(\d+(?:\.\d{1,2})?)", combined)
        if not m_amt:
            return None
        amount = float(m_amt.group(1))
        direction = Direction.INCOME if any(k in combined for k in ("收款", "到账", "退款")) else Direction.EXPENSE

        m_merchant = re.search(r"向(.+?)(?:付款|支付)", combined)
        merchant = m_merchant.group(1).strip() if m_merchant else (title or "微信支付")

        m_card = re.search(r"(招商银行[^，,。\s)]*\(\d{4}\))", combined)
        payment_method = m_card.group(1) if m_card else "微信支付"
        m_last4 = re.search(r"\((\d{4})\)", payment_method)
        card_last4 = m_last4.group(1) if m_last4 else ""

        return Transaction(
            tx_time=tx_time,
            account=AccountType.WECHAT,
            direction=direction,
            amount_cny=amount,
            original_amount=amount,
            original_currency="CNY",
            merchant=merchant,
            description=combined,
            payment_method=payment_method,
            card_last4=card_last4,
            source_type=SourceType.NOTIFICATION,
            source_file="android_notification",
            raw_text=combined,
        )

    # 2. 支付宝通知（com.eg.android.AlipayGphone / 支付宝）
    if (
        "alipay" in app_l
        or "alipaygphone" in app_l
        or "支付宝" in app_l
        or "支付宝" in combined
        or "花呗" in combined
        or "余额宝" in combined
    ) and not any(k in combined for k in ("招行", "招商银行", "掌上生活")):
        m_amt = re.search(
            r"(?:付款|支付|消费|支出|扣款|收款|到账|转入|收入|金额)[：:\s]*[¥￥]?\s*(\d[\d,]*(?:\.\d{1,2})?)",
            combined,
        )
        if not m_amt:
            m_amt = re.search(r"[¥￥]\s*(\d[\d,]*(?:\.\d{1,2})?)", combined)
        if not m_amt:
            m_amt = re.search(r"(\d[\d,]*(?:\.\d{1,2})?)\s*元", combined)
        if not m_amt:
            return None

        amount = float(m_amt.group(1).replace(",", ""))
        direction = (
            Direction.INCOME
            if any(k in combined for k in ("收款", "到账", "转入", "收入", "退款"))
            and not any(k in combined for k in ("收款方", "向"))
            else Direction.EXPENSE
        )
        # 特殊修正：若同时出现“成功付款”与“收款方”，明确为支出
        if any(k in combined for k in ("付款", "支出", "消费", "扣款")):
            direction = Direction.EXPENSE

        merchant = ""
        for pat in (
            r"向([^\s，,。]+?)(?:付款|支付)",
            r"收款方[：:\s]*([^\s，,。]+)",
            r"商户[：:\s]*([^\s，,。]+)",
            r"在([^\s，,。]+?)(?:消费|付款|支付)",
        ):
            m_m = re.search(pat, combined)
            if m_m:
                merchant = m_m.group(1).strip()
                break
        if not merchant:
            merchant = title if title and "支付宝" not in title else "支付宝交易"

        m_card = re.search(r"(招商银行[^，,。\s)]*\(\d{4}\)|招行[^，,。\s)]*\(\d{4}\))", combined)
        if m_card:
            payment_method = m_card.group(1)
        elif "花呗" in combined:
            payment_method = "花呗"
        elif "余额宝" in combined:
            payment_method = "余额宝"
        else:
            payment_method = "支付宝"

        m_last4 = re.search(r"(?:\(|尾号)(\d{4})", combined)
        card_last4 = m_last4.group(1) if m_last4 else ""

        return Transaction(
            tx_time=tx_time,
            account=AccountType.ALIPAY,
            direction=direction,
            amount_cny=amount,
            original_amount=amount,
            original_currency="CNY",
            merchant=merchant,
            description=combined,
            payment_method=payment_method,
            card_last4=card_last4,
            source_type=SourceType.NOTIFICATION,
            source_file="android_notification",
            raw_text=combined,
        )

    # 3. 招商银行短信 / 招行 App / 掌上生活通知
    if any(k in combined for k in ("招行", "招商银行", "掌上生活", "尾号", "账户")) or "cmb" in app_l:
        m_last4 = re.search(r"(?:尾号|账户|卡号)\D*(\d{4})", combined)
        last4 = m_last4.group(1) if m_last4 else ""

        # 外币优先匹配（例如 消费USD 20.00 / JPY 3200 / EUR 15.50）
        m_fx = re.search(r"(?<![A-Za-z])(USD|EUR|GBP|HKD|JPY|SGD|AUD|CAD|KRW)\s*(\d[\d,]*(?:\.\d{1,2})?)", combined, re.I)
        if m_fx:
            currency = m_fx.group(1).upper()
            orig_amt = float(m_fx.group(2).replace(",", ""))
            cny_amt = 0.0
            fx_is_estimated = True
        else:
            m_cny = re.search(r"(?:人民币|CNY|RMB|[¥￥])\s*(\d[\d,]*(?:\.\d{1,2})?)", combined)
            if not m_cny:
                m_cny = re.search(r"(\d[\d,]*(?:\.\d{1,2})?)\s*元", combined)
            if not m_cny:
                return None
            currency = "CNY"
            orig_amt = float(m_cny.group(1).replace(",", ""))
            cny_amt = orig_amt
            fx_is_estimated = False

        if accounts.cmb_visa_last4 and last4 == accounts.cmb_visa_last4:
            account = AccountType.CMB_VISA
        elif accounts.cmb_unionpay_last4 and last4 == accounts.cmb_unionpay_last4:
            account = AccountType.CMB_UNIONPAY
        elif accounts.cmb_debit_last4 and last4 == accounts.cmb_debit_last4:
            account = AccountType.CMB_DEBIT
        elif currency != "CNY" or "visa" in combined.lower():
            account = AccountType.CMB_VISA
        elif "信用卡" in combined or "掌上生活" in combined:
            account = AccountType.CMB_UNIONPAY
        else:
            account = AccountType.CMB_DEBIT

        direction = (
            Direction.INCOME
            if any(k in combined for k in ("入账", "收入", "转入", "退款", "工资", "还入"))
            else Direction.EXPENSE
        )

        m_merch = re.search(r"(?:商户|在|于)(?:[：:\s]*)([^\s，,。]+)", combined)
        merchant = m_merch.group(1) if m_merch else (title or account.label)

        return Transaction(
            tx_time=tx_time,
            account=account,
            direction=direction,
            amount_cny=cny_amt,
            original_amount=orig_amt,
            original_currency=currency,
            fx_rate=1.0 if currency == "CNY" else 0.0,
            fx_is_estimated=fx_is_estimated,
            merchant=merchant,
            description=combined,
            payment_method=f"{account.label}({last4})" if last4 else account.label,
            card_last4=last4,
            source_type=SourceType.NOTIFICATION,
            source_file="android_notification",
            raw_text=combined,
        )

    return None
