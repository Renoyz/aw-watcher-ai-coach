from datetime import date, datetime, timedelta

import pytest

from aw_coach.collector import ActivitySlice
from aw_coach.config import Config, TasksConfig
from aw_coach.day_snapshot import (
    UNASSIGNED_PROJECT_LABEL,
    UNASSIGNED_TASK_LABEL,
    _project_breakdown,
    _task_breakdown,
    build_day_snapshot,
)
from aw_coach.task_models import TaskSession


class _Collector:
    def __init__(self, slices):
        self.slices = slices

    def fetch_range(self, _start, _end):
        return list(self.slices)


class _Storage:
    def __init__(self, visual=None):
        self.visual = visual or []

    def get_screenshot_events(self, _day, limit=1000):
        return list(self.visual)

    def get_inbox_items(self, **_kwargs):
        return []


def _slice():
    start = datetime(2026, 6, 23, 9, 0)
    return ActivitySlice(
        start=start,
        end=start + timedelta(hours=1),
        duration=3600,
        is_afk=False,
        primary_app="Code",
        primary_title="main.py",
    )


def test_task_breakdown_always_matches_effective_time():
    session = TaskSession(
        task_id="task:one",
        label="one",
        project=None,
        intent="programming",
        started_at=datetime(2026, 6, 23, 9, 0),
        ended_at=datetime(2026, 6, 23, 9, 30),
        accumulated_sec=1800,
    )

    breakdown = _task_breakdown([session], 1.0)

    assert breakdown["one"] == pytest.approx(0.5)
    assert breakdown[UNASSIGNED_TASK_LABEL] == pytest.approx(0.5)
    assert sum(breakdown.values()) == pytest.approx(1.0)


def test_project_breakdown_only_uses_confident_project_identity():
    start = datetime(2026, 6, 23, 9, 0)
    sessions = [
        TaskSession(
            task_id="x-system:main",
            label="x_system branch",
            project="x_system",
            intent="programming",
            started_at=start,
            ended_at=start + timedelta(minutes=30),
            accumulated_sec=1800,
            confidence=0.9,
        ),
        TaskSession(
            task_id="unknown:research",
            label="research",
            project=None,
            intent="research",
            started_at=start + timedelta(minutes=30),
            ended_at=start + timedelta(hours=1),
            accumulated_sec=1800,
            confidence=0.9,
        ),
    ]

    breakdown = _project_breakdown(sessions, 1.0)

    assert breakdown["x_system"] == pytest.approx(0.5)
    assert breakdown[UNASSIGNED_PROJECT_LABEL] == pytest.approx(0.5)
    assert "research" not in breakdown


def test_snapshot_fingerprint_changes_with_visual_source_data():
    config = Config(tasks=TasksConfig(enabled=False))
    first = build_day_snapshot(
        date(2026, 6, 23),
        config,
        collector=_Collector([_slice()]),
        storage=_Storage(),
    )
    second = build_day_snapshot(
        date(2026, 6, 23),
        config,
        collector=_Collector([_slice()]),
        storage=_Storage([{"id": 1, "timestamp": "2026-06-23T09:30:00"}]),
    )

    assert first.source_fingerprint != second.source_fingerprint
    assert first.analysis.analysis_version == 2
