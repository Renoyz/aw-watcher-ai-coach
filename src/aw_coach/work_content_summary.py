"""Finalize work-content candidates with deterministic or bounded LLM summaries."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Union

from aw_coach.ai.cost import budgeted
from aw_coach.task_models import WorkContent

logger = logging.getLogger(__name__)

SNIPPET_MAX_LEN = 120
LLM_OPERATION = "work_content_summary"
_GENERIC_TITLES = {
    "unknown",
    "research",
    "programming",
    "meeting",
    "writing",
    "admin",
    "social",
    "ai_assisted",
    "unnamed work block",
    "其他",
    "开发",
    "沟通",
    "文档",
    "研究",
    "编程",
    "会议",
}
_GENERIC_NEXT_STEP_PREFIXES = (
    "continue the work on",
    "continue implementation for",
    "continue investigation for",
    "validate findings related to",
    "refine and review documentation for",
    "继续处理",
    "继续推进",
    "继续开展",
    "继续完成",
    "继续工作",
)


def finalize_work_content_items(
    candidates: Sequence[Union[WorkContent, Mapping[str, Any]]],
    backend: Optional[Any] = None,
    *,
    rule_only: bool = False,
    cost_controller: Optional[Any] = None,
    diagnostic: Optional[Dict[str, Any]] = None,
) -> List[WorkContent]:
    if not candidates:
        return []
    normalized = _aggregate_candidates([_to_work_content(item) for item in candidates])
    fallback = [_make_deterministic_work_content(item) for item in normalized]
    if rule_only or backend is None or not _cost_allows(
        len(normalized), backend, cost_controller
    ):
        if diagnostic is not None:
            diagnostic.update({"mode": "rule_fallback", "reason": "rule_only_or_budget"})
        return fallback

    try:
        prompt = build_work_content_prompt(normalized)
        estimator = getattr(backend, "estimate_cost", None)
        estimated = estimator(LLM_OPERATION, len(normalized)) if callable(estimator) else 0.02
        with budgeted(cost_controller, backend, LLM_OPERATION, estimated):
            response = _invoke_backend(backend, prompt, len(normalized))
            raw = _extract_response_content(response)
            try:
                _track_llm_cost(
                    response,
                    response_content=raw,
                    prompt=prompt,
                    backend=backend,
                    cost_controller=cost_controller,
                )
            except Exception:
                logger.warning("Work content cost tracking failed", exc_info=True)
        updates = _parse_llm_output(raw, len(normalized))
        if diagnostic is not None:
            diagnostic.update({"mode": "llm", "reason": "ok"})
        return _apply_llm_updates(normalized, updates)
    except Exception as exc:
        logger.warning("Work content LLM enrichment failed, falling back to rules: %s", exc)
        if diagnostic is not None:
            reason = "timeout" if isinstance(exc, TimeoutError) else type(exc).__name__
            diagnostic.update({"mode": "rule_fallback", "reason": reason})
        return fallback


def build_work_content_prompt(items: Sequence[WorkContent]) -> str:
    context = []
    for index, item in enumerate(items):
        context.append(
            {
                "index": index,
                "task_id": item.task_id,
                "title": item.title,
                "project": item.project,
                "intent": item.intent,
                "duration_sec": item.duration_sec,
                "time": {"started_at": item.started_at, "ended_at": item.ended_at},
                "evidence": _extract_evidence_context(item.evidence),
            }
        )
    schema = (
        '{"items":[{"index":0,"summary":"...","outcome":"...",'
        '"next_step":"...","intent":"...","title":"...","project":"..."}]}'
    )
    return (
        "You are a work-content enrichment assistant.\n"
        "Return JSON only, without markdown. Keep every value concise.\n\n"
        f"Input items:\n{json.dumps(context, ensure_ascii=False)}\n\n"
        "For every input item return summary, outcome, next_step, intent, and optional "
        f"title/project. Preserve input order.\nExpected shape: {schema}"
    )


def _to_work_content(item: Union[WorkContent, Mapping[str, Any]]) -> WorkContent:
    if isinstance(item, WorkContent):
        return item
    if not isinstance(item, Mapping):
        raise TypeError("work-content candidate must be a WorkContent or mapping")
    return WorkContent.from_dict(dict(item))


def _make_deterministic_work_content(item: WorkContent) -> WorkContent:
    row = asdict(item)
    topic = item.summary.strip() or _deterministic_summary(item)
    intent = _normalize_intent(item.intent)
    outcome = item.outcome.strip().lower()
    if outcome not in {"completed", "blocked"}:
        outcome = ""
    next_step = item.next_step.strip()
    if next_step.casefold().startswith(_GENERIC_NEXT_STEP_PREFIXES):
        next_step = ""
    row.update(
        summary=topic,
        intent=intent,
        outcome=outcome,
        next_step=next_step,
    )
    return WorkContent.from_dict(row)


def _deterministic_summary(item: WorkContent) -> str:
    visual_summary = _matching_visual_summary(item)
    if visual_summary:
        return visual_summary
    title = item.title.strip()
    project = (item.project or "").strip()
    if title and project:
        return f"{project}: {title}"
    if title:
        return title
    app = _first_evidence_value(item.evidence, "app")
    return f"Work in {app}" if app else "Unnamed work block"


def _extract_evidence_context(
    evidence: Optional[Iterable[Mapping[str, Any]]],
) -> List[Dict[str, Any]]:
    output = []
    for raw in evidence or []:
        if not isinstance(raw, Mapping):
            continue
        item = {
            key: raw[key]
            for key in (
                "app", "title", "content_type", "activity_type", "trigger_reason",
                "diff_ratio", "confidence", "time", "screen_state",
                "vision_activity", "vision_summary", "vision_task_label",
                "vision_project_hint", "vision_category", "vision_confidence",
            )
            if raw.get(key) not in (None, "")
        }
        snippet = _short_snippet(str(raw.get("ocr_snippet") or raw.get("ocr_text") or ""))
        if snippet:
            item["ocr_snippet"] = snippet
        output.append(item)
        if len(output) == 3:
            break
    return output


def _short_snippet(value: str) -> str:
    text = " ".join(value.split())
    if len(text) <= SNIPPET_MAX_LEN:
        return text
    return text[: SNIPPET_MAX_LEN - 3] + "..."


def _cost_allows(count: int, backend: Any, cost_controller: Optional[Any]) -> bool:
    if cost_controller is None or not callable(getattr(cost_controller, "can_use_llm", None)):
        return True
    estimator = getattr(backend, "estimate_cost", None)
    estimated = estimator(LLM_OPERATION, count) if callable(estimator) else 0.02
    return bool(cost_controller.can_use_llm(estimated))


def _invoke_backend(backend: Any, prompt: str, item_count: int = 1) -> Any:
    if callable(backend) and not hasattr(backend, "chat_completion"):
        return backend(prompt)
    chat_completion = getattr(backend, "chat_completion", None)
    if not callable(chat_completion):
        raise TypeError("backend must be callable or provide chat_completion")
    return chat_completion(
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"},
        temperature=0.2,
        max_tokens=_max_output_tokens(item_count),
    )


def _max_output_tokens(item_count: int) -> int:
    # Each returned item carries ~6 short fields; a flat 700-token cap truncated
    # larger days mid-JSON and forced the rule-based fallback.
    return min(8000, max(700, 160 * max(1, item_count)))


def _extract_response_content(response: Any) -> str:
    if isinstance(response, str):
        return response
    if isinstance(response, Mapping):
        if isinstance(response.get("content"), str):
            return str(response["content"])
        choices = response.get("choices")
        if isinstance(choices, list) and choices:
            return _choice_content(choices[0])
    choices = getattr(response, "choices", None)
    if choices:
        return _choice_content(choices[0])
    return ""


def _choice_content(choice: Any) -> str:
    if isinstance(choice, Mapping):
        message = choice.get("message")
        if isinstance(message, Mapping):
            return str(message.get("content") or "")
        if isinstance(message, str):
            return message
        if isinstance(choice.get("text"), str):
            return str(choice["text"])
    message = getattr(choice, "message", None)
    if message is not None:
        return str(getattr(message, "content", "") or "")
    return str(getattr(choice, "content", "") or "")


def _parse_llm_output(raw: str, count: int) -> List[Dict[str, Any]]:
    data = json.loads(raw)
    if not isinstance(data, Mapping):
        raise ValueError("LLM response must be an object")
    items = data.get("items")
    if not isinstance(items, list) or len(items) != count:
        raise ValueError("LLM items must match the input count")
    output = []
    for position, entry in enumerate(items):
        if not isinstance(entry, Mapping):
            raise ValueError("LLM item must be an object")
        index = entry.get("index", position)
        if not isinstance(index, int) or index != position:
            raise ValueError("LLM index must be sequential and ordered")
        row: Dict[str, Any] = {"index": index}
        for key in ("summary", "outcome", "next_step", "intent"):
            value = entry.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"LLM item missing required field: {key}")
            row[key] = value.strip()
        row["title"] = _optional_text(entry.get("title"))
        row["project"] = _optional_text(entry.get("project"))
        output.append(row)
    return output


def _apply_llm_updates(
    items: Sequence[WorkContent], updates: Sequence[Mapping[str, Any]]
) -> List[WorkContent]:
    output = []
    for item, update in zip(items, updates):
        row = asdict(item)
        for key in ("summary", "outcome", "next_step", "intent"):
            row[key] = update[key]
        for key in ("title", "project"):
            if update.get(key):
                row[key] = update[key]
        output.append(WorkContent.from_dict(row))
    return output


def _track_llm_cost(
    response: Any,
    *,
    response_content: str,
    prompt: str,
    backend: Any,
    cost_controller: Optional[Any],
) -> None:
    track = getattr(cost_controller, "track_call", None)
    if not callable(track):
        return
    usage = _extract_usage(response)
    input_tokens, output_tokens = usage or (
        max(1, len(prompt) // 4), max(1, len(response_content) // 4)
    )
    track(getattr(backend, "model", "unknown"), input_tokens, output_tokens, LLM_OPERATION)


def _extract_usage(response: Any) -> Optional[tuple[int, int]]:
    usage = (
        response.get("usage")
        if isinstance(response, Mapping)
        else getattr(response, "usage", None)
    )
    if usage is None:
        return None
    if isinstance(usage, Mapping):
        values = usage.get("prompt_tokens"), usage.get("completion_tokens")
    else:
        values = getattr(usage, "prompt_tokens", 0), getattr(usage, "completion_tokens", 0)
    result = int(values[0] or 0), int(values[1] or 0)
    return result if any(result) else None


def _optional_text(value: Any) -> Optional[str]:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _normalize_intent(value: Any) -> str:
    return value.strip().lower() if isinstance(value, str) and value.strip() else "unknown"


def _first_evidence_value(evidence: Iterable[Mapping[str, Any]], key: str) -> str:
    for item in evidence:
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _aggregate_candidates(items: Sequence[WorkContent]) -> List[WorkContent]:
    """Merge repeated semantic work blocks while retaining bounded evidence."""
    grouped: Dict[tuple[str, str], WorkContent] = {}
    for item in items:
        project = (
            item.project
            or _first_evidence_value(item.evidence, "vision_project_hint")
            or None
        )
        if project and " / " in str(project):
            project = str(project).split(" / ", 1)[0].strip()
        title = _semantic_title(item, project=project)
        key_title = " ".join(title.casefold().split())
        key_project = _project_identity_key(project)
        key = (key_project, key_title or item.task_id.casefold())
        existing = grouped.get(key)
        if existing is None:
            row = asdict(item)
            row["title"] = title or item.title
            row["project"] = project
            grouped[key] = WorkContent.from_dict(row)
            continue

        row = asdict(existing)
        row["started_at"] = min(existing.started_at, item.started_at)
        row["ended_at"] = max(existing.ended_at, item.ended_at)
        row["duration_sec"] = existing.duration_sec + item.duration_sec
        row["confidence"] = max(existing.confidence, item.confidence)
        row["source_version"] = max(existing.source_version, item.source_version)
        if existing.intent == "unknown" and item.intent != "unknown":
            row["intent"] = item.intent
        if item.outcome in {"completed", "blocked"}:
            row["outcome"] = item.outcome
        if not existing.next_step and item.next_step:
            row["next_step"] = item.next_step
        evidence = list(existing.evidence)
        for evidence_item in item.evidence:
            if evidence_item not in evidence:
                evidence.append(dict(evidence_item))
            if len(evidence) >= 10:
                break
        row["evidence"] = evidence[:10]
        grouped[key] = WorkContent.from_dict(row)
    return sorted(grouped.values(), key=lambda item: item.started_at)


def _semantic_title(item: WorkContent, *, project: Any = None) -> str:
    visual_title = _first_evidence_value(item.evidence, "vision_task_label")
    if visual_title and not _is_generic_title(visual_title):
        return _strip_project_prefix(visual_title, project or item.project)
    return item.title.strip()


def _matching_visual_summary(item: WorkContent) -> str:
    title_key = " ".join(item.title.casefold().split())
    project_key = " ".join(str(item.project or "").casefold().split())
    ranked = []
    for index, evidence in enumerate(item.evidence):
        visual_title = " ".join(
            str(evidence.get("vision_task_label") or "").casefold().split()
        )
        visual_project = " ".join(
            str(evidence.get("vision_project_hint") or "").casefold().split()
        )
        summary = str(
            evidence.get("vision_summary")
            or evidence.get("vision_activity")
            or ""
        ).strip()
        if not summary:
            continue
        try:
            confidence = float(evidence.get("vision_confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        title_match = bool(visual_title and visual_title == title_key)
        project_match = bool(project_key and visual_project == project_key)
        ranked.append((title_match, project_match, confidence, -index, summary))
    if not ranked:
        return ""
    return max(ranked)[-1]


def is_generic_work_title(value: Any) -> bool:
    return _is_generic_title(str(value or ""))


def is_generic_next_step(value: Any) -> bool:
    text = str(value or "").strip().casefold()
    return not text or text.startswith(_GENERIC_NEXT_STEP_PREFIXES)


def _is_generic_title(value: str) -> bool:
    return " ".join(value.casefold().split()) in _GENERIC_TITLES


def _project_identity_key(value: Any) -> str:
    text = " ".join(str(value or "").casefold().split())
    if " / " in text:
        text = text.split(" / ", 1)[0]
    if "@" in text:
        text = text.split("@", 1)[0]
    return text


def _strip_project_prefix(title: str, project: Any) -> str:
    project_key = _project_identity_key(project)
    normalized_title = " ".join(title.split())
    folded = normalized_title.casefold()
    prefix = project_key + " "
    if project_key and folded.startswith(prefix):
        return normalized_title[len(prefix) :].strip()
    return normalized_title


__all__ = [
    "build_work_content_prompt",
    "finalize_work_content_items",
    "is_generic_next_step",
    "is_generic_work_title",
]
