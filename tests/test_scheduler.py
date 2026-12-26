"""Tests for scheduler-side persistence helpers."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aw_coach.collector import ActivitySlice
from aw_coach.config import (
    CURRENT_SCREENSHOT_CONSENT_VERSION,
    Config,
    CostConfig,
    ModelPricing,
    ScreenshotConfig,
    VisionConfig,
)
from aw_coach.scheduler import CoachScheduler
from aw_coach.screenshot import ScreenshotAnalysisResult, VisionActivityResult
from aw_coach.storage import Storage


def test_component_error_diagnostic_keeps_bounded_error_detail():
    scheduler = CoachScheduler.__new__(CoachScheduler)
    scheduler._storage = Mock()
    scheduler._component_error_state = {}

    scheduler._record_component_error(
        "screenshot",
        RuntimeError("Database schema 19 is newer than supported schema 17"),
    )

    key, raw = scheduler._storage.set_scheduler_state.call_args.args
    payload = json.loads(raw)
    assert key == "diagnostic:last_error"
    assert payload["failed_component"] == "screenshot"
    assert payload["error_type"] == "RuntimeError"
    assert payload["error_detail"] == (
        "Database schema 19 is newer than supported schema 17"
    )


def test_component_success_clears_persisted_error_after_restart():
    scheduler = CoachScheduler.__new__(CoachScheduler)
    scheduler._storage = Mock()
    scheduler._component_error_state = {}
    scheduler._storage.get_scheduler_state.return_value = json.dumps(
        {
            "failed_component": "screenshot",
            "error_type": "RuntimeError",
            "consecutive_failures": 67,
        }
    )

    scheduler._record_component_success("screenshot")

    scheduler._storage.set_scheduler_state.assert_called_once_with(
        "diagnostic:last_error",
        "{}",
    )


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
            "screen_state": "unknown",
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
        vision_input_tokens=0,
        vision_output_tokens=0,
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


def _screenshot_scheduler_for_submission(
    consent_version: int = CURRENT_SCREENSHOT_CONSENT_VERSION,
):
    scheduler = CoachScheduler.__new__(CoachScheduler)
    scheduler.config = Config(
        screenshot=ScreenshotConfig(
            enabled=True,
            consent_version=consent_version,
        )
    )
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


def test_vision_access_blocks_unpriced_model_before_client_creation(tmp_path):
    scheduler = CoachScheduler.__new__(CoachScheduler)
    scheduler.config = Config(
        vision=VisionConfig(
            enabled=True,
            api_key="secret",
            model="unpriced-vision",
        )
    )
    scheduler._get_vision_client = Mock()

    with Storage(tmp_path / "coach.db") as storage:
        client, status, error = scheduler._vision_access(storage)

    assert client is None
    assert status == "budget_blocked"
    assert error == "pricing_missing"
    scheduler._get_vision_client.assert_not_called()


def test_vision_access_allows_explicit_unpriced_exception(tmp_path):
    scheduler = CoachScheduler.__new__(CoachScheduler)
    scheduler.config = Config(
        vision=VisionConfig(
            enabled=True,
            api_key="secret",
            model="unpriced-vision",
            allow_unpriced=True,
        )
    )
    expected_client = Mock()
    scheduler._get_vision_client = Mock(return_value=expected_client)

    with Storage(tmp_path / "coach.db") as storage:
        client, status, error = scheduler._vision_access(storage)

    assert client is expected_client
    assert status == "pending"
    assert error == ""


def test_vision_access_blocks_priced_call_over_budget(tmp_path):
    scheduler = CoachScheduler.__new__(CoachScheduler)
    scheduler.config = Config(
        cost=CostConfig(
            monthly_budget_usd=0.01,
            model_pricing={
                "priced-vision": ModelPricing(
                    input_per_million=10.0,
                    output_per_million=20.0,
                )
            },
        ),
        vision=VisionConfig(
            enabled=True,
            api_key="secret",
            model="priced-vision",
        ),
    )
    scheduler._get_vision_client = Mock()

    with Storage(tmp_path / "coach.db") as storage:
        client, status, error = scheduler._vision_access(storage)

    assert client is None
    assert status == "budget_blocked"
    assert error == "monthly_budget"
    scheduler._get_vision_client.assert_not_called()


def test_vision_access_skips_remote_client_while_circuit_is_open(tmp_path):
    scheduler = CoachScheduler.__new__(CoachScheduler)
    scheduler.config = Config(
        vision=VisionConfig(
            enabled=True,
            api_key="secret",
            model="unpriced-vision",
            allow_unpriced=True,
        )
    )
    scheduler._get_vision_client = Mock()

    with Storage(tmp_path / "coach.db") as storage:
        circuit = scheduler._vision_circuit(storage)
        for _ in range(3):
            circuit.record_failure(datetime.now(timezone.utc))
        client, status, error = scheduler._vision_access(storage)

    assert client is None
    assert status == "circuit_open"
    assert error == "circuit_open"
    scheduler._get_vision_client.assert_not_called()


def test_report_enrichment_is_submitted_without_running_remote_work_inline():
    scheduler = CoachScheduler.__new__(CoachScheduler)
    scheduler.config = Config()
    scheduler._report_future = None
    scheduler._pending_report_enrichment = None
    pending = Mock()
    pending.done.return_value = False
    scheduler._report_executor = Mock()
    scheduler._report_executor.submit.return_value = pending

    submitted = scheduler._submit_report_enrichment(
        date(2026, 7, 27),
        source_fingerprint="source-fp",
        status="provisional",
        analysis=Mock(),
        project_breakdown={"aw-coach": 2.0},
        inbox_items=[],
        daily_insights=[],
        visual_events=[],
    )

    assert submitted is True
    scheduler._report_executor.submit.assert_called_once()
    assert scheduler._report_future is pending
    assert scheduler._pending_report_enrichment["source_fingerprint"] == "source-fp"


def test_report_enrichment_timeout_keeps_deterministic_report(monkeypatch):
    scheduler = CoachScheduler.__new__(CoachScheduler)
    scheduler.config = SimpleNamespace(
        report=SimpleNamespace(llm_timeout_seconds=1)
    )
    future = Mock()
    future.done.return_value = False
    scheduler._report_future = future
    scheduler._pending_report_enrichment = {
        "report_date": date(2026, 7, 27),
        "source_fingerprint": "source-fp",
        "status": "provisional",
        "submitted_at": datetime.now() - timedelta(seconds=5),
    }
    scheduler._report_executor = Mock()
    replacement = Mock()
    monkeypatch.setattr(
        "aw_coach.scheduler.ThreadPoolExecutor",
        Mock(return_value=replacement),
    )

    scheduler._poll_report_enrichment()

    future.cancel.assert_called_once()
    assert scheduler._report_executor is not replacement
    scheduler._report_executor.shutdown.assert_not_called()
    assert scheduler._report_future is None
    assert scheduler._pending_report_enrichment is None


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
    scheduler.config.screenshot.interval_minutes = 5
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
    scheduler.config.screenshot.interval_minutes = 5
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


def test_screenshot_not_submitted_without_consent():
    scheduler = _screenshot_scheduler_for_submission(consent_version=0)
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


def test_screenshot_not_submitted_with_outdated_consent_version():
    scheduler = _screenshot_scheduler_for_submission()
    state = SimpleNamespace(current_app="Code", current_title="main.py")
    latest = SimpleNamespace(primary_app="Code", primary_title="main.py")
    rule = SimpleNamespace(skip_screenshot=False)

    # The accepted version no longer matches once the current version moves on.
    with patch("aw_coach.config.CURRENT_SCREENSHOT_CONSENT_VERSION", 2):
        scheduler._maybe_schedule_screenshot(
            state,
            latest,
            rule,
            datetime(2026, 7, 5, 10, 0, tzinfo=timezone.utc),
        )

    scheduler._screenshot_executor.submit.assert_not_called()


def test_consent_hot_reload_stops_and_resumes_screenshot_scheduling():
    scheduler = _screenshot_scheduler_for_submission()
    scheduler._storage.count_screenshot_events_since.side_effect = [0, 0, 0, 0]
    scheduler._screenshot_executor.submit.return_value = Mock()
    state = SimpleNamespace(current_app="Code", current_title="main.py")
    latest = SimpleNamespace(primary_app="Code", primary_title="main.py")
    rule = SimpleNamespace(skip_screenshot=False)
    now = datetime(2026, 7, 5, 10, 0, tzinfo=timezone.utc)
    granted = Config(
        screenshot=ScreenshotConfig(
            enabled=True,
            consent_version=CURRENT_SCREENSHOT_CONSENT_VERSION,
        )
    )
    revoked = Config(screenshot=ScreenshotConfig(enabled=True, consent_version=0))

    with patch.object(
        CoachScheduler, "_config_file_mtime", side_effect=[1, 2, 3]
    ), patch(
        "aw_coach.scheduler.load_config",
        side_effect=[granted, revoked, granted],
    ):
        scheduler._refresh_task_overrides()
        scheduler._maybe_schedule_screenshot(state, latest, rule, now)
        assert scheduler._screenshot_executor.submit.call_count == 1

        # privacy revoke: the next cycle stops submitting captures.
        scheduler._screenshot_future = None
        scheduler._refresh_task_overrides()
        scheduler._maybe_schedule_screenshot(state, latest, rule, now)
        assert scheduler._screenshot_executor.submit.call_count == 1

        # privacy accept: the following cycle resumes captures.
        scheduler._refresh_task_overrides()
        scheduler._maybe_schedule_screenshot(state, latest, rule, now)
        assert scheduler._screenshot_executor.submit.call_count == 2
    scheduler = CoachScheduler.__new__(CoachScheduler)
    scheduler.config = Config(
        screenshot=ScreenshotConfig(
            enabled=True,
            consent_version=CURRENT_SCREENSHOT_CONSENT_VERSION,
        )
    )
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

    scheduler.config = Config(
        screenshot=ScreenshotConfig(
            enabled=True,
            consent_version=CURRENT_SCREENSHOT_CONSENT_VERSION,
        )
    )
    assert scheduler._load_visual_events_for_report(date(2026, 7, 5)) == []


def _live_slice(start: datetime, duration: int = 60, *, afk: bool = False):
    return ActivitySlice(
        start=start,
        end=start + timedelta(seconds=duration),
        duration=duration,
        is_afk=afk,
        primary_app="Code",
        primary_title="main.py",
    )


def test_current_activity_rejects_stale_foreground_data():
    scheduler = CoachScheduler.__new__(CoachScheduler)
    scheduler.config = Config()
    now = datetime(2026, 7, 5, 10, 10)

    slices, status = scheduler._derive_current_activity(
        [_live_slice(datetime(2026, 7, 5, 10, 0))], now
    )

    assert slices == []
    assert status["active"] is False
    assert status["reason"] == "stale"


def test_current_activity_afk_breaks_live_chain():
    scheduler = CoachScheduler.__new__(CoachScheduler)
    scheduler.config = Config()
    active = _live_slice(datetime(2026, 7, 5, 10, 0))
    afk = _live_slice(datetime(2026, 7, 5, 10, 1), afk=True)

    slices, status = scheduler._derive_current_activity(
        [active, afk], datetime(2026, 7, 5, 10, 2)
    )

    assert slices == []
    assert status["reason"] == "afk"


def test_daily_finalizer_silently_regenerates_unchanged_snapshot_as_final():
    scheduler = CoachScheduler.__new__(CoachScheduler)
    scheduler.config = Config()
    scheduler._collector = Mock()
    scheduler._storage = Mock()
    scheduler._get_daily_report_generation = Mock(
        return_value={
            "status": "provisional",
            "source_fingerprint": "same",
            "delivered": True,
        }
    )
    scheduler._set_daily_report_generation = Mock()
    scheduler._generate_daily_report = Mock(return_value=True)
    snapshot = SimpleNamespace(slices=[object()], source_fingerprint="same")

    with patch("aw_coach.day_snapshot.build_day_snapshot", return_value=snapshot):
        assert scheduler._finalize_previous_daily_report(
            datetime(2026, 7, 6, 9, 0)
        )

    scheduler._generate_daily_report.assert_called_once_with(
        date(2026, 7, 5),
        deliver=False,
        final=True,
        snapshot=snapshot,
    )
    scheduler._set_daily_report_generation.assert_called_once_with(
        date(2026, 7, 5),
        status="finalizing",
        source_fingerprint="same",
        delivered=True,
    )


def test_daily_finalizer_delivers_when_provisional_is_missing():
    scheduler = CoachScheduler.__new__(CoachScheduler)
    scheduler.config = Config()
    scheduler._collector = Mock()
    scheduler._storage = Mock()
    scheduler._get_daily_report_generation = Mock(return_value={})
    scheduler._set_daily_report_generation = Mock()
    scheduler._generate_daily_report = Mock(return_value=True)
    snapshot = SimpleNamespace(slices=[object()], source_fingerprint="new")

    with patch("aw_coach.day_snapshot.build_day_snapshot", return_value=snapshot):
        assert scheduler._finalize_previous_daily_report(
            datetime(2026, 7, 6, 9, 0)
        )

    scheduler._generate_daily_report.assert_called_once_with(
        date(2026, 7, 5),
        deliver=True,
        final=True,
        snapshot=snapshot,
    )
