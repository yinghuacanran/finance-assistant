from __future__ import annotations

import calendar
from datetime import datetime
from typing import List

from .config import AppConfig, RecurringItem
from .db import FinanceDB
from .dedup import run_dedup_and_reconcile
from .fx import FxConverter
from .models import AccountType, Direction, SourceType, Transaction


def ensure_recurring_for_month(cfg: AppConfig, year: int, month: int) -> int:
    """
    为指定年月幂等补入固定周期订阅（例如 Visa 卡每月 Gemini Pro USD 19.99）。
    标记为 NOTIFICATION + fx_is_estimated=True，后续招行官方电子账单到达后会自动校准为实入账人民币。
    """
    if not cfg.recurring:
        return 0

    db = FinanceDB(cfg.db_path)
    fx = FxConverter(cfg.fx)
    inserted_count = 0
    max_day = calendar.monthrange(year, month)[1]

    try:
        for item in cfg.recurring:
            day = min(max(1, item.day_of_month), max_day)
            tx_time = datetime(year, month, day, 10, 0, 0)
            ext_id = f"recurring:{item.name}:{year:04d}-{month:02d}"
            account = AccountType(item.account)
            tx = Transaction(
                tx_time=tx_time,
                account=account,
                direction=Direction.EXPENSE,
                amount_cny=0.0 if item.original_currency.upper() != "CNY" else item.original_amount,
                original_amount=item.original_amount,
                original_currency=item.original_currency.upper(),
                fx_rate=1.0 if item.original_currency.upper() == "CNY" else 0.0,
                fx_is_estimated=(item.original_currency.upper() != "CNY"),
                merchant=item.name,
                description=f"每月固定订阅 | {item.name}",
                payment_method=f"{account.label}({item.card_last4})" if item.card_last4 else account.label,
                card_last4=item.card_last4,
                external_id=ext_id,
                category=item.category or "数字订阅",
                is_internal_transfer=False,
                source_type=SourceType.NOTIFICATION,
                source_file="recurring_rule",
                raw_text=ext_id,
            )
            fx.enrich(tx)
            _, inserted = db.insert_transaction(tx)
            if inserted:
                inserted_count += 1

        if inserted_count > 0:
            run_dedup_and_reconcile(db, cfg.accounts)
        return inserted_count
    finally:
        db.close()
