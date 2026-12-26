"""Confidence and usability helpers shared by report renderers."""

from __future__ import annotations

import json
from collections import defaultdict
from typing import Any, Dict, Iterable, Mapping, Tuple

VALID_SCREEN_STATES = {"active", "locked", "blank", "idle", "unknown"}
_LOCKED_MARKERS = ("锁屏", "屏幕锁定", "lock screen", "screen locked")
_BLANK_MARKERS = ("全黑", "无可见内容", "blank screen")
_IDLE_MARKERS = ("桌面待机", "待机状态", "idle screen")


def visual_result(event: Mapping[str, Any]) -> Dict[str, Any]:
    value = event.get("vision")
    if isinstance(value, dict):
        return dict(value)
    value = event.get("vision_json")
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


def visual_confidence(event: Mapping[str, Any]) -> float:
    try:
        return max(0.0, min(float(visual_result(event).get("confidence") or 0.0), 1.0))
    except (TypeError, ValueError):
        return 0.0


def visual_screen_state(event: Mapping[str, Any]) -> str:
    """Return a conservative screen state, including legacy-event fallbacks."""
    vision = visual_result(event)
    state = str(vision.get("screen_state") or "unknown").strip().lower()
    if state in VALID_SCREEN_STATES and state != "unknown":
        return state

    try:
        raw_brightness = event.get("brightness")
        brightness = float(raw_brightness if raw_brightness is not None else 1.0)
    except (TypeError, ValueError):
        brightness = 1.0
    if brightness <= 0.02:
        return "blank"

    text = " ".join(
        str(vision.get(key) or "") for key in ("activity", "summary", "category")
    ).casefold()
    if any(marker in text for marker in _LOCKED_MARKERS):
        return "locked"
    if any(marker in text for marker in _BLANK_MARKERS):
        return "blank"
    if any(marker in text for marker in _IDLE_MARKERS):
        return "idle"
    return "unknown"


def visual_quality(event: Mapping[str, Any], *, min_confidence: float = 0.55) -> str:
    """Classify report usefulness separately from transport/model status."""
    status = str(event.get("vision_status") or "unknown").lower()
    if status == "failed":
        return "parse_failed"
    if status == "pending":
        return "processing"
    if visual_screen_state(event) in {"locked", "blank", "idle"}:
        return "unavailable"
    if status in {"disabled", "no_key", "budget_blocked", "circuit_open"}:
        return "local_only"
    if status != "ok":
        return "unknown"
    if visual_confidence(event) < min_confidence:
        return "low_confidence"
    return "usable"


def hourly_visual_availability(
    events: Iterable[Mapping[str, Any]],
    *,
    min_confidence: float = 0.55,
) -> Dict[int, Tuple[int, int]]:
    """Map local hour to (sample count, unavailable sample count)."""
    counts: Dict[int, list[int]] = defaultdict(lambda: [0, 0])
    for event in events:
        timestamp = str(event.get("timestamp") or "")
        try:
            hour = int(timestamp[11:13])
        except (TypeError, ValueError):
            continue
        counts[hour][0] += 1
        if visual_quality(event, min_confidence=min_confidence) == "unavailable":
            counts[hour][1] += 1
    return {hour: (values[0], values[1]) for hour, values in counts.items()}


__all__ = [
    "hourly_visual_availability",
    "visual_confidence",
    "visual_quality",
    "visual_result",
    "visual_screen_state",
]
