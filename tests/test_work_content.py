"""Work-content extraction, persistence, and fallback summarization."""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from unittest.mock import patch

from aw_coach.storage import Storage
from aw_coach.task_models import TaskSession, WorkContent


def _event(timestamp: str, *, app: str = "Code", title: str = "main.py", ocr: str = ""):
    return {
        "id": 1,
        "timestamp": timestamp,
        "app": app,
        "title": title,
        "activity_type": "programming",
        "confidence": 0.8,
        "trigger_reason": "interval",
        "content_type": "editing",
        "ocr_text": ocr,
    }


def test_work_content_round_trip_preserves_public_fields() -> None:
    item = WorkContent(
        date="2026-07-05",
        task_id="repo:aw-coach",
        title="Implement report",
        project="aw-coach",
        started_at="2026-07-05T09:00:00+08:00",
        ended_at="2026-07-05T09:45:00+08:00",
        duration_sec=2700,
        intent="implement",
        summary="Implemented report output",
        outcome="progressed",
        next_step="Run tests",
        confidence=0.9,
        evidence=[{"app": "Code", "ocr_snippet": "pytest"}],
        source_version=1,
    )

    assert WorkContent.from_dict(item.to_dict()) == item


def test_extractor_prefers_task_sessions_and_bounds_ocr() -> None:
    from aw_coach.work_content_extractor import extract_work_content_from_screenshot_events

    session = TaskSession(
        task_id="repo:aw-coach",
        label="Implement report",
        project="aw-coach",
        intent="implement",
        started_at=datetime.fromisoformat("2026-07-05T09:00:00+08:00"),
        ended_at=datetime.fromisoformat("2026-07-05T10:00:00+08:00"),
        accumulated_sec=3600,
        confidence=0.9,
    )
    events = [
        _event("2026-07-05T09:05:00+08:00", ocr="alpha " * 80),
        _event("2026-07-05T09:15:00+08:00", title="tests.py", ocr="pytest"),
    ]

    items = extract_work_content_from_screenshot_events(
        events, task_sessions=[session.to_dict()]
    )

    assert len(items) == 1
    assert items[0].task_id == "repo:aw-coach"
    assert items[0].title == "Implement report"
    assert items[0].duration_sec == 3600
    assert len(items[0].evidence) == 2
    assert len(items[0].evidence[0]["ocr_snippet"]) <= 120
    assert "ocr_text" not in items[0].evidence[0]


def test_extractor_clusters_unmatched_events_by_app_title_and_gap() -> None:
    from aw_coach.work_content_extractor import extract_work_content_from_screenshot_events

    events = [
        _event("2026-07-05T09:00:00+08:00"),
        _event("2026-07-05T09:10:00+08:00"),
        _event("2026-07-05T09:30:00+08:00"),
        _event("2026-07-05T09:35:00+08:00", app="Browser", title="Docs"),
    ]

    items = extract_work_content_from_screenshot_events(events, task_sessions=[])

    assert len(items) == 3
    assert items[0].duration_sec == 600
    assert items[0].task_id.startswith("work-content:")
    assert items[0].task_id != items[1].task_id


def test_extractor_clips_cross_midnight_session_to_event_day() -> None:
    from aw_coach.work_content_extractor import extract_work_content_from_screenshot_events

    session = TaskSession(
        task_id="repo:overnight",
        label="Overnight work",
        project="aw-coach",
        intent="implement",
        started_at=datetime.fromisoformat("2026-07-04T23:30:00+08:00"),
        ended_at=datetime.fromisoformat("2026-07-05T00:30:00+08:00"),
        accumulated_sec=3600,
        confidence=0.9,
    )

    items = extract_work_content_from_screenshot_events(
        [_event("2026-07-05T00:05:00+08:00")],
        task_sessions=[session],
    )

    assert items[0].date == "2026-07-05"
    assert items[0].started_at == "2026-07-05T00:00:00+08:00"
    assert items[0].ended_at == "2026-07-05T00:30:00+08:00"
    assert items[0].duration_sec == 1800


