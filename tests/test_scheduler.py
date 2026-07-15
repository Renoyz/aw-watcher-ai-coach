"""Tests for scheduler-side persistence helpers."""

from __future__ import annotations

from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

from aw_coach.config import Config, ScreenshotConfig
from aw_coach.scheduler import CoachScheduler
from aw_coach.screenshot import ScreenshotAnalysisResult, VisionActivityResult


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
        vision=VisionActivityResult(
            activity="coding",
            category="开发",
            summary="用户正在查看 GitHub 代码",
            task_label="GitHub 代码审查",
            project_hint="aw-coach",
            visible_text=["main.py"],
            ui_entities=["GitHub"],
            confidence=0.84,
            concerns=[],
        ),
        vision_status="ok",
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
        vision_json={
            "activity": "coding",
            "category": "开发",
            "summary": "用户正在查看 GitHub 代码",
            "task_label": "GitHub 代码审查",
            "project_hint": "aw-coach",
            "visible_text": ["main.py"],
            "ui_entities": ["GitHub"],
            "confidence": 0.84,
            "concerns": [],
        },
        vision_status="ok",
        vision_error_code="",
        vision_http_status=None,
        vision_latency_ms=None,
        vision_request_id="",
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


def test_task_session_evidence_includes_high_confidence_vision_summary():
    candidate = SimpleNamespace(
        task_id="aw-coach:main",
        evidence=[],
    )
    task = SimpleNamespace(task_id="aw-coach:main", confidence=0.8)
    rule = SimpleNamespace(activity_type="programming", confidence=0.82)
    screenshot = ScreenshotAnalysisResult(
        captured_at=datetime(2026, 7, 5, 9, 58, tzinfo=timezone.utc),
        app="Code",
        title="main.py",
        diff_ratio=0.42,
        content_type="scrolling",
        brightness=0.55,
        ocr_text=None,
        trigger_reason="periodic_10min",
        vision=VisionActivityResult(
            activity="coding",
            category="开发",
            summary="用户正在实现视觉活动时间线",
            confidence=0.84,
        ),
        vision_status="ok",
    )

    evidence = CoachScheduler._task_session_evidence(
        candidate,
        task,
        rule,
        screenshot,
        min_vision_confidence=0.55,
    )

    assert any(
        item.source == "vision" and item.value == "用户正在实现视觉活动时间线"
        for item in evidence
    )


def _screenshot_scheduler_for_submission():
    scheduler = CoachScheduler.__new__(CoachScheduler)
    scheduler.config = Config(screenshot=ScreenshotConfig(enabled=True))
    scheduler._storage = Mock()
    scheduler._storage.get_latest_screenshot_event.return_value = None
    scheduler._screenshot_trigger = None
    scheduler._screenshot_future = None
    scheduler._last_screenshot_image = None
    scheduler._screenshot_executor = Mock()
    return scheduler


def test_screenshot_submission_is_bounded_and_non_blocking():
    scheduler = _screenshot_scheduler_for_submission()
    scheduler._storage.count_screenshot_events_since.side_effect = [0, 0]
    pending = Mock()
    scheduler._screenshot_executor.submit.return_value = pending
    state = SimpleNamespace(current_app="Code", current_title="main.py")
    latest = SimpleNamespace(primary_app="Code", primary_title="main.py")
    rule = SimpleNamespace(skip_screenshot=False)

    scheduler._maybe_schedule_screenshot(
        state,
        latest,
        rule,
        datetime(2026, 7, 5, 10, 0, tzinfo=timezone.utc),
    )

    scheduler._screenshot_executor.submit.assert_called_once()
    assert scheduler._screenshot_future is pending


def test_persisted_rate_limit_survives_scheduler_restart():
    scheduler = _screenshot_scheduler_for_submission()
    scheduler._storage.count_screenshot_events_since.side_effect = [6, 12]
    state = SimpleNamespace(current_app="Code", current_title="main.py")
    latest = SimpleNamespace(primary_app="Code", primary_title="main.py")
    rule = SimpleNamespace(skip_screenshot=False)

    scheduler._maybe_schedule_screenshot(
        state,
        latest,
        rule,
        datetime(2026, 7, 5, 10, 0, tzinfo=timezone.utc),
    )

    scheduler._screenshot_executor.submit.assert_not_called()


def test_persisted_interval_survives_scheduler_restart():
    scheduler = _screenshot_scheduler_for_submission()
    scheduler.config.vision.interval_minutes = 5
    scheduler._storage.count_screenshot_events_since.side_effect = [1, 1]
    scheduler._storage.get_latest_screenshot_event.return_value = {
        "timestamp": "2026-07-05T09:58:00+00:00"
    }
    state = SimpleNamespace(current_app="Code", current_title="main.py")
    latest = SimpleNamespace(primary_app="Code", primary_title="main.py")
    rule = SimpleNamespace(skip_screenshot=False)

    scheduler._maybe_schedule_screenshot(
        state,
        latest,
        rule,
        datetime(2026, 7, 5, 10, 2, tzinfo=timezone.utc),
    )

    scheduler._screenshot_executor.submit.assert_not_called()


def test_persisted_interval_allows_capture_at_next_deadline():
    scheduler = _screenshot_scheduler_for_submission()
    scheduler.config.vision.interval_minutes = 5
    scheduler._storage.count_screenshot_events_since.side_effect = [1, 1]
    scheduler._storage.get_latest_screenshot_event.return_value = {
        "timestamp": "2026-07-05T09:58:00+00:00"
    }
    scheduler._screenshot_executor.submit.return_value = Mock()
    state = SimpleNamespace(current_app="Code", current_title="main.py")
    latest = SimpleNamespace(primary_app="Code", primary_title="main.py")
    rule = SimpleNamespace(skip_screenshot=False)

    scheduler._maybe_schedule_screenshot(
        state,
        latest,
        rule,
        datetime(2026, 7, 5, 10, 3, tzinfo=timezone.utc),
    )

    scheduler._screenshot_executor.submit.assert_called_once()


def test_daily_report_visual_events_load_all_rows_for_target_day():
    scheduler = CoachScheduler.__new__(CoachScheduler)
    scheduler.config = Config(screenshot=ScreenshotConfig(enabled=True))
    scheduler._storage = Mock()
    events = [{"id": 1, "vision_status": "ok", "vision": {"summary": "done"}}]
    scheduler._storage.get_screenshot_events.return_value = events

    result = scheduler._load_visual_events_for_report(date(2026, 7, 5))

    assert result == events
    scheduler._storage.get_screenshot_events.assert_called_once_with(
        "2026-07-05",
        limit=1000,
    )


def test_daily_report_visual_events_distinguish_disabled_and_empty():
    scheduler = CoachScheduler.__new__(CoachScheduler)
    scheduler._storage = Mock()
    scheduler._storage.get_screenshot_events.return_value = []

    scheduler.config = Config()
    assert scheduler._load_visual_events_for_report(date(2026, 7, 5)) is None

    scheduler.config = Config(screenshot=ScreenshotConfig(enabled=True))
    assert scheduler._load_visual_events_for_report(date(2026, 7, 5)) == []
