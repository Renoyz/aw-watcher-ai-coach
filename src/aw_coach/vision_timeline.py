"""Build visual activity timeline items from screenshot vision events."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional


def build_visual_timeline(
    task_sessions: List[Dict[str, Any]],
    screenshot_events: List[Dict[str, Any]],
    *,
    min_confidence: float = 0.55,
    merge_gap_minutes: int = 15,
) -> List[Dict[str, Any]]:
    del task_sessions  # v1 uses screenshot events as the visual timeline source.
    items: List[Dict[str, Any]] = []
    for event in sorted(screenshot_events, key=lambda row: str(row.get("timestamp") or "")):
        vision = event.get("vision")
        if not isinstance(vision, dict):
            vision = event.get("vision_json")
        if not isinstance(vision, dict):
            continue
        confidence = _float_value(vision.get("confidence"))
        if confidence < min_confidence:
            continue
        timestamp = _parse_datetime(event.get("timestamp"))
        if timestamp is None:
            continue
        category = str(vision.get("category") or "其他")
        task_label = str(vision.get("task_label") or vision.get("activity") or category)
        summary = str(vision.get("summary") or vision.get("activity") or "")
        app = str(event.get("app") or "")
        title = str(event.get("title") or "")

        if items and _can_merge(items[-1], timestamp, category, task_label, merge_gap_minutes):
            item = items[-1]
            item["end"] = timestamp.strftime("%H:%M")
            item["time"] = timestamp.strftime("%H:%M:%S")
            item["summary"] = summary or item["summary"]
            item["confidence"] = max(float(item["confidence"]), confidence)
            item["evidence_count"] += 1
            _append_unique(item["apps"], app)
            _append_unique(item["titles"], title)
            item["_last_timestamp"] = timestamp
            continue

        items.append({
            "start": timestamp.strftime("%H:%M"),
            "end": timestamp.strftime("%H:%M"),
            "time": timestamp.strftime("%H:%M:%S"),
            "category": category,
            "task_label": task_label,
            "summary": summary,
            "confidence": confidence,
            "evidence_count": 1,
            "apps": [app] if app else [],
            "titles": [title] if title else [],
            "_last_timestamp": timestamp,
        })

    for item in items:
        item.pop("_last_timestamp", None)
    return items


def _can_merge(
    item: Dict[str, Any],
    timestamp: datetime,
    category: str,
    task_label: str,
    merge_gap_minutes: int,
) -> bool:
    last = item.get("_last_timestamp")
    if not isinstance(last, datetime):
        return False
    gap = (timestamp - last).total_seconds() / 60
    return (
        0 <= gap <= merge_gap_minutes
        and item.get("category") == category
        and item.get("task_label") == task_label
    )


def _parse_datetime(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _float_value(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _append_unique(items: List[str], value: str) -> None:
    if value and value not in items:
        items.append(value)
