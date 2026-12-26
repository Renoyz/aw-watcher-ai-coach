from datetime import date, datetime, timedelta
from unittest.mock import Mock

import pytest
from aw_core.models import Event
from click.testing import CliRunner

from aw_coach.ai.cost import CostController
from aw_coach.cli import main
from aw_coach.collector import DataCollector
from aw_coach.config import Config, CostConfig
from aw_coach.day_snapshot import build_day_snapshot
from aw_coach.reports.evidence import LocalReader, collect
from aw_coach.scheduler import CoachScheduler
from aw_coach.storage import Storage
from aw_coach.task_models import TaskSession

DAY = date(2026, 1, 5)
START = datetime(2026, 1, 5, 10).astimezone()
END = START + timedelta(minutes=30)


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr("aw_coach.config.DEFAULT_DATA_DIR", tmp_path)
    monkeypatch.setattr("aw_coach.config.DEFAULT_CONFIG_PATH", tmp_path / "config.toml")

    def get(self, path):
        if path == "buckets/":
            return {"aw-watcher-window_demo": {}, "aw-watcher-afk_demo": {}}
        if "afk" in path:
            return []
        return [
            dict(
                timestamp=START.isoformat(),
                duration=3600,
                data=dict(app="firefox", title="test", url="https://github.com/u/demo/issues/42"),
            )
        ]

    monkeypatch.setattr(LocalReader, "_get", get)
    return Config()


def test_range_and_missing_afk(cfg):
    client = Mock()
    client.get_buckets.return_value = {"aw-watcher-window_demo": {}}
    client.get_events.side_effect = [
        [
            Event(
                timestamp=START - timedelta(seconds=30),
                duration=timedelta(hours=1),
                data={"app": "code"},
            )
        ],
        [],
    ]
    rows = DataCollector(client).fetch_range(START, END)
    assert sum(s.duration for s in rows) == 1800
    assert rows[0].presence == "unknown"
    packet = collect(cfg, DAY, END.isoformat()).packet
    assert packet["effective_seconds"] == packet["quality"]["unknown_seconds"] == 1800


def test_growth_after_cutoff_and_confirmed_replay(cfg):
    with Storage(cfg.db_path) as db:
        task = TaskSession(
            "github:demo#42",
            "inferred",
            None,
            "test",
            START,
            last_observed_at=END,
            accumulated_sec=1800,
        )
        db.upsert_task_session(task)
        db.set_scheduler_state("semantic_state", '{"state":{}}')
        old = collect(cfg, DAY, END.isoformat()).packet
        task.last_observed_at = END + timedelta(minutes=1)
        task.accumulated_sec += 60
        db.upsert_task_session(task)
        assert collect(cfg, DAY, END.isoformat()).packet == old
        assert CliRunner().invoke(main, ["task", "confirm", "--label", "确认排查"]).exit_code == 0
        task = db.task_session_from_row(db.get_active_task_session())
        task.ended_at = task.last_observed_at
        task.outcome = "progressed"
        db.upsert_task_session(task)
        for _ in range(2):
            snap = build_day_snapshot(DAY, cfg, collector=DataCollector(LocalReader()), storage=db)
            assert snap.task_breakdown["确认排查"] * 3600 == pytest.approx(1860)
            assert len(snap.task_sessions) == 2
            db.replace_task_sessions_for_day(str(DAY), snap.task_sessions)
        assert collect(cfg, DAY).packet["quality"]["matched_confirmations"] == 1


def test_preview_offline(cfg, monkeypatch):
    monkeypatch.setattr(
        "aw_coach.classifier.create_classifier", lambda *a, **kw: pytest.fail("model")
    )
    monkeypatch.setattr("aw_coach.collector._bounded_client", lambda *a, **k: pytest.fail("queue"))
    for command in (
        ["report", "--ai", "--dry-run"],
        ["task", "rebuild"],
        ["repair-history", "--from"],
    ):
        run = CliRunner().invoke(main, [*command, str(DAY)])
        assert run.exit_code == 0, (run.output, run.exception)
        assert not cfg.db_path.exists() and not cfg.reports_dir.exists()


def test_budget_atomic_and_idempotent(cfg):
    config = CostConfig(monthly_budget_usd=0.015)
    with Storage(cfg.db_path) as a, Storage(cfg.db_path) as b:
        ca, cb = CostController(config, a), CostController(config, b)
        req = ca.reserve("gpt-4o", 0.01, "summary")
        assert req and not cb.reserve("gpt-4o", 0.01, "vision")
        ca.uncertain(req)
        assert not cb.reserve("gpt-4o", 0.01, "vision")
        cb.settle(req, 0, 400)
        ca.settle(req, 0, 400)
        assert a.get_monthly_cost() == pytest.approx(0.004)
        assert cb.reserve("gpt-4o", 0.01, "vision")


