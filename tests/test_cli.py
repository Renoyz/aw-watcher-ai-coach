"""Tests for CLI entry point."""

import json
import os
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import yaml
from click.testing import CliRunner

from aw_coach.analyzer import AnalysisResult
from aw_coach.cli import (
    _dedupe_hourly_analysis_events,
    _get_weekly_analyses,
    _try_read_from_bucket,
    main,
)
from aw_coach.collector import ActivitySlice, DataCollector
from aw_coach.config import (
    AIConfig,
    AnalysisConfig,
    Config,
    CostConfig,
    OpenAIConfig,
    ReportConfig,
    TasksConfig,
    load_config,
)
from aw_coach.daily_insights import SOURCE_VERSION
from aw_coach.storage import SCHEMA_VERSION, Storage
from aw_coach.task_models import TaskSession


def test_version_flag():
    runner = CliRunner()
    result = runner.invoke(main, ["--version"])
    assert result.exit_code == 0
    assert "0.1.0" in result.output


def test_no_subcommand_shows_help():
    runner = CliRunner()
    result = runner.invoke(main, [])
    assert result.exit_code == 0
    assert "aw-coach" in result.output
    assert "status" in result.output
    assert "report" in result.output
    assert "doctor" in result.output
    assert "rule-test" in result.output


def _repair_snapshot(day: date):
    analysis = AnalysisResult(
        total_hours=1.0,
        effective_hours=1.0,
        deep_work_hours=0.5,
        focus_score=70,
        switch_count=2,
        task_switch_count=1,
        activity_breakdown={"programming": 1.0},
        hourly_scores=[],
    )
    session = TaskSession(
        task_id="task:one",
        label="one",
        project="project",
        intent="programming",
        started_at=datetime.combine(day, datetime.min.time()) + timedelta(hours=9),
        ended_at=datetime.combine(day, datetime.min.time()) + timedelta(hours=10),
        accumulated_sec=3600,
        outcome="progressed",
        confidence=0.9,
    )
    return SimpleNamespace(
        target=day,
        slices=[SimpleNamespace()],
        rules=[],
        analysis=analysis,
        task_sessions=[session],
        task_breakdown={"one": 1.0},
        project_breakdown={"project": 1.0},
        visual_events=[],
        inbox_items=[],
        source_fingerprint="fingerprint-1",
    )


def test_repair_history_defaults_to_dry_run_without_replacing_sessions(tmp_path):
    day = date(2020, 1, 2)
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path / "reports",
        tasks=TasksConfig(enabled=True),
        vision=SimpleNamespace(min_confidence=0.55),
    )
    with Storage(cfg.db_path):
        pass
    before_mtime = cfg.db_path.stat().st_mtime_ns
    with patch("aw_coach.cli.load_config", return_value=cfg), patch.object(
        DataCollector, "__init__", lambda self, **_kwargs: None
    ), patch(
        "aw_coach.day_snapshot.build_day_snapshot",
        return_value=_repair_snapshot(day),
    ):
        result = CliRunner().invoke(
            main, ["repair-history", "--from", day.isoformat()]
        )

    assert result.exit_code == 0
    assert "Dry run complete" in result.output
    with Storage(cfg.db_path) as storage:
        assert storage.get_task_sessions_for_day(day.isoformat()) == []
    assert cfg.db_path.stat().st_mtime_ns == before_mtime
    assert not list(tmp_path.glob("coach.db.bak-repair-history-*"))


def test_repair_history_apply_creates_backup_and_replaces_ledger(tmp_path):
    day = date(2020, 1, 2)
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path / "reports",
        tasks=TasksConfig(enabled=True),
        vision=SimpleNamespace(min_confidence=0.55),
    )
    with patch("aw_coach.cli.load_config", return_value=cfg), patch.object(
        DataCollector, "__init__", lambda self, **_kwargs: None
    ), patch(
        "aw_coach.day_snapshot.build_day_snapshot",
        return_value=_repair_snapshot(day),
    ), patch("aw_coach.cli.generate_html_dashboard", create=True), patch(
        "aw_coach.cli._upsert_repair_daily_event"
    ):
        result = CliRunner().invoke(
            main,
            ["repair-history", "--from", day.isoformat(), "--apply"],
        )

    assert result.exit_code == 0, result.output
    assert list(tmp_path.glob("coach.db.bak-repair-history-*"))
    with Storage(cfg.db_path) as storage:
        rows = storage.get_task_sessions_for_day(day.isoformat())
        assert [row["task_id"] for row in rows] == ["task:one"]
        state = json.loads(
            storage.get_scheduler_state(f"daily_report_state:{day.isoformat()}")
        )
        assert state["status"] == "final"


def test_dedupe_hourly_analysis_events_prefers_full_hour():
    ts = datetime(2026, 6, 23, 12, 0)
    partial = SimpleNamespace(
        timestamp=ts,
        duration=timedelta(minutes=31),
        data={"type": "hourly_analysis", "period_start": "2026-06-23T12:00:00"},
    )
    full = SimpleNamespace(
        timestamp=ts,
        duration=timedelta(hours=1),
        data={"type": "hourly_analysis", "period_start": "2026-06-23T12:00:00"},
    )
    other = SimpleNamespace(
        timestamp=ts,
        duration=timedelta(hours=1),
        data={"type": "partial_hour_analysis", "period_start": "2026-06-23T12:00:00"},
    )

    result = _dedupe_hourly_analysis_events([partial, other, full])

    assert result == [full]


def test_dedupe_hourly_analysis_events_prefers_newer_schema():
    ts = datetime(2026, 6, 23, 12, 0)
    old_schema = SimpleNamespace(
        timestamp=ts,
        duration=timedelta(hours=1),
        data={
            "type": "hourly_analysis",
            "period_start": "2026-06-23T12:00:00",
            "schema_version": 2,
            "deep_work_hours": 0.1,
        },
    )
    new_schema = SimpleNamespace(
        timestamp=ts,
        duration=timedelta(hours=1),
        data={
            "type": "hourly_analysis",
            "period_start": "2026-06-23T12:00:00",
            "schema_version": 3,
            "deep_work_hours": 0.4,
        },
    )

    result = _dedupe_hourly_analysis_events([old_schema, new_schema])

    assert result == [new_schema]


