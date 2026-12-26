"""Persistent failure backoff for remote visual analysis."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Optional, Tuple

logger = logging.getLogger(__name__)

VISION_CIRCUIT_STATE_KEY = "remote_circuit:vision"
_COOLDOWNS: Tuple[timedelta, ...] = (
    timedelta(minutes=15),
    timedelta(minutes=30),
    timedelta(minutes=60),
)


@dataclass(frozen=True)
class CircuitSnapshot:
    allowed: bool
    status: str
    consecutive_failures: int
    backoff_level: int
    next_probe_at: Optional[datetime]
    fingerprint: str


class VisionCircuitBreaker:
    def __init__(
        self,
        storage: Any,
        *,
        fingerprint: str,
        failure_threshold: int = 3,
    ) -> None:
        self.storage = storage
        self.fingerprint = fingerprint
        self.failure_threshold = max(1, failure_threshold)

    def before_call(self, now: Optional[datetime] = None) -> CircuitSnapshot:
        current = _aware(now or datetime.now().astimezone())
        state = self._load()
        next_probe = _parse_time(state.get("next_probe_at"))
        if state["status"] == "open" and next_probe is not None and current < next_probe:
            return self._snapshot(state, allowed=False)
        if state["status"] in {"open", "half_open"}:
            state["status"] = "half_open"
            state["next_probe_at"] = None
            self._save(state)
            return self._snapshot(state, allowed=True)
        return self._snapshot(state, allowed=True)

    def record_failure(self, now: Optional[datetime] = None) -> CircuitSnapshot:
        current = _aware(now or datetime.now().astimezone())
        state = self._load()
        state["consecutive_failures"] += 1
        should_open = (
            state["status"] == "half_open"
            or state["consecutive_failures"] >= self.failure_threshold
        )
        if should_open:
            if state["status"] == "half_open":
                state["backoff_level"] = min(
                    state["backoff_level"] + 1,
                    len(_COOLDOWNS) - 1,
                )
            cooldown = _COOLDOWNS[state["backoff_level"]]
            state["status"] = "open"
            state["next_probe_at"] = (current + cooldown).isoformat()
            logger.warning(
                "Remote vision circuit opened for %s minutes after %s failures",
                int(cooldown.total_seconds() // 60),
                state["consecutive_failures"],
            )
        self._save(state)
        return self._snapshot(state, allowed=state["status"] != "open")

    def record_success(self, now: Optional[datetime] = None) -> CircuitSnapshot:
        del now
        previous = self._load()
        state = self._default_state()
        self._save(state)
        if previous["consecutive_failures"]:
            logger.info("Remote vision circuit recovered")
        return self._snapshot(state, allowed=True)

    def snapshot(self) -> CircuitSnapshot:
        state = self._load()
        return self._snapshot(state, allowed=state["status"] != "open")

    def _load(self) -> dict[str, Any]:
        raw = self.storage.get_scheduler_state(VISION_CIRCUIT_STATE_KEY, "")
        try:
            parsed = json.loads(raw) if raw else {}
        except (TypeError, json.JSONDecodeError):
            parsed = {}
        if not isinstance(parsed, dict) or parsed.get("fingerprint") != self.fingerprint:
            state = self._default_state()
            if parsed:
                self._save(state)
            return state
        try:
            failures = max(0, int(parsed.get("consecutive_failures") or 0))
            level = min(
                len(_COOLDOWNS) - 1,
                max(0, int(parsed.get("backoff_level") or 0)),
            )
        except (TypeError, ValueError):
            failures = level = 0
        status = str(parsed.get("status") or "closed")
        if status not in {"closed", "open", "half_open"}:
            status = "closed"
        return {
            "status": status,
            "consecutive_failures": failures,
            "backoff_level": level,
            "next_probe_at": parsed.get("next_probe_at"),
            "fingerprint": self.fingerprint,
        }

    def _default_state(self) -> dict[str, Any]:
        return {
            "status": "closed",
            "consecutive_failures": 0,
            "backoff_level": 0,
            "next_probe_at": None,
            "fingerprint": self.fingerprint,
        }

    def _save(self, state: dict[str, Any]) -> None:
        self.storage.set_scheduler_state(
            VISION_CIRCUIT_STATE_KEY,
            json.dumps(state, ensure_ascii=False, sort_keys=True),
        )

    def _snapshot(self, state: dict[str, Any], *, allowed: bool) -> CircuitSnapshot:
        return CircuitSnapshot(
            allowed=allowed,
            status=str(state["status"]),
            consecutive_failures=int(state["consecutive_failures"]),
            backoff_level=int(state["backoff_level"]),
            next_probe_at=_parse_time(state.get("next_probe_at")),
            fingerprint=self.fingerprint,
        )


def _parse_time(value: object) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        return _aware(datetime.fromisoformat(value))
    except ValueError:
        return None


def _aware(value: datetime) -> datetime:
    return value.astimezone() if value.tzinfo is None else value


__all__ = [
    "CircuitSnapshot",
    "VISION_CIRCUIT_STATE_KEY",
    "VisionCircuitBreaker",
]