def test_storage_persists_work_content_and_source_state(tmp_path) -> None:
    item = WorkContent(
        date="2026-07-05",
        task_id="repo:aw-coach",
        title="Implement report",
        project="aw-coach",
        started_at="2026-07-05T09:00:00+08:00",
        ended_at="2026-07-05T10:00:00+08:00",
        duration_sec=3600,
        intent="implement",
        summary="Implemented report output",
        outcome="progressed",
        next_step="Run tests",
        confidence=0.9,
        evidence=[{"app": "Code", "ocr_snippet": "pytest"}],
        source_version=1,
    )

    with Storage(tmp_path / "coach.db") as storage:
        storage.replace_work_content_items_for_day(
            "2026-07-05",
            [item],
            source_event_count=2,
            source_event_max_id=7,
            source_fingerprint="fingerprint-1",
        )
        rows = storage.get_work_content_items_for_day("2026-07-05")
        assert rows[0]["summary"] == "Implemented report output"
        assert rows[0]["evidence"][0]["ocr_snippet"] == "pytest"
        assert storage.get_work_content_source_state("2026-07-05") == {
            "source_version": 1,
            "source_event_count": 2,
            "source_event_max_id": 7,
            "source_fingerprint": "fingerprint-1",
        }
        storage.delete_work_content_items_for_day("2026-07-05")
        assert storage.get_work_content_items_for_day("2026-07-05") == []


def test_pipeline_invalidates_cache_when_screenshot_source_changes() -> None:
    from aw_coach.work_content_pipeline import get_or_generate_work_content

    class FakeStorage:
        def __init__(self):
            self.replaced = []

        def get_screenshot_source_state(self, _day):
            return {"source_event_count": 1, "source_event_max_id": 9}

        def get_work_content_source_state(self, _day):
            return {"source_version": 1, "source_event_count": 1, "source_event_max_id": 8}

        def get_work_content_items_for_day(self, _day):
            return [{"summary": "stale"}]

        def get_screenshot_events(self, _day, limit=1000):
            return [_event("2026-07-05T09:00:00+08:00") | {"id": 9}]

        def get_task_sessions_for_day(self, _day):
            return []

        def replace_work_content_items_for_day(self, day, items, **source):
            self.replaced.append((day, items, source))

        def delete_work_content_items_for_day(self, _day):
            pass

    storage = FakeStorage()
    rows = get_or_generate_work_content(storage, date(2026, 7, 5))

    assert rows[0]["summary"] == "main.py"
    assert storage.replaced


def test_pipeline_invalidates_cache_when_task_sessions_change(tmp_path) -> None:
    from aw_coach.work_content_pipeline import get_or_generate_work_content

    with Storage(tmp_path / "coach.db") as storage:
        storage.save_screenshot_event(
            timestamp="2026-07-05T09:05:00+08:00",
            app="Code",
            title="main.py",
            activity_type="programming",
            confidence=0.8,
            trigger_reason="interval",
            diff_ratio=0.2,
            content_type="editing",
            brightness=0.5,
            ocr_text="pytest",
            state_snapshot_id=None,
        )
        initial = get_or_generate_work_content(storage, date(2026, 7, 5))
        storage.replace_task_sessions_for_day(
            "2026-07-05",
            [
                TaskSession(
                    task_id="repo:aw-coach",
                    label="New task session",
                    project="aw-coach",
                    intent="implement",
                    started_at=datetime.fromisoformat(
                        "2026-07-05T09:00:00+08:00"
                    ),
                    ended_at=datetime.fromisoformat(
                        "2026-07-05T10:00:00+08:00"
                    ),
                    accumulated_sec=3600,
                    confidence=0.9,
                )
            ],
        )
        refreshed = get_or_generate_work_content(storage, date(2026, 7, 5))

    assert initial[0]["title"] == "main.py"
    assert refreshed[0]["title"] == "New task session"