def test_bucket_daily_task_coverage_is_weighted_by_effective_hours():
    timestamp = datetime(2026, 6, 23, 9, 0)

    def hourly_event(hour: int, effective_hours: float, task_coverage: float):
        return SimpleNamespace(
            timestamp=timestamp + timedelta(hours=hour),
            duration=timedelta(hours=1),
            data={
                "type": "hourly_analysis",
                "period_start": f"2026-06-23T{9 + hour:02d}:00:00",
                "analysis_version": 2,
                "effective_hours": effective_hours,
                "deep_work_hours": 0.0,
                "switch_count": 0,
                "task_switch_count": 0,
                "focus_score": 70,
                "productivity_score": 70,
                "activity_breakdown": {"programming": effective_hours},
                "task_breakdown": {},
                "task_deep_work_breakdown": {},
                "task_coverage": task_coverage,
                "focus_confidence": "high",
                "focus_switch_source": "task",
            },
        )

    events = [hourly_event(0, 1.0, 1.0), hourly_event(1, 1 / 60, 0.0)]
    collector = SimpleNamespace(
        hostname="test-host",
        client=SimpleNamespace(get_events=lambda *_args, **_kwargs: events),
    )

    with patch("aw_coach.collector.DataCollector", return_value=collector):
        result = _try_read_from_bucket(date(2026, 6, 23), SimpleNamespace())

    assert result is not None
    assert result.task_coverage == pytest.approx(60 / 61)


def test_rule_test_command():
    runner = CliRunner()
    result = runner.invoke(main, ["rule-test", "--app", "Code", "--title", "main.py"])
    assert result.exit_code == 0
    assert "programming" in result.output
    assert "confidence" in result.output


def test_rule_test_unknown_app():
    runner = CliRunner()
    result = runner.invoke(main, ["rule-test", "--app", "random-xyz", "--title", "window"])
    assert result.exit_code == 0
    assert "unknown" in result.output


def test_rule_test_with_url():
    runner = CliRunner()
    result = runner.invoke(main, [
        "rule-test", "--app", "chrome",
        "--title", "YouTube", "--url", "https://youtube.com"
    ])
    assert result.exit_code == 0
    assert "entertainment" in result.output


def test_cost_command_rule_only(tmp_path):
    runner = CliRunner()
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        cost=CostConfig(),
        ai=SimpleNamespace(backend="rule_only"),
    )
    with patch("aw_coach.cli.load_config", return_value=cfg):
        result = runner.invoke(main, ["cost"])
    assert result.exit_code == 0
    assert "$0.00" in result.output or "rule_only" in result.output


def test_verbose_flag(tmp_path):
    runner = CliRunner()
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        cost=CostConfig(),
        ai=SimpleNamespace(backend="rule_only"),
    )
    with patch("aw_coach.cli.load_config", return_value=cfg):
        result = runner.invoke(main, ["-v", "cost"])
    assert result.exit_code == 0


def test_quiet_flag(tmp_path):
    runner = CliRunner()
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        cost=CostConfig(),
        ai=SimpleNamespace(backend="rule_only"),
    )
    with patch("aw_coach.cli.load_config", return_value=cfg):
        result = runner.invoke(main, ["-q", "cost"])
    assert result.exit_code == 0


def _report_day(cfg, analysis):
    snap = _repair_snapshot(date(2026, 6, 23))
    snap.analysis = analysis
    with Storage(cfg.db_path) as db:
        snap.visual_events = db.get_screenshot_events(str(snap.target))
    snap.project_breakdown = {"fresh-project": 1.0}
    return snap


def test_report_prefers_live_project_breakdown_over_stale_storage(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path / "reports",
        ai=SimpleNamespace(backend="rule_only"),
    )
    with Storage(cfg.db_path) as storage:
        storage.upsert_task_daily_summary("2026-06-23", "old", "stale-task", 7200)
    analysis = AnalysisResult(
        total_hours=1.0,
        effective_hours=1.0,
        deep_work_hours=0.0,
        focus_score=50,
        switch_count=1,
        activity_breakdown={"programming": 1.0},
        hourly_scores=[],
        task_breakdown={"fresh-task": 1.0},
    )

    with patch("aw_coach.cli.load_config", return_value=cfg), \
         patch("aw_coach.day_snapshot.build_day_snapshot", return_value=_report_day(cfg, analysis)):
        runner = CliRunner()
        result = runner.invoke(main, ["report", "2026-06-23"])

    assert result.exit_code == 0
    assert "fresh-project" in result.output
    assert "stale-task" not in result.output


@pytest.mark.parametrize(
    ("arguments", "expects_ai_config"),
    [
        (["report", "2026-06-23"], False),
        (["report", "--full", "2026-06-23"], True),
    ],
)
def test_report_work_content_respects_full_ai_boundary(
    tmp_path,
    arguments,
    expects_ai_config,
):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path / "reports",
        ai=AIConfig(
            backend="openai",
            openai=OpenAIConfig(api_key="test-key"),
        ),
    )
    analysis = AnalysisResult(
        total_hours=1.0,
        effective_hours=1.0,
        deep_work_hours=0.0,
        focus_score=50,
        switch_count=1,
        activity_breakdown={"programming": 1.0},
        hourly_scores=[],
    )
    seen_configs = []

    def capture_work_content(_storage, _target, *, config=None, **_kwargs):
        seen_configs.append(config)
        return []

    with patch("aw_coach.cli.load_config", return_value=cfg), patch(
        "aw_coach.day_snapshot.build_day_snapshot", return_value=_report_day(cfg, analysis)
    ), patch(
        "aw_coach.cli._get_or_generate_daily_insights", return_value=[]
    ), patch(
        "aw_coach.work_content_pipeline.get_or_generate_work_content",
        side_effect=capture_work_content,
    ), patch(
        "aw_coach.report.ReportGenerator.generate_daily",
        return_value="# report",
    ):
        result = CliRunner().invoke(main, arguments)

    assert result.exit_code == 0, result.output
    assert seen_configs == ([cfg] if expects_ai_config else [None])


