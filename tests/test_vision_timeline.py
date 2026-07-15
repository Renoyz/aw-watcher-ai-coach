from __future__ import annotations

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
