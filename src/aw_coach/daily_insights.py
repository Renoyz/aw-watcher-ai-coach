"""Daily background insights for end-of-day reports."""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any, Dict, Iterable, List, Optional, Tuple

SOURCE_VERSION = 4
CHAT_ACTIVITY_TYPES = {"meeting", "social", "chatting"}
RESEARCH_INTENTS = {"research", "ai_assisted", "browse"}
BUILD_INTENTS = {"implement", "test", "debug", "commit", "programming", "terminal"}
EXTERNAL_STATE_TERMS = {
    "action",
    "actions",
    "auth",
    "authorization",
    "billing",
    "ci",
    "github",
    "invoice",
    "payment",
    "paypal",
    "permission",
    "runner",
}
CODE_DIAGNOSIS_TERMS = {
    "build",
    "code",
    "commit",
    "lint",
    "merge",
    "pr",
    "pull request",
    "pytest",
    "ruff",
    "test",
}
SCREENSHOT_EVIDENCE_LIMIT = 5
SCREENSHOT_SNIPPET_LIMIT = 120
SCREENSHOT_EVIDENCE_KEYS = {
    "timestamp",
    "time",
    "app",
    "title",
    "activity_type",
    "trigger_reason",
    "content_type",
    "diff_ratio",
    "confidence",
    "ocr_text",
}


@dataclass
class DailyInsight:
    date: str
    kind: str
    title: str
    body: str
    evidence: List[Dict[str, Any]] = field(default_factory=list)
    suggestion: str = ""
    severity: float = 0.0
    confidence: float = 0.0
    source_version: int = SOURCE_VERSION
    source_fingerprint: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_row(cls, row: Dict[str, Any]) -> "DailyInsight":
        return cls(
            date=str(row.get("date") or ""),
            kind=str(row.get("kind") or "unknown"),
            title=str(row.get("title") or ""),
            body=str(row.get("body") or ""),
            evidence=_safe_json_list(row.get("evidence_json") or row.get("evidence")),
            suggestion=str(row.get("suggestion") or ""),
            severity=float(row.get("severity") or 0.0),
            confidence=float(row.get("confidence") or 0.0),
            source_version=int(row.get("source_version") or SOURCE_VERSION),
            source_fingerprint=str(row.get("source_fingerprint") or ""),
        )


def _load_screenshot_events(storage, day: str) -> List[Dict[str, Any]]:
    try:
        getter = getattr(storage, "get_screenshot_events", None)
        if not callable(getter):
            return []
        rows = getter(day)
    except Exception:
        return []
    return _coerce_screenshot_events(rows)


def _coerce_screenshot_events(rows: Any) -> List[Dict[str, Any]]:
    if not isinstance(rows, (list, tuple)):
        return []

    events = []
    for row in rows:
        if isinstance(row, dict):
            source = row
        elif hasattr(row, "keys"):
            source = dict(row)
        else:
            continue
        events.append(_normalize_screenshot_event(source))
    return [event for event in events if event]


