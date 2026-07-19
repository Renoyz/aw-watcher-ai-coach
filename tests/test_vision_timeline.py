from __future__ import annotations

from datetime import datetime, timedelta

from aw_coach.collector import ActivitySlice
from aw_coach.rules.engine import RuleResult
from aw_coach.vision_timeline import build_visual_timeline


def test_build_visual_timeline_merges_adjacent_same_activity():
    events = [
        {
            "timestamp": "2026-07-05T17:00:00+08:00",
            "app": "Code",
            "title": "main.py",
            "vision_status": "ok",
            "vision": {
                "category": "开发",
                "task_label": "实现视觉时间线",
                "summary": "用户正在实现视觉时间线",
                "confidence": 0.86,
            },
        },
        {
            "timestamp": "2026-07-05T17:10:00+08:00",
            "app": "Code",
            "title": "tests.py",
            "vision_status": "ok",
            "vision": {
                "category": "开发",
                "task_label": "实现视觉时间线",
                "summary": "用户正在补充视觉时间线测试",
                "confidence": 0.9,
            },
        },
    ]

    timeline = build_visual_timeline([], events)

    assert len(timeline) == 1
    assert timeline[0]["category"] == "开发"
    assert timeline[0]["summary"] == "用户正在补充视觉时间线测试"
    assert timeline[0]["evidence_count"] == 2
    assert timeline[0]["apps"] == ["Code"]
    assert timeline[0]["start"] == "17:00"
    assert timeline[0]["end"] == "17:10"
    assert timeline[0]["time"] == "17:00:00"
    assert timeline[0]["span_sec"] == 600


def test_build_visual_timeline_filters_low_confidence_as_primary_summary():
    events = [
        {
            "timestamp": "2026-07-05T17:00:00+08:00",
            "app": "Chrome",
            "title": "unknown",
            "vision_status": "ok",
            "vision": {
                "category": "其他",
                "summary": "不确定的页面",
                "confidence": 0.4,
            },
        }
    ]

    assert build_visual_timeline([], events, min_confidence=0.55) == []


def test_screenshot_timeline_handles_legacy_naive_task_timestamps():
    tasks = [
        {
            "task_id": "legacy-task",
            "label": "历史任务",
            "started_at": "2026-07-05T17:00:00",
            "ended_at": "2026-07-05T17:30:00",
        }
    ]
    events = [
        {
            "id": 1,
            "timestamp": "2026-07-05T17:10:00+08:00",
            "vision": {
                "category": "开发",
                "summary": "继续历史任务",
                "confidence": 0.9,
            },
        }
    ]

    timeline = build_visual_timeline(tasks, events)

    assert timeline[0]["task_label"] == "历史任务"


def test_build_visual_timeline_falls_back_to_activitywatch_without_vision():
    start = datetime.fromisoformat("2026-07-05T09:00:00+08:00")
    slices = [
        ActivitySlice(
            start=start,
            end=start + timedelta(minutes=20),
            duration=1200,
            is_afk=False,
            primary_app="Code",
            primary_title="vision_timeline.py",
            task_id="aw-coach:timeline",
            task_label="实现视觉时间线",
        )
    ]
    rules = [RuleResult("programming", 0.95, "rule_app_exact")]

    timeline = build_visual_timeline(
        [], [], activity_slices=slices, rules=rules
    )

    assert len(timeline) == 1
    assert timeline[0]["activity_type"] == "programming"
    assert timeline[0]["category"] == "开发"
    assert timeline[0]["task_label"] == "实现视觉时间线"
    assert timeline[0]["duration_sec"] == 1200
    assert timeline[0]["span_sec"] == 1200
    assert timeline[0]["sources"]["window"] == 1
    assert timeline[0]["sources"]["visual"] == 0
    assert timeline[0]["id"]
    assert timeline[0]["content_version"]


