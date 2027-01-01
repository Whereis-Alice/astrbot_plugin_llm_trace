"""按当前价格重算费用。按次只认宿主的逐次请求，累计时使用整数避免浮点误差。"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import NamedTuple

from . import privacy

SCALE = 1_000_000_000
PRICE_KEYS = ("currency", "price_table", "per_call_prices")


def revision(config):
    raw = json.dumps([config.get(k) for k in PRICE_KEYS], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _rule(row):
    if (
        not isinstance(row, dict)
        or row.keys() - {"model", "provider", "price", "charge", "__template_key"}
        or row.get("__template_key", "per_call") != "per_call"
    ):
        raise ValueError("请使用单模型按次计价模板")
    model = row.get("model")
    provider = row.get("provider", "")
    if not isinstance(model, str) or model.strip() in ("", "*") or len(model) > 2048:
        raise ValueError("请填写完整模型名，不支持通配符")
    if not isinstance(provider, str) or provider.strip() == "*" or len(provider) > 2048:
        raise ValueError("请填写服务商 ID，不限定时留空")
    price = row.get("price")
    if type(price) not in (int, float) or not 0 <= price <= 1_000_000_000:
        raise ValueError("单价应为 0 至 10 亿之间的数值")
    if Decimal(str(price)).as_tuple().exponent < -9:
        raise ValueError("单价最多支持 9 位小数")
    charge = row.get("charge", "completed")
    if charge not in ("completed", "all"):
        raise ValueError("请选择仅成功完成或每次尝试")
    return {
        "__template_key": "per_call",
        "model": model.strip(),
        "price": price,
        "provider": provider.strip(),
        "charge": charge,
    }


def validate_rules(rows):
    if not isinstance(rows, list):
        raise TypeError("按次价格需要填写为列表")
    result = []
    seen = {}
    for i, row in enumerate(rows, 1):
        try:
            rule = _rule(row)
        except ValueError as exc:
            raise ValueError(f"按次计价第 {i} 条：{exc}") from exc
        key = (rule["model"], rule["provider"])
        if key in seen:
            raise ValueError(f"按次计价第 {i} 条与第 {seen[key]} 条的模型和服务商重复")
        seen[key] = i
        result.append(rule)
    return result


class Quote(NamedTuple):
    mode: str
    units: int | None = None
    unit_price: float | None = None
    charge: str | None = None
    billable: bool | None = None

    @property
    def cost(self):
        return self.units / SCALE if self.units is not None else None

    def fields(self):
        return {
            "pricing_mode": self.mode,
            "unit_price": self.unit_price,
            "charge": self.charge,
            "billable": self.billable,
            "cost": self.cost,
        }


UNPRICED = Quote("unpriced")
NO_USAGE = Quote("tokens")


class Pricing:
    def __init__(self, config):
        self.currency = config.get("currency", "CNY")
        self.revision = revision(config)
        self.warnings = []
        self.table = {}
        self.calls = {}
        try:
            self.table = privacy.pricing_table(config.get("price_table"))
        except (TypeError, ValueError, RecursionError):
            self.warnings.append("Token 价格表格式无效，已暂停按 Token 估价。")
        # 原生表单也可以写入配置。无效的按次规则不能静默改用通用 Token 价。
        try:
            rules = validate_rules(config.get("per_call_prices", []))
        except (ValueError, TypeError) as exc:
            self.warnings.append(f"{exc}。已暂停估价，请在存储与配置中修正。")
            self.calls = None
        else:
            for rule in rules:
                units = int(Decimal(str(rule["price"])) * SCALE)
                self.calls[rule["model"], rule["provider"]] = (units, rule["price"], rule["charge"])
        self.rates = {
            model: tuple(
                Decimal(str(row.get(key, row["input"]))) * 1000
                for key in ("input", "cached", "output")
            )
            for model, row in self.table.items()
        }

    def quote(self, model, provider, pt, ct, cached, *, status=None):
        """省略 status 表示对话视图，只返回按次单价，避免按对话条数计费。"""
        if self.calls is None:
            return Quote("invalid")
        if self.calls:
            rule = self.calls.get((model, provider)) or self.calls.get((model, ""))
            if rule is not None:
                units, price, charge = rule
                if status is None:
                    return Quote("per_call", None, price, charge)
                billable = charge == "all" or status == "completed"
                return Quote("per_call", units if billable else 0, price, charge, billable)
        rates = self.rates.get(model) or self.rates.get("*")
        if rates is None:
            return UNPRICED
        if pt is None or ct is None:
            return NO_USAGE
        cache = min(pt, max(0, cached or 0))
        units = round((pt - cache) * rates[0] + cache * rates[1] + ct * rates[2])
        return Quote("tokens", units)
