from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from aw_coach.collector import ActivitySlice
from aw_coach.config import (
    CURRENT_SCREENSHOT_CONSENT_VERSION,
    AnalysisConfig,
    CostConfig,
    ScreenshotConfig,
    VisionConfig,
)
from aw_coach.storage import Storage
from aw_coach.web.data import DashboardDataService


class FakeCollector:
    def __init__(self, slices, **_kwargs):
        self.slices = slices

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def fetch_range(self, _start, _end):
        return self.slices


def _service(tmp_path):
    start = datetime.fromisoformat("2026-07-15T09:00:00+08:00")
    slices = [
        ActivitySlice(
            start=start,
            end=start + timedelta(minutes=20),
            duration=1200,
            is_afk=False,
            primary_app="Code",
            primary_title="dashboard_data.py",
            task_id="aw-coach:v2",
            task_label="迁移新版 UI",
        ),
        ActivitySlice(
            start=start + timedelta(minutes=21),
            end=start + timedelta(minutes=25),
            duration=240,
            is_afk=False,
            primary_app="Chrome",
            primary_title="ActivityWatch documentation",
        ),
    ]
    db_path = tmp_path / "coach.db"
    with Storage(db_path) as storage:
        storage.save_screenshot_event(
            timestamp=(start + timedelta(minutes=10)).isoformat(),
            app="Code",
            title="dashboard_data.py",
            activity_type="programming",
            confidence=0.9,
            trigger_reason="periodic_10min",
            diff_ratio=0.3,
            content_type="code",
            brightness=0.5,
            ocr_text=None,
            vision_json={
                "category": "开发",
                "task_label": "迁移新版 UI",
                "project_hint": "aw-coach",
                "summary": "正在接入真实工作阶段",
                "visible_text": ["dashboard_data.py"],
                "ui_entities": ["DashboardDataService"],
                "confidence": 0.91,
                "concerns": [],
                "raw_response": '{"summary":"正在接入真实工作阶段"}',
            },
            vision_status="ok",
            state_snapshot_id=None,
        )
        storage.save_screenshot_event(
            timestamp=(start + timedelta(minutes=15)).isoformat(),
            app="Code",
            title="dashboard_data.py",
            activity_type="programming",
            confidence=0.9,
            trigger_reason="periodic_10min",
            diff_ratio=0.1,
            content_type="code",
            brightness=0.5,
            ocr_text=None,
            vision_json={"raw_response": "not valid json"},
            vision_status="failed",
            vision_error_code="timeout",
            vision_latency_ms=90001,
            vision_request_id="request-timeout",
            state_snapshot_id=None,
        )
    config = SimpleNamespace(
        db_path=db_path,
        analysis=AnalysisConfig(),
        cost=CostConfig(),
        screenshot=ScreenshotConfig(
            enabled=True,
            consent_version=CURRENT_SCREENSHOT_CONSENT_VERSION,
        ),
        vision=VisionConfig(enabled=True, api_key="test"),
    )
    return DashboardDataService(
        config,
        collector_factory=lambda **kwargs: FakeCollector(slices, **kwargs),
        cache_seconds=0,
    )