def test_build_visual_timeline_fuses_task_and_visual_evidence():
    start = datetime.fromisoformat("2026-07-05T09:00:00+08:00")
    slices = [
        ActivitySlice(
            start=start,
            end=start + timedelta(minutes=15),
            duration=900,
            is_afk=False,
            primary_app="Code",
            primary_title="timeline.py",
        ),
        ActivitySlice(
            start=start + timedelta(minutes=16),
            end=start + timedelta(minutes=30),
            duration=840,
            is_afk=False,
            primary_app="Terminal",
            primary_title="pytest",
        ),
    ]
    rules = [
        RuleResult("programming", 0.9, "rule_app_exact"),
        RuleResult("research", 0.9, "rule_app_exact"),
    ]
    tasks = [
        {
            "task_id": "aw-coach:timeline",
            "label": "迁移视觉时间线",
            "started_at": start.isoformat(),
            "ended_at": (start + timedelta(minutes=30)).isoformat(),
            "confidence": 0.88,
        }
    ]
    screenshots = [
        {
            "id": 7,
            "timestamp": (start + timedelta(minutes=10)).isoformat(),
            "app": "Code",
            "title": "timeline.py",
            "vision": {
                "category": "开发",
                "task_label": "迁移视觉时间线",
                "project_hint": "aw-coach",
                "summary": "正在实现融合工作阶段",
                "visible_text": ["vision_timeline.py"],
                "ui_entities": ["build_visual_timeline"],
                "confidence": 0.91,
                "concerns": [],
                "raw_response": '{"summary":"正在实现融合工作阶段"}',
            },
        }
    ]

    timeline = build_visual_timeline(
        tasks,
        screenshots,
        activity_slices=slices,
        rules=rules,
    )

    assert len(timeline) == 1
    assert timeline[0]["summary"] == "正在实现融合工作阶段"
    assert timeline[0]["activity_type"] == "programming"
    assert timeline[0]["needs_review"] is True
    assert timeline[0]["task_label"] == "迁移视觉时间线"
    assert timeline[0]["sources"] == {"window": 2, "visual": 1, "task": 1}
    assert timeline[0]["evidence_count"] == 3
    assert timeline[0]["apps"] == ["Code", "Terminal"]
    assert timeline[0]["_source_refs"][0]["slice_key"]
    evidence = timeline[0]["visual_evidence"][0]
    assert evidence["activity"] == ""
    assert evidence["project_hint"] == "aw-coach"
    assert evidence["visible_text"] == ["vision_timeline.py"]
    assert evidence["ui_entities"] == ["build_visual_timeline"]
    assert evidence["raw_response"] == (
        '{"summary":"正在实现融合工作阶段"}'
    )


def test_build_visual_timeline_sorts_mixed_orphan_evidence_chronologically():
    start = datetime.fromisoformat("2026-07-15T09:00:00+08:00")
    slices = [
        ActivitySlice(
            start=start,
            end=start + timedelta(minutes=10),
            duration=600,
            is_afk=False,
            primary_app="Code",
            primary_title="main.py",
        ),
        ActivitySlice(
            start=start + timedelta(hours=1),
            end=start + timedelta(hours=1, minutes=10),
            duration=600,
            is_afk=False,
            primary_app="Firefox",
            primary_title="Documentation",
        ),
    ]
    rules = [
        RuleResult("programming", 0.9, "rule_app_exact"),
        RuleResult("research", 0.9, "rule_app_exact"),
    ]
    screenshots = [
        {
            "id": 9,
            "timestamp": (start + timedelta(minutes=30)).isoformat(),
            "app": "Firefox",
            "title": "V2EX",
            "vision": {
                "category": "其他",
                "task_label": "research",
                "summary": "浏览技术社区",
                "confidence": 0.92,
            },
        }
    ]

    timeline = build_visual_timeline(
        [], screenshots, activity_slices=slices, rules=rules
    )

    assert [item["start"] for item in timeline] == ["09:00", "09:30", "10:00"]
    assert all(
        right["time"] >= left["time"]
        for left, right in zip(timeline, timeline[1:])
    )


def test_build_visual_timeline_absorbs_visual_event_in_tiny_window_gap():
    start = datetime.fromisoformat("2026-07-15T09:00:00+08:00")
    slices = [
        ActivitySlice(
            start=start,
            end=start + timedelta(minutes=10),
            duration=600,
            is_afk=False,
            primary_app="Code",
            primary_title="main.py",
        ),
        ActivitySlice(
            start=start + timedelta(minutes=10, seconds=1),
            end=start + timedelta(minutes=20),
            duration=599,
            is_afk=False,
            primary_app="Firefox",
            primary_title="V2EX",
        ),
    ]
    rules = [
        RuleResult("programming", 0.9, "rule_app_exact"),
        RuleResult("research", 0.9, "rule_app_exact"),
    ]
    screenshots = [
        {
            "id": 9,
            "timestamp": (
                start + timedelta(minutes=10, milliseconds=800)
            ).isoformat(),
            "app": "Firefox",
            "title": "V2EX",
            "vision": {
                "category": "调研",
                "summary": "浏览技术社区",
                "confidence": 0.92,
            },
        }
    ]

    timeline = build_visual_timeline(
        [], screenshots, activity_slices=slices, rules=rules
    )

    assert len(timeline) == 2
    assert timeline[1]["sources"]["visual"] == 1
    assert timeline[1]["summary"] == "浏览技术社区"
