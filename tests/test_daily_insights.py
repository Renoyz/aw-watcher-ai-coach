"""Tests for daily background insights."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from aw_coach.analyzer import AnalysisResult
from aw_coach.daily_insights import generate_daily_insights, render_daily_insights
from aw_coach.storage import Storage
from aw_coach.task_models import TaskEvidence, TaskSession


def _analysis(**kwargs):
    defaults = dict(
        total_hours=2.0,
        effective_hours=1.5,
        deep_work_hours=0.5,
        focus_score=60,
        switch_count=5,
        activity_breakdown={"programming": 0.5, "research": 1.0},
        hourly_scores=[],
    )
    defaults.update(kwargs)
    return AnalysisResult(**defaults)


def _save_session(storage, **kwargs):
    defaults = dict(
        task_id="aw-coach:main",
        label="main.py",
        project="aw-coach",
        intent="implement",
        started_at=datetime(2026, 6, 23, 9, 0),
        ended_at=datetime(2026, 6, 23, 9, 30),
        accumulated_sec=1800,
        outcome="progressed",
        confidence=0.8,
    )
    defaults.update(kwargs)
    storage.upsert_task_session(TaskSession(**defaults))


def test_fragmented_main_task_insight(tmp_path):
    storage = Storage(tmp_path / "coach.db")
    start = datetime(2026, 6, 23, 9, 0)
    for idx in range(4):
        _save_session(
            storage,
            started_at=start + timedelta(minutes=idx * 20),
            ended_at=start + timedelta(minutes=idx * 20 + 15),
            accumulated_sec=900,
        )

    insights = generate_daily_insights(date(2026, 6, 23), storage)

    assert any(item.kind == "fragmented_main_task" for item in insights)
    assert any("恢复成本" in item.title for item in insights)


def test_misleading_deep_work_gap_becomes_blind_spot(tmp_path):
    storage = Storage(tmp_path / "coach.db")
    start = datetime(2026, 6, 23, 9, 0)
    for idx in range(8):
        _save_session(
            storage,
            task_id=f"aw-coach:task-{idx % 3}",
            label=f"task-{idx % 3}",
            started_at=start + timedelta(minutes=idx * 25),
            ended_at=start + timedelta(minutes=idx * 25 + 18),
            accumulated_sec=1080,
        )

    insights = generate_daily_insights(
        date(2026, 6, 23),
        storage,
        _analysis(effective_hours=4.0, deep_work_hours=0.0),
    )

    assert any(item.kind == "misleading_deep_work_gap" for item in insights)
    item = next(item for item in insights if item.kind == "misleading_deep_work_gap")
    assert "没有推进" in item.title
    assert item.evidence


def test_external_state_blind_spot(tmp_path):
    storage = Storage(tmp_path / "coach.db")
    _save_session(
        storage,
        task_id="github:actions",
        label="GitHub Actions runner billing",
        intent="debug",
        accumulated_sec=2400,
    )
    _save_session(
        storage,
        task_id="ci:pytest",
        label="pytest and ruff CI failure",
        intent="test",
        started_at=datetime(2026, 6, 23, 10, 0),
        ended_at=datetime(2026, 6, 23, 10, 30),
        accumulated_sec=1800,
    )

    insights = generate_daily_insights(date(2026, 6, 23), storage)

    assert any(item.kind == "external_state_blind_spot" for item in insights)


def test_recovery_cost_insight(tmp_path):
    storage = Storage(tmp_path / "coach.db")
    _save_session(
        storage,
        task_id="meeting:sync",
        label="daily sync",
        intent="meeting",
        started_at=datetime(2026, 6, 23, 10, 0),
        ended_at=datetime(2026, 6, 23, 10, 30),
        accumulated_sec=1800,
    )
    _save_session(
        storage,
        task_id="aw-coach:main",
        label="main.py",
        intent="implement",
        started_at=datetime(2026, 6, 23, 11, 0),
        ended_at=datetime(2026, 6, 23, 11, 30),
        accumulated_sec=1800,
    )

    insights = generate_daily_insights(date(2026, 6, 23), storage)

    assert any(item.kind == "recovery_cost" for item in insights)


def test_pseudo_progress_insight(tmp_path):
    storage = Storage(tmp_path / "coach.db")
    _save_session(
        storage,
        task_id="research:memory",
        label="memory research",
        intent="research",
        started_at=datetime(2026, 6, 23, 9, 0),
        ended_at=datetime(2026, 6, 23, 10, 10),
        accumulated_sec=4200,
    )
    _save_session(
        storage,
        task_id="aw-coach:main",
        label="main.py",
        intent="implement",
        started_at=datetime(2026, 6, 23, 10, 15),
        ended_at=datetime(2026, 6, 23, 10, 35),
        accumulated_sec=1200,
    )

    insights = generate_daily_insights(
        date(2026, 6, 23),
        storage,
        _analysis(focus_confidence="medium"),
    )

    assert any(item.kind == "pseudo_progress" for item in insights)


def test_unknown_time_is_not_counted_as_research(tmp_path):
    storage = Storage(tmp_path / "coach.db")
    _save_session(
        storage,
        task_id="unknown:block",
        label="unknown",
        project=None,
        intent="unknown",
        accumulated_sec=5400,
    )

    insights = generate_daily_insights(
        date(2026, 6, 23),
        storage,
        _analysis(
            activity_breakdown={"unknown": 1.5, "programming": 0.2},
            focus_confidence="medium",
        ),
    )

    assert not any(item.kind == "pseudo_progress" for item in insights)


def test_productive_closure_insight(tmp_path):
    storage = Storage(tmp_path / "coach.db")
    storage.upsert_task_session(
        TaskSession(
            task_id="aw-coach:ledger",
            label="task ledger",
            project="aw-coach",
            intent="implement",
            started_at=datetime(2026, 6, 23, 9, 0),
            ended_at=datetime(2026, 6, 23, 10, 0),
            accumulated_sec=3600,
            evidence=[TaskEvidence("git", "feature/task-ledger", 0.8)],
            source={"git_branch": "feature/task-ledger"},
        )
    )

    insights = generate_daily_insights(date(2026, 6, 23), storage)

    assert any(item.kind == "productive_closure" for item in insights)


def test_ignored_prompt_insight(tmp_path):
    storage = Storage(tmp_path / "coach.db")
    for idx in range(3):
        storage._conn.execute(
            "INSERT INTO delivery_log (timestamp, kind, channel, status) "
            "VALUES (?, ?, ?, ?)",
            (f"2026-06-23T1{idx}:00:00", "task_confirm", "inbox", "sent"),
        )
    storage._conn.commit()
    _save_session(storage)

    insights = generate_daily_insights(date(2026, 6, 23), storage)

    assert any(item.kind == "ignored_prompt" for item in insights)


def test_render_daily_insights_omits_empty_section():
    assert render_daily_insights([]) == ""


def test_render_daily_insights_uses_diagnostic_shape():
    rendered = render_daily_insights([
        {
            "date": "2026-06-23",
            "kind": "misleading_deep_work_gap",
            "title": "不要把今天误判成没有推进",
            "body": "有效工作不低，但无打断深潜很低。",
            "evidence": [{
                "effective_hours": 4.0,
                "deep_hours": 0.0,
                "top5_share": 0.9,
                "sessions_per_hour": 8.0,
            }],
            "suggestion": "先看主任务是否形成闭环。",
        }
    ])

    assert "## 今日盲区与下一步" in rendered
    assert "观察：" in rendered
    assert "证据：" in rendered
    assert "下一步：" in rendered


def test_screenshot_context_from_only_screenshot_events(tmp_path):
    class DummyStorage:
        def get_task_timeline(self, day):
            return []

        def get_recent_delivery_logs(self, limit=30):
            return []

        def get_screenshot_events(self, day):
            return [
                {
                    "timestamp": "2026-06-23T10:15:00",
                    "app": "vscode",
                    "title": "main.py",
                    "activity_type": "implement",
                    "trigger_reason": "same_title_30min",
                    "content_type": "scrolling",
                    "diff_ratio": 0.12345,
                    "confidence": 0.9123,
                    "ocr_text": "Open code window with function main",
                }
            ]

    storage = DummyStorage()
    insights = generate_daily_insights(date(2026, 6, 23), storage)
    assert len(insights) == 1
    assert insights[0].kind == "screenshot_context"


def test_screenshot_evidence_is_metadata_only_and_snippet_limited(tmp_path):
    long_ocr = "A" * 200

    class DummyStorage:
        def get_task_timeline(self, day):
            return []

        def get_recent_delivery_logs(self, limit=30):
            return []

        def get_screenshot_events(self, day):
            return [
                {
                    "timestamp": "2026-06-23T10:15:00",
                    "app": "vscode",
                    "title": "main.py",
                    "activity_type": "implement",
                    "trigger_reason": "same_title_30min",
                    "content_type": "scrolling",
                    "diff_ratio": "0.412",
                    "confidence": "0.89",
                    "ocr_text": long_ocr,
                    "image_path": "/tmp/secret.png",
                    "raw_image": b"abc",
                }
            ]

    storage = DummyStorage()
    insights = generate_daily_insights(date(2026, 6, 23), storage)
    evidence = insights[0].evidence[0]

    assert set(evidence.keys()) <= {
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
    assert len(evidence["ocr_text"]) <= 120
    assert evidence["ocr_text"] == long_ocr[:120]


def test_render_daily_insights_displays_screenshot_context():
    report = render_daily_insights(
        [
            {
                "date": "2026-06-23",
                "kind": "screenshot_context",
                "title": "Visual context signals detected",
                "body": "Visual context captured for 1 event(s)",
                "evidence": [
                    {
                        "time": "10:15",
                        "app": "vscode",
                        "title": "main.py",
                        "content_type": "scrolling",
                        "ocr_text": "Open code window with function main",
                    }
                ],
                "suggestion": "",
                "severity": 0.2,
                "confidence": 0.7,
            }
        ]
    )

    assert "vscode / main.py" in report
    assert "Open code window with function main" in report
    assert "10:15" in report


def test_screenshot_context_keeps_session_insights(tmp_path):
    storage = Storage(tmp_path / "coach.db")
    start = datetime(2026, 6, 23, 9, 0)
    for idx in range(4):
        _save_session(
            storage,
            started_at=start + timedelta(minutes=idx * 20),
            ended_at=start + timedelta(minutes=idx * 20 + 15),
            accumulated_sec=900,
        )

    storage.get_screenshot_events = lambda day: [
        {
            "timestamp": "2026-06-23T10:15:00",
            "app": "vscode",
            "title": "main.py",
            "activity_type": "implement",
            "trigger_reason": "same_title_30min",
            "content_type": "scrolling",
            "diff_ratio": 0.12345,
            "confidence": 0.91,
        }
    ]
    insights = generate_daily_insights(date(2026, 6, 23), storage)

    kinds = {item.kind for item in insights}
    assert "fragmented_main_task" in kinds
    assert "screenshot_context" in kinds
