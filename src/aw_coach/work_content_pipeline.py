"""Shared work-content pipeline for CLI, reports, scheduler, and web."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import date
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from aw_coach.work_content_extractor import (
    SOURCE_VERSION,
    extract_work_content_from_screenshot_events,
)
from aw_coach.work_content_summary import finalize_work_content_items

logger = logging.getLogger(__name__)

SCREENSHOT_FINGERPRINT_FIELDS = (
    "id",
    "timestamp",
    "app",
    "title",
    "activity_type",
    "confidence",
    "trigger_reason",
    "diff_ratio",
    "content_type",
    "brightness",
    "ocr_text",
    "vision_status",
    "vision_error_code",
    "vision_json",
    "vision",
)
TASK_SESSION_FINGERPRINT_FIELDS = (
    "session_uid",
    "task_id",
    "label",
    "project",
    "intent",
    "started_at",
    "ended_at",
    "last_observed_at",
    "accumulated_sec",
    "confidence",
)


def get_or_generate_work_content(
    storage: Any,
    target: date,
    config: Optional[Any] = None,
    rebuild: bool = False,
    analysis: Optional[Any] = None,
    task_sessions: Optional[Sequence[Any]] = None,
    *,
    observations: Optional[Sequence[Dict[str, Any]]] = None,
    persist: bool = True,
) -> List[Dict[str, Any]]:
    del analysis
    day = target.isoformat() if isinstance(target, date) else str(target)
    if observations is None:
        source = storage.get_screenshot_source_state(day)
        screenshot_rows = storage.get_screenshot_events(day, limit=1000)
    else:
        screenshot_rows = list(observations)
        source = dict(
            source_event_count=len(observations),
            source_event_max_id=max((v.get("id", 0) for v in observations), default=0),
        )
    if not screenshot_rows:
        if persist:
            storage.delete_work_content_items_for_day(day)
        return []
    try:
        if task_sessions is None:
            task_sessions = storage.get_task_sessions_for_day(day)
    except Exception:
        logger.debug("Task sessions unavailable for work-content extraction", exc_info=True)
        task_sessions = []
    source_fingerprint = _source_fingerprint(
        screenshot_rows,
        task_sessions,
        _enrichment_profile(config),
    )
    cached_source = storage.get_work_content_source_state(day)
    if not rebuild and _cache_matches(cached_source, source, source_fingerprint):
        cached = storage.get_work_content_items_for_day(day)
        if cached:
            if not persist:
                return [dict(item) for item in cached]
            try:
                storage.set_scheduler_state(
                    "diagnostic:work_content",
                    json.dumps({"date": day, "mode": "cached", "reason": "fresh"}),
                )
            except Exception:
                logger.debug("Work-content cache diagnostic failed", exc_info=True)
            return [dict(item) for item in cached]
    candidates = extract_work_content_from_screenshot_events(
        screenshot_rows, task_sessions=task_sessions
    )
    backend, cost_controller, rule_only = _backend_and_cost(config, storage)
    diagnostic: Dict[str, Any] = {}
    items = finalize_work_content_items(
        candidates,
        backend=backend,
        rule_only=rule_only,
        cost_controller=cost_controller,
        diagnostic=diagnostic,
    )
    if not persist:
        return [item.to_dict() for item in items]
    try:
        storage.set_scheduler_state(
            "diagnostic:work_content",
            json.dumps({"date": day, **diagnostic}, ensure_ascii=False),
        )
    except Exception:
        logger.debug("Work-content diagnostic persistence failed", exc_info=True)
    storage.replace_work_content_items_for_day(
        day,
        items,
        source_event_count=int(source.get("source_event_count") or 0),
        source_event_max_id=int(source.get("source_event_max_id") or 0),
        source_fingerprint=source_fingerprint,
    )
    return [item.to_dict() for item in items]


def _cache_matches(
    cached: Optional[Dict[str, Any]],
    source: Dict[str, Any],
    source_fingerprint: str,
) -> bool:
    if not cached:
        return False
    return (
        int(cached.get("source_version") or 0) == SOURCE_VERSION
        and int(cached.get("source_event_count") or 0)
        == int(source.get("source_event_count") or 0)
        and int(cached.get("source_event_max_id") or 0)
        == int(source.get("source_event_max_id") or 0)
        and str(cached.get("source_fingerprint") or "") == source_fingerprint
    )


def _source_fingerprint(
    screenshot_rows: Sequence[Any],
    task_sessions: Sequence[Any],
    enrichment_profile: str,
) -> str:
    events = [
        _fingerprint_record(item, SCREENSHOT_FINGERPRINT_FIELDS)
        for item in screenshot_rows
    ]
    events.sort(key=lambda item: (str(item.get("timestamp") or ""), int(item.get("id") or 0)))
    sessions = [
        _fingerprint_record(item, TASK_SESSION_FINGERPRINT_FIELDS)
        for item in task_sessions
    ]
    sessions.sort(
        key=lambda item: (
            str(item.get("started_at") or ""),
            str(item.get("session_uid") or item.get("task_id") or ""),
        )
    )
    payload = {
        "source_version": SOURCE_VERSION,
        "enrichment_profile": enrichment_profile,
        "screenshot_events": events,
        "task_sessions": sessions,
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _fingerprint_record(item: Any, fields: Sequence[str]) -> Dict[str, Any]:
    if isinstance(item, Mapping):
        return {field: item.get(field) for field in fields}
    return {field: getattr(item, field, None) for field in fields}


def _enrichment_profile(config: Any) -> str:
    ai_config = getattr(config, "ai", None)
    if ai_config is None:
        return "rule_only"
    backend = str(getattr(ai_config, "backend", "rule_only") or "rule_only")
    openai_config = getattr(ai_config, "openai", None)
    if (
        backend == "rule_only"
        or openai_config is None
        or not getattr(openai_config, "api_key", "")
    ):
        return "rule_only"
    return "|".join(
        (
            "llm",
            backend,
            str(getattr(openai_config, "base_url", "") or ""),
            str(getattr(openai_config, "model", "") or ""),
        )
    )


def _backend_and_cost(config: Any, storage: Any) -> Tuple[Any, Any, bool]:
    if _enrichment_profile(config) == "rule_only":
        return None, None, True
    openai_config = getattr(config.ai, "openai", None)
    if openai_config is None or not getattr(openai_config, "api_key", ""):
        return None, None, True
    try:
        from aw_coach.ai.cost import CostController
        from aw_coach.ai.openai_backend import OpenAIBackend

        backend = OpenAIBackend(
            api_key=openai_config.api_key,
            model=openai_config.model,
            base_url=openai_config.base_url,
            model_pricing=getattr(config.cost, "model_pricing", {}),
        )
        return backend, CostController(config.cost, storage), False
    except Exception:
        logger.warning("Work-content LLM backend unavailable; using rules", exc_info=True)
        return None, None, True
