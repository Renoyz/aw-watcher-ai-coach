"""Bounded daily analysis. Slices outside the managed block are immutable."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from typing import Any, Dict, Iterator, Optional, Sequence, Tuple

from aw_coach.analyzer import AnalysisResult
from aw_coach.reports.quality import visual_result
from aw_coach.task_models import TaskSession

START_MARKER = "<!-- aw-daily-work-analysis:start -->"
END_MARKER = "<!-- aw-daily-work-analysis:end -->"
SECTION_HEADING = "## 每日工作内容分析"
INSERT_BEFORE = ("## 明日启动卡", "## 核心指标", "## 审计详情")
STALE = "> 证据已更新，原分析已过期。请重新分析，旧内容可在修订历史中查看。"


def daily_fingerprint(
    day: date,
    analysis: AnalysisResult,
    projects: Optional[Dict[str, float]],
    sessions: Sequence[Any],
    visual: Optional[Sequence[Dict[str, Any]]],
) -> str:
    """Share a report basis across the CLI, scheduler, repair and daily skill.

    Include exact metrics and original evidence, never generated summaries
    or timestamps of the generation job. The scheduler keeps its separate
    raw-slice fingerprint for detecting late background completions.
    """
    rows = []
    for row in sessions:
        task = row if isinstance(row, TaskSession) else TaskSession.from_dict(row)
        rows.append(
            [
                task.session_uid,
                task.label,
                task.project,
                task.outcome,
                task.confidence,
                task.accumulated_sec,
                task.ended_at,
                task.last_observed_at,
            ]
        )
    observations = [
        [
            v.get("id"),
            v.get("timestamp"),
            v.get("vision_status"),
            {
                k: visual_result(v).get(k)
                for k in (
                    "summary",
                    "activity",
                    "task_label",
                    "project_hint",
                    "category",
                    "confidence",
                    "screen_state",
                )
            },
        ]
        for v in visual or ()
    ]
    payload = [
        day,
        analysis.effective_hours,
        analysis.total_hours,
        analysis.activity_breakdown,
        analysis.deep_work_hours,
        analysis.focus_score,
        analysis.focus_switch_source,
        analysis.focus_confidence,
        analysis.task_switch_count,
        analysis.switch_count,
        analysis.task_coverage,
        analysis.analysis_version,
        projects or {"未归属项目": analysis.effective_hours},
        sorted(rows, key=lambda row: str(row[0])),
        sorted(observations, key=lambda row: (str(row[1]), str(row[0]))),
    ]
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _lines(text: str) -> Iterator[Tuple[int, str]]:
    fence = ""
    pos = 0
    for raw in text.splitlines(keepends=True):
        line = raw.rstrip("\r\n")
        if fence:
            if re.fullmatch(r" {0,3}" + fence[0] + "{" + str(len(fence)) + ",}[ \\t]*", line):
                fence = ""
        else:
            match = re.match(r" {0,3}(`{3,}|~{3,})", line)
            if match:
                fence = match[1]
            else:
                yield pos, line
        pos += len(raw)
    if fence:
        raise ValueError("Unclosed Markdown fence")


def _bounds(text: str) -> Tuple[int, int]:
    start, end = [], []
    insertion = len(text)
    for pos, line in _lines(text):
        if line == START_MARKER:
            start.append(pos)
        if line == END_MARKER:
            end.append(pos)
        if line.rstrip() in INSERT_BEFORE:
            insertion = min(insertion, pos)
    if not start and not end and START_MARKER not in text and END_MARKER not in text:
        return insertion, insertion
    if (
        len(start) != 1
        or len(end) != 1
        or text.count(START_MARKER) != 1
        or text.count(END_MARKER) != 1
        or start[0] >= end[0]
    ):
        raise ValueError("Invalid or duplicate managed markers")
    return start[0], end[0] + len(END_MARKER)


def extract_block(text: str) -> Optional[str]:
    if START_MARKER not in text and END_MARKER not in text:
        return None
    i, j = _bounds(text)
    return text[i:j]


def render_block(body: str) -> str:
    body = body.strip()
    if body and body.splitlines()[0] == SECTION_HEADING:
        body = body[len(SECTION_HEADING) :].strip()
    if not body or START_MARKER in body or END_MARKER in body:
        raise ValueError("Empty analysis or embedded managed marker")
    if any(re.match(r"^ {0,3}#{1,2}(?:\\s|$)", line) for _, line in _lines(body)):
        raise ValueError("Only subheadings are allowed inside the analysis")
    return f"{START_MARKER}\n{SECTION_HEADING}\n\n{body}\n{END_MARKER}"


def insert_block(text: str, block: str) -> str:
    i, j = _bounds(text)
    if i != j:
        return text[:i] + block + text[j:]
    before, after = text[:i], text[j:]
    separator = (
        "" if not before or before.endswith("\n\n") else ("\n" if before.endswith("\n") else "\n\n")
    )
    return before + separator + block + ("\n\n" if after else "\n") + after


def upsert_analysis(text: str, body: str) -> str:
    return insert_block(text, render_block(body))