def test_report_regeneration_replaces_imported_daily_file(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path / "reports",
        ai=SimpleNamespace(backend="rule_only"),
    )
    report_path = cfg.reports_dir / "daily" / "2026-06-23.md"
    report_path.parent.mkdir(parents=True)
    report_path.write_text("stale report", encoding="utf-8")
    analysis = AnalysisResult(
        total_hours=1.0,
        effective_hours=1.0,
        deep_work_hours=0.0,
        focus_score=50,
        switch_count=1,
        activity_breakdown={"programming": 1.0},
        hourly_scores=[],
        task_breakdown={"fresh-task": 1.0},
    )

    with patch("aw_coach.cli.load_config", return_value=cfg), \
         patch("aw_coach.day_snapshot.build_day_snapshot", return_value=_report_day(cfg, analysis)):
        result = CliRunner().invoke(main, ["report", "2026-06-23"])

    assert result.exit_code == 0
    report_text = report_path.read_text(encoding="utf-8")
    assert report_text != "stale report"
    with Storage(cfg.db_path) as storage:
        document = storage.get_report_document(report_key="daily:2026-06-23")
        assert document is not None
        assert document["content_md"] == report_text
        assert document["current_origin"] == "generated"
        assert document["update_available"] is False
        origins = [item["origin"] for item in storage.get_report_revisions(document["id"])]
        assert origins == ["generated", "imported"]


def test_report_writes_persisted_visual_events_to_markdown(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path / "reports",
        ai=SimpleNamespace(backend="rule_only"),
        screenshot=SimpleNamespace(enabled=True),
        vision=SimpleNamespace(enabled=True, min_confidence=0.55),
    )
    with Storage(cfg.db_path) as storage:
        storage.save_screenshot_event(
            timestamp="2026-06-23T10:15:00",
            app="Code",
            title="report.py",
            activity_type="programming",
            confidence=0.9,
            trigger_reason="periodic_10min",
            diff_ratio=0.2,
            content_type="scrolling",
            brightness=0.5,
            ocr_text="must not reach markdown",
            state_snapshot_id=None,
            vision_json={
                "category": "开发",
                "activity": "编写日报",
                "task_label": "文件日报接入",
                "project_hint": "aw-coach",
                "summary": "将视觉事件写入 Markdown 日报",
                "confidence": 0.92,
            },
            vision_status="ok",
        )
    analysis = AnalysisResult(
        total_hours=1.0,
        effective_hours=1.0,
        deep_work_hours=0.0,
        focus_score=50,
        switch_count=1,
        activity_breakdown={"programming": 1.0},
        hourly_scores=[],
    )

    with patch("aw_coach.cli.load_config", return_value=cfg), \
         patch("aw_coach.day_snapshot.build_day_snapshot", return_value=_report_day(cfg, analysis)):
        result = CliRunner().invoke(main, ["report", "2026-06-23"])

    report_path = cfg.reports_dir / "daily" / "2026-06-23.md"
    report_text = report_path.read_text(encoding="utf-8")
    assert result.exit_code == 0
    assert "## 视觉活动明细" in report_text
    assert "将视觉事件写入 Markdown 日报" in report_text
    assert "must not reach markdown" not in report_text


def test_report_uses_replay_despite_stale_ledger(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path / "reports",
        ai=SimpleNamespace(backend="rule_only"),
    )
    with Storage(cfg.db_path) as storage:
        storage.upsert_task_session(
            TaskSession(
                task_id="ledger:task",
                label="ledger-task",
                project="ledger-project",
                intent="implement",
                started_at=datetime(2026, 6, 23, 9, 0),
                ended_at=datetime(2026, 6, 23, 10, 0),
                accumulated_sec=3600,
                outcome="progressed",
                confidence=0.9,
            )
        )
    analysis = AnalysisResult(
        total_hours=1.0,
        effective_hours=1.0,
        deep_work_hours=0.0,
        focus_score=50,
        switch_count=1,
        activity_breakdown={"programming": 1.0},
        hourly_scores=[],
        task_breakdown={"live-task": 1.0},
    )

    with patch("aw_coach.cli.load_config", return_value=cfg), \
         patch("aw_coach.day_snapshot.build_day_snapshot", return_value=_report_day(cfg, analysis)):
        runner = CliRunner()
        result = runner.invoke(main, ["report", "2026-06-23"])

    assert result.exit_code == 0
    assert "ledger-project" not in result.output
    assert "fresh-project" in result.output
    assert "ledger-task" not in result.output


def test_task_timeline_and_explain_commands(tmp_path):
    cfg = SimpleNamespace(db_path=tmp_path / "coach.db")
    with Storage(cfg.db_path) as storage:
        storage.upsert_task_session(
            TaskSession(
                task_id="aw-coach:main",
                label="main.py",
                project="aw-coach",
                intent="implement",
                started_at=datetime(2026, 6, 23, 9, 0),
                ended_at=datetime(2026, 6, 23, 9, 30),
                accumulated_sec=1800,
                outcome="progressed",
                confidence=0.8,
                source={"app": "Code"},
            )
        )

    with patch("aw_coach.cli.load_config", return_value=cfg):
        runner = CliRunner()
        timeline = runner.invoke(main, ["task", "timeline", "2026-06-23"])
        explain = runner.invoke(main, ["task", "explain", "2026-06-23"])

    assert timeline.exit_code == 0
    assert "main.py" in timeline.output
    assert "09:00-09:30" in timeline.output
    assert explain.exit_code == 0
    assert "uid=" in explain.output
    assert "source: app=Code" in explain.output