def test_dashboard_data_exposes_overview_stage_evidence_and_pagination(tmp_path):
    service = _service(tmp_path)

    day = service.get_day("2026-07-15")

    assert day["counts"]["stages"] == 2
    assert day["counts"]["raw_events"] == 2
    assert len(day["content_version"]) == 64
    assert day["status"]["state"] == "ready"
    assert day["status"]["raw_images_persisted"] is False
    assert day["status"]["visual"] == {
        "interval_minutes": 10,
        "timeout_seconds": 90,
        "attempts": 2,
        "succeeded": 1,
        "failed": 1,
        "pending": 0,
        "blocked": 0,
        "latest_attempt_at": "2026-07-15T09:15:00+08:00",
        "latest_success_at": "2026-07-15T09:10:00+08:00",
        "earliest_next_attempt_at": None,
        "last_error": {
            "timestamp": "2026-07-15T09:15:00+08:00",
            "code": "timeout",
            "http_status": None,
            "latency_ms": 90001,
            "request_id": "request-timeout",
        },
    }
    assert day["visual_attempts"][-1]["error_code"] == "timeout"
    assert day["visual_attempts"][-1]["request_id"] == "request-timeout"
    failed_detail = service.get_visual_attempt(2, "2026-07-15")
    assert failed_detail["attempt"]["error_code"] == "timeout"
    assert failed_detail["attempt"]["raw_response"] == "not valid json"
    assert day["stages"][0]["summary"] == "正在接入真实工作阶段"
    assert day["stages"][0]["visual_observations"] == [
        {
            "time": "09:10",
            "activity": "",
            "summary": "正在接入真实工作阶段",
            "category": "开发",
            "task_label": "迁移新版 UI",
            "project_hint": "aw-coach",
            "confidence": 0.91,
        }
    ]
    assert "_source_refs" not in day["stages"][0]

    detail = service.get_stage(day["stages"][0]["id"], "2026-07-15")
    assert detail["evidence"]["visual"][0]["summary"] == "正在接入真实工作阶段"
    assert detail["evidence"]["visual"][0]["visible_text"] == [
        "dashboard_data.py"
    ]
    assert detail["evidence"]["visual"][0]["raw_response"] == (
        '{"summary":"正在接入真实工作阶段"}'
    )
    assert detail["evidence"]["windows"][0]["app"] == "Code"
    assert detail["privacy"]["raw_image_persisted"] is False

    first_page = service.get_raw_events("2026-07-15", limit=1)
    assert len(first_page["items"]) == 1
    assert first_page["next_cursor"] == "1"
    second_page = service.get_raw_events(
        "2026-07-15", cursor=first_page["next_cursor"], limit=1
    )
    assert len(second_page["items"]) == 1
    assert second_page["next_cursor"] is None


def test_dashboard_data_raw_rows_link_to_stages(tmp_path):
    service = _service(tmp_path)

    day = service.get_day("2026-07-15")
    stage_ids = {stage["id"] for stage in day["stages"]}
    rows = service.get_raw_events("2026-07-15", limit=10)["items"]

    assert len(rows) == 2
    assert rows[0]["app"] == "Code"
    assert rows[0]["stage_id"] in stage_ids
    assert rows[1]["app"] == "Chrome"
    assert rows[1]["stage_id"] in stage_ids


def test_dashboard_content_version_changes_only_with_content(tmp_path):
    service = _service(tmp_path)

    first = service.get_day("2026-07-15")
    same_content = service.get_day("2026-07-15")
    assert first["content_version"] == same_content["content_version"]

    with Storage(service.config.db_path) as storage:
        storage.save_screenshot_event(
            timestamp="2026-07-15T09:18:00+08:00",
            app="Code",
            title="changed.py",
            activity_type="programming",
            confidence=0.8,
            trigger_reason="interval",
            diff_ratio=0.2,
            content_type="editing",
            brightness=0.5,
            ocr_text=None,
            vision_json=None,
            vision_status="failed",
            state_snapshot_id=None,
        )

    changed = service.get_day("2026-07-15")
    assert changed["content_version"] != first["content_version"]


def test_dashboard_data_key_correction_and_undo_round_trip(tmp_path):
    service = _service(tmp_path)
    stage = service.get_day("2026-07-15")["stages"][1]

    keyed = service.set_stage_key(stage["id"], "2026-07-15", True, 0)
    assert keyed["annotation"]["version"] == 1

    action = service.correct_stage(
        stage["id"],
        "2026-07-15",
        "admin",
        "event",
        1,
    )["action"]
    corrected = next(
        item
        for item in service.get_day("2026-07-15")["stages"]
        if item["id"] == stage["id"]
    )
    assert corrected["activity_type"] == "admin"
    assert corrected["is_key"] is True

    assert service.undo_correction(action["id"])["status"] == "undone"
    restored = next(
        item
        for item in service.get_day("2026-07-15")["stages"]
        if item["id"] == stage["id"]
    )
    assert restored["activity_type"] != "admin"
    assert restored["is_key"] is True
