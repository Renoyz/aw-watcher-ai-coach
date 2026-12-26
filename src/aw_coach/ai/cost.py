"""Cost controller - budget tracking, auto-degrade, alerts."""

from __future__ import annotations

import logging
import math
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterator, Optional, Set
from uuid import uuid4

from aw_coach.config import CostConfig
from aw_coach.storage import Storage

logger = logging.getLogger(__name__)

PRICING = {
    "gpt-4o": {"input": 0.0025, "output": 0.01},
    "gpt-4o-mini": {"input": 0.00015, "output": 0.0006},
    "deepseek-chat": {"input": 0.00014, "output": 0.00028},
    "deepseek-v4-flash": {"input": 0.00014, "output": 0.00028},
    "deepseek-v4-pro": {"input": 0.000435, "output": 0.00087},
}


@dataclass(frozen=True)
class CostDecision:
    allowed: bool
    reason: str
    estimated_cost_usd: Optional[float]


def estimate_operation_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    """Estimate a call cost, refusing to guess for models without configured pricing."""
    pricing = PRICING.get(model)
    if pricing is None:
        return math.inf
    return (
        input_tokens / 1000 * pricing["input"]
        + output_tokens / 1000 * pricing["output"]
    )


@dataclass
class _Attempt:
    controller: CostController
    model: str
    operation: str
    estimate: float
    uid: str
    settled: bool = False


_active: ContextVar[Optional[_Attempt]] = ContextVar("cost_request", default=None)


def reserve_retry() -> None:
    """An HTTP timeout may still have incurred usage on the previous attempt."""
    active = _active.get()
    if active:
        active.controller.uncertain(active.uid)
        uid = active.controller.reserve(active.model, active.estimate, active.operation)
        if uid is None:
            raise ValueError("Retry would exceed monthly budget")
        active.uid = uid


@contextmanager
def budgeted(controller: Any, backend: Any, operation: str, estimate: float) -> Iterator[None]:
    """One reservation per attempt, also for parallel workers using the same DB."""
    if not isinstance(getattr(controller, "storage", None), Storage):
        # Non-SQLite embedders retain their own approval and usage hooks.
        yield
        return
    uid = controller.reserve(backend.model, estimate, operation)
    if not uid:
        raise ValueError("Monthly budget exceeded")
    active = _Attempt(controller, backend.model, operation, estimate, uid)
    token = _active.set(active)
    try:
        yield
    finally:
        _active.reset(token)
        if not active.settled:
            controller.uncertain(active.uid)


class CostController:
    def __init__(self, config: CostConfig, storage: Storage):
        self.budget = config.monthly_budget_usd
        self.alert_thresholds = getattr(config, "alert_thresholds", [0.5, 0.8, 1.0])
        self.model_pricing = {
            model: {
                "input": price.input_per_million / 1000,
                "output": price.output_per_million / 1000,
            }
            for model, price in getattr(config, "model_pricing", {}).items()
        }
        self.storage = storage
        self._alerts_sent: Set[float] = set()

    def this_month_total(self) -> float:
        return self.storage.get_monthly_cost()

    def can_use_llm(self, estimated_cost: float = 0.02) -> bool:
        current = self.this_month_total()
        if isinstance(self.storage, Storage):
            current += sum(self.storage.pending_costs().values())
        self._check_thresholds(current)
        if current + estimated_cost > self.budget:
            logger.warning(
                f"Budget ${self.budget:.2f} reached (current: ${current:.2f}). "
                "Falling back to rule-only."
            )
            return False
        return True

    def estimate_call(
        self, model: str, input_tokens: int, output_tokens: int
    ) -> Optional[float]:
        pricing = self.model_pricing.get(model)
        cost = (
            input_tokens / 1000 * pricing["input"]
            + output_tokens / 1000 * pricing["output"]
            if pricing is not None
            else estimate_operation_cost(model, input_tokens, output_tokens)
        )
        return cost if math.isfinite(cost) else None

    def authorize_call(
        self,
        model: str,
        input_tokens: int,
        output_tokens: int,
        *,
        allow_unpriced: bool = False,
    ) -> CostDecision:
        estimated = self.estimate_call(model, input_tokens, output_tokens)
        if estimated is None:
            return CostDecision(
                allowed=allow_unpriced,
                reason="unpriced_override" if allow_unpriced else "pricing_missing",
                estimated_cost_usd=None,
            )
        if not self.can_use_llm(estimated):
            return CostDecision(False, "monthly_budget", estimated)
        return CostDecision(True, "allowed", estimated)

    def reserve(self, model: str, estimate: float, operation: str) -> Optional[str]:
        if not math.isfinite(estimate) or estimate < 0 or self.estimate_call(model, 0, 0) is None:
            return None
        uid = uuid4().hex
        return (
            uid if self.storage.reserve_cost(uid, model, operation, estimate, self.budget) else None
        )

    def release(self, uid: str) -> None:
        self.storage.reservation_state(uid, "released")

    def uncertain(self, uid: str) -> None:
        self.storage.reservation_state(uid, "unknown")

    def settle(self, uid: str, input_tokens: int, output_tokens: int) -> float:
        actual = self.storage.settle_cost(uid, input_tokens, output_tokens, self.estimate_call)
        self._check_thresholds(self.this_month_total())
        return actual

    def track_call(
        self, model: str, input_tokens: int, output_tokens: int, operation: str
    ) -> float:
        cost = self.estimate_call(model, input_tokens, output_tokens)
        if cost is None:
            raise ValueError(
                f"No pricing configured for model {model!r}; refusing inaccurate cost tracking"
            )
        active = _active.get()
        if active is not None and active.controller is self:
            if active.model != model or active.operation != operation:
                raise ValueError("Cost attribution mismatch")
            actual = self.settle(active.uid, input_tokens, output_tokens)
            active.settled = True
            return actual
        self.storage.record_cost(model, input_tokens, output_tokens, cost, operation)
        total = self.this_month_total()
        logger.info(f"LLM call: ${cost:.4f} | Monthly: ${total:.2f}/${self.budget:.2f}")
        self._check_thresholds(total)
        return cost

    def _check_thresholds(self, current: float) -> None:
        if self.budget <= 0:
            return
        ratio = current / self.budget
        for threshold in self.alert_thresholds:
            if ratio >= threshold and threshold not in self._alerts_sent:
                self._alerts_sent.add(threshold)
                pct = int(threshold * 100)
                logger.warning(
                    f"Cost alert: {pct}% of monthly budget used "
                    f"(${current:.2f}/${self.budget:.2f})"
                )