def _normalize_screenshot_event(event: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(event, dict):
        return {}
    value = {
        "timestamp": event.get("timestamp") or event.get("time"),
        "app": event.get("app"),
        "title": event.get("title"),
        "activity_type": event.get("activity_type"),
        "trigger_reason": event.get("trigger_reason"),
        "content_type": event.get("content_type"),
        "diff_ratio": _round_value(event.get("diff_ratio"), 3),
        "confidence": _round_value(event.get("confidence"), 2),
    }
    snippet = _trim_ocr_snippet(event.get("ocr_text"))
    if snippet:
        value["ocr_text"] = snippet
    normalized = _normalize_screenshot_evidence_time(value)
    return {key: normalized[key] for key in SCREENSHOT_EVIDENCE_KEYS if key in normalized}


def _normalize_screenshot_evidence_time(event: Dict[str, Any]) -> Dict[str, Any]:
    timestamp = event.get("timestamp")
    if not timestamp:
        return event

    if isinstance(timestamp, datetime):
        event["time"] = timestamp.strftime("%H:%M")
    else:
        value = str(timestamp)
        if len(value) >= 16 and "T" in value:
            event["time"] = value.replace("T", " ")[11:16]
        elif len(value) >= 5:
            event["time"] = value[:16]
        else:
            event["time"] = value
    return event


def _round_value(value: Any, digits: int) -> Optional[float]:
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def _trim_ocr_snippet(ocr_text: Any) -> Optional[str]:
    if not ocr_text:
        return None
    text = str(ocr_text).strip()
    if not text:
        return None
    return text[:SCREENSHOT_SNIPPET_LIMIT]


def _visual_signal_insight(day: str, events: List[Dict[str, Any]]) -> Optional[DailyInsight]:
    if not events:
        return None

    evidence = events[:SCREENSHOT_EVIDENCE_LIMIT]
    if not evidence:
        return None

    total = len(events)
    top_content = Counter(event.get("content_type") for event in evidence).most_common(1)
    summary = top_content[0][0] if top_content else None
    body = f"Visual context captured for {total} event(s)"
    if summary:
        body += f" (dominant content: {summary})"

    severity = min(1.0, min(total, 5) / 5)
    confidence_values = [
        float(value)
        for event in evidence
        if isinstance((value := event.get("confidence")), (int, float))
    ]
    confidence = max(
        0.4,
        sum(confidence_values) / max(1, len(evidence)),
    )
    return DailyInsight(
        date=day,
        kind="screenshot_context",
        title="Visual context signals detected",
        body=body,
        evidence=evidence,
        suggestion="Use app/title + OCR snippets to review any blocked work context quickly.",
        severity=severity,
        confidence=min(1.0, confidence),
    )


def generate_daily_insights(
    day: date | str,
    storage,
    analysis: Optional[object] = None,
    *, replay=None,
) -> List[DailyInsight]:
    """Generate evidence-backed daily insights from persisted local data."""
    day_str = day.isoformat() if isinstance(day, date) else str(day)
    sessions = _load_sessions(storage, day_str) if replay is None else [s.to_dict() for s in replay]
    screenshot_events = _load_screenshot_events(storage, day_str)

    if not sessions and not screenshot_events:
        return []

    raw_task_insights: List[Optional[DailyInsight]] = [
        _misleading_deep_work_gap(day_str, sessions, analysis),
        _external_state_blind_spot(day_str, sessions),
        _fragmented_main_task(day_str, sessions),
        _recovery_cost(day_str, sessions),
        _pseudo_progress(day_str, sessions, analysis),
        _productive_closure(day_str, sessions),
        _ignored_prompt(day_str, storage),
    ]
    task_insights: List[DailyInsight] = [
        item for item in raw_task_insights if item is not None
    ]

    ranked: List[DailyInsight] = []
    ranked.extend(task_insights)

    if not sessions:
        ranked = []

    screenshot_insight = _visual_signal_insight(day_str, screenshot_events)
    if screenshot_insight:
        if sessions:
            if len(ranked) < 4:
                ranked.append(screenshot_insight)
        else:
            ranked.append(screenshot_insight)

    ranked = sorted(
        ranked,
        key=lambda item: (item.severity, item.confidence),
        reverse=True,
    )

    if not ranked:
        return []

    selected: List[DailyInsight] = []
    selected_kinds: set[str] = set()
    for item in ranked:
        if item.kind in selected_kinds:
            continue
        selected.append(item)
        selected_kinds.add(item.kind)
        if len(selected) >= 4:
            break
    return selected


def render_daily_insights(insights: Iterable[DailyInsight | Dict[str, Any]]) -> str:
    items: List[DailyInsight] = []
    for raw_item in insights:
        item = _coerce_insight(raw_item)
        if item is not None:
            items.append(item)
    if not items:
        return ""

    lines = ["## 今日盲区与下一步", ""]
    for item in items[:3]:
        lines.append(f"- **观察：{item.title}**")
        lines.append(f"  {item.body}")
        if item.evidence:
            evidence_text = _format_evidence(item.evidence[:2])
            if evidence_text:
                lines.append(f"  证据：{evidence_text}")
        if item.suggestion:
            lines.append(f"  下一步：{item.suggestion}")
    return "\n".join(lines)


def insights_to_jsonable(
    insights: Iterable[DailyInsight | Dict[str, Any]],
) -> List[Dict[str, Any]]:
    return [
        item.to_dict() if isinstance(item, DailyInsight) else dict(item)
        for item in insights
    ]


def _load_sessions(storage, day: str) -> List[Dict[str, Any]]:
    try:
        rows = storage.get_task_timeline(day)
    except Exception:
        return []
    sessions = [row for row in rows if float(row.get("accumulated_sec") or 0.0) > 0]
    return sorted(sessions, key=lambda row: str(row.get("started_at") or ""))


def _task_profile(sessions: List[Dict[str, Any]]) -> Dict[str, Any]:
    totals: Dict[str, float] = defaultdict(float)
    session_count = 0
    total_sec = 0.0
    longest_sec = 0.0
    for row in sessions:
        task_id = str(row.get("task_id") or "")
        label = str(row.get("label") or task_id or "unknown")
        key = task_id if task_id and not task_id.startswith("unknown:") else label
        sec = float(row.get("accumulated_sec") or 0.0)
        if sec <= 0:
            continue
        totals[key] += sec
        total_sec += sec
        session_count += 1
        longest_sec = max(longest_sec, sec)

    ranked = sorted(totals.values(), reverse=True)
    top1 = ranked[0] if ranked else 0.0
    top3 = sum(ranked[:3])
    top5 = sum(ranked[:5])
    return {
        "total_sec": total_sec,
        "session_count": session_count,
        "task_count": len(totals),
        "top1_share": top1 / total_sec if total_sec else 0.0,
        "top3_share": top3 / total_sec if total_sec else 0.0,
        "top5_share": top5 / total_sec if total_sec else 0.0,
        "longest_minutes": longest_sec / 60 if longest_sec else 0.0,
        "sessions_per_hour": session_count / (total_sec / 3600) if total_sec else 0.0,
    }


def _misleading_deep_work_gap(
    day: str,
    sessions: List[Dict[str, Any]],
    analysis: Optional[object],
) -> Optional[DailyInsight]:
    if analysis is None:
        return None
    effective_hours = float(getattr(analysis, "effective_hours", 0.0) or 0.0)
    deep_hours = float(getattr(analysis, "deep_work_hours", 0.0) or 0.0)
    if effective_hours < 3.0 or deep_hours >= 0.5:
        return None

    profile = _task_profile(sessions)
    if profile["total_sec"] < 2 * 3600:
        return None
    if profile["top5_share"] < 0.7 and profile["sessions_per_hour"] < 6:
        return None

    evidence = [{
        "effective_hours": round(effective_hours, 1),
        "deep_hours": round(deep_hours, 1),
        "top5_share": round(profile["top5_share"], 2),
        "sessions_per_hour": round(profile["sessions_per_hour"], 1),
    }]
    return DailyInsight(
        date=day,
        kind="misleading_deep_work_gap",
        title="不要把今天误判成没有推进",
        body=(
            f"今天有效工作约 {effective_hours:.1f}h，但无打断深潜很低。"
            "结合任务集中度看，更像是主线工作被工具和上下文切换切碎，"
            "不是没有投入。"
        ),
        evidence=evidence,
        suggestion="复盘时优先看主任务是否形成闭环和卡点是否被定位，不要把无打断时长当核心目标。",
        severity=min(1.0, profile["sessions_per_hour"] / 10),
        confidence=0.78,
    )


def _external_state_blind_spot(
    day: str,
    sessions: List[Dict[str, Any]],
) -> Optional[DailyInsight]:
    external_sec = 0.0
    diagnosis_sec = 0.0
    examples: List[Dict[str, Any]] = []
    for row in sessions:
        label = str(row.get("label") or row.get("task_id") or "")
        intent = str(row.get("intent") or "")
        raw_source = row.get("source")
        source: Dict[str, Any] = raw_source if isinstance(raw_source, dict) else {}
        raw_evidence = row.get("evidence")
        evidence: List[Any] = raw_evidence if isinstance(raw_evidence, list) else []
        text_parts = [label, intent]
        text_parts.extend(str(value) for value in source.values() if value)
        text_parts.extend(
            str(item.get("value"))
            for item in evidence
            if isinstance(item, dict) and item.get("value")
        )
        text = " ".join(text_parts).lower()
        sec = float(row.get("accumulated_sec") or 0.0)
        if _contains_term(text, EXTERNAL_STATE_TERMS):
            external_sec += sec
            if len(examples) < 3:
                examples.append({"task": label, "minutes": round(sec / 60)})
        if _contains_term(text, CODE_DIAGNOSIS_TERMS):
            diagnosis_sec += sec

    if external_sec < 20 * 60 or diagnosis_sec < 20 * 60:
        return None
    return DailyInsight(
        date=day,
        kind="external_state_blind_spot",
        title="可能把外部状态当成代码问题排查",
        body=(
            f"今天 CI/GitHub/权限/账单一类外部状态累计约 {external_sec / 3600:.1f}h。"
            "这类问题如果没有 runner、日志或 step 输出，优先查账号状态和平台限制，"
            "继续改代码的收益通常很低。"
        ),
        evidence=examples,
        suggestion=(
            "下次 CI 或平台任务 15 分钟内没有进入代码级证据时，"
            "先查状态页、权限、账单和 runner 分配。"
        ),
        severity=min(1.0, external_sec / 3600),
        confidence=0.7,
    )


def _contains_term(text: str, terms: set[str]) -> bool:
    for term in terms:
        if " " in term:
            if term in text:
                return True
            continue
        if re.search(rf"\b{re.escape(term)}\b", text):
            return True
    return False


def _fragmented_main_task(day: str, sessions: List[Dict[str, Any]]) -> Optional[DailyInsight]:
    by_task: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for row in sessions:
        task_id = str(row.get("task_id") or "")
        if not task_id or task_id.startswith("unknown:"):
            continue
        by_task[task_id].append(row)
    if not by_task:
        return None

    task_id, parts = max(
        by_task.items(),
        key=lambda item: sum(float(row.get("accumulated_sec") or 0.0) for row in item[1]),
    )
    total_sec = sum(float(row.get("accumulated_sec") or 0.0) for row in parts)
    if len(parts) < 4 or total_sec < 45 * 60:
        return None
    label = str(parts[0].get("label") or task_id)
    longest = max(float(row.get("accumulated_sec") or 0.0) for row in parts)
    evidence = [
        {
            "task": label,
            "segments": len(parts),
            "total_minutes": round(total_sec / 60),
            "longest_minutes": round(longest / 60),
        }
    ]
    return DailyInsight(
        date=day,
        kind="fragmented_main_task",
        title="主线明确但恢复成本偏高",
        body=(
            f"`{label}` 今天累计约 {total_sec / 3600:.1f}h，"
            f"但分成了 {len(parts)} 段，最长连续段约 {longest / 60:.0f} 分钟。"
        ),
        evidence=evidence,
        suggestion="明天开始同一任务前，先看 3 分钟 task timeline 或最近提交，降低恢复成本。",
        severity=min(1.0, len(parts) / 8),
        confidence=0.82,
    )


def _recovery_cost(day: str, sessions: List[Dict[str, Any]]) -> Optional[DailyInsight]:
    gaps: List[Dict[str, Any]] = []
    previous_focus: Optional[Tuple[str, Optional[datetime]]] = None
    for row in sessions:
        intent = str(row.get("intent") or "").lower()
        label = str(row.get("label") or row.get("task_id") or "")
        started_at = _parse_datetime(row.get("started_at"))
        ended_at = _parse_datetime(row.get("ended_at"))
        if started_at is None:
            continue

        if previous_focus is not None and intent not in CHAT_ACTIVITY_TYPES:
            previous_label, prev_end = previous_focus
            if prev_end is not None:
                gap_min = _minutes_between(prev_end, started_at)
                if gap_min is not None and gap_min >= 15:
                    gaps.append({
                        "after": previous_label,
                        "next": label,
                        "gap_minutes": round(gap_min),
                    })
            previous_focus = None

        if intent in CHAT_ACTIVITY_TYPES:
            previous_focus = (label, ended_at)

    if not gaps:
        return None
    avg_gap = sum(item["gap_minutes"] for item in gaps) / len(gaps)
    return DailyInsight(
        date=day,
        kind="recovery_cost",
        title="沟通后的恢复间隔偏长",
        body=(
            f"今天有 {len(gaps)} 次会议/聊天后，超过 15 分钟才进入下一个非沟通任务，"
            f"平均间隔约 {avg_gap:.0f} 分钟。"
        ),
        evidence=gaps[:3],
        suggestion="可以把会议后第一步设成恢复上下文，而不是立即切到新的浏览或聊天窗口。",
        severity=min(1.0, avg_gap / 45),
        confidence=0.74,
    )


def _pseudo_progress(
    day: str,
    sessions: List[Dict[str, Any]],
    analysis: Optional[object],
) -> Optional[DailyInsight]:
    session_research_sec = 0.0
    session_build_sec = 0.0
    research_rows: List[Tuple[str, float, str]] = []
    for row in sessions:
        intent = str(row.get("intent") or "").lower()
        label = str(row.get("label") or row.get("task_id") or "")
        sec = float(row.get("accumulated_sec") or 0.0)
        if intent in RESEARCH_INTENTS:
            session_research_sec += sec
            research_rows.append((label, sec, intent))
        if intent in BUILD_INTENTS:
            session_build_sec += sec

    if analysis is not None:
        if str(getattr(analysis, "focus_confidence", "low") or "low") == "low":
            return None
        breakdown = getattr(analysis, "activity_breakdown", {}) or {}
        research_sec = float(
            breakdown.get("research", 0.0) + breakdown.get("ai_assisted", 0.0)
        ) * 3600
        build_sec = float(
            breakdown.get("programming", 0.0) + breakdown.get("terminal", 0.0)
        ) * 3600
    else:
        research_sec = session_research_sec
        build_sec = session_build_sec

    if research_sec < 45 * 60 or build_sec >= research_sec * 0.7:
        return None

    evidence: List[Dict[str, Any]] = []
    remaining = research_sec
    for label, seconds, intent in research_rows:
        if remaining <= 0:
            break
        evidenced = min(seconds, remaining)
        if evidenced <= 0:
            continue
        evidence.append(
            {
                "task": label,
                "minutes": round(evidenced / 60),
                "intent": intent,
            }
        )
        remaining -= evidenced
    return DailyInsight(
        date=day,
        kind="pseudo_progress",
        title="研究/AI 辅助时间明显高于构建时间",
        body=(
            f"今天 research/AI 相关时间约 {research_sec / 3600:.1f}h，"
            f"构建类时间约 {build_sec / 3600:.1f}h，可能有一段是在积累上下文而不是直接产出。"
        ),
        evidence=evidence[:3],
        suggestion="下次类似状态超过 25 分钟时，可以先写一个最小测试或验证命令固定问题边界。",
        severity=min(1.0, research_sec / max(build_sec + 1, 3600)),
        confidence=0.68,
    )


def _productive_closure(day: str, sessions: List[Dict[str, Any]]) -> Optional[DailyInsight]:
    candidates: List[Tuple[float, str, Dict[str, Any], List[Any]]] = []
    for row in sessions:
        label = str(row.get("label") or row.get("task_id") or "")
        raw_source = row.get("source")
        source: Dict[str, Any] = raw_source if isinstance(raw_source, dict) else {}
        raw_evidence = row.get("evidence")
        evidence: List[Any] = raw_evidence if isinstance(raw_evidence, list) else []
        raw_modes = row.get("modes")
        modes: List[Any] = raw_modes if isinstance(raw_modes, list) else []
        sec = float(row.get("accumulated_sec") or 0.0)
        if sec < 30 * 60:
            continue
        has_git = bool(source.get("git_branch")) or any(
            isinstance(item, dict) and item.get("source") == "git" for item in evidence
        )
        has_build_mode = any(str(mode).lower() in BUILD_INTENTS for mode in modes)
        if has_git or has_build_mode:
            candidates.append((sec, label, source, modes))

    if not candidates:
        return None
    sec, label, source, modes = max(candidates, key=lambda item: item[0])
    evidence = [{
        "task": label,
        "minutes": round(sec / 60),
        "git_branch": source.get("git_branch"),
        "modes": modes[:4],
    }]
    return DailyInsight(
        date=day,
        kind="productive_closure",
        title="今天有一段形成闭环的推进",
        body=(
            f"`{label}` 累计约 {sec / 3600:.1f}h，并带有 git 或构建类上下文，"
            "说明这段不是单纯停留。"
        ),
        evidence=evidence,
        suggestion="明天如果继续这个方向，可以先从这条任务时间轴和最近变更恢复上下文。",
        severity=0.45,
        confidence=0.72,
    )


def _ignored_prompt(day: str, storage) -> Optional[DailyInsight]:
    try:
        rows = storage.get_recent_delivery_logs(limit=30)
    except Exception:
        return None
    day_rows = [
        row for row in rows
        if str(row.get("timestamp") or "").startswith(day)
        and row.get("channel") in {"inbox", "notify"}
    ]
    if len(day_rows) < 3:
        return None
    counts = Counter(str(row.get("kind") or "unknown") for row in day_rows)
    kind, count = counts.most_common(1)[0]
    if count < 3:
        return None
    return DailyInsight(
        date=day,
        kind="ignored_prompt",
        title="同类提醒今天出现较多",
        body=(
            f"`{kind}` 类提示今天出现 {count} 次，"
            "可能更适合批量放在日报里看，而不是当天反复出现。"
        ),
        evidence=[{"kind": kind, "count": count}],
        suggestion="如果这类信息没有改变当天行动，可以把它保留为日终观察而不是即时提醒。",
        severity=min(1.0, count / 6),
        confidence=0.65,
    )


def _coerce_insight(item: DailyInsight | Dict[str, Any]) -> Optional[DailyInsight]:
    if isinstance(item, DailyInsight):
        return item
    if isinstance(item, dict):
        return DailyInsight.from_row(item)
    return None


def _format_evidence(evidence: List[Dict[str, Any]]) -> str:
    parts = []
    for item in evidence:
        if "app" in item and "title" in item:
            app = item.get("app") or "unknown_app"
            title = item.get("title") or "unknown_title"
            label = f"{app} / {title}"
            if item.get("time"):
                label += f" ({item['time']})"
            if item.get("content_type"):
                label += f" [{item['content_type']}]"
            if item.get("ocr_text"):
                label += f" OCR: {item['ocr_text']}"
            parts.append(label)
        elif "task" in item and "minutes" in item:
            parts.append(f"{item['task']} {item['minutes']} 分钟")
        elif "segments" in item:
            parts.append(
                f"{item.get('task', '任务')} {item['segments']} 段，"
                f"最长 {item.get('longest_minutes', '-')} 分钟"
            )
        elif "gap_minutes" in item:
            parts.append(f"{item.get('after', '沟通')} 后间隔 {item['gap_minutes']} 分钟")
        elif "kind" in item and "count" in item:
            parts.append(f"{item['kind']} {item['count']} 次")
        elif "effective_hours" in item:
            parts.append(
                f"有效 {item['effective_hours']}h，无打断 {item['deep_hours']}h，"
                f"top5 任务占比 {item['top5_share']:.0%}，"
                f"{item['sessions_per_hour']} 段/小时"
            )
    return "；".join(parts)


def _safe_json_list(value: Any) -> List[Dict[str, Any]]:
    if isinstance(value, list):
        return [item for item in value if isinstance(item, dict)]
    try:
        loaded = json.loads(value or "[]")
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(loaded, list):
        return []
    return [item for item in loaded if isinstance(item, dict)]


def _parse_datetime(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _minutes_between(start: datetime, end: datetime) -> Optional[float]:
    try:
        return (end - start).total_seconds() / 60
    except TypeError:
        try:
            return (
                end.replace(tzinfo=None) - start.replace(tzinfo=None)
            ).total_seconds() / 60
        except Exception:
            return None
