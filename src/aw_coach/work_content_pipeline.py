"""Shared work-content pipeline for CLI, reports, scheduler, and web."""

from __future__ import annotations

import logging
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from aw_coach.work_content_extractor import (
    SOURCE_VERSION,
    extract_work_content_from_screenshot_events,
)
from aw_coach.work_content_summary import finalize_work_content_items

logger = logging.getLogger(__name__)


def get_or_generate_work_content(
    storage: Any,
    target: date,
    config: Optional[Any] = None,
    rebuild: bool = False,
    analysis: Optional[Any] = None,
) -> List[Dict[str, Any]]:
    del analysis
    day = target.isoformat() if isinstance(target, date) else str(target)
    source = storage.get_screenshot_source_state(day)
    cached_source = storage.get_work_content_source_state(day)
    if not rebuild and _cache_matches(cached_source, source):
        cached = storage.get_work_content_items_for_day(day)
        if cached:
            return [dict(item) for item in cached]
    if rebuild:
        storage.delete_work_content_items_for_day(day)

    screenshot_rows = storage.get_screenshot_events(day, limit=1000)
    if not screenshot_rows:
        storage.delete_work_content_items_for_day(day)
        return []
    try:
        task_sessions = storage.get_task_sessions_for_day(day)
    except Exception:
        logger.debug("Task sessions unavailable for work-content extraction", exc_info=True)
        task_sessions = []
    candidates = extract_work_content_from_screenshot_events(
        screenshot_rows, task_sessions=task_sessions
    )
    backend, cost_controller, rule_only = _backend_and_cost(config, storage)
    items = finalize_work_content_items(
        candidates,
        backend=backend,
        rule_only=rule_only,
        cost_controller=cost_controller,
    )
    storage.replace_work_content_items_for_day(
        day,
        items,
        source_event_count=int(source.get("source_event_count") or 0),
        source_event_max_id=int(source.get("source_event_max_id") or 0),
    )
    return [item.to_dict() for item in items]


def _cache_matches(
    cached: Optional[Dict[str, Any]], source: Dict[str, Any]
) -> bool:
    if not cached:
        return False
    return (
        int(cached.get("source_version") or 0) == SOURCE_VERSION
        and int(cached.get("source_event_count") or 0)
        == int(source.get("source_event_count") or 0)
        and int(cached.get("source_event_max_id") or 0)
        == int(source.get("source_event_max_id") or 0)
    )


def _backend_and_cost(config: Any, storage: Any) -> Tuple[Any, Any, bool]:
    if config is None or getattr(config, "ai", None) is None:
        return None, None, True
    if getattr(config.ai, "backend", "rule_only") == "rule_only":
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
        )
        return backend, CostController(config.cost, storage), False
    except Exception:
        logger.warning("Work-content LLM backend unavailable; using rules", exc_info=True)
        return None, None, True
