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
    raise ValueError(f"无法识别微信账单文件编码: {path}")


def _clean_cell(val: str) -> str:
    return (val or "").strip().strip("\t").strip('"').strip()


def _parse_amount(val: str) -> float:
    cleaned = _clean_cell(val).replace("¥", "").replace("￥", "").replace(",", "")
    return abs(float(cleaned)) if cleaned else 0.0


def _extract_last4(payment_method: str) -> str:
    m = re.search(r"\((\d{4})\)", payment_method)
    if m:
        return m.group(1)
    m2 = re.search(r"(\d{4})$", payment_method)
    return m2.group(1) if m2 else ""


def _read_xlsx_rows(path: Path) -> List[List[str]]:
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    rows = []
    for row in ws.iter_rows(values_only=True):
        rows.append(["" if c is None else str(c) for c in row])
    wb.close()
    return rows


def parse_wechat_bill(path: str | Path, accounts: AccountsConfig) -> List[Transaction]:
    """解析微信支付账单（CSV / XLSX）。"""
    file_path = Path(path)
    if file_path.suffix.lower() in (".xlsx", ".xlsm"):
        all_rows = _read_xlsx_rows(file_path)
    else:
        lines = _read_lines(file_path)
        all_rows = list(csv.reader(lines))

    header_idx = None
    for idx, row in enumerate(all_rows):
        joined = ",".join(_clean_cell(c) for c in row)
        if "交易时间" in joined and ("金额" in joined or "收/支" in joined):
            header_idx = idx
            break

    if header_idx is None:
        raise ValueError(f"未在微信账单中找到表头行: {file_path}")

    headers = [_clean_cell(c) for c in all_rows[header_idx]]
    txs: List[Transaction] = []

    for row in all_rows[header_idx + 1 :]:
        if not row or len(row) < 6:
            continue
        record = {headers[i]: _clean_cell(row[i]) for i in range(min(len(headers), len(row)))}
        tx_time_str = record.get("交易时间", "")
        if not tx_time_str:
            continue
        try:
            tx_time = datetime.strptime(tx_time_str[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            try:
                tx_time = datetime.strptime(tx_time_str[:16], "%Y-%m-%d %H:%M")
            except ValueError:
                continue

        status_raw = record.get("当前状态", "")
        # 已全额退款 / 对方已退还 的成对支出与退款流水直接忽略，不计入收支
        if status_raw in ("已全额退款", "对方已退还"):
            continue

        direction_raw = record.get("收/支", "")
        if direction_raw == "支出":
            direction = Direction.EXPENSE
        elif direction_raw == "收入":
            direction = Direction.INCOME
        else:
            direction = Direction.NEUTRAL

        amount_raw = record.get("金额(元)", "") or record.get("金额", "")
        amount = _parse_amount(amount_raw)
        if amount == 0:
            continue

        payment_method = record.get("支付方式", "")
        card_last4 = _extract_last4(payment_method)
        merchant = record.get("交易对方", "")
        goods = record.get("商品", "")
        tx_type = record.get("交易类型", "")
        status = record.get("当前状态", "")
        remark = record.get("备注", "")
        desc_parts = [p for p in (tx_type, goods, status if ("退" in status) else "", remark) if p and p != "/"]

        txs.append(
            Transaction(
                tx_time=tx_time,
                account=AccountType.WECHAT,
                direction=direction,
                amount_cny=amount,
                original_amount=amount,
                original_currency="CNY",
                fx_rate=1.0,
                fx_is_estimated=False,
                merchant=merchant or tx_type,
                description=" | ".join(desc_parts),
                payment_method=payment_method,
                card_last4=card_last4,
                external_id=record.get("交易单号", ""),
                source_type=SourceType.FILE,
                source_file=file_path.name,
                raw_text=",".join(row),
            )
        )
    return txs