def test_empty_hours_and_finalization_backoff(cfg):
    client = Mock()
    client.get_buckets.return_value = {"aw-watcher-window_demo": {}}
    client.get_events.return_value = []
    s = CoachScheduler.__new__(CoachScheduler)
    s._collector = DataCollector(client)
    s.config = cfg
    now = datetime(2026, 1, 6, 9)
    with Storage(cfg.db_path) as db:
        s._storage = db
        s._reconcile_recent_hourly(now)
        assert client.get_events.call_count <= 20
        client.reset_mock()
        for minute in range(60):
            s._finalize_previous_daily_report(now + timedelta(minutes=minute))
        assert 2 <= client.get_events.call_count <= 10


def test_quality_and_comparable_trends(cfg):
    import json

    run = CliRunner()
    quality = run.invoke(main, ["evidence", "quality", str(DAY), "--json"])
    assert quality.exit_code == 0, quality.exception
    assert json.loads(quality.output)["quality"]["afk_coverage"] == 0
    result = run.invoke(main, ["evidence", "trends", "--as-of", str(DAY), "--days", "7", "--json"])
    assert result.exit_code == 0, result.exception
    data = json.loads(result.output)
    assert data["current"]["sample_days"] == 1
    assert data["current"]["effective_seconds"] == 3600
    assert data["previous"]["effective_seconds"] is None
    assert data["current"]["daily"][0]["status"] == "missing"
    assert not cfg.db_path.exists()
    assert "github.com" not in result.output
    from aw_coach.web.data import DashboardDataService

    web = DashboardDataService(cfg)
    assert web.get_trends(str(DAY), 7, "") == data
    assert web.get_trends(str(DAY), 7, "other")["current"]["sample_days"] == 0


def test_missing_sources_do_not_erase_history(cfg, monkeypatch):
    monkeypatch.setattr(
        LocalReader,
        "_get",
        lambda self, path: {"aw-watcher-window_demo": {}} if path == "buckets/" else [],
    )
    out = CliRunner().invoke(main, ["task", "rebuild", str(DAY), "--apply"])
    assert out.exit_code != 0
    assert not cfg.db_path.exists()


def test_v22_readonly_then_migration_only_imports_confirmed_session(cfg):
    import sqlite3

    first = TaskSession(
        "same",
        "first",
        None,
        "test",
        START,
        ended_at=END,
        outcome="progressed",
        accumulated_sec=1800,
        source={"user_confirmed": True},
    )
    later = TaskSession(
        "same",
        "other",
        None,
        "test",
        END,
        ended_at=END + timedelta(minutes=10),
        accumulated_sec=600,
        outcome="progressed",
    )
    with Storage(cfg.db_path) as db:
        db.upsert_task_session(first)
        db.upsert_task_session(later)
        db.set_scheduler_state("task_confirmed:same", '{"label":"broad"}')
        db._conn.executescript(
            "DROP TABLE task_confirmations; DROP TABLE cost_reservations; PRAGMA user_version=22;"
        )
    with Storage(cfg.db_path, readonly=True) as db:
        assert [r["label"] for r in db.confirmations(str(DAY))] == ["first"]
        assert db.pending_costs() == {}
    assert not list(cfg.db_path.parent.glob("*.bak-v22-*"))
    with Storage(cfg.db_path) as db:
        assert [r["session_uid"] for r in db.confirmations(str(DAY))] == [first.session_uid]
    (backup,) = cfg.db_path.parent.glob("*.bak-v22-*")
    old = sqlite3.connect(backup)
    try:
        assert old.execute("PRAGMA user_version").fetchone() == (22,)
        assert old.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    finally:
        old.close()


def test_ambiguous_confirmation_and_exact_session_only(cfg):
    from dataclasses import replace

    from aw_coach.task_models import stable_session_uid

    raw = DataCollector(LocalReader()).fetch_range(START, END)[0]
    rows = [raw, replace(raw, start=END + timedelta(minutes=5), end=END + timedelta(minutes=35))]
    task = "github:demo#42"
    note = dict(
        session_uid="old",
        task_id=task,
        started_at=(START - timedelta(seconds=5)).isoformat(),
        ended_at=None,
        label="only first",
    )
    snap = build_day_snapshot(DAY, cfg, raw=rows, confirmations=[note])
    assert snap.analysis.quality["pending_confirmations"] == 1
    assert "only first" not in snap.task_breakdown
    note.update(session_uid=stable_session_uid(task, START), started_at=START.isoformat())
    snap = build_day_snapshot(DAY, cfg, raw=rows, confirmations=[note])
    assert snap.task_breakdown["only first"] == 0.5


