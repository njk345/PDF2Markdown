"""Minimal stand-in for the Apify SDK so src/main.py can be tested offline.

It mimics pay-per-event billing: each event has a price, the user has a spending
limit, and Actor.charge() only bills what fits under the limit.
"""
import logging
import math
from dataclasses import dataclass
from types import SimpleNamespace

logging.basicConfig(level=logging.INFO)


@dataclass
class ChargeResult:
    event_charge_limit_reached: bool
    charged_count: int
    chargeable_within_limit: dict


class _ChargingManager:
    def __init__(self, actor):
        self.actor = actor

    def get_pricing_info(self):
        return SimpleNamespace(is_pay_per_event=self.actor.ppe)

    def calculate_max_event_charge_count_within_limit(self, event_name):
        if self.actor.limit_usd is None:
            return math.inf
        left = self.actor.limit_usd - self.actor.spent_usd
        return max(0, math.floor(left / self.actor.prices[event_name] + 1e-9))


class _Actor:
    def __init__(self):
        self.reset()

    def reset(self, actor_input=None, ppe=True, limit_usd=None, prices=None):
        self.input = actor_input or {}
        self.ppe = ppe
        self.limit_usd = limit_usd
        self.prices = prices or {"page-text": 0.0008, "page-ocr": 0.0025, "page-accurate": 0.006}
        self.spent_usd = 0.0
        self.charges = []  # (event, count)
        self.dataset = []
        self.kv = {}
        self.status = None
        self.failed = None
        self.log = logging.getLogger("fake-actor")

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get_input(self):
        return self.input

    async def push_data(self, data, charged_event_name=None):
        self.dataset.extend(data if isinstance(data, list) else [data])

    async def set_value(self, key, value):
        self.kv[key] = value

    async def set_status_message(self, message, **kwargs):
        self.status = message

    async def fail(self, status_message=None, **kwargs):
        self.failed = status_message

    def get_charging_manager(self):
        return _ChargingManager(self)

    async def charge(self, event_name, count=1):
        allowed = _ChargingManager(self).calculate_max_event_charge_count_within_limit(event_name)
        n = count if allowed == math.inf else min(count, allowed)
        self.spent_usd += n * self.prices[event_name]
        if n:
            self.charges.append((event_name, n))
        left = _ChargingManager(self).calculate_max_event_charge_count_within_limit(event_name)
        return ChargeResult(event_charge_limit_reached=left == 0, charged_count=n, chargeable_within_limit={})


Actor = _Actor()
