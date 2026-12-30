from __future__ import annotations

from typing import Dict, Tuple

import requests

from .config import FxConfig
from .models import Transaction


class FxConverter:
    """外币汇率折算器：优先保留官方账单实入账人民币；缺少实入账金额时按在线/配置汇率折算并标记估算。"""

    def __init__(self, fx_config: FxConfig):
        self.cfg = fx_config
        self._cache: Dict[str, float] = dict(fx_config.fallback_rates_to_cny)

    def get_rate_to_cny(self, currency: str) -> Tuple[float, bool]:
        code = (currency or "CNY").upper()
        if code == "CNY":
            return 1.0, False

        if self.cfg.enable_online_lookup:
            try:
                url = self.cfg.online_api_url.format(currency=code)
                resp = requests.get(url, timeout=5)
                if resp.status_code == 200:
                    data = resp.json()
                    cny = (data.get("rates") or {}).get("CNY")
                    if cny:
                        rate = float(cny)
                        self._cache[code] = rate
                        return rate, True
            except Exception:
                pass

        rate = self._cache.get(code, 1.0)
        return rate, True

    def enrich(self, tx: Transaction) -> Transaction:
        code = (tx.original_currency or "CNY").upper()
        tx.original_currency = code

        if code == "CNY":
            tx.fx_rate = 1.0
            tx.fx_is_estimated = False
            if tx.amount_cny == 0 and tx.original_amount > 0:
                tx.amount_cny = tx.original_amount
            return tx

        # 官方账单已给出真实入账人民币金额时，不覆盖
        if tx.amount_cny > 0 and not tx.fx_is_estimated:
            if tx.original_amount > 0:
                tx.fx_rate = round(tx.amount_cny / tx.original_amount, 6)
            return tx

        rate, is_est = self.get_rate_to_cny(code)
        tx.fx_rate = round(rate, 6)
        tx.amount_cny = round(tx.original_amount * rate, 2)
        tx.fx_is_estimated = is_est
        return tx
