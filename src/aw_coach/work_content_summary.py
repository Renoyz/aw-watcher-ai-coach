"""Finalize work-content candidates with deterministic or bounded LLM summaries."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Union

from aw_coach.task_models import WorkContent

logger = logging.getLogger(__name__)

SNIPPET_MAX_LEN = 120
LLM_OPERATION = "work_content_summary"


def finalize_work_content_items(
    candidates: Sequence[Union[WorkContent, Mapping[str, Any]]],
    backend: Optional[Any] = None,
    *,
    rule_only: bool = False,
    cost_controller: Optional[Any] = None,
) -> List[WorkContent]:
    if not candidates:
        return []
    normalized = [_to_work_content(item) for item in candidates]
    fallback = [_make_deterministic_work_content(item) for item in normalized]
    if rule_only or backend is None or not _cost_allows(
        len(normalized), backend, cost_controller
    ):
        return fallback

    try:
        prompt = build_work_content_prompt(normalized)
        response = _invoke_backend(backend, prompt)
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
        return _apply_llm_updates(normalized, updates)
    except Exception as exc:
        logger.warning("Work content LLM enrichment failed, falling back to rules: %s", exc)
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
    topic = _deterministic_summary(item)
    intent = _normalize_intent(item.intent)
    row.update(
        summary=topic,
        intent=intent,
        outcome="progressed" if item.duration_sec >= 1800 else "in_progress",
        next_step=_deterministic_next_step(topic, intent),
    )
    return WorkContent.from_dict(row)


def _deterministic_summary(item: WorkContent) -> str:
    title = item.title.strip()
    project = (item.project or "").strip()
    if title and project:
        return f"{project}: {title}"
    if title:
        return title
    app = _first_evidence_value(item.evidence, "app")
    return f"Work in {app}" if app else "Unnamed work block"


def _deterministic_next_step(topic: str, intent: str) -> str:
    prefixes = {
        "implement": "Continue implementation for",
        "debug": "Continue investigation for",
        "research": "Validate findings related to",
        "document": "Refine and review documentation for",
    }
    return f"{prefixes.get(intent, 'Continue the work on')} {topic}."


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
                "diff_ratio", "confidence", "time",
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


def _invoke_backend(backend: Any, prompt: str) -> Any:
    if callable(backend) and not hasattr(backend, "chat_completion"):
        return backend(prompt)
    chat_completion = getattr(backend, "chat_completion", None)
    if not callable(chat_completion):
        raise TypeError("backend must be callable or provide chat_completion")
    return chat_completion(
        messages=[{"role": "user", "content": prompt}],
        response_format={"type": "json_object"},
        temperature=0.2,
        max_tokens=700,
    )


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


__all__ = ["build_work_content_prompt", "finalize_work_content_items"]
