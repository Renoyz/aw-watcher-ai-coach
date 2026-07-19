"""Tests for ReportGenerator - Markdown daily report."""

from datetime import date

import pytest

from aw_coach.analyzer import AnalysisResult
from aw_coach.report import ReportGenerator, generate_rule_suggestions


@pytest.fixture
def sample_analysis():
    return AnalysisResult(
        total_hours=6.5,
        effective_hours=5.2,
        deep_work_hours=2.25,
        focus_score=72,
        switch_count=23,
        activity_breakdown={
            "programming": 3.3,
            "meeting": 1.5,
            "research": 1.0,
            "admin": 0.4,
        },
        hourly_scores=[(9, 85), (10, 78), (11, 62), (14, 75), (15, 55), (16, 35)],
        task_switch_count=4,
        task_breakdown={"api": 3.0, "docs": 1.0},
        task_deep_work_breakdown={"api": 1.5},
    )


@pytest.fixture
def generator():
    return ReportGenerator()


class TestDailyReport:
    def test_contains_date(self, generator, sample_analysis):
        report = generator.generate_daily(date(2026, 5, 30), sample_analysis)
        assert "2026-05-30" in report

    def test_contains_work_content_when_provided(self, generator, sample_analysis):
        report = generator.generate_daily(
            date(2026, 5, 30),
            sample_analysis,
            work_content_items=[
                {
                    "started_at": "2026-05-30T09:00:00+08:00",
                    "ended_at": "2026-05-30T10:00:00+08:00",
                    "title": "Authentication flow",
                    "project": "aw-coach",
                    "summary": "Implemented token refresh handling",
                    "outcome": "progressed",
                    "next_step": "Run authentication tests",
                }
            ],
        )

        assert "主要工作内容" in report
        assert "Implemented token refresh handling" in report
        assert "Run authentication tests" in report

    def test_contains_overview_table(self, generator, sample_analysis):
        report = generator.generate_daily(date(2026, 5, 30), sample_analysis)
        assert "5.2" in report or "5.20" in report  # effective hours
        assert "深度工作时长" not in report
        assert "72" in report  # focus score
        assert "23" in report  # switch count
        assert "任务切换" in report
        assert "4" in report

    def test_contains_activity_breakdown(self, generator, sample_analysis):
        report = generator.generate_daily(date(2026, 5, 30), sample_analysis)
        assert "programming" in report
        assert "meeting" in report
        assert "api" in report
        assert "深度 1.5h" not in report

    def test_contains_energy_curve(self, generator, sample_analysis):
        report = generator.generate_daily(date(2026, 5, 30), sample_analysis)
        assert "09:00" in report or "9:" in report
        assert "85" in report  # hour 9 score

    def test_is_valid_markdown(self, generator, sample_analysis):
        report = generator.generate_daily(date(2026, 5, 30), sample_analysis)
        assert report.startswith("#")
        assert "##" in report

    def test_daily_insights_section_is_optional(self, generator, sample_analysis):
        report = generator.generate_daily(
            date(2026, 5, 30),
            sample_analysis,
            daily_insights=[
                {
                    "date": "2026-05-30",
                    "kind": "fragmented_main_task",
                    "title": "主任务被切成多段",
                    "body": "api 今天被拆成多段。",
                    "evidence": [{"task": "api", "segments": 4, "longest_minutes": 20}],
                    "suggestion": "先看最近任务时间轴恢复上下文。",
                    "severity": 0.8,
                    "confidence": 0.7,
                }
            ],
        )

        assert "## 今日盲区与下一步" in report
        assert "主任务被切成多段" in report
        assert "下一步" in report

    def test_daily_insights_section_includes_screenshot_context(self, generator, sample_analysis):
        report = generator.generate_daily(
            date(2026, 5, 30),
            sample_analysis,
            daily_insights=[
                {
                    "date": "2026-05-30",
                    "kind": "screenshot_context",
                    "title": "Visual context signals detected",
                    "body": "Visual context captured for 1 event(s)",
                    "evidence": [
                        {
                            "time": "10:15",
                            "app": "vscode",
                            "title": "main.py",
                            "content_type": "scrolling",
                            "ocr_text": "Open file and update function main implementation",
                        }
                    ],
                    "suggestion": "Use screenshot evidence for blocked context.",
                    "severity": 0.2,
                    "confidence": 0.7,
                }
            ],
        )

        assert "vscode / main.py" in report
        assert "Open file and update function main implementation" in report
        assert "10:15" in report

    def test_visual_activity_details_include_all_statuses_without_sensitive_fields(
        self,
        generator,
        sample_analysis,
    ):
        report = generator.generate_daily(
            date(2026, 5, 30),
            sample_analysis,
            daily_insights=[
                {
                    "date": "2026-05-30",
                    "kind": "screenshot_context",
                    "title": "Generic visual context",
                    "body": "Duplicate visual signal",
                },
                {
                    "date": "2026-05-30",
                    "kind": "fragmented_main_task",
                    "title": "Keep this insight",
                    "body": "Task context remains useful.",
                },
            ],
            visual_events=[
                {
                    "id": 3,
                    "timestamp": "2026-05-30T10:20:00",
                    "app": "Firefox",
                    "title": "Broken | window",
                    "vision_status": "failed",
                    "vision_error_code": "timeout",
                    "vision_latency_ms": 90012,
                    "vision": {},
                    "ocr_text": "SECRET_FAILED_OCR",
                },
                {
                    "id": 1,
                    "timestamp": "2026-05-30T10:00:00",
                    "app": "Code",
                    "title": "report.py",
                    "vision_status": "ok",
                    "vision": {
                        "category": "开发",
                        "activity": "修改 Markdown 日报",
                        "task_label": "日报接入",
                        "project_hint": "aw-coach",
                        "summary": "实现\n视觉日报明细",
                        "confidence": 0.4,
                        "visible_text": ["SECRET_VISIBLE_TEXT"],
                        "ui_entities": ["SECRET_UI_ENTITY"],
                        "concerns": ["SECRET_CONCERN"],
                    },
                    "ocr_text": "SECRET_OCR",
                    "raw_image": b"SECRET_IMAGE",
                    "image_path": "/tmp/secret.png",
                },
                {
                    "id": 2,
                    "timestamp": "2026-05-30T10:10:00",
                    "app": "Code",
                    "title": "tests.py",
                    "vision_status": "pending",
                    "vision": {},
                },
                {
                    "id": 4,
                    "timestamp": "2026-05-30T10:30:00",
                    "app": "Terminal",
                    "title": "pytest",
                    "vision_status": "disabled",
                    "vision": {},
                },
            ],
        )

        assert "## 视觉活动明细" in report
        assert "共 4 条" in report
        assert "成功 1" in report
        assert "低置信度 1" in report
        assert "失败 1" in report
        assert "超时" in report
        assert "90.0s" in report
        assert "处理中 1" in report
        assert "本地分析 1" in report
        assert "实现 视觉日报明细" in report
        assert "日报接入" in report
        assert "aw-coach" in report
        assert "Code / report.py" in report
        assert report.index("10:00") < report.index("10:10") < report.index("10:20")
        assert "Generic visual context" not in report
        assert "Keep this insight" in report
        for sensitive in (
            "SECRET_OCR",
            "SECRET_FAILED_OCR",
            "SECRET_VISIBLE_TEXT",
            "SECRET_UI_ENTITY",
            "SECRET_CONCERN",
            "SECRET_IMAGE",
            "/tmp/secret.png",
        ):
            assert sensitive not in report

    def test_visual_activity_section_distinguishes_disabled_and_empty_days(
        self,
        generator,
        sample_analysis,
    ):
        disabled = generator.generate_daily(
            date(2026, 5, 30),
            sample_analysis,
            visual_events=None,
        )
        enabled_but_empty = generator.generate_daily(
            date(2026, 5, 30),
            sample_analysis,
            visual_events=[],
        )

        assert "## 视觉活动明细" not in disabled
        assert "## 视觉活动明细" in enabled_but_empty
        assert "今日无视觉事件" in enabled_but_empty