def test_insights_command_outputs_daily_observations(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path / "reports",
        ai=SimpleNamespace(backend="rule_only"),
    )
    start = datetime(2026, 6, 23, 9, 0)
    with Storage(cfg.db_path) as storage:
        for idx in range(4):
            storage.upsert_task_session(
                TaskSession(
                    task_id="aw-coach:main",
                    label="main.py",
                    project="aw-coach",
                    intent="implement",
                    started_at=start + timedelta(minutes=idx * 20),
                    ended_at=start + timedelta(minutes=idx * 20 + 15),
                    accumulated_sec=900,
                    outcome="progressed",
                )
            )
    analysis = AnalysisResult(
        total_hours=1.0,
        effective_hours=1.0,
        deep_work_hours=0.0,
        focus_score=50,
        switch_count=1,
        activity_breakdown={"programming": 1.0},
        hourly_scores=[],
    )

    with Storage(cfg.db_path, readonly=True) as db:
        sessions = [db.task_session_from_row(row) for row in db.get_task_timeline("2026-06-23")]
    snap = SimpleNamespace(analysis=analysis, slices=[1], task_sessions=sessions,
                           source_fingerprint="replay")
    with patch("aw_coach.cli.load_config", return_value=cfg), \
         patch("aw_coach.cli._read_replay", return_value=snap):
        runner = CliRunner()
        result = runner.invoke(main, ["insights", "2026-06-23"])

    assert result.exit_code == 0
    assert "## 今日盲区与下一步" in result.output
    assert "主线明确但恢复成本偏高" in result.output


def test_insights_command_json_output(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path / "reports",
        ai=SimpleNamespace(backend="rule_only"),
    )
    with Storage(cfg.db_path) as storage:
        storage.save_daily_insights(
            "2026-06-23",
            [{
                "kind": "productive_closure",
                "title": "形成闭环",
                "body": "body",
                "evidence": [],
                "suggestion": "",
                "severity": 0.5,
                "confidence": 0.7,
                "source_version": SOURCE_VERSION,
            }],
        )

    with patch("aw_coach.cli.load_config", return_value=cfg), \
         patch("aw_coach.cli._read_replay", side_effect=OSError("offline")):
        runner = CliRunner()
        result = runner.invoke(main, ["insights", "--json", "2026-06-23"])

    assert result.exit_code == 0
    assert '"kind": "productive_closure"' in result.output


def test_task_rebuild_dry_run_does_not_write(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        tasks=TasksConfig(),
    )
    start = datetime(2026, 6, 23, 9, 0)
    slices = [
        ActivitySlice(
            start=start,
            end=start + timedelta(minutes=10),
            duration=600,
            is_afk=False,
            primary_app="Code",
            primary_title="main.py - aw-coach",
        )
    ]

    class FakeCollector:
        def fetch_range(self, _start, _end):
            return slices

    with patch("aw_coach.cli.load_config", return_value=cfg), \
         patch("aw_coach.collector.DataCollector", return_value=FakeCollector()):
        runner = CliRunner()
        result = runner.invoke(main, ["task", "rebuild", "2026-06-23"])

    assert result.exit_code == 0
    assert "Dry-run only" in result.output
    with Storage(cfg.db_path) as storage:
        assert storage.get_task_timeline("2026-06-23") == []


def test_task_rebuild_does_not_persist_title_only_project(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        tasks=TasksConfig(),
    )
    start = datetime(2026, 6, 23, 9, 0)
    slices = [
        ActivitySlice(
            start=start,
            end=start + timedelta(minutes=10),
            duration=600,
            is_afk=False,
            primary_app="Code",
            primary_title="main.py - aw-coach",
        )
    ]

    class FakeCollector:
        def fetch_range(self, _start, _end):
            return slices

    with patch("aw_coach.cli.load_config", return_value=cfg), \
         patch("aw_coach.collector.DataCollector", return_value=FakeCollector()):
        runner = CliRunner()
        result = runner.invoke(main, ["task", "rebuild", "--apply", "2026-06-23"])

    assert result.exit_code == 0
    with Storage(cfg.db_path) as storage:
        rows = storage.get_task_timeline("2026-06-23")
    assert rows == []


def test_task_confirm_persists_active_session_confirmation(tmp_path):
    cfg = SimpleNamespace(db_path=tmp_path / "coach.db")
    session = TaskSession(
        task_id="repo:issue-12",
        label="inferred task",
        project="repo",
        intent="implement",
        started_at=datetime.now() - timedelta(minutes=20),
        confidence=0.45,
    )
    with Storage(cfg.db_path) as storage:
        storage.upsert_task_session(session)
        storage.set_scheduler_state(
            "semantic_state",
            '{"state":{"task_id":"repo:issue-12","task_label":"inferred task"}}',
        )

    with patch("aw_coach.cli.load_config", return_value=cfg):
        result = CliRunner().invoke(main, ["task", "confirm", "--label", "Issue 12"])

    assert result.exit_code == 0
    with Storage(cfg.db_path) as storage:
        row = storage.get_active_task_session()
    assert row["label"] == "Issue 12"
    assert row["confidence"] == 1.0
    assert row["source"]["user_confirmed"] is True
    assert row["evidence"][-1]["source"] == "user_confirmation"


def test_task_set_and_clear_persist_daily_override(monkeypatch, tmp_path):
    config_path = tmp_path / "coach.toml"
    monkeypatch.setattr("aw_coach.cli.DEFAULT_CONFIG_PATH", config_path)
    runner = CliRunner()

    result = runner.invoke(main, ["task", "set", "Ship the migration"])

    assert result.exit_code == 0
    config = load_config(config_path)
    assert config.tasks.user_task_label == "Ship the migration"
    assert config.tasks.user_task_id.startswith("user:")
    assert config.tasks.user_task_date == datetime.now().date().isoformat()

    result = runner.invoke(main, ["task", "clear"])
    assert result.exit_code == 0
    config = load_config(config_path)
    assert config.tasks.user_task_label == ""
    assert config.tasks.user_task_id == ""
    assert config.tasks.user_task_date == ""


def test_debug_day_outputs_replay_stages(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        tasks=TasksConfig(),
    )
    start = datetime(2026, 6, 23, 9, 0)
    slices = [
        ActivitySlice(
            start=start,
            end=start + timedelta(minutes=10),
            duration=600,
            is_afk=False,
            primary_app="Code",
            primary_title="main.py - aw-coach",
        )
    ]

    class FakeCollector:
        def fetch_range(self, _start, _end):
            return slices

    with patch("aw_coach.cli.load_config", return_value=cfg), \
         patch("aw_coach.collector.DataCollector", return_value=FakeCollector()):
        runner = CliRunner()
        result = runner.invoke(main, ["debug-day", "2026-06-23"])

    assert result.exit_code == 0
    assert "raw_slices:" in result.output
    assert "Final sessions" in result.output


