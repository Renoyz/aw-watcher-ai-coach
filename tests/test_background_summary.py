"""Tests for background summary silent logic."""

from __future__ import annotations

import json
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Lock
from types import SimpleNamespace
from typing import Optional
from unittest.mock import Mock

from aw_coach.ai.base import ClassificationResult
from aw_coach.analyzer import AnalysisResult
from aw_coach.background_summary import (
    build_background_summary_prompt,
    build_period_diagnostic,
    should_silent_summary,
)
from aw_coach.collector import ActivitySlice
from aw_coach.config import (
    Config,
    ContextCaptureConfig,
    DeliveryConfig,
    PolicyConfig,
    ReportConfig,
    TasksConfig,
)
from aw_coach.cron_runner import CronRunner
from aw_coach.daily_insights import SOURCE_VERSION, DailyInsight
from aw_coach.detectors import AgentSignal
from aw_coach.notification_gate import NotificationGate
from aw_coach.policy import ActionDecision
from aw_coach.rules.engine import RuleResult
from aw_coach.scheduler import CoachScheduler
from aw_coach.state import AgentState, CoachAgentStateMachine
from aw_coach.storage import Storage
from aw_coach.task_fusion import TaskFusionEngine
from aw_coach.task_models import WorkTask
from aw_coach.task_tracker import TaskSessionTracker


def _analysis(**kwargs) -> AnalysisResult:
    defaults = dict(
        total_hours=1.0,
        effective_hours=0.2,
        deep_work_hours=0.1,
        focus_score=50,
        productivity_score=50,
        switch_count=3,
        activity_breakdown={"programming": 0.2},
        hourly_scores=[],
        death_loops=[],
    )
    defaults.update(kwargs)
    return AnalysisResult(**defaults)


