"""Read-only activity comparisons using local, half-open calendar days."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from typing import Any, Dict, List

from aw_coach.analyzer import PatternAnalyzer
from aw_coach.collector import DataCollector, clip_range
from aw_coach.config import Config
from aw_coach.day_snapshot import UNASSIGNED_PROJECT_LABEL, DayAnalysisSnapshot, build_day_snapshot
from aw_coach.reports.evidence import LocalReader, _safe
from aw_coach.storage import Storage

Data = Dict[str, Any]


def _sample(snap: DayAnalysisSnapshot, config: Config, project: str) -> Data:
    row: Data = dict(date=snap.target.isoformat(), status="missing")
    if not snap.slices:
        return row
    analysis = snap.analysis
    quality = analysis.quality
    if project:
        # Preserve the gaps between visits to the project. Only replayed, trusted
        # project sessions count, even when an unrelated window has a similar title.
        spans = [
            (t.started_at, t.ended_at)
            for t in snap.task_sessions
            if t.project == project and t.ended_at
        ]
        if not spans:
            return dict(row, status="no_project_evidence")
        scoped = []
        pos = 0
        for item in snap.slices:
            while pos < len(spans) and spans[pos][1] <= item.start:
                pos += 1
            included = (
                pos < len(spans)
                and spans[pos][0] < item.end
                and (item.semantic_project or item.git_repo) == project
            )
            scoped.append(item if included else replace(item, is_afk=True))
        analysis = PatternAnalyzer(config.analysis).analyze(scoped, snap.rules)
    seconds = round(analysis.effective_hours * 3600, 6)
    return dict(
        row,
        status="ok",
        effective_seconds=seconds,
        deep_work_seconds=round(analysis.deep_work_hours * 3600, 6),
        switches=analysis.switch_count,
        task_switches=analysis.task_switch_count,
        switches_per_hour=analysis.switch_count * 3600 / seconds if seconds else None,
        window_seconds=quality["window_seconds"],
        unknown_seconds=quality["unknown_seconds"],
        task_coverage=quality["task_coverage"],
        project_coverage=quality["project_coverage"],
        afk_coverage=quality["afk_coverage"],
        gap_seconds=quality["gap_seconds"],
    )


def _period(days: List[Data]) -> Data:
    samples = [r for r in days if r["status"] == "ok"]
    seconds = sum(r["effective_seconds"] for r in samples)
    windows = sum(r["window_seconds"] for r in samples)
    switches = sum(r["switches"] for r in samples)

    def weighted(key: str) -> Any:
        return (
            sum((r[key] or 0) * r["effective_seconds"] for r in samples) / seconds
            if seconds
            else None
        )

    return dict(
        start=days[0]["date"],
        end=days[-1]["date"],
        sample_days=len(samples),
        missing_days=[r["date"] for r in days if r["status"] != "ok"],
        effective_seconds=seconds if samples else None,
        deep_work_seconds=sum(r["deep_work_seconds"] for r in samples) if samples else None,
        switches_per_hour=switches * 3600 / seconds if seconds else None,
        task_switches_per_hour=sum(r["task_switches"] for r in samples) * 3600 / seconds
        if seconds
        else None,
        task_coverage=weighted("task_coverage"),
        project_coverage=weighted("project_coverage"),
        afk_coverage=1 - sum(r["unknown_seconds"] for r in samples) / windows if windows else None,
        daily=days,
    )


def trends(config: Config, end: date, days: int, project: str = "") -> Data:
    if days not in (7, 30) or end > date.today() or end.toordinal() < 2 * days:
        raise ValueError("Choose a past or current date and a 7 or 30 day period")
    if project and (_safe(project) != project or project == UNASSIGNED_PROJECT_LABEL):
        raise ValueError("Invalid project")
    first = end - timedelta(days=2 * days - 1)
    now = datetime.now().astimezone()
    reader = LocalReader()
    projects: set[str] = set()
    rows: List[Data] = []
    with ExitStack() as stack:
        db = None
        if config.db_path.exists():
            db = stack.enter_context(Storage(config.db_path, readonly=True))
        collector = stack.enter_context(DataCollector(client=reader))
        while first <= end:
            after = min(first + timedelta(days=7), end + timedelta(days=1))
            stop = min(now, datetime.combine(after, time.min).astimezone())
            reader.errors.clear()
            try:
                raw = collector.fetch_range(datetime.combine(first, time.min), stop)
            except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                raw = None
            while first < after:
                key = first.isoformat()
                if raw is None:
                    rows.append(dict(date=key, status="unavailable"))
                else:
                    start = datetime.combine(first, time.min)
                    cutoff = min(stop, (start + timedelta(days=1)).astimezone())
                    snap = build_day_snapshot(
                        first,
                        config,
                        raw=clip_range(raw, start, cutoff),
                        end=cutoff,
                        confirmations=db.confirmations(key) if db else [],
                        observations=[],
                    )
                    projects.update(
                        k
                        for k in snap.project_breakdown
                        if k and k != UNASSIGNED_PROJECT_LABEL and _safe(k) == k
                    )
                    row = _sample(snap, config, project)
                    if reader.errors:
                        row["issues"] = sorted(set(reader.errors))
                    rows.append(row)
                first += timedelta(days=1)
    return dict(
        as_of=end.isoformat(),
        days=days,
        project=project,
        projects=sorted(projects),
        current=_period(rows[days:]),
        previous=_period(rows[:days]),
    )
