from __future__ import annotations

import csv
import re
from datetime import datetime
from pathlib import Path
from typing import List

from ..config import AccountsConfig
from ..models import AccountType, Direction, SourceType, Transaction


def _read_lines(path: Path) -> List[str]:
    for enc in ("utf-8-sig", "utf-8", "gb18030", "gbk"):
        try:
            return path.read_text(encoding=enc).splitlines()
        except UnicodeDecodeError:
            continue
    raise ValueError(f"无法识别招行储蓄卡账单编码: {path}")


def _clean(val: str) -> str:
    return (val or "").strip().strip('"').strip()


def _parse_float(val: str) -> float:
    cleaned = _clean(val).replace(",", "").replace("¥", "").replace("￥", "")
    if not cleaned or cleaned in ("-", "--"):
        return 0.0
    return float(cleaned)


def _parse_dt(date_str: str, time_str: str = "") -> datetime:
    d = _clean(date_str).replace("/", "-")
    t = _clean(time_str)
    if len(d) == 8 and d.isdigit():
        d = f"{d[:4]}-{d[4:6]}-{d[6:8]}"
    if t:
        if len(t) == 6 and t.isdigit():
            t = f"{t[:2]}:{t[2:4]}:{t[4:6]}"
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(f"{d} {t}", fmt)
            except ValueError:
                pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(d[:19], fmt)
        except ValueError:
            pass
    raise ValueError(f"无法解析日期: {date_str} {time_str}")


def _parse_pdf_lines(path: Path, accounts: AccountsConfig) -> List[Transaction]:
    import pymupdf

    doc = pymupdf.open(str(path))
    full_lines: List[str] = []
    for page in doc:
        for line in page.get_text("text").splitlines():
            s = line.strip()
            if s:
                full_lines.append(s)
    doc.close()

    # 提取卡号后四位（如 账号：6214********0861）
    card_last4 = accounts.cmb_debit_last4
    for l in full_lines[:20]:
        m_acc = re.search(r"账号[：:]\s*\d+\*+(\d{4})", l)
        if m_acc:
            card_last4 = m_acc.group(1)
            break

    # 1. 优先解析招行官方多行垂直流式 PDF 格式:
    #    YYYY-MM-DD / CNY / -4.00 / 6.00 / 交易摘要 / 对手信息(可能跨行)
    date_re = re.compile(r"^\d{4}-\d{2}-\d{2}$")
    amt_re = re.compile(r"^[+-]?\d[\d,]*\.\d{2}$")
    curr_re = re.compile(r"^[A-Z]{3}$")
    stop_markers = ("记账日期", "Date", "温馨提示", "Transaction Statement", "招商银行交易流水", "————")

    txs: List[Transaction] = []
    i = 0
    n = len(full_lines)
    while i < n:
        if (
            date_re.match(full_lines[i])
            and i + 4 < n
            and curr_re.match(full_lines[i + 1])
            and amt_re.match(full_lines[i + 2])
            and amt_re.match(full_lines[i + 3])
        ):
            tx_date_str = full_lines[i]
            currency = full_lines[i + 1]
            amt = _parse_float(full_lines[i + 2])
            balance_str = full_lines[i + 3]
            summary = full_lines[i + 4]
            j = i + 5
            cp_parts: List[str] = []
            while j < n:
                nxt = full_lines[j]
                if date_re.match(nxt) or re.match(r"^\d+/\d+$", nxt) or any(nxt.startswith(m) for m in stop_markers):
                    break
                cp_parts.append(nxt)
                j += 1
            counterparty = "".join(cp_parts).strip()
            i = j

            if amt == 0:
                continue
            direction = Direction.EXPENSE if amt < 0 else Direction.INCOME
            merchant = counterparty or summary
            desc = f"{summary} | {counterparty}" if counterparty else summary
            txs.append(
                Transaction(
                    tx_time=_parse_dt(tx_date_str),
                    account=AccountType.CMB_DEBIT,
                    direction=direction,
                    amount_cny=abs(amt),
                    original_amount=abs(amt),
                    original_currency=currency,
                    merchant=merchant,
                    description=desc,
                    payment_method=f"招商银行储蓄卡({card_last4})",
                    card_last4=card_last4,
                    external_id=f"cmb_pdf:{tx_date_str}:{balance_str}:{len(txs)}",
                    source_type=SourceType.FILE,
                    source_file=path.name,
                    raw_text=f"{tx_date_str} {currency} {amt} {balance_str} {desc}",
                )
            )
        else:
            i += 1

    if txs:
        return txs

    # 2. 兼容单行格式兜底
    pattern = re.compile(
        r"(?P<date>\d{4}[-/]\d{2}[-/]\d{2})\s+(?:CNY|RMB|人民币)?\s*"
        r"(?P<amount>[+-]?\d[\d,]*\.\d{2})\s+(?P<balance>[\d,]+\.\d{2})\s+(?P<summary>.+)"
    )
    for line in full_lines:
        m = pattern.search(line)
        if not m:
            continue
        amt = _parse_float(m.group("amount"))
        if amt == 0:
            continue
        direction = Direction.EXPENSE if amt < 0 else Direction.INCOME
        summary = m.group("summary").strip()
        txs.append(
            Transaction(
                tx_time=_parse_dt(m.group("date")),
                account=AccountType.CMB_DEBIT,
                direction=direction,
                amount_cny=abs(amt),
                original_amount=abs(amt),
                original_currency="CNY",
                merchant=summary[:40],
                description=summary,
                payment_method=f"招商银行储蓄卡({card_last4})",
                card_last4=card_last4,
                source_type=SourceType.FILE,
                source_file=path.name,
                raw_text=line,
            )
        )
    return txs