class TestBackgroundSummary:
    def test_silent_when_low_activity(self):
        config = Config()
        assert should_silent_summary(_analysis(effective_hours=0.1), config) is True

    def test_not_silent_with_death_loops(self):
        config = Config()
        assert should_silent_summary(
            _analysis(effective_hours=0.1, death_loops=[{"apps": ["a", "b"]}]),
            config,
        ) is False

    def test_not_silent_with_signal_override(self):
        config = Config()
        assert should_silent_summary(
            _analysis(effective_hours=0.1),
            config,
            active_signals=["stuck"],
        ) is False

    def test_prompt_includes_task_sessions(self):
        from aw_coach.task_models import TaskSession

        session = TaskSession(
            task_id="aw-coach:main",
            label="main.py",
            project="aw-coach",
            intent="implement",
            started_at=__import__("datetime").datetime.now(),
            accumulated_sec=3600,
        )
        prompt = build_background_summary_prompt(
            _analysis(effective_hours=2.0),
            task_sessions=[session],
        )
        assert "main.py" in prompt
        assert "任务会话" in prompt
        assert "时段判断特征" in prompt
        assert "深度工作时长" not in prompt

    def test_period_diagnostic_prioritizes_context_accumulation(self):
        diagnostic = build_period_diagnostic(
            _analysis(
                effective_hours=1.0,
                activity_breakdown={"research": 0.7, "programming": 0.2},
            )
        )

        assert "积累上下文" in diagnostic
        assert "问题边界" in diagnostic

    def test_period_diagnostic_handles_fragmented_progress(self):
        diagnostic = build_period_diagnostic(
            _analysis(
                effective_hours=1.0,
                switch_count=8,
                activity_breakdown={"programming": 1.0},
            )
        )

        assert "上下文切换" in diagnostic
        assert "小闭环" in diagnostic

    def test_fallback_summary_keeps_notification_preference(self):
        scheduler = CoachScheduler.__new__(CoachScheduler)
        future = Future()
        future.set_result(None)
        scheduler._summary_future = future
        scheduler._pending_summary_delivery = {
            "kind": "summary",
            "title": "AI Coach 摘要",
            "fallback_body": "fallback",
            "now": datetime(2026, 6, 17, 10, 0),
            "detail_url": "http://127.0.0.1:8899/",
            "silent": False,
            "prefer_notify": True,
        }
        delivered = []

        def fake_deliver(kind, title, body, *, now, detail_url=None, prefer_notify=True):
            delivered.append((kind, title, body, now, detail_url, prefer_notify))

        scheduler._deliver_summary = fake_deliver

        scheduler._poll_summary_future()

        assert delivered == [
            (
                "summary",
                "AI Coach 摘要",
                "fallback",
                datetime(2026, 6, 17, 10, 0),
                "http://127.0.0.1:8899/",
                True,
            )
        ]
        assert scheduler._summary_future is None
        assert scheduler._pending_summary_delivery is None

    def test_background_summary_timeout_delivers_fallback(self):
        scheduler = CoachScheduler.__new__(CoachScheduler)
        future = Future()
        scheduler._summary_future = future
        scheduler.config = SimpleNamespace(report=ReportConfig(llm_timeout_seconds=1))
        now = datetime(2026, 6, 17, 10, 0)
        scheduler._pending_summary_delivery = {
            "kind": "summary",
            "title": "AI Coach 摘要",
            "fallback_body": "fallback",
            "now": now,
            "detail_url": None,
            "silent": False,
            "prefer_notify": None,
            "submitted_at": datetime.now() - timedelta(seconds=2),
            "timeout_seconds": 1,
        }
        delivered = []

        def fake_deliver(kind, title, body, *, now, detail_url=None, prefer_notify=None):
            delivered.append((kind, title, body, prefer_notify))

        scheduler._deliver_summary = fake_deliver

        scheduler._poll_summary_future()

        assert delivered == [("summary", "AI Coach 摘要", "fallback", None)]
        assert scheduler._summary_future is None
        assert scheduler._pending_summary_delivery is None

    def test_silent_final_summary_updates_report_without_delivery(self):
        scheduler = CoachScheduler.__new__(CoachScheduler)
        future = Future()
        future.set_result("final AI summary")
        scheduler._summary_future = future
        received = []
        scheduler._pending_summary_delivery = {
            "kind": "daily_report_finalization",
            "title": "final",
            "fallback_body": "deterministic",
            "now": datetime(2026, 6, 18, 9, 0),
            "detail_url": None,
            "silent": True,
            "prefer_notify": False,
            "deliver_result": False,
            "on_result": lambda body, used_ai: received.append((body, used_ai)),
        }
        scheduler._deliver_summary = Mock()

        scheduler._poll_summary_future()

        scheduler._deliver_summary.assert_not_called()
        assert received == [("final AI summary", True)]
        assert scheduler._pending_summary_delivery is None

    def test_summary_notify_success_records_delivery_without_inbox(self, tmp_path, monkeypatch):
        scheduler = _scheduler_for_delivery(tmp_path)
        sent = []
        monkeypatch.setattr(
            "aw_coach.scheduler.send_notification",
            lambda title, body, detail_url=None: sent.append((title, body)) or True,
        )

        scheduler._deliver_summary(
            "summary",
            "AI Coach 摘要",
            "body",
            now=datetime(2026, 6, 17, 10, 0),
        )

        assert sent == [("AI Coach 摘要", "body")]
        assert scheduler.storage.get_inbox_items() == []
        messages = scheduler.storage.get_messages()
        assert len(messages) == 1
        assert messages[0]["kind"] == "summary"
        assert messages[0]["body"] == "body"
        logs = scheduler.storage.get_recent_delivery_logs()
        assert logs[0]["kind"] == "summary"
        assert logs[0]["channel"] == "notify"
        assert logs[0]["status"] == "sent"

    def test_budget_exempt_summary_does_not_block_daily_report(
        self, tmp_path, monkeypatch
    ):
        scheduler = _scheduler_for_delivery(tmp_path)
        monkeypatch.setattr(
            "aw_coach.scheduler.send_notification",
            lambda title, body, detail_url=None: True,
        )
        now = datetime(2026, 6, 17, 10, 0)

        for idx in range(8):
            scheduler._deliver_summary(
                "summary",
                f"AI Coach 摘要 {idx}",
                "body",
                now=now + timedelta(hours=idx),
            )
        scheduler._deliver_summary(
            "daily_report",
            "AI Coach 日报",
            "body",
            now=now + timedelta(hours=9),
        )

        logs = scheduler.storage.get_recent_delivery_logs(limit=1)
        assert logs[0]["kind"] == "daily_report"
        assert logs[0]["channel"] == "notify"
        assert logs[0]["status"] == "sent"
        assert scheduler._notification_gate.notifications_today == 0

    def test_information_notify_suppression_stays_in_message_feed(self, tmp_path):
        scheduler = _scheduler_for_delivery(
            tmp_path,
            policy=PolicyConfig(quiet_hours_start="22:00", quiet_hours_end="08:00"),
        )

        scheduler._deliver_summary(
            "daily_report",
            "AI Coach 日报",
            "body",
            now=datetime(2026, 6, 17, 23, 0),
        )

        assert scheduler.storage.get_inbox_items() == []
        messages = scheduler.storage.get_messages()
        assert len(messages) == 1
        assert messages[0]["kind"] == "daily_report"
        assert messages[0]["body"] == "body"
        logs = scheduler.storage.get_recent_delivery_logs(limit=2)
        assert logs[0]["channel"] == "notify"
        assert logs[0]["status"] == "suppressed"
        assert logs[1]["channel"] == "feed"
        assert logs[1]["status"] == "sent"

    def test_classify_slices_rule_only_skips_classifier(self):
        scheduler = CoachScheduler.__new__(CoachScheduler)
        scheduler.classifier = SimpleNamespace(
            batch_classify=lambda slices: (_ for _ in ()).throw(AssertionError())
        )

        class Engine:
            def classify(self, app, title, url):
                return SimpleNamespace(activity_type="programming", confidence=1.0)

        scheduler._get_rule_engine = lambda: Engine()
        slices = [SimpleNamespace(primary_app="Code", primary_title="main.py", web_url=None)]

        results = scheduler._classify_slices(slices, allow_llm=False)

        assert results[0].activity_type == "programming"

    def test_classification_cache_deduplicates_and_summary_reuses_llm_result(
        self, tmp_path
    ):
        scheduler = _scheduler_for_delivery(tmp_path)
        calls = []
        scheduler._rule_engine = SimpleNamespace(
            classify=lambda app, title, url: RuleResult("unknown", 0.0, "rule_miss")
        )
        scheduler.classifier = SimpleNamespace(
            batch_classify=lambda slices: calls.append(list(slices))
            or [ClassificationResult("programming", 0.9, "llm_batch") for _ in slices]
        )
        start = datetime(2026, 6, 17, 10, 0)
        slices = [
            ActivitySlice(start, start + timedelta(minutes=1), 60, False, "App", "same"),
            ActivitySlice(
                start + timedelta(minutes=1),
                start + timedelta(minutes=2),
                60,
                False,
                "App",
                "same",
            ),
        ]

        first = scheduler._classify_slices(slices, remote_limit=8)
        second = scheduler._classify_slices(slices, allow_llm=False)

        assert len(calls) == 1
        assert len(calls[0]) == 1
        assert [item.method for item in first] == ["llm_batch", "llm_batch"]
        assert [item.method for item in second] == ["llm_batch", "llm_batch"]

    def test_snapshot_changes_debounce_modes_but_not_risk(self, tmp_path):
        scheduler = _scheduler_for_delivery(tmp_path)
        payload = {
            "state": {
                "likely_mode": "coding",
                "semantic_project": "aw-coach",
                "task_id": "task:1",
            },
            "context_stack": {"depth": 1},
        }

        assert scheduler._snapshot_change_ready("mode_change", payload) is False
        assert scheduler._snapshot_change_ready("mode_change", payload) is True
        assert scheduler._snapshot_change_ready("risk_change", payload) is True

    def test_detect_change_prioritizes_signal_over_mode(self, tmp_path):
        scheduler = _scheduler_for_delivery(tmp_path)
        previous = {
            "state": {
                "detected_signal": None,
                "risk_level": "normal",
                "likely_mode": "coding",
            }
        }
        current = {
            "state": {
                "detected_signal": "stuck",
                "risk_level": "stuck",
                "likely_mode": "browsing",
            }
        }

        assert scheduler._detect_change(previous, current) == "signal_change"

    def test_hourly_remote_classification_is_polled_from_worker(self, tmp_path):
        scheduler = _scheduler_for_delivery(tmp_path)
        scheduler.config.ai = SimpleNamespace(max_remote_classifications_per_hour=8)
        scheduler._hourly_executor = ThreadPoolExecutor(max_workers=1)
        scheduler._pending_hourly_analysis = None
        start = datetime(2026, 6, 17, 9, 0)
        end = start + timedelta(hours=1)
        slices = [
            ActivitySlice(start, end, 3600, False, "Code", "main.py")
        ]
        scheduler._collector = SimpleNamespace(fetch_range=lambda begin, finish: slices)
        calls = []
        scheduler._classify_slices = lambda values, **kwargs: calls.append(kwargs) or [
            RuleResult("programming", 1.0, "rule_app_exact")
        ]
        scheduler._finalize_hourly_analysis = lambda *args, **kwargs: True
        scheduler._record_scheduler_diagnostic = lambda *args, **kwargs: None
        scheduler._record_component_success = lambda *args, **kwargs: None
        scheduler._classification_cache_lock = Lock()
        scheduler._last_classification_diagnostics = {}

        try:
            assert scheduler._start_hourly_analysis(start, end) is None
            scheduler._pending_hourly_analysis["future"].result(timeout=2)
            assert scheduler._poll_hourly_analysis(start + timedelta(seconds=1)) == end
        finally:
            scheduler._hourly_executor.shutdown(wait=True)

        assert calls == [{"allow_llm": True, "remote_limit": 8}]

    def test_task_confirm_requires_duration_and_daily_budget(self, tmp_path):
        delivery = DeliveryConfig(task_confirm_min_minutes=10, task_confirm_daily_limit=1)
        scheduler = _scheduler_for_delivery(
            tmp_path,
            report=ReportConfig(delivery=delivery),
        )
        delivered = []
        scheduler._deliver_message = lambda **kwargs: delivered.append(kwargs) or {
            "notified": False,
            "inbox": True,
        }
        state = SimpleNamespace(task_id="unknown", task_label="unknown")
        start = datetime(2026, 6, 17, 10, 0)

        scheduler._maybe_queue_task_confirm_inbox(state, start)
        scheduler._maybe_queue_task_confirm_inbox(state, start + timedelta(minutes=9))
        scheduler._maybe_queue_task_confirm_inbox(state, start + timedelta(minutes=10))
        scheduler._maybe_queue_task_confirm_inbox(
            SimpleNamespace(task_id="other", task_label="other"),
            start + timedelta(minutes=30),
        )

        assert len(delivered) == 1
        assert delivered[0]["kind"] == "task_confirm"

    def test_partial_hour_shutdown_uses_distinct_event_type(self, tmp_path, monkeypatch):
        scheduler = CoachScheduler.__new__(CoachScheduler)
        called = []

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                value = datetime(2026, 6, 17, 10, 5, 0)
                return value if tz is None else value.replace(tzinfo=tz)

        monkeypatch.setattr("aw_coach.scheduler.datetime", FixedDateTime)
        scheduler._save_last_summary = lambda now: None
        scheduler._hourly_analyze = lambda start, end, **kwargs: called.append(
            (start, end, kwargs)
        ) or True
        scheduler._summary_executor = SimpleNamespace(
            shutdown=lambda wait=False, cancel_futures=True: None
        )

        scheduler._shutdown(None, None)

        assert called
        assert called[0][2]["allow_llm"] is False
        assert called[0][2]["event_type"] == "partial_hour_analysis"

    def test_context_snapshot_written_to_context_bucket(self, monkeypatch):
        scheduler = CoachScheduler.__new__(CoachScheduler)
        scheduler.config = SimpleNamespace(
            context_capture=ContextCaptureConfig(interval_seconds=60)
        )
        scheduler._context_bucket_created = False
        scheduler._last_context_capture = None
        inserted = []
        created = []

        class Client:
            def create_bucket(self, bucket_id, event_type, queued=False):
                created.append((bucket_id, event_type, queued))

            def insert_event(self, bucket_id, event):
                inserted.append((bucket_id, event))

        scheduler._collector = SimpleNamespace(
            hostname="host",
            client=Client(),
        )
        snapshot = SimpleNamespace(
            process_name="pytest",
            process_cwd="/repo",
            git_repo="aw-coach",
            git_branch="feat/context",
            terminal_command_summary="pytest tests",
            terminal_action="testing",
        )
        monkeypatch.setattr(
            "aw_coach.process_context.capture_process_context",
            lambda **kwargs: snapshot,
        )
        latest = SimpleNamespace(primary_app="gnome-terminal")

        result = scheduler._capture_context_snapshot(
            datetime(2026, 6, 17, 10, 0),
            latest,
        )

        assert result is snapshot
        assert created[0][0] == "aw-coach-context_host"
        assert inserted[0][0] == "aw-coach-context_host"
        assert inserted[0][1].data["type"] == "context_snapshot"
        assert inserted[0][1].data["git_repo"] == "aw-coach"

    def test_context_snapshot_is_forward_looking_with_source(self, monkeypatch):
        scheduler = CoachScheduler.__new__(CoachScheduler)
        scheduler.config = SimpleNamespace(
            context_capture=ContextCaptureConfig(interval_seconds=60)
        )
        scheduler._context_bucket_created = False
        scheduler._last_context_capture = None
        inserted = []

        class Client:
            def create_bucket(self, bucket_id, event_type, queued=False):
                pass

            def insert_event(self, bucket_id, event):
                inserted.append(event)

        scheduler._collector = SimpleNamespace(hostname="host", client=Client())
        snapshot = SimpleNamespace(
            process_name="pytest",
            process_cwd="/repo",
            git_repo="aw-coach",
            git_branch="feat/context",
            terminal_command_summary="pytest tests",
            terminal_action="testing",
        )
        monkeypatch.setattr(
            "aw_coach.process_context.capture_process_context",
            lambda **kwargs: snapshot,
        )
        now = datetime(2026, 6, 17, 10, 0)
        latest = SimpleNamespace(
            primary_app="gnome-terminal",
            primary_title="pytest tests",
            is_afk=False,
        )

        scheduler._capture_context_snapshot(now, latest)

        event = inserted[0]
        assert event.timestamp == now.astimezone(timezone.utc)
        assert event.duration == timedelta(seconds=60)
        assert event.data["schema_version"] == 2
        assert event.data["source_app"] == "gnome-terminal"
        assert event.data["source_title"] == "pytest tests"
        assert event.data["captured_at"] == now.isoformat()

    def test_context_snapshot_skipped_while_afk(self, monkeypatch):
        scheduler = CoachScheduler.__new__(CoachScheduler)
        scheduler.config = SimpleNamespace(
            context_capture=ContextCaptureConfig(interval_seconds=60)
        )
        scheduler._context_bucket_created = False
        scheduler._last_context_capture = None

        def fail_capture(**kwargs):
            raise AssertionError("capture should not run while AFK")

        monkeypatch.setattr(
            "aw_coach.process_context.capture_process_context", fail_capture
        )
        latest = SimpleNamespace(primary_app="gnome-terminal", is_afk=True)

        result = scheduler._capture_context_snapshot(
            datetime(2026, 6, 17, 10, 0), latest
        )

        assert result is None
        assert scheduler._last_context_capture is None

    def test_task_tracker_state_persists_through_scheduler_state(self, tmp_path):
        scheduler = CoachScheduler.__new__(CoachScheduler)
        scheduler.config = SimpleNamespace(
            tasks=TasksConfig(enabled=True),
            db_path=tmp_path / "coach.db",
        )
        scheduler._storage = Storage(scheduler.config.db_path)
        tracker = TaskSessionTracker()
        start = datetime(2026, 6, 17, 10, 0)
        task = WorkTask("aw-coach:main", "main", "aw-coach", "implement", 0.8)
        state = SimpleNamespace(
            likely_mode="coding",
            detected_signal=None,
            risk_level="normal",
        )
        tracker.update(task, state, start)
        scheduler._task_tracker = tracker

        scheduler._persist_task_tracker()

        scheduler._task_tracker = None
        restored = scheduler._restore_task_tracker()

        assert restored.current_session is not None
        assert restored.current_session.task_id == "aw-coach:main"
        assert restored.current_session.started_at == start

    def test_inbox_policy_uses_explicit_state_transitions(self, tmp_path):
        scheduler = _scheduler_for_delivery(tmp_path)
        scheduler._state_machine = CoachAgentStateMachine()
        transitions = []
        original_transition = scheduler._state_machine.transition_to

        def tracked_transition(new_state, *args, **kwargs):
            transitions.append(new_state)
            return original_transition(new_state, *args, **kwargs)

        scheduler._state_machine.transition_to = tracked_transition
        scheduler._deliver_message = lambda **kwargs: {
            "notified": False,
            "inbox": True,
        }
        now = datetime(2026, 6, 17, 10, 0)
        signal = AgentSignal("search_loop", severity=0.6, evidence="loop")

        scheduler._apply_policy_decision(
            ActionDecision("inbox", "medium", "loop"),
            signal,
            now,
            task_id="aw-coach:main",
        )

        assert transitions == [
            AgentState.DETECTED,
            AgentState.DECIDING,
            AgentState.ACTING,
            AgentState.COOLDOWN,
        ]

    def test_inbox_signal_is_deduplicated_across_restart(self, tmp_path):
        now = datetime(2026, 6, 17, 10, 0)
        signal = AgentSignal("search_loop", severity=0.6, evidence="loop")
        decision = ActionDecision("inbox", "medium", "loop")
        scheduler = _scheduler_for_delivery(tmp_path)
        scheduler._state_machine = CoachAgentStateMachine()

        scheduler._apply_policy_decision(
            decision,
            signal,
            now,
            task_id="aw-coach:main",
        )
        assert len(scheduler.storage.get_inbox_items()) == 1
        scheduler.storage.close()

        restarted = _scheduler_for_delivery(tmp_path)
        restarted._state_machine = None
        restarted._apply_policy_decision(
            decision,
            signal,
            now + timedelta(minutes=1),
            task_id="aw-coach:main",
        )

        assert len(restarted.storage.get_inbox_items()) == 1

    def test_task_switch_persists_completed_session_immediately(self, tmp_path):
        scheduler = CoachScheduler.__new__(CoachScheduler)
        scheduler.config = SimpleNamespace(
            tasks=TasksConfig(enabled=True),
            db_path=tmp_path / "coach.db",
        )
        scheduler._storage = Storage(scheduler.config.db_path)
        tracker = TaskSessionTracker()
        state = SimpleNamespace(
            likely_mode="coding",
            detected_signal=None,
            risk_level="normal",
        )
        start = datetime(2026, 6, 17, 10, 0)
        first = WorkTask("aw-coach:first", "first", "aw-coach", "implement", 0.8)
        second = WorkTask("aw-coach:second", "second", "aw-coach", "implement", 0.8)
        tracker.update(first, state, start)
        scheduler._task_tracker = tracker
        scheduler._persist_current_task_session()

        tracker.update(second, state, start + timedelta(minutes=5))
        scheduler._persist_completed_sessions()
        scheduler._persist_current_task_session()

        rows = scheduler.storage.get_task_timeline(start.date().isoformat())
        first_row = next(row for row in rows if row["task_id"] == first.task_id)
        active = scheduler.storage.get_active_task_session()
        assert first_row["ended_at"] is not None
        assert first_row["outcome"] != "in_progress"
        assert active is not None
        assert active["task_id"] == second.task_id

    def test_cron_last_run_restores_across_restart(self, tmp_path):
        job_config = SimpleNamespace(
            template="work_progress",
            schedule="every 4h",
            delivery="inbox",
        )
        now = datetime(2026, 6, 17, 10, 0)
        scheduler = _scheduler_for_delivery(tmp_path)
        scheduler._cron_runner = CronRunner.from_config([job_config])
        scheduler._cron_state_restored = True
        scheduler._mark_cron_run(scheduler._cron_runner.jobs[0], now)
        scheduler.storage.close()

        restarted = _scheduler_for_delivery(tmp_path)
        restarted._cron_runner = CronRunner.from_config([job_config])
        restarted._cron_state_restored = False
        restarted._restore_cron_runs()

        assert restarted._cron_runner.due_jobs(now + timedelta(hours=1)) == []
        assert len(restarted._cron_runner.due_jobs(now + timedelta(hours=4))) == 1

    def test_stale_daily_insights_are_rebuilt(self, tmp_path, monkeypatch):
        scheduler = _scheduler_for_delivery(tmp_path)
        day = "2026-06-17"
        scheduler.storage.save_daily_insights(
            day,
            [
                {
                    "kind": "old",
                    "title": "stale",
                    "body": "stale",
                    "source_version": SOURCE_VERSION - 1,
                }
            ],
        )
        generated = DailyInsight(
            date=day,
            kind="fresh",
            title="fresh",
            body="fresh",
        )
        monkeypatch.setattr(
            "aw_coach.daily_insights.generate_daily_insights",
            lambda report_date, storage, analysis: [generated],
        )

        rows = scheduler._get_or_generate_daily_insights(
            datetime.fromisoformat(day).date(),
            _analysis(),
        )

        assert [row["kind"] for row in rows] == ["fresh"]
        assert rows[0]["source_version"] == SOURCE_VERSION

    def test_daily_insights_rebuild_when_snapshot_fingerprint_changes(
        self, tmp_path, monkeypatch
    ):
        scheduler = _scheduler_for_delivery(tmp_path)
        day = "2026-06-17"
        scheduler.storage.save_daily_insights(
            day,
            [
                DailyInsight(
                    date=day,
                    kind="old",
                    title="old",
                    body="old",
                    source_fingerprint="before",
                )
            ],
        )
        monkeypatch.setattr(
            "aw_coach.daily_insights.generate_daily_insights",
            lambda report_date, storage, analysis: [
                DailyInsight(
                    date=day,
                    kind="fresh",
                    title="fresh",
                    body="fresh",
                )
            ],
        )

        rows = scheduler._get_or_generate_daily_insights(
            datetime.fromisoformat(day).date(),
            _analysis(),
            source_fingerprint="after",
        )

        assert [row["kind"] for row in rows] == ["fresh"]
        assert rows[0]["source_fingerprint"] == "after"

    def test_message_delivery_is_idempotent_within_same_tick(self, tmp_path):
        scheduler = _scheduler_for_delivery(tmp_path)
        now = datetime(2026, 6, 17, 10, 0)

        for _ in range(2):
            scheduler._deliver_message(
                kind="search_loop",
                title="AI Coach · search_loop",
                body="loop",
                severity=0.6,
                reason="medium",
                now=now,
                delivery="inbox",
            )

        assert len(scheduler.storage.get_inbox_items()) == 1
        logs = scheduler.storage.get_recent_delivery_logs()
        assert len(logs) == 1
        assert logs[0]["dedupe_key"]

    def test_action_delivery_semantically_collapses_later_occurrence(self, tmp_path):
        scheduler = _scheduler_for_delivery(tmp_path)
        first = datetime(2026, 6, 17, 10, 0)

        for now, body in (
            (first, "first evidence"),
            (first + timedelta(hours=2), "latest evidence"),
        ):
            scheduler._deliver_message(
                kind="stuck",
                title="AI Coach · stuck",
                body=body,
                severity=0.6,
                reason="medium",
                now=now,
                delivery="inbox",
                semantic_key="stuck:task-1",
            )

        items = scheduler.storage.get_inbox_items()
        assert len(items) == 1
        assert items[0]["occurrence_count"] == 2
        assert items[0]["evidence"] == "latest evidence"

    def test_user_task_confirmation_is_not_overwritten_by_daemon(self, tmp_path):
        scheduler = CoachScheduler.__new__(CoachScheduler)
        scheduler.config = SimpleNamespace(
            tasks=TasksConfig(enabled=True),
            db_path=tmp_path / "coach.db",
        )
        scheduler._storage = Storage(scheduler.config.db_path)
        scheduler._task_fusion = TaskFusionEngine()
        scheduler._task_tracker = TaskSessionTracker()
        start = datetime(2026, 6, 17, 10, 0)
        task = WorkTask("aw-coach:main", "guessed", "aw-coach", "implement", 0.4)
        state = SimpleNamespace(
            likely_mode="coding",
            detected_signal=None,
            risk_level="normal",
        )
        current = scheduler._task_tracker.update(task, state, start)
        scheduler.storage.upsert_task_session(current)

        persisted = scheduler.storage.task_session_from_row(
            scheduler.storage.get_active_task_session()
        )
        persisted.label = "Confirmed task"
        persisted.confidence = 1.0
        persisted.source["user_confirmed"] = True
        scheduler.storage.upsert_task_session(persisted)
        scheduler.storage.set_scheduler_state(
            f"task_confirmed:{task.task_id}",
            json.dumps(
                {
                    "task_id": task.task_id,
                    "label": "Confirmed task",
                    "confidence": 1.0,
                }
            ),
        )

        scheduler._persist_current_task_session()

        active = scheduler.storage.task_session_from_row(
            scheduler.storage.get_active_task_session()
        )
        assert active.label == "Confirmed task"
        assert active.confidence == 1.0
        assert active.source["user_confirmed"] is True
        assert active.evidence[-1].source == "user_confirmation"
        assert scheduler._task_fusion.state.confirmed_label == "Confirmed task"

    def test_task_override_hot_reload_resets_only_task_caches(
        self, tmp_path, monkeypatch
    ):
        config_path = tmp_path / "config.toml"
        config_path.write_text("[tasks]\n", encoding="utf-8")
        scheduler = CoachScheduler.__new__(CoachScheduler)
        report = ReportConfig()
        scheduler.config = SimpleNamespace(
            tasks=TasksConfig(
                user_task_id="user:old",
                user_task_label="old",
                user_task_date="2026-06-17",
            ),
            report=report,
        )
        scheduler._tasks_config_mtime = None
        scheduler._task_signal_extractor = object()
        scheduler._task_fusion = object()
        scheduler._skip_task_tracker_restore_once = False
        fresh = SimpleNamespace(
            tasks=TasksConfig(
                user_task_id="user:new",
                user_task_label="new",
                user_task_date="2026-06-18",
            )
        )
        monkeypatch.setattr("aw_coach.scheduler.DEFAULT_CONFIG_PATH", config_path)
        monkeypatch.setattr("aw_coach.scheduler.load_config", lambda path: fresh)

        scheduler._refresh_task_overrides()

        assert scheduler.config.tasks.user_task_id == "user:new"
        assert scheduler.config.tasks.user_task_label == "new"
        assert scheduler.config.tasks.user_task_date == "2026-06-18"
        assert scheduler.config.report is report
        assert scheduler._task_signal_extractor is None
        assert scheduler._task_fusion is None
        assert scheduler._skip_task_tracker_restore_once is True

    def test_summary_completion_marker_runs_after_future_delivery(self):
        scheduler = CoachScheduler.__new__(CoachScheduler)
        future = Future()
        future.set_result("AI summary")
        completed = []
        scheduler._summary_future = future
        scheduler._pending_summary_delivery = {
            "kind": "summary",
            "title": "AI Coach 摘要",
            "fallback_body": "fallback",
            "now": datetime(2026, 6, 17, 10, 0),
            "detail_url": None,
            "silent": False,
            "prefer_notify": True,
            "on_success": lambda: completed.append(True),
        }
        scheduler._deliver_summary = lambda *args, **kwargs: True

        scheduler._poll_summary_future()

        assert completed == [True]


def _scheduler_for_delivery(
    tmp_path,
    *,
    report: Optional[ReportConfig] = None,
    policy: Optional[PolicyConfig] = None,
):
    scheduler = CoachScheduler.__new__(CoachScheduler)
    config = SimpleNamespace(
        report=report or ReportConfig(),
        policy=policy or PolicyConfig(),
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path / "reports",
    )
    scheduler.config = config
    scheduler._storage = Storage(config.db_path)
    scheduler._notification_gate = NotificationGate.from_config(config)
    scheduler._task_confirm_candidates = {}
    scheduler._task_confirm_count_date = None
    scheduler._task_confirm_count = 0
    return scheduler