def test_pipeline_invalidates_cache_when_enrichment_profile_changes(tmp_path) -> None:
    from aw_coach.work_content_pipeline import get_or_generate_work_content

    config = SimpleNamespace(
        ai=SimpleNamespace(
            backend="openai",
            openai=SimpleNamespace(
                api_key="test-key",
                base_url="https://example.invalid/v1",
                model="test-model",
            ),
        )
    )
    with Storage(tmp_path / "coach.db") as storage:
        storage.save_screenshot_event(
            timestamp="2026-07-05T09:05:00+08:00",
            app="Code",
            title="main.py",
            activity_type="programming",
            confidence=0.8,
            trigger_reason="interval",
            diff_ratio=0.2,
            content_type="editing",
            brightness=0.5,
            ocr_text="pytest",
            state_snapshot_id=None,
        )
        get_or_generate_work_content(storage, date(2026, 7, 5))
        with patch(
            "aw_coach.work_content_pipeline._backend_and_cost",
            return_value=(None, None, True),
        ) as backend_factory:
            get_or_generate_work_content(
                storage,
                date(2026, 7, 5),
                config=config,
            )
            get_or_generate_work_content(
                storage,
                date(2026, 7, 5),
                config=config,
            )

    assert backend_factory.call_count == 1


def test_llm_summary_tracks_cost_and_preserves_stable_fields() -> None:
    from aw_coach.work_content_summary import finalize_work_content_items

    item = WorkContent(
        date="2026-07-05",
        task_id="repo:aw-coach",
        title="main.py",
        project="aw-coach",
        started_at="2026-07-05T09:00:00+08:00",
        ended_at="2026-07-05T09:30:00+08:00",
        duration_sec=1800,
        intent="implement",
        evidence=[{"app": "Code", "ocr_snippet": "pytest"}],
    )

    class Backend:
        model = "test-model"

        def estimate_cost(self, operation, count):
            return 0.01

        def chat_completion(self, **_kwargs):
            return {
                "choices": [{"message": {"content": (
                    '{"items":[{"index":0,"summary":"Implemented tests",'
                    '"outcome":"progressed","next_step":"Run pytest",'
                    '"intent":"implement"}]}'
                )}}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10},
            }

    class Cost:
        calls = []

        def can_use_llm(self, _estimated):
            return True

        def track_call(self, *args):
            self.calls.append(args)

    cost = Cost()
    result = finalize_work_content_items([item], Backend(), cost_controller=cost)[0]

    assert result.summary == "Implemented tests"
    assert result.task_id == item.task_id
    assert result.evidence == item.evidence
    assert cost.calls == [("test-model", 20, 10, "work_content_summary")]


def test_llm_max_tokens_scales_with_item_count() -> None:
    from aw_coach.work_content_summary import finalize_work_content_items

    def make_item(index: int) -> WorkContent:
        return WorkContent(
            date="2026-07-05",
            task_id=f"repo:task-{index}",
            title=f"task {index}",
            project="aw-coach",
            started_at=f"2026-07-05T09:{index:02d}:00+08:00",
            ended_at=f"2026-07-05T09:{index:02d}:30+08:00",
            duration_sec=30,
            intent="implement",
        )

    class Backend:
        model = "test-model"

        def __init__(self):
            self.kwargs_seen = {}

        def chat_completion(self, **kwargs):
            self.kwargs_seen.update(kwargs)
            return '{"items":[]}'

    single = Backend()
    finalize_work_content_items([make_item(0)], single)
    assert single.kwargs_seen["max_tokens"] == 700

    many = Backend()
    finalize_work_content_items([make_item(i) for i in range(20)], many)
    assert many.kwargs_seen["max_tokens"] == 3200