def parse_cmb_debit_bill(path: str | Path, accounts: AccountsConfig) -> List[Transaction]:
    """解析招商银行储蓄卡流水（CSV / XLSX / PDF）。"""
    file_path = Path(path)
    suffix = file_path.suffix.lower()
    if suffix == ".pdf":
        return _parse_pdf_lines(file_path, accounts)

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
        if ("交易日期" in joined or "记账日期" in joined) and (
            "交易金额" in joined or "支出" in joined or "收入" in joined
        ):
            header_idx = idx
            break

    if header_idx is None:
        raise ValueError(f"未在招行储蓄卡流水中找到表头行: {file_path}")

    headers = [_clean(c) for c in all_rows[header_idx]]
    txs: List[Transaction] = []

    for row in all_rows[header_idx + 1 :]:
        if not row or len(row) < 3:
            continue
        rec = {headers[i]: _clean(row[i]) for i in range(min(len(headers), len(row)))}
        date_val = rec.get("交易日期") or rec.get("记账日期") or ""
        if not date_val or not re.search(r"\d{4}", date_val):
            continue
        time_val = rec.get("交易时间", "")
        tx_time = _parse_dt(date_val, time_val)

        if "交易金额" in rec and rec["交易金额"]:
            amt_signed = _parse_float(rec["交易金额"])
            if amt_signed == 0:
                continue
            direction = Direction.EXPENSE if amt_signed < 0 else Direction.INCOME
            amount = abs(amt_signed)
        else:
            exp = _parse_float(rec.get("支出", "") or rec.get("支出金额", ""))
            inc = _parse_float(rec.get("收入", "") or rec.get("收入金额", ""))
            if exp > 0:
                direction, amount = Direction.EXPENSE, exp
            elif inc > 0:
                direction, amount = Direction.INCOME, inc
            else:
                continue

        summary = rec.get("交易摘要") or rec.get("摘要") or ""
        counterparty = rec.get("对手信息") or rec.get("交易对方") or ""
        remark = rec.get("交易备注") or rec.get("备注") or ""
        card_last4 = rec.get("卡号后四位") or rec.get("卡号") or accounts.cmb_debit_last4
        card_last4 = card_last4[-4:] if len(card_last4) >= 4 else accounts.cmb_debit_last4

        merchant = counterparty or summary
        desc_parts = [p for p in (summary, counterparty, remark) if p]

        txs.append(
            Transaction(
                tx_time=tx_time,
                account=AccountType.CMB_DEBIT,
                direction=direction,
                amount_cny=amount,
                original_amount=amount,
                original_currency="CNY",
                merchant=merchant,
                description=" | ".join(desc_parts),
                payment_method=f"招商银行储蓄卡({card_last4})",
                card_last4=card_last4,
                external_id=rec.get("流水号", ""),
                source_type=SourceType.FILE,
                source_file=file_path.name,
                raw_text=",".join(row),
            )
        )
    return txs