def test_timeout_retains_reservation_and_retry_cannot_overspend(cfg):
    from aw_coach.ai.cost import budgeted
    from aw_coach.ai.openai_backend import OpenAIBackend

    model = OpenAIBackend.__new__(OpenAIBackend)
    model.model = "gpt-4o"
    model.client = Mock()
    model.client.chat.completions.create.side_effect = TimeoutError("late")
    model._is_transient_error = lambda e: True
    with Storage(cfg.db_path) as db:
        controller = CostController(CostConfig(monthly_budget_usd=0.015), db)
        with pytest.raises(ValueError, match="Retry"):
            with budgeted(controller, model, "summary", 0.01):
                model.chat_completion(messages=[])
        assert model.client.chat.completions.create.call_count == 1
        assert db.pending_costs() == {"unknown": 0.01}
        assert db.get_monthly_cost() == 0


def test_two_simultaneous_reservations_and_release(cfg):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    cap = CostConfig(monthly_budget_usd=0.015)
    gate = Barrier(2)

    def reserve(operation):
        with Storage(cfg.db_path) as db:
            gate.wait(timeout=5)
            return CostController(cap, db).reserve("gpt-4o", 0.01, operation)

    with Storage(cfg.db_path) as db, ThreadPoolExecutor(2) as pool:
        accepted = [v for v in pool.map(reserve, ("summary", "vision")) if v]
        assert len(accepted) == 1
        controller = CostController(cap, db)
        controller.release(accepted[0])
        controller.release(accepted[0])
        assert not db.pending_costs()
        with pytest.raises(ValueError):
            controller.settle(accepted[0], 123, 4)


def test_unavailable_afk_and_conflicting_status_do_not_remove_window(cfg, monkeypatch):
    original = LocalReader._get

    def missing(self, path):
        if "afk" in path:
            raise OSError("unavailable")
        return original(self, path)

    monkeypatch.setattr(LocalReader, "_get", missing)
    packet = collect(cfg, DAY).packet
    assert packet["usable"] and packet["quality"]["unknown_seconds"] == 3600

    def conflicting(self, path):
        if "afk" in path:
            return [
                dict(timestamp=START.isoformat(), duration=3600, data={"status": v})
                for v in ("afk", "not-afk")
            ]
        return original(self, path)

    monkeypatch.setattr(LocalReader, "_get", conflicting)
    assert collect(cfg, DAY).packet["quality"]["unknown_seconds"] == 3600


def test_dashboard_read_without_database(cfg):
    from aw_coach.web.data import DashboardDataService

    service = DashboardDataService(cfg, collector_factory=lambda **kw: DataCollector(LocalReader()))
    day = service.get_day(str(DAY))
    assert day["quality"] == collect(cfg, DAY).packet["quality"]
    assert not cfg.db_path.exists()


def test_project_scope_uses_clipped_schedule(cfg):
    from aw_coach.reports.trends import _sample

    cfg.analysis.restrict_to_work_schedule = True
    cfg.analysis.work_hours_start = "10:15"
    row = DataCollector(LocalReader()).fetch_range(START, END)[0]
    row.web_url = None
    row.primary_app = "Code"
    row.git_repo = "sample"
    row.git_branch = "feature/work"
    day = build_day_snapshot(DAY, cfg, raw=[row])
    assert day.project_breakdown["sample"] == 0.25
    assert _sample(day, cfg, "sample")["effective_seconds"] == 900


def test_backfill_uses_one_hour_index_and_preserves_already_recorded_hours(cfg):
    from aw_coach.analyzer import ANALYSIS_SCHEMA_VERSION

    client = Mock()
    client.get_buckets.return_value = {"aw-watcher-window_demo": {}}
    now = datetime(2026, 1, 6, 9)
    cfg.report.hourly_backfill_hours = 24
    existing = [
        Event(
            timestamp=(now - timedelta(hours=n)).astimezone(),
            duration=timedelta(hours=1),
            data=dict(type="hourly_analysis", schema_version=ANALYSIS_SCHEMA_VERSION),
        )
        for n in range(1, 25)
    ]
    client.get_events.return_value = existing
    s = CoachScheduler.__new__(CoachScheduler)
    s.config = cfg
    s._collector = DataCollector(client)
    with Storage(cfg.db_path) as db:
        s._storage = db
        s._reconcile_recent_hourly(now, batch_days=1)
        s._reconcile_recent_hourly(now + timedelta(minutes=1), batch_days=1)
        assert client.get_events.call_count == 1
        assert not client.insert_event.called