def test_malformed_llm_response_is_costed_then_falls_back() -> None:
    from aw_coach.work_content_summary import finalize_work_content_items

    item = WorkContent(
        date="2026-07-05",
        task_id="unknown:test",
        title="main.py",
        project=None,
        started_at="2026-07-05T09:00:00+08:00",
        ended_at="2026-07-05T09:10:00+08:00",
        duration_sec=600,
    )

    class Backend:
        model = "test-model"

        def chat_completion(self, **_kwargs):
            return "not json"

    class Cost:
        calls = []

        def can_use_llm(self, _estimated):
            return True

        def track_call(self, *args):
            self.calls.append(args)

    cost = Cost()
    result = finalize_work_content_items([item], Backend(), cost_controller=cost)[0]

    assert result.summary == "main.py"
    assert cost.calls and cost.calls[0][-1] == "work_content_summary"


def test_rule_summary_merges_repeated_semantic_work_and_uses_visual_summary() -> None:
    from aw_coach.work_content_summary import finalize_work_content_items

    items = [
        WorkContent(
            date="2026-07-05",
            task_id=f"repo:aw-coach:{index}",
            title="aw-coach branch",
            project="aw-coach",
            started_at=f"2026-07-05T{9 + index:02d}:00:00+08:00",
            ended_at=f"2026-07-05T{9 + index:02d}:20:00+08:00",
            duration_sec=1200,
            confidence=0.9,
            evidence=[
                {
                    "vision_task_label": "日报聚合",
                    "vision_summary": "合并日报中重复的工作片段",
                    "vision_confidence": 0.9,
                }
            ],
        )
        for index in range(2)
    ]

    result = finalize_work_content_items(items, rule_only=True)

    assert len(result) == 1
    assert result[0].title == "日报聚合"
    assert result[0].summary == "合并日报中重复的工作片段"
    assert result[0].duration_sec == 2400
    assert result[0].outcome == ""
    assert result[0].next_step == ""


def test_extractor_excludes_blank_screen_events() -> None:
    from aw_coach.work_content_extractor import extract_work_content_from_screenshot_events

    event = _event("2026-07-05T09:00:00+08:00")
    event.update(
        brightness=0.0,
        vision_status="ok",
        vision={"screen_state": "blank", "confidence": 0.9},
    )

    assert extract_work_content_from_screenshot_events([event]) == []


def test_prompt_only_contains_bounded_ocr_snippet() -> None:
    from aw_coach.work_content_summary import build_work_content_prompt

    raw = "sensitive " * 100
    item = WorkContent(
        date="2026-07-05",
        task_id="unknown:test",
        title="main.py",
        project=None,
        started_at="2026-07-05T09:00:00+08:00",
        ended_at="2026-07-05T09:10:00+08:00",
        duration_sec=600,
        evidence=[{"ocr_text": raw, "raw_image_path": "secret.png"}],
    )

    prompt = build_work_content_prompt([item])

    assert raw not in prompt
    assert "raw_image_path" not in prompt
    assert "ocr_snippet" in prompt


def test_task_content_cli_outputs_json(tmp_path, monkeypatch) -> None:
    import json
    from types import SimpleNamespace

    from click.testing import CliRunner

    from aw_coach.cli import main

    db_path = tmp_path / "coach.db"
    with Storage(db_path) as storage:
        storage.save_screenshot_event(
            timestamp="2026-07-05T09:00:00+08:00",
            app="Code",
            title="main.py",
            activity_type="programming",
            confidence=0.9,
            trigger_reason="interval",
            diff_ratio=0.2,
            content_type="editing",
            brightness=0.5,
            ocr_text="pytest",
            state_snapshot_id=None,
        )
    config = SimpleNamespace(
        db_path=db_path,
        ai=SimpleNamespace(backend="rule_only"),
    )
    monkeypatch.setattr("aw_coach.cli.load_config", lambda: config)

    result = CliRunner().invoke(main, ["task", "content", "2026-07-05", "--json"])

    assert result.exit_code == 0, result.exception
    payload = json.loads(result.output)
    assert payload[0]["summary"] == "main.py"
