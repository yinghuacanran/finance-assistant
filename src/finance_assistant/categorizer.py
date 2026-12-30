from __future__ import annotations

from pathlib import Path
from typing import Dict, List

import yaml

from .models import Direction, Transaction


class Categorizer:
    """消费自动分类器 + 内部转账/信用卡还款识别。"""

    def __init__(self, rules_path: str | Path):
        path = Path(rules_path)
        with path.open("r", encoding="utf-8") as f:
            raw = yaml.safe_load(f) or {}

        self.internal_keywords: List[str] = [
            k.lower() for k in (raw.get("internal_transfer_keywords") or [])
        ]
        self.expense_categories: Dict[str, List[str]] = {
            cat: [kw.lower() for kw in kws]
            for cat, kws in (raw.get("expense_categories") or {}).items()
        }
        self.income_categories: Dict[str, List[str]] = {
            cat: [kw.lower() for kw in kws]
            for cat, kws in (raw.get("income_categories") or {}).items()
        }

    def classify(self, tx: Transaction) -> Transaction:
        text = f"{tx.merchant} {tx.description} {tx.payment_method}".lower()

        # 1. 优先判断内部转账 / 信用卡还款 / 中性交易
        if tx.direction == Direction.NEUTRAL or any(kw in text for kw in self.internal_keywords):
            tx.is_internal_transfer = True
            tx.category = "内部转账/还款"
            return tx

        # 2. 按支出/收入规则表匹配分类
        tx.is_internal_transfer = False
        rule_map = self.expense_categories if tx.direction == Direction.EXPENSE else self.income_categories
        for category, keywords in rule_map.items():
            if any(kw in text for kw in keywords):
                tx.category = category
                return tx

        tx.category = "其他支出" if tx.direction == Direction.EXPENSE else "其他收入"
        return tx