class TestStatusOutput:
    def test_contains_current_stats(self, generator, sample_analysis):
        output = generator.generate_status(sample_analysis)
        assert "72" in output  # focus score
        assert "programming" in output

    def test_contains_progress_bars(self, generator, sample_analysis):
        output = generator.generate_status(sample_analysis)
        assert "█" in output or "=" in output


class TestRuleSuggestions:
    def test_high_switches_suggestion(self):
        analysis = AnalysisResult(
            total_hours=6.0, effective_hours=5.0, deep_work_hours=2.0,
            focus_score=60, switch_count=25,
            activity_breakdown={"programming": 5.0},
            hourly_scores=[(9, 70)],
        )
        suggestions = generate_rule_suggestions(analysis)
        assert any("切换" in s or "switch" in s.lower() for s in suggestions)

    def test_low_deep_work_does_not_generate_generic_suggestion(self):
        analysis = AnalysisResult(
            total_hours=6.0, effective_hours=5.0, deep_work_hours=0.5,
            focus_score=60, switch_count=5,
            activity_breakdown={"programming": 5.0},
            hourly_scores=[(9, 70)],
        )
        suggestions = generate_rule_suggestions(analysis)
        assert not any("深度" in s or "deep" in s.lower() for s in suggestions)

    def test_high_entertainment_suggestion(self):
        analysis = AnalysisResult(
            total_hours=6.0, effective_hours=3.0, deep_work_hours=1.0,
            focus_score=40, switch_count=5,
            activity_breakdown={"programming": 3.0, "entertainment": 3.0},
            hourly_scores=[(9, 70)],
        )
        suggestions = generate_rule_suggestions(analysis)
        assert any("娱乐" in s or "entertainment" in s.lower() for s in suggestions)

    def test_best_hour_suggestion(self):
        analysis = AnalysisResult(
            total_hours=6.0, effective_hours=5.0, deep_work_hours=2.0,
            focus_score=70, switch_count=5,
            activity_breakdown={"programming": 5.0},
            hourly_scores=[(9, 90), (10, 60), (14, 70)],
        )
        suggestions = generate_rule_suggestions(analysis)
        assert any("9" in s for s in suggestions)

    def test_max_5_suggestions(self):
        analysis = AnalysisResult(
            total_hours=6.0, effective_hours=3.0, deep_work_hours=0.3,
            focus_score=30, switch_count=30,
            activity_breakdown={"programming": 2.0, "entertainment": 3.0, "social": 1.0},
            hourly_scores=[(9, 90), (10, 20)],
        )
        suggestions = generate_rule_suggestions(analysis)
        assert len(suggestions) <= 5

    def test_empty_analysis_no_crash(self):
        analysis = AnalysisResult(
            total_hours=0, effective_hours=0, deep_work_hours=0,
            focus_score=0, switch_count=0,
            activity_breakdown={},
            hourly_scores=[],
        )
        suggestions = generate_rule_suggestions(analysis)
        assert isinstance(suggestions, list)
