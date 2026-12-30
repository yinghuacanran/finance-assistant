from __future__ import annotations

import csv
import re
from datetime import datetime
from pathlib import Path
from typing import List, Tuple

from ..config import AccountsConfig
from ..models import AccountType, Direction, SourceType, Transaction


def _read_lines(path: Path) -> List[str]:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return path.read_text(encoding=enc).splitlines()
        except UnicodeDecodeError:
            continue
    raise ValueError(f"无法识别招行信用卡账单编码: {path}")


def _clean(val: str) -> str:
    return (val or "").strip().strip('"').strip()


def _parse_float(val: str) -> float:
    cleaned = _clean(val).replace(",", "").replace("¥", "").replace("￥", "")
    if not cleaned or cleaned in ("-", "--"):
        return 0.0
    return float(cleaned)


def _parse_orig_currency_amount(raw: str, fallback_amt: float) -> Tuple[str, float]:
    """解析类似 'USD 19.99' / 'JPY 3200' / '19.99(USD)' / 'CNY 128.00'。"""
    text = _clean(raw)
    if not text:
        return "CNY", abs(fallback_amt)
    m = re.search(r"([A-Z]{3})\s*([+-]?\d[\d,]*(?:\.\d+)?)", text.upper())
    if m:
        return m.group(1), abs(float(m.group(2).replace(",", "")))
    m2 = re.search(r"([+-]?\d[\d,]*(?:\.\d+)?)\s*\(?([A-Z]{3})\)?", text.upper())
    if m2:
        return m2.group(2), abs(float(m2.group(1).replace(",", "")))
    try:
        return "CNY", abs(_parse_float(text))
    except ValueError:
        return "CNY", abs(fallback_amt)


def _resolve_credit_account(card_last4: str, card_type_hint: str, currency: str, accounts: AccountsConfig) -> AccountType:
    last4 = card_last4[-4:] if len(card_last4) >= 4 else card_last4
    if accounts.cmb_visa_last4 and last4 == accounts.cmb_visa_last4:
        return AccountType.CMB_VISA
    if accounts.cmb_unionpay_last4 and last4 == accounts.cmb_unionpay_last4:
        return AccountType.CMB_UNIONPAY
    hint = (card_type_hint or "").lower()
    if "visa" in hint or currency.upper() != "CNY":
        return AccountType.CMB_VISA
    return AccountType.CMB_UNIONPAY


def _parse_dt(date_str: str) -> datetime:
    d = _clean(date_str).replace("/", "-")
    if len(d) == 8 and d.isdigit():
        d = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(d[:19], fmt)
        except ValueError:
            pass
    raise ValueError(f"无法解析招行信用卡交易日期: {date_str}")


def _parse_pdf(path: Path, accounts: AccountsConfig) -> List[Transaction]:
    import fitz

    doc = fitz.open(str(path))
    lines: List[str] = []
    for page in doc:
        lines.extend(page.get_text("text").splitlines())
    doc.close()

    # 兼容招行信用卡 PDF 常见格式: 2026-12-20 2026-12-21 OPENAI *CHATGPT 8899 145.60 USD 20.00
    pattern = re.compile(
        r"(?P<tx_date>\d{4}[-/]\d{2}[-/]\d{2})\s+(?:\d{4}[-/]\d{2}[-/]\d{2}\s+)?"
        r"(?P<desc>.+?)\s+(?P<last4>\d{4})\s+(?P<cny>[+-]?\d[\d,]*\.\d{2})"
        r"(?:\s+(?P<orig>[A-Z]{3}\s*[+-]?\d[\d,]*(?:\.\d+)?))?"
    )
    txs: List[Transaction] = []
    for line in lines:
        m = pattern.search(line.strip())
        if not m:
            continue
        cny_signed = _parse_float(m.group("cny"))
        if cny_signed == 0:
            continue
        # 信用卡账单中，正数通常是消费（支出），负数通常是还款或退款（收入）
        direction = Direction.EXPENSE if cny_signed > 0 else Direction.INCOME
        cny_abs = abs(cny_signed)
        orig_currency, orig_amt = _parse_orig_currency_amount(m.group("orig") or "", cny_abs)
        last4 = m.group("last4")
        account = _resolve_credit_account(last4, "", orig_currency, accounts)
        fx_rate = round(cny_abs / orig_amt, 6) if orig_amt > 0 and orig_currency != "CNY" else 1.0
        desc = m.group("desc").strip()
        txs.append(
            Transaction(
                tx_time=_parse_dt(m.group("tx_date")),
                account=account,
                direction=direction,
                amount_cny=cny_abs,
                original_amount=orig_amt,
                original_currency=orig_currency,
                fx_rate=fx_rate,
                fx_is_estimated=False,
                merchant=desc,
                description=desc,
                payment_method=f"{account.label}({last4})",
                card_last4=last4,
                source_type=SourceType.FILE,
                source_file=path.name,
                raw_text=line.strip(),
            )
        )
    return txs