def test_health_command_reads_local_state(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        data_dir=tmp_path,
        report=ReportConfig(),
        cost=CostConfig(monthly_budget_usd=5.0),
        screenshot=SimpleNamespace(enabled=True),
        vision=SimpleNamespace(
            enabled=True,
            interval_minutes=5,
            timeout_seconds=90,
            max_per_hour=12,
            max_per_day=144,
        ),
    )
    with Storage(cfg.db_path) as storage:
        storage.set_scheduler_state("last_hourly", "2026-06-17T09:00:00")
        storage.set_scheduler_state("last_summary", "2026-06-17T09:30:00")
        storage.record_delivery("summary", "notify", "sent", "ok", "AI Coach 摘要")
        storage.save_screenshot_event(
            timestamp="2026-06-17T10:00:00+08:00",
            app="Code",
            title="main.py",
            activity_type="programming",
            confidence=0.8,
            trigger_reason="periodic_5min",
            diff_ratio=0.2,
            content_type="code",
            brightness=0.5,
            ocr_text=None,
            vision_status="failed",
            vision_error_code="timeout",
            vision_latency_ms=90000,
            state_snapshot_id=None,
        )

    with patch("aw_coach.cli.load_config", return_value=cfg), \
         patch("aw_coach.cli.shutil.which", return_value=None):
        runner = CliRunner()
        result = runner.invoke(main, ["health"])

    assert result.exit_code == 0
    assert "service:" in result.output
    assert "version:" in result.output
    assert f"db={SCHEMA_VERSION}" in result.output
    assert "vision_gate:" in result.output
    assert "last_summary:" in result.output
    assert "last_delivery:" in result.output
    assert "summary=notify" in result.output
    assert "inbox:" in result.output
    assert "messages:" in result.output
    assert "scheduler_error: none" in result.output
    assert "vision:         enabled cadence=5m timeout=90s limit=12/h,144/24h" in result.output
    assert "vision_today:" in result.output
    assert "timeout" in result.output


def test_inbox_accept_records_distinct_terminal_state(tmp_path):
    cfg = SimpleNamespace(db_path=tmp_path / "coach.db")
    with Storage(cfg.db_path) as storage:
        item_id = storage.add_inbox_item("task_confirm", 0.5, evidence="confirm me")

    with patch("aw_coach.cli.load_config", return_value=cfg):
        runner = CliRunner()
        accepted = runner.invoke(main, ["inbox", "accept", str(item_id)])
        repeated = runner.invoke(main, ["inbox", "accept", str(item_id)])
        conflict = runner.invoke(main, ["inbox", "dismiss", str(item_id)])

    assert accepted.exit_code == 0
    assert repeated.exit_code == 0
    assert conflict.exit_code != 0
    with Storage(cfg.db_path) as storage:
        assert storage.get_inbox_item(item_id)["status"] == "accepted"


def test_inbox_archive_all_requires_confirmation_and_archives(tmp_path):
    cfg = SimpleNamespace(db_path=tmp_path / "coach.db")
    with Storage(cfg.db_path) as storage:
        storage.add_inbox_item("task_confirm", 0.5)
        storage.add_inbox_item("stuck", 0.7)

    with patch("aw_coach.cli.load_config", return_value=cfg):
        runner = CliRunner()
        aborted = runner.invoke(main, ["inbox", "archive-all"], input="n\n")
        archived = runner.invoke(main, ["inbox", "archive-all", "--yes"])

    assert aborted.exit_code != 0
    assert archived.exit_code == 0
    assert "2" in archived.output
    with Storage(cfg.db_path) as storage:
        assert storage.get_inbox_items() == []


def test_messages_cli_list_read_and_read_all(tmp_path):
    cfg = SimpleNamespace(db_path=tmp_path / "coach.db")
    with Storage(cfg.db_path) as storage:
        first = storage.add_message("summary", "First", "body one")
        storage.add_message("daily_report", "Second", "body two")

    with patch("aw_coach.cli.load_config", return_value=cfg):
        runner = CliRunner()
        listed = runner.invoke(main, ["messages", "list"])
        read = runner.invoke(main, ["messages", "read", str(first)])
        read_all = runner.invoke(main, ["messages", "read-all"])

    assert listed.exit_code == 0
    assert "First" in listed.output
    assert "Second" in listed.output
    assert read.exit_code == 0
    assert read_all.exit_code == 0
    with Storage(cfg.db_path) as storage:
        assert storage.get_message_health()["counts"]["unread"] == 0


def test_config_path_command(monkeypatch, tmp_path):
    config_path = tmp_path / "coach.toml"
    monkeypatch.setattr("aw_coach.cli.DEFAULT_CONFIG_PATH", config_path)

    runner = CliRunner()
    result = runner.invoke(main, ["config", "path"])

    assert result.exit_code == 0
    assert str(config_path) in result.output


def test_config_show_command():
    runner = CliRunner()
    config = Config(
        ai=AIConfig(openai=OpenAIConfig(api_key="dummy-api-key"))
    )
    with patch("aw_coach.cli.load_config", return_value=config):
        result = runner.invoke(main, ["config", "show"])

    assert result.exit_code == 0
    assert '"backend": "hybrid"' in result.output
    assert "dummy-api-key" not in result.output
    assert "***REDACTED***" in result.output


def test_config_set_writes_values(monkeypatch, tmp_path):
    config_path = tmp_path / "coach.toml"
    monkeypatch.setattr("aw_coach.cli.DEFAULT_CONFIG_PATH", config_path)

    runner = CliRunner()
    result = runner.invoke(main, ["config", "set", "ai.backend", "hybrid"])
    assert result.exit_code == 0

    result = runner.invoke(main, ["config", "set", "cost.monthly_budget_usd", "12.5"])
    assert result.exit_code == 0

    config = load_config(config_path=Path(config_path))
    assert config.ai.backend == "hybrid"
    assert config.cost.monthly_budget_usd == 12.5
    if os.name != "nt":  # Windows chmod does not apply Unix permission bits
        assert config_path.stat().st_mode & 0o777 == 0o600


