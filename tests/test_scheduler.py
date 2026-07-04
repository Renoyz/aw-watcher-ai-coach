"""Tests for scheduler-side persistence helpers."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from aw_coach.scheduler import CoachScheduler
from aw_coach.screenshot import ScreenshotAnalysisResult


def test_persist_screenshot_event_writes_expected_metadata():
    scheduler = CoachScheduler.__new__(CoachScheduler)
    scheduler._storage = Mock()

    now = datetime(2026, 7, 5, 10, 0, tzinfo=timezone.utc)
    latest = SimpleNamespace(primary_app="Code", primary_title="main.py")
    rule = SimpleNamespace(activity_type="coding", confidence=0.82)
    result = ScreenshotAnalysisResult(
        captured_at=datetime(2026, 7, 5, 9, 58, tzinfo=timezone.utc),
        app="Chrome",
        title="GitHub",
        diff_ratio=0.42,
        content_type="scrolling",
        brightness=0.55,
        ocr_text="auth token",
        trigger_reason="unknown_idle",
    )

    scheduler._persist_screenshot_event(now, latest, rule, result)

    scheduler._storage.save_screenshot_event.assert_called_once_with(
        timestamp=result.captured_at.isoformat(),
        app="Chrome",
        title="GitHub",
        activity_type="coding",
        confidence=0.82,
        trigger_reason="unknown_idle",
        diff_ratio=0.42,
        content_type="scrolling",
        brightness=0.55,
        ocr_text="auth token",
        state_snapshot_id=None,
    )


def test_persist_screenshot_event_handles_storage_errors():
    scheduler = CoachScheduler.__new__(CoachScheduler)
    scheduler._storage = Mock()
    scheduler._storage.save_screenshot_event.side_effect = RuntimeError("db down")

    now = datetime(2026, 7, 5, 10, 0, tzinfo=timezone.utc)
    latest = SimpleNamespace(primary_app="Code", primary_title="main.py")
    rule = SimpleNamespace(activity_type="coding", confidence=0.82)
    result = ScreenshotAnalysisResult(
        captured_at=datetime(2026, 7, 5, 9, 58, tzinfo=timezone.utc),
        app="Chrome",
        title="GitHub",
        diff_ratio=0.42,
        content_type="scrolling",
        brightness=0.55,
        ocr_text="auth token",
        trigger_reason="unknown_idle",
    )

    scheduler._persist_screenshot_event(now, latest, rule, result)