def parse_cmb_credit_bill(path: str | Path, accounts: AccountsConfig) -> List[Transaction]:
    """解析招商银行信用卡账单（自动按卡号末四位拆分银联卡与 Visa 卡，支持外币原额 + 入账人民币）。"""
    file_path = Path(path)
    suffix = file_path.suffix.lower()
    if suffix == ".pdf":
        return _parse_pdf(file_path, accounts)

    if suffix in (".xlsx", ".xlsm"):
        import openpyxl

        wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
        ws = wb.active
        all_rows = [["" if c is None else str(c) for c in r] for r in ws.iter_rows(values_only=True)]
        wb.close()
    else:
        all_rows = list(csv.reader(_read_lines(file_path)))

    header_idx = None
    for idx, row in enumerate(all_rows):
        joined = ",".join(_clean(c) for c in row)
        if ("交易日" in joined or "交易日期" in joined) and (
            "人民币金额" in joined or "记账金额" in joined or "交易金额" in joined
        ):
            header_idx = idx
            break

    if header_idx is None:
        raise ValueError(f"未在招行信用卡账单中找到表头行: {file_path}")

    headers = [_clean(c) for c in all_rows[header_idx]]
    txs: List[Transaction] = []

    for row in all_rows[header_idx + 1 :]:
        if not row or len(row) < 4:
            continue
        rec = {headers[i]: _clean(row[i]) for i in range(min(len(headers), len(row)))}
        date_val = rec.get("交易日") or rec.get("交易日期") or ""
        if not date_val or not re.search(r"\d{4}", date_val):
            continue
        tx_time = _parse_dt(date_val)

        cny_raw = rec.get("人民币金额") or rec.get("记账金额") or rec.get("交易金额") or ""
        cny_signed = _parse_float(cny_raw) if cny_raw else 0.0

        orig_currency_col = rec.get("原币种") or rec.get("交易币种") or ""
        orig_amount_col = rec.get("原币金额") or rec.get("交易地金额") or ""

        if orig_currency_col and orig_amount_col:
            orig_currency = orig_currency_col.upper()
            orig_amt_signed = _parse_float(orig_amount_col)
            orig_amt = abs(orig_amt_signed)
        elif orig_amount_col:
            orig_currency, orig_amt = _parse_orig_currency_amount(orig_amount_col, cny_signed)
            orig_amt_signed = -orig_amt if cny_signed < 0 else orig_amt
        else:
            orig_currency = (orig_currency_col or "CNY").upper()
            orig_amt = abs(cny_signed)
            orig_amt_signed = cny_signed

        if cny_signed == 0 and orig_amt == 0:
            continue

        # 信用卡账单惯例：正数为消费（支出），负数为还款或退款（收入）
        signed_ref = cny_signed if cny_signed != 0 else orig_amt_signed
        direction = Direction.EXPENSE if signed_ref > 0 else Direction.INCOME

        cny_abs = abs(cny_signed)
        card_last4 = rec.get("卡号末四位") or rec.get("卡号后四位") or rec.get("卡号") or ""
        card_last4 = card_last4[-4:] if len(card_last4) >= 4 else card_last4
        card_type_hint = rec.get("卡种") or rec.get("卡片类型") or ""
        account = _resolve_credit_account(card_last4, card_type_hint, orig_currency, accounts)

        if cny_abs > 0 and orig_amt > 0 and orig_currency != "CNY":
            fx_rate = round(cny_abs / orig_amt, 6)
            fx_is_estimated = False
        elif orig_currency == "CNY":
            fx_rate = 1.0
            fx_is_estimated = False
            if cny_abs == 0:
                cny_abs = orig_amt
        else:
            # 只有外币原额，没有入账人民币金额，交给 fx 模块估算折算
            fx_rate = 0.0
            fx_is_estimated = True

        desc = rec.get("交易摘要") or rec.get("摘要") or rec.get("商户名称") or ""
        location = rec.get("交易地点") or ""
        full_desc = f"{desc} | {location}" if location else desc

        txs.append(
            Transaction(
                tx_time=tx_time,
                account=account,
                direction=direction,
                amount_cny=cny_abs,
                original_amount=orig_amt,
                original_currency=orig_currency,
                fx_rate=fx_rate,
                fx_is_estimated=fx_is_estimated,
                merchant=desc,
                description=full_desc,
                payment_method=f"{account.label}({card_last4})" if card_last4 else account.label,
                card_last4=card_last4,
                source_type=SourceType.FILE,
                source_file=file_path.name,
                raw_text=",".join(row),
            )
        )
    return txs
