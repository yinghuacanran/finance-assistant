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
    raise ValueError(f"无法识别支付宝账单文件编码: {path}")


def _clean_cell(val: str) -> str:
    return (val or "").strip().strip("\t").strip('"').strip()


def _parse_amount(val: str) -> float:
    cleaned = _clean_cell(val).replace("¥", "").replace("￥", "").replace(",", "")
    return abs(float(cleaned)) if cleaned else 0.0


def _extract_last4(payment_method: str) -> str:
    m = re.search(r"\((\d{4})\)", payment_method)
    if m:
        return m.group(1)
    m2 = re.search(r"(\d{4})\s*$", payment_method)
    return m2.group(1) if m2 else ""


def _read_xlsx_rows(path: Path) -> List[List[str]]:
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    ws = wb.active
    rows = [["" if c is None else str(c) for c in row] for row in ws.iter_rows(values_only=True)]
    wb.close()
    return rows


def parse_alipay_bill(path: str | Path, accounts: AccountsConfig) -> List[Transaction]:
    """解析支付宝官方导出账单（CSV / XLSX）。"""
    file_path = Path(path)
    if file_path.suffix.lower() in (".xlsx", ".xlsm"):
        all_rows = _read_xlsx_rows(file_path)
    else:
        all_rows = list(csv.reader(_read_lines(file_path)))

    header_idx = None
    for idx, row in enumerate(all_rows):
        joined = ",".join(_clean_cell(c) for c in row)
        if "交易时间" in joined and ("收/支" in joined or "金额" in joined) and "交易对方" in joined:
            header_idx = idx
            break

    if header_idx is None:
        raise ValueError(f"未在支付宝账单中找到表头行: {file_path}")

    headers = [_clean_cell(c) for c in all_rows[header_idx]]
    txs: List[Transaction] = []

    for row in all_rows[header_idx + 1 :]:
        if not row or len(row) < 6:
            continue
        rec = {headers[i]: _clean_cell(row[i]) for i in range(min(len(headers), len(row)))}
        tx_time_str = rec.get("交易时间", "")
        if not tx_time_str:
            continue
        try:
            tx_time = datetime.strptime(tx_time_str[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            try:
                tx_time = datetime.strptime(tx_time_str[:16], "%Y-%m-%d %H:%M")
            except ValueError:
                continue

        status = rec.get("交易状态", "")
        if status and any(k in status for k in ("交易关闭", "已关闭", "失败")):
            continue

        direction_raw = rec.get("收/支", "")
        if direction_raw == "支出":
            direction = Direction.EXPENSE
        elif direction_raw == "收入":
            direction = Direction.INCOME
        else:
            direction = Direction.NEUTRAL

        amount = _parse_amount(rec.get("金额", "") or rec.get("金额(元)", ""))
        if amount == 0:
            continue

        payment_method = rec.get("收/付款方式", "") or rec.get("付款方式", "")
        card_last4 = _extract_last4(payment_method)
        merchant = rec.get("交易对方", "")
        goods = rec.get("商品说明", "") or rec.get("商品名称", "")
        biz_cat = rec.get("交易分类", "")
        remark = rec.get("备注", "")
        desc_parts = [p for p in (biz_cat, goods, status if ("退" in status) else "", remark) if p and p != "/"]

        txs.append(
            Transaction(
                tx_time=tx_time,
                account=AccountType.ALIPAY,
                direction=direction,
                amount_cny=amount,
                original_amount=amount,
                original_currency="CNY",
                fx_rate=1.0,
                fx_is_estimated=False,
                merchant=merchant or goods or "支付宝交易",
                description=" | ".join(desc_parts),
                payment_method=payment_method or "支付宝",
                card_last4=card_last4,
                external_id=rec.get("交易订单号", "") or rec.get("交易号", ""),
                source_type=SourceType.FILE,
                source_file=file_path.name,
                raw_text=",".join(row),
            )
        )
    return txs
