"""Build readable work stages from ActivityWatch, task, and vision evidence."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Sequence

ACTIVITY_LABELS = {
    "programming": "开发",
    "writing": "写作",
    "meeting": "沟通",
    "communication": "沟通",
    "terminal": "终端",
    "research": "调研",
    "design": "设计",
    "entertainment": "娱乐",
    "admin": "行政",
    "social": "社交",
    "ai_assisted": "开发",
    "sensitive": "其他",
    "unknown": "其他",
}

VISION_ACTIVITY_TYPES = {
    "开发": "programming",
    "编程": "programming",
    "写作": "writing",
    "沟通": "communication",
    "会议": "meeting",
    "终端": "terminal",
    "调研": "research",
    "研究": "research",
    "设计": "design",
    "娱乐": "entertainment",
    "行政": "admin",
    "社交": "social",
    "其他": "unknown",
}

VISUAL_BOUNDARY_TOLERANCE_SECONDS = 2.0


def build_visual_timeline(
    task_sessions: List[Dict[str, Any]],
    screenshot_events: List[Dict[str, Any]],
    *,
    activity_slices: Optional[Sequence[Any]] = None,
    rules: Optional[Sequence[Any]] = None,
    annotations: Optional[Dict[str, Dict[str, Any]]] = None,
    min_confidence: float = 0.55,
    merge_gap_minutes: int = 15,
) -> List[Dict[str, Any]]:
    """Return work stages while retaining the legacy screenshot-only contract.

    ActivityWatch slices are the duration source of truth.  Task sessions name
    the surrounding context and screenshots add structured summaries; the
    screenshot payload never contains or points to the original image.
    """
    if activity_slices is None:
        return _build_screenshot_only(
            task_sessions,
            screenshot_events,
            annotations=annotations or {},
            min_confidence=min_confidence,
            merge_gap_minutes=merge_gap_minutes,
        )

    stages = _build_activity_stages(
        task_sessions,
        activity_slices,
        rules or [],
        merge_gap_minutes,
    )
    _attach_visual_evidence(stages, screenshot_events, min_confidence)

    # A day may contain screenshot observations before ActivityWatch starts.
    assigned_ids = {
        int(ref["event_id"])
        for stage in stages
        for ref in stage.get("_source_refs", [])
        if ref.get("kind") == "visual" and ref.get("event_id") is not None
    }
    remaining = [
        event
        for event in screenshot_events
        if event.get("id") is None or int(event["id"]) not in assigned_ids
    ]
    stages.extend(
        _build_screenshot_only(
            task_sessions,
            remaining,
            annotations={},
            min_confidence=min_confidence,
            merge_gap_minutes=merge_gap_minutes,
        )
    )
    stages.sort(key=_stage_sort_seconds)
    return [
        _finalize_stage(stage, annotations or {})
        if "_start_timestamp" in stage
        else _apply_annotation(stage, annotations or {})
        for stage in stages
    ]


def _build_activity_stages(
    task_sessions: List[Dict[str, Any]],
    activity_slices: Sequence[Any],
    rules: Sequence[Any],
    merge_gap_minutes: int,
) -> List[Dict[str, Any]]:
    stages: List[Dict[str, Any]] = []
    for index, item in enumerate(activity_slices):
        if bool(getattr(item, "is_afk", False)):
            continue
        start = _parse_datetime(getattr(item, "start", None))
        end = _parse_datetime(getattr(item, "end", None))
        if start is None or end is None or end <= start:
            continue
        duration = max(0.0, float(getattr(item, "duration", 0.0) or 0.0))
        if duration <= 0:
            duration = (end - start).total_seconds()
        rule = rules[index] if index < len(rules) else None
        activity_type = str(getattr(rule, "activity_type", "unknown") or "unknown")
        confidence = _float_value(getattr(rule, "confidence", 0.0))
        app = str(getattr(item, "primary_app", "") or "unknown")
        title = str(getattr(item, "primary_title", "") or "")
        task = _best_task(task_sessions, start, end)
        task_id = str(
            (task or {}).get("task_id")
            or getattr(item, "task_id", "")
            or ""
        )
        task_label = str(
            (task or {}).get("label")
            or getattr(item, "task_label", "")
            or ""
        )
        has_task_context = bool(task_id or task_label)
        context_key = task_id or task_label.lower() or activity_type
        generic_label = _generic_task_label(task_label)
        display_label = (
            task_label
            if not generic_label
            else title
            if title and title.lower() != "unknown"
            else f"{ACTIVITY_LABELS.get(activity_type, '其他')}活动"
        )
        slice_key = _slice_key(start, app, title)
        source_ref = {
            "kind": "window",
            "slice_key": slice_key,
            "timestamp": start.isoformat(),
            "app": app,
            "title": title,
            "original_type": activity_type,
            "duration_sec": duration,
        }
        stage = {
            "_start_timestamp": start,
            "_end_timestamp": end,
            "_context_key": context_key,
            "_has_task_context": has_task_context,
            "_generic_label": generic_label,
            "_task_ids": {task_id} if task_id else set(),
            "_activity_seconds": {activity_type: duration},
            "_visual_types": set(),
            "_source_refs": [source_ref],
            "activity_type": activity_type,
            "category": ACTIVITY_LABELS.get(activity_type, "其他"),
            "task_label": display_label or app,
            "summary": (
                task_label
                if task_label and not generic_label
                else f"在 {app} 中处理 {title}" if title else f"使用 {app}"
            ),
            "confidence": confidence,
            "duration_sec": duration,
            "evidence_count": 1,
            "apps": [app] if app else [],
            "titles": [title] if title else [],
            "sources": {"window": 1, "visual": 0, "task": 1 if task else 0},
            "needs_review": activity_type == "unknown" or confidence < 0.6,
            "visual_evidence": [],
        }
        if stages and _can_merge_activity_stage(
            stages[-1], stage, merge_gap_minutes
        ):
            current = stages[-1]
            current["_end_timestamp"] = end
            current["duration_sec"] += duration
            current["evidence_count"] += 1
            current["sources"]["window"] += 1
            current["confidence"] = max(float(current["confidence"]), confidence)
            current["_source_refs"].append(source_ref)
            current["_task_ids"].update(stage["_task_ids"])
            current["_activity_seconds"][activity_type] = (
                current["_activity_seconds"].get(activity_type, 0.0) + duration
            )
            if task and current["sources"]["task"] == 0:
                current["sources"]["task"] = 1
            _append_unique(current["apps"], app)
            _append_unique(current["titles"], title)
            continue
        stages.append(stage)
    return stages


def _can_merge_activity_stage(
    previous: Dict[str, Any], current: Dict[str, Any], merge_gap_minutes: int
) -> bool:
    gap = (
        current["_start_timestamp"] - previous["_end_timestamp"]
    ).total_seconds() / 60
    if not 0 <= gap <= merge_gap_minutes:
        return False
    same_context = previous["_context_key"] == current["_context_key"]
    if (
        previous.get("_has_task_context")
        and current.get("_has_task_context")
        and same_context
    ):
        return True
    return bool(same_context and previous["activity_type"] == current["activity_type"])


def _attach_visual_evidence(
    stages: List[Dict[str, Any]],
    screenshot_events: List[Dict[str, Any]],
    min_confidence: float,
) -> None:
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
        stage = _find_activity_stage(stages, timestamp, event)
        if stage is None:
            continue
        category = str(vision.get("category") or "其他")
        visual_type = VISION_ACTIVITY_TYPES.get(category, "unknown")
        if visual_type != "unknown":
            stage["_visual_types"].add(visual_type)
        summary = str(vision.get("summary") or vision.get("activity") or "")
        task_label = str(vision.get("task_label") or vision.get("activity") or "")
        if summary:
            stage["summary"] = summary
        if task_label and (
            not stage.get("task_label") or stage.get("_generic_label")
        ):
            stage["task_label"] = task_label
            stage["_generic_label"] = False
        stage["confidence"] = max(float(stage["confidence"]), confidence)
        stage["sources"]["visual"] += 1
        stage["evidence_count"] += 1
        evidence = _visual_evidence(event, timestamp, vision, confidence)
        stage["visual_evidence"].append(evidence)
        stage["_source_refs"].append(
            {"kind": "visual", "event_id": event.get("id")}
        )


def _finalize_stage(
    stage: Dict[str, Any], annotations: Dict[str, Dict[str, Any]]
) -> Dict[str, Any]:
    start = stage.pop("_start_timestamp")
    end = stage.pop("_end_timestamp")
    context_key = str(stage.get("_context_key", ""))
    activity_seconds = stage.pop("_activity_seconds", {})
    visual_types = stage.pop("_visual_types", set())
    if activity_seconds:
        dominant_type, dominant_seconds = max(
            activity_seconds.items(), key=lambda item: item[1]
        )
        stage["activity_type"] = dominant_type
        stage["category"] = ACTIVITY_LABELS.get(dominant_type, "其他")
        dominant_share = float(dominant_seconds) / max(
            float(stage["duration_sec"]), 1.0
        )
        stage["needs_review"] = (
            dominant_type == "unknown"
            or dominant_share < 0.6
            or any(value != dominant_type for value in visual_types)
        )
    if stage.pop("_generic_label", False):
        stage["task_label"] = (
            f"{stage['category']} · {stage['apps'][0]}"
            if stage.get("apps")
            else f"{stage['category']}活动"
        )
    stage.pop("_has_task_context", None)
    stage.pop("_task_ids", None)
    first_ref = next(
        (
            str(ref.get("slice_key") or ref.get("event_id") or "")
            for ref in stage["_source_refs"]
        ),
        start.isoformat(),
    )
    stage_id = _digest(f"{start.date().isoformat()}|{first_ref}|{context_key}", 16)
    stage["id"] = stage_id
    stage["start"] = start.strftime("%H:%M")
    stage["end"] = end.strftime("%H:%M")
    stage["time"] = start.strftime("%H:%M:%S")
    stage["span_sec"] = max(0.0, (end - start).total_seconds())
    stage["content_version"] = _digest(
        "|".join(
            [
                stage_id,
                end.isoformat(),
                stage["activity_type"],
                stage["summary"],
                *[
                    str(ref.get("slice_key") or ref.get("event_id") or "")
                    for ref in stage["_source_refs"]
                ],
            ]
        ),
        12,
    )
    return _apply_annotation(stage, annotations)


def _build_screenshot_only(
    task_sessions: List[Dict[str, Any]],
    screenshot_events: List[Dict[str, Any]],
    *,
    annotations: Dict[str, Dict[str, Any]],
    min_confidence: float,
    merge_gap_minutes: int,
) -> List[Dict[str, Any]]:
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
        activity_type = VISION_ACTIVITY_TYPES.get(category, "unknown")
        task = _best_task(task_sessions, timestamp, timestamp + timedelta(seconds=1))
        task_label = str(
            (task or {}).get("label")
            or vision.get("task_label")
            or vision.get("activity")
            or category
        )
        summary = str(vision.get("summary") or vision.get("activity") or "")
        app = str(event.get("app") or "")
        title = str(event.get("title") or "")
        event_ref = {"kind": "visual", "event_id": event.get("id")}

        if items and _can_merge_legacy(
            items[-1], timestamp, category, task_label, merge_gap_minutes
        ):
            item = items[-1]
            item["end"] = timestamp.strftime("%H:%M")
            item["span_sec"] = max(
                0.0,
                (timestamp - item["_first_timestamp"]).total_seconds(),
            )
            item["summary"] = summary or item["summary"]
            item["confidence"] = max(float(item["confidence"]), confidence)
            item["evidence_count"] += 1
            item["sources"]["visual"] += 1
            item["_source_refs"].append(event_ref)
            item["visual_evidence"].append(
                _visual_evidence(event, timestamp, vision, confidence)
            )
            _append_unique(item["apps"], app)
            _append_unique(item["titles"], title)
            item["_last_timestamp"] = timestamp
            continue

        stage_id = _digest(
            "|".join(
                (
                    timestamp.date().isoformat(),
                    f"visual:{event.get('id', timestamp.isoformat())}",
                    task_label,
                )
            ),
            16,
        )
        items.append(
            {
                "id": stage_id,
                "start": timestamp.strftime("%H:%M"),
                "end": timestamp.strftime("%H:%M"),
                "time": timestamp.strftime("%H:%M:%S"),
                "category": category,
                "activity_type": activity_type,
                "task_label": task_label,
                "summary": summary,
                "confidence": confidence,
                "duration_sec": 0.0,
                "span_sec": 0.0,
                "evidence_count": 1,
                "apps": [app] if app else [],
                "titles": [title] if title else [],
                "sources": {"window": 0, "visual": 1, "task": 1 if task else 0},
                "needs_review": activity_type == "unknown",
                "visual_evidence": [
                    _visual_evidence(event, timestamp, vision, confidence)
                ],
                "_source_refs": [event_ref],
                "_first_timestamp": timestamp,
                "_last_timestamp": timestamp,
                "content_version": "",
            }
        )

    for item in items:
        item.pop("_first_timestamp", None)
        item.pop("_last_timestamp", None)
        item["content_version"] = _digest(
            f"{item['id']}|{item['end']}|{item['summary']}|{item['evidence_count']}",
            12,
        )
    return [_apply_annotation(item, annotations) for item in items]


def _find_activity_stage(
    stages: List[Dict[str, Any]],
    timestamp: datetime,
    event: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    for candidate in stages:
        if candidate["_start_timestamp"] <= timestamp <= candidate["_end_timestamp"]:
            return candidate

    event_app = str(event.get("app") or "").casefold()
    event_title = str(event.get("title") or "").casefold()
    nearby = []
    for index, candidate in enumerate(stages):
        start = candidate["_start_timestamp"]
        end = candidate["_end_timestamp"]
        distance = min(
            abs((timestamp - start).total_seconds()),
            abs((timestamp - end).total_seconds()),
        )
        if distance > VISUAL_BOUNDARY_TOLERANCE_SECONDS:
            continue
        apps = {str(value).casefold() for value in candidate.get("apps", [])}
        titles = {str(value).casefold() for value in candidate.get("titles", [])}
        nearby.append(
            (
                0 if event_title and event_title in titles else 1,
                0 if event_app and event_app in apps else 1,
                distance,
                index,
                candidate,
            )
        )
    if not nearby:
        return None
    return min(nearby, key=lambda item: item[:4])[-1]


def _stage_sort_seconds(stage: Dict[str, Any]) -> float:
    timestamp = stage.get("_start_timestamp")
    if isinstance(timestamp, datetime):
        return (
            timestamp.hour * 3600
            + timestamp.minute * 60
            + timestamp.second
            + timestamp.microsecond / 1_000_000
        )
    value = str(stage.get("time") or stage.get("start") or "")
    try:
        parts = [float(part) for part in value.split(":")]
    except ValueError:
        return float("inf")
    if len(parts) < 2:
        return float("inf")
    return parts[0] * 3600 + parts[1] * 60 + (parts[2] if len(parts) > 2 else 0)


def _apply_annotation(
    stage: Dict[str, Any], annotations: Dict[str, Dict[str, Any]]
) -> Dict[str, Any]:
    annotation = annotations.get(str(stage.get("id"))) or {}
    corrected = str(annotation.get("corrected_type") or "")
    if corrected:
        stage["activity_type"] = corrected
        stage["category"] = ACTIVITY_LABELS.get(corrected, "其他")
        stage["needs_review"] = False
    stage["is_key"] = bool(annotation.get("is_key", False))
    stage["version"] = int(annotation.get("version") or 0)
    return stage


def _best_task(
    sessions: List[Dict[str, Any]], start: datetime, end: datetime
) -> Optional[Dict[str, Any]]:
    best: Optional[Dict[str, Any]] = None
    best_overlap = 0.0
    for session in sessions:
        task_start = _parse_datetime(session.get("started_at"))
        task_end = _parse_datetime(
            session.get("ended_at") or session.get("last_observed_at")
        )
        if task_start is None:
            continue
        if task_end is None:
            task_end = task_start + timedelta(
                seconds=max(1.0, _float_value(session.get("accumulated_sec")))
            )
        overlap = min(end.timestamp(), task_end.timestamp()) - max(
            start.timestamp(), task_start.timestamp()
        )
        if overlap > best_overlap:
            best = session
            best_overlap = overlap
    return best


def _can_merge_legacy(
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


def _visual_evidence(
    event: Dict[str, Any],
    timestamp: datetime,
    vision: Dict[str, Any],
    confidence: float,
) -> Dict[str, Any]:
    def string_list(value: Any) -> List[str]:
        if not isinstance(value, list):
            return []
        return [str(item) for item in value if str(item).strip()]

    return {
        "event_id": event.get("id"),
        "time": timestamp.strftime("%H:%M"),
        "activity": str(vision.get("activity") or ""),
        "summary": str(vision.get("summary") or vision.get("activity") or ""),
        "category": str(vision.get("category") or "其他"),
        "task_label": str(vision.get("task_label") or ""),
        "project_hint": str(vision.get("project_hint") or ""),
        "visible_text": string_list(vision.get("visible_text")),
        "ui_entities": string_list(vision.get("ui_entities")),
        "confidence": confidence,
        "concerns": string_list(vision.get("concerns")),
        "raw_response": str(vision.get("raw_response") or ""),
        "request_id": str(
            event.get("vision_request_id") or vision.get("request_id") or ""
        ),
        "latency_ms": event.get("vision_latency_ms") or vision.get("latency_ms"),
        "http_status": event.get("vision_http_status"),
        "app": str(event.get("app") or ""),
        "title": str(event.get("title") or ""),
    }


def _slice_key(timestamp: datetime, app: str, title: str) -> str:
    raw = "\0".join((timestamp.isoformat(), app, title))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _digest(value: str, length: int) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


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


def _generic_task_label(value: str) -> bool:
    normalized = value.strip().lower()
    return not normalized or normalized in {
        "unknown",
        "programming",
        "writing",
        "meeting",
        "research",
        "design",
        "entertainment",
        "admin",
        "social",
        "ai_assisted",
    }