def test_config_set_redacts_secret_and_preserves_cron_tables(monkeypatch, tmp_path):
    config_path = tmp_path / "coach.toml"
    config_path.write_text(
        '[[cron_jobs]]\nschedule = "every 4h"\ntemplate = "work_progress"\n'
        'delivery = "inbox"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("aw_coach.cli.DEFAULT_CONFIG_PATH", config_path)

    runner = CliRunner()
    result = runner.invoke(
        main, ["config", "set", "ai.openai.api_key", "sk-do-not-print"]
    )

    assert result.exit_code == 0
    assert "sk-do-not-print" not in result.output
    assert "***REDACTED***" in result.output
    raw = config_path.read_text(encoding="utf-8")
    assert "[[cron_jobs]]" in raw
    config = load_config(config_path)
    assert len(config.cron_jobs) == 1
    assert config.cron_jobs[0].template == "work_progress"
    assert config.ai.openai.api_key == "sk-do-not-print"


def test_purge_deletes_generated_data(tmp_path):
    data_dir = tmp_path / "data"
    reports_dir = data_dir / "reports"
    screenshots_dir = data_dir / "screenshots"
    db_path = data_dir / "aw-coach.db"
    reports_dir.mkdir(parents=True)
    screenshots_dir.mkdir()
    (reports_dir / "daily.md").write_text("report", encoding="utf-8")
    (screenshots_dir / "shot.png").write_bytes(b"png")
    db_path.write_text("db", encoding="utf-8")

    cfg = SimpleNamespace(data_dir=data_dir, reports_dir=reports_dir, db_path=db_path)

    with patch("aw_coach.cli.load_config", return_value=cfg):
        runner = CliRunner()
        result = runner.invoke(main, ["purge", "--yes"])

    assert result.exit_code == 0
    assert not reports_dir.exists()
    assert not screenshots_dir.exists()
    assert not db_path.exists()


def test_doctor_calibrate_runs_calibration_flow():
    t = datetime(2026, 5, 30, 9, 0)
    slices = [
        ActivitySlice(
            t,
            t + timedelta(minutes=30),
            1800,
            False,
            "mystery-app",
            "Window",
            None,
        ),
    ]

    def fake_init(self, **kw):
        self._hostname = "test-host"
        self.client = SimpleNamespace(get_buckets=lambda: {})

    with patch.object(DataCollector, "__init__", fake_init), \
         patch.object(DataCollector, "fetch_range", return_value=slices):
        runner = CliRunner()
        result = runner.invoke(main, ["doctor", "--calibrate"], input="s\n")

    assert result.exit_code == 0
    assert "aw-server" in result.output
    assert "mystery-app" in result.output


def test_correct_review_records_low_confidence_correction(tmp_path):
    today = datetime.now().replace(hour=10, minute=0, second=0, microsecond=0)
    slices = [
        ActivitySlice(
            start=today,
            end=today + timedelta(minutes=15),
            duration=900,
            is_afk=False,
            primary_app="chrome",
            primary_title="Some random page",
            web_url="https://example.com",
        ),
        ActivitySlice(
            start=today + timedelta(minutes=15),
            end=today + timedelta(minutes=30),
            duration=900,
            is_afk=False,
            primary_app="Code",
            primary_title="main.py",
        ),
    ]
    cfg = SimpleNamespace(db_path=tmp_path / "coach.db")

    with patch("aw_coach.cli.load_config", return_value=cfg), \
         patch.object(DataCollector, "__init__", lambda self, **kw: None), \
         patch.object(DataCollector, "fetch_range", return_value=slices):
        runner = CliRunner()
        result = runner.invoke(main, ["correct", "--review"], input="programming\n")

    assert result.exit_code == 0
    assert "low-confidence" in result.output

    with closing(sqlite3.connect(cfg.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM corrections").fetchall()
        assert len(rows) == 1
        assert rows[0]["app"] == "chrome"
        assert rows[0]["original_type"] == "research"
        assert rows[0]["corrected_type"] == "programming"


def test_rule_suggest_accept_writes_rule_with_source_stats(tmp_path):
    cfg = SimpleNamespace(db_path=tmp_path / "coach.db", data_dir=tmp_path)
    with Storage(cfg.db_path) as storage:
        for minute in range(3):
            storage.add_correction(
                f"2026-05-30T09:0{minute}",
                "myapp",
                "Main",
                "unknown",
                "programming",
            )

    with patch("aw_coach.cli.load_config", return_value=cfg):
        runner = CliRunner()
        result = runner.invoke(main, ["rule-suggest"], input="a\n")

    assert result.exit_code == 0
    assert "Pending rule suggestions" in result.output

    user_rules = tmp_path / "rules" / "user.yml"
    data = yaml.safe_load(user_rules.read_text(encoding="utf-8"))
    rule = data["rules"][0]
    assert rule["match_apps"] == ["myapp"]
    assert rule["default_type"] == "programming"
    assert rule["source"]["correction_count"] == 3
    assert rule["source"]["latest_corrected_at"]


def test_rule_suggest_edit_writes_edited_rule(tmp_path):
    cfg = SimpleNamespace(db_path=tmp_path / "coach.db", data_dir=tmp_path)
    with Storage(cfg.db_path) as storage:
        for minute in range(3):
            storage.add_correction(
                f"2026-05-30T09:0{minute}", "rawapp", "Main", "unknown", "admin"
            )

    with patch("aw_coach.cli.load_config", return_value=cfg):
        runner = CliRunner()
        result = runner.invoke(
            main,
            ["rule-suggest"],
            input="e\nCustom App\nwriting\n0.88\n",
        )

    assert result.exit_code == 0
    user_rules = tmp_path / "rules" / "user.yml"
    data = yaml.safe_load(user_rules.read_text(encoding="utf-8"))
    rule = data["rules"][0]
    assert rule["match_apps"] == ["Custom App"]
    assert rule["default_type"] == "writing"
    assert rule["confidence"] == 0.88


def test_rule_suggest_reject_hides_pending_suggestion(tmp_path):
    cfg = SimpleNamespace(db_path=tmp_path / "coach.db", data_dir=tmp_path)
    with Storage(cfg.db_path) as storage:
        for minute in range(3):
            storage.add_correction(
                f"2026-05-30T09:0{minute}",
                "rejectapp",
                "Main",
                "unknown",
                "admin",
            )

    with patch("aw_coach.cli.load_config", return_value=cfg):
        runner = CliRunner()
        result = runner.invoke(main, ["rule-suggest"], input="r\n")
        assert result.exit_code == 0

        result = runner.invoke(main, ["rule-suggest"])

    assert result.exit_code == 0
    assert "No pending rule suggestions" in result.output


def test_correct_last_records_real_activity(tmp_path):
    now = datetime.now()
    slices = [
        ActivitySlice(
            start=now - timedelta(minutes=20),
            end=now - timedelta(minutes=5),
            duration=900,
            is_afk=False,
            primary_app="Code",
            primary_title="main.py",
        )
    ]
    cfg = SimpleNamespace(db_path=tmp_path / "coach.db")

    with patch("aw_coach.cli.load_config", return_value=cfg), \
         patch.object(DataCollector, "__init__", lambda self, **kw: None), \
         patch.object(DataCollector, "fetch_range", return_value=slices):
        runner = CliRunner()
        result = runner.invoke(main, ["correct", "--last", "admin"])

    assert result.exit_code == 0
    assert "Code" in result.output

    with closing(sqlite3.connect(cfg.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM corrections").fetchone()
        assert row["app"] == "Code"
        assert row["title"] == "main.py"
        assert row["original_type"] == "programming"
        assert row["corrected_type"] == "admin"


def test_correct_time_records_real_activity_range(tmp_path):
    today = datetime.now().replace(hour=14, minute=0, second=0, microsecond=0)
    slices = [
        ActivitySlice(
            start=today,
            end=today + timedelta(minutes=20),
            duration=1200,
            is_afk=False,
            primary_app="Code",
            primary_title="main.py",
        ),
        ActivitySlice(
            start=today + timedelta(minutes=20),
            end=today + timedelta(minutes=30),
            duration=600,
            is_afk=True,
            primary_app="",
            primary_title="",
        ),
    ]
    cfg = SimpleNamespace(db_path=tmp_path / "coach.db")

    with patch("aw_coach.cli.load_config", return_value=cfg), \
         patch.object(DataCollector, "__init__", lambda self, **kw: None), \
         patch.object(DataCollector, "fetch_range", return_value=slices):
        runner = CliRunner()
        result = runner.invoke(main, ["correct", "--time", "14:00-15:00", "admin"])

    assert result.exit_code == 0
    assert "1 correction" in result.output

    with closing(sqlite3.connect(cfg.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("SELECT * FROM corrections").fetchall()
        assert len(rows) == 1
        assert rows[0]["app"] == "Code"
        assert rows[0]["original_type"] == "programming"
        assert rows[0]["corrected_type"] == "admin"


def test_url_prints_discovery_entry(tmp_path):
    discovery = tmp_path / ".serve-url"
    discovery.write_text("http://127.0.0.1:5601/?token=abc123\n", encoding="utf-8")
    cfg = SimpleNamespace(data_dir=tmp_path)
    with patch("aw_coach.cli.load_config", return_value=cfg):
        result = CliRunner().invoke(main, ["url"])
    assert result.exit_code == 0
    assert "http://127.0.0.1:5601/?token=abc123" in result.output


def test_url_without_running_server_errors(tmp_path):
    cfg = SimpleNamespace(data_dir=tmp_path)
    with patch("aw_coach.cli.load_config", return_value=cfg):
        result = CliRunner().invoke(main, ["url"])
    assert result.exit_code != 0
    assert "serve" in result.output


def _reclassify_config(tmp_path):
    return SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path / "reports",
        analysis=AnalysisConfig(),
        tasks=TasksConfig(enabled=False),
    )


def _reclassify_slices(day: date):
    start = datetime.combine(day, datetime.min.time()) + timedelta(hours=9)
    return [
        ActivitySlice(
            start,
            start + timedelta(hours=2),
            7200,
            False,
            "Code",
            "main.py",
            None,
        ),
    ]


def _run_reclassify(cfg, day: date, slices):
    with patch("aw_coach.cli.load_config", return_value=cfg), patch.object(
        DataCollector, "__init__", lambda self, **_kwargs: None
    ), patch.object(DataCollector, "fetch_range", return_value=slices):
        return CliRunner().invoke(
            main, ["reclassify", "--from", day.isoformat(), "--to", day.isoformat()]
        )


def test_reclassify_report_document_matches_disk_export(tmp_path):
    day = date(2020, 1, 2)
    cfg = _reclassify_config(tmp_path)

    result = _run_reclassify(cfg, day, _reclassify_slices(day))

    assert result.exit_code == 0, result.output
    report_path = cfg.reports_dir / "daily" / f"{day.isoformat()}.md"
    assert report_path.exists()
    with Storage(cfg.db_path) as storage:
        document = storage.get_report_document(report_key=f"daily:{day.isoformat()}")
        assert document is not None
        assert document["content_md"] == report_path.read_text(encoding="utf-8")
        assert document["current_origin"] == "generated"
        assert document["update_available"] is False


def test_reclassify_preserves_human_edited_report_as_candidate(tmp_path):
    day = date(2020, 1, 2)
    cfg = _reclassify_config(tmp_path)
    with Storage(cfg.db_path) as storage:
        document = storage.save_generated_report(
            report_key=f"daily:{day.isoformat()}",
            kind="daily",
            period_start=day.isoformat(),
            period_end=day.isoformat(),
            content_md="original generated",
            facts=[],
            source_fingerprint="fp-0",
        )
        storage.save_report_edit(
            document["id"],
            "human edited report",
            expected_version=document["version"],
        )

    result = _run_reclassify(cfg, day, _reclassify_slices(day))

    assert result.exit_code == 0, result.output
    assert "edited report preserved" in result.output
    with Storage(cfg.db_path) as storage:
        document = storage.get_report_document(report_key=f"daily:{day.isoformat()}")
        assert document["content_md"] == "human edited report"
        assert document["current_origin"] == "user"
        assert document["update_available"] is True
        assert document["candidate_revision"] is not None
    report_path = cfg.reports_dir / "daily" / f"{day.isoformat()}.md"
    assert report_path.read_text(encoding="utf-8") == "human edited report"


def test_repair_history_preserves_human_edited_report_as_candidate(tmp_path):
    day = date(2020, 1, 2)
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path / "reports",
        tasks=TasksConfig(enabled=True),
        vision=SimpleNamespace(min_confidence=0.55),
    )
    with Storage(cfg.db_path) as storage:
        document = storage.save_generated_report(
            report_key=f"daily:{day.isoformat()}",
            kind="daily",
            period_start=day.isoformat(),
            period_end=day.isoformat(),
            content_md="original generated",
            facts=[],
            source_fingerprint="fp-0",
        )
        storage.save_report_edit(
            document["id"],
            "human edited report",
            expected_version=document["version"],
        )

    with patch("aw_coach.cli.load_config", return_value=cfg), patch.object(
        DataCollector, "__init__", lambda self, **_kwargs: None
    ), patch(
        "aw_coach.day_snapshot.build_day_snapshot",
        return_value=_repair_snapshot(day),
    ), patch("aw_coach.cli.generate_html_dashboard", create=True), patch(
        "aw_coach.cli._upsert_repair_daily_event"
    ):
        result = CliRunner().invoke(
            main,
            ["repair-history", "--from", day.isoformat(), "--apply"],
        )

    assert result.exit_code == 0, result.output
    assert "edited report preserved" in result.output
    with Storage(cfg.db_path) as storage:
        document = storage.get_report_document(report_key=f"daily:{day.isoformat()}")
        assert document["content_md"] == "human edited report"
        assert document["current_origin"] == "user"
        assert document["update_available"] is True
    report_path = cfg.reports_dir / "daily" / f"{day.isoformat()}.md"
    assert report_path.read_text(encoding="utf-8") == "human edited report"


def _report_ai_config(tmp_path):
    return SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path / "reports",
        ai=AIConfig(
            backend="openai",
            openai=OpenAIConfig(api_key="test-key"),
        ),
    )


def _report_ai_analysis():
    return AnalysisResult(
        total_hours=1.0,
        effective_hours=1.0,
        deep_work_hours=0.0,
        focus_score=50,
        switch_count=1,
        activity_breakdown={"programming": 1.0},
        hourly_scores=[],
    )


def _run_report_with_ai(cfg, arguments):
    with (
        patch("aw_coach.cli.load_config", return_value=cfg),
        patch(
            "aw_coach.day_snapshot.build_day_snapshot",
            return_value=_report_day(cfg, _report_ai_analysis()),
        ),
        patch("aw_coach.cli._get_or_generate_daily_insights", return_value=[]),
        patch(
            "aw_coach.reports.documents.polish_facts",
            return_value="## 工作摘要（AI 润色）\n\n- 打磨后的结论",
        ),
    ):
        return CliRunner(mix_stderr=False).invoke(main, arguments)


def test_report_ai_polishes_daily_summary(tmp_path):
    cfg = _report_ai_config(tmp_path)

    result = _run_report_with_ai(cfg, ["report", "--ai", "2026-06-23"])

    assert result.exit_code == 0, result.output
    assert "打磨后的结论" in result.stdout
    assert "AI polish was constrained" in result.stderr


def test_report_full_deprecated_alias_matches_ai(tmp_path):
    ai_result = _run_report_with_ai(
        _report_ai_config(tmp_path), ["report", "--ai", "2026-06-23"]
    )
    full_result = _run_report_with_ai(
        _report_ai_config(tmp_path), ["report", "--full", "2026-06-23"]
    )

    assert ai_result.exit_code == 0, ai_result.output
    assert full_result.exit_code == 0, full_result.output
    assert "[WARNING] --full is deprecated; use --ai." in full_result.stderr
    assert "[WARNING]" not in ai_result.stderr
    assert "打磨后的结论" in full_result.stdout
    assert full_result.stdout == ai_result.stdout


def _weekly_config(tmp_path):
    return SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path / "reports",
        ai=SimpleNamespace(backend="rule_only"),
    )


def _run_weekly(cfg, arguments, *, mix_stderr=True):
    analysis = AnalysisResult(
        total_hours=1.0,
        effective_hours=1.0,
        deep_work_hours=0.5,
        focus_score=60,
        switch_count=2,
        activity_breakdown={"programming": 1.0},
        hourly_scores=[],
    )
    with patch("aw_coach.cli.load_config", return_value=cfg), patch(
        "aw_coach.cli._get_weekly_analyses", return_value=[analysis]
    ):
        return CliRunner(mix_stderr=mix_stderr).invoke(main, arguments)


def test_weekly_loader_fetches_one_range_and_splits_cross_midnight_slice():
    start = datetime(2026, 7, 20, 23, 30)
    cross_midnight = ActivitySlice(
        start=start,
        end=start + timedelta(hours=1),
        duration=3600,
        is_afk=False,
        primary_app="Code",
        primary_title="main.py",
        web_url=None,
    )

    class Collector:
        def __init__(self):
            self.calls = []

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return None

        def fetch_range(self, range_start, range_end):
            self.calls.append((range_start, range_end))
            return [cross_midnight]

    collector = Collector()
    config = Config(tasks=TasksConfig(enabled=False))
    with patch("aw_coach.collector.DataCollector", return_value=collector):
        results = _get_weekly_analyses(date(2026, 7, 20), config)

    assert len(collector.calls) == 1
    assert [item.report_date for item in results] == [
        date(2026, 7, 20),
        date(2026, 7, 21),
    ]
    assert [item.total_hours for item in results] == pytest.approx([0.5, 0.5])


def test_weekly_start_selects_requested_week(tmp_path):
    result = _run_weekly(_weekly_config(tmp_path), ["weekly", "--start", "2026-06-23"])

    assert result.exit_code == 0, result.output
    assert "2026-06-23" in result.output


def test_weekly_start_rejects_invalid_date(tmp_path):
    result = _run_weekly(
        _weekly_config(tmp_path), ["weekly", "--start", "not-a-date"]
    )

    assert result.exit_code == 2
    assert "must be an ISO date" in result.output


def test_weekly_full_shows_deprecation_warning(tmp_path):
    result = _run_weekly(
        _weekly_config(tmp_path),
        ["weekly", "--full", "--start", "2026-06-23"],
        mix_stderr=False,
    )

    assert result.exit_code == 0, result.output
    assert "[WARNING] --full is deprecated; use --ai." in result.stderr
