"""Tests for ReportGenerator - Markdown daily report."""

from datetime import date

import pytest

from aw_coach.analyzer import AnalysisResult, HourlyFocusMetric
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
        task_coverage=0.9,
        focus_confidence="high",
        focus_switch_source="task",
        hourly_metrics=[
            HourlyFocusMetric(hour, score, 1.0, 0.75, 0.9, "high", "task")
            for hour, score in [
                (9, 85), (10, 78), (11, 62), (14, 75), (15, 55), (16, 35)
            ]
        ],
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
                    "confidence": 0.9,
                }
            ],
        )

        assert "今日成果" in report
        assert "Implemented token refresh handling" in report
        assert "Run authentication tests" in report

    def test_contains_overview_table(self, generator, sample_analysis):
        report = generator.generate_daily(
            date(2026, 5, 30),
            sample_analysis,
            project_breakdown={"api": 3.0, "未归属项目": 2.2},
        )
        assert "5.2" in report or "5.20" in report  # effective hours
        assert "深度工作时长" not in report
        assert "72" in report  # focus score
        assert "23" in report  # switch count
        assert "任务切换" in report
        assert "4" in report

    def test_contains_activity_breakdown(self, generator, sample_analysis):
        report = generator.generate_daily(
            date(2026, 5, 30),
            sample_analysis,
            project_breakdown={"api": 3.0, "未归属项目": 2.2},
        )
        assert "programming" in report
        assert "meeting" in report
        assert "api" in report
        assert "深度 1.5h" not in report

    def test_contains_energy_curve(self, generator, sample_analysis):
        report = generator.generate_daily(date(2026, 5, 30), sample_analysis)
        assert "分时专注" in report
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

        assert "### 今日盲区与下一步" in report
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

        assert "### 视觉活动明细" in report
        assert "共 4 条" in report
        assert "可用 0" in report
        assert "低置信度 1" in report
        assert "解析失败 1" in report
        assert "超时" in report
        assert "90.0s" in report
        assert "处理中 1" in report
        assert "本地记录 1" in report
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

        assert "视觉活动明细" not in disabled
        assert "### 视觉活动明细" in enabled_but_empty
        assert "今日无视觉事件" in enabled_but_empty

    def test_low_confidence_activity_switch_is_not_mislabeled(
        self, generator, sample_analysis
    ):
        sample_analysis.focus_confidence = "low"
        sample_analysis.focus_switch_source = "activity"
        sample_analysis.switch_count = 41
        sample_analysis.task_switch_count = 9

        report = generator.generate_daily(date(2026, 5, 30), sample_analysis)
        main = report.split("## 审计详情", 1)[0]

        assert "| 活动类型切换 | 41 次 |" in main
        assert "| 任务切换 |" not in main
        assert "效率最高" not in main
        assert "相对专注时段" not in main

    def test_hourly_focus_uses_absolute_colour_thresholds(
        self, generator, sample_analysis
    ):
        sample_analysis.hourly_scores = [(13, 47), (14, 70)]

        report = generator.generate_daily(date(2026, 5, 30), sample_analysis)

        assert "13:00  🔴 47" in report
        assert "14:00  🟢 70" in report

    def test_generic_work_items_do_not_enter_main_report(
        self, generator, sample_analysis
    ):
        report = generator.generate_daily(
            date(2026, 5, 30),
            sample_analysis,
            work_content_items=[
                {
                    "title": "research",
                    "summary": "research",
                    "confidence": 0.9,
                    "next_step": "Continue the work on research.",
                }
            ],
        )

        main = report.split("## 审计详情", 1)[0]
        assert "Continue the work on" not in report
        assert "**research**" not in main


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
            focus_confidence="medium",
        )
        suggestions = generate_rule_suggestions(analysis)
        assert any("切换" in s or "switch" in s.lower() for s in suggestions)

    def test_low_deep_work_does_not_generate_generic_suggestion(self):
        analysis = AnalysisResult(
            total_hours=6.0, effective_hours=5.0, deep_work_hours=0.5,
            focus_score=60, switch_count=5,
            activity_breakdown={"programming": 5.0},
            hourly_scores=[(9, 70)],
            focus_confidence="medium",
        )
        suggestions = generate_rule_suggestions(analysis)
        assert not any("深度" in s or "deep" in s.lower() for s in suggestions)

    def test_high_entertainment_suggestion(self):
        analysis = AnalysisResult(
            total_hours=6.0, effective_hours=3.0, deep_work_hours=1.0,
            focus_score=40, switch_count=5,
            activity_breakdown={"programming": 3.0, "entertainment": 3.0},
            hourly_scores=[(9, 70)],
            focus_confidence="medium",
        )
        suggestions = generate_rule_suggestions(analysis)
        assert any("娱乐" in s or "entertainment" in s.lower() for s in suggestions)

    def test_best_hour_suggestion(self):
        analysis = AnalysisResult(
            total_hours=6.0, effective_hours=5.0, deep_work_hours=2.0,
            focus_score=70, switch_count=5,
            activity_breakdown={"programming": 5.0},
            hourly_scores=[(9, 90), (10, 60), (14, 70)],
            focus_confidence="high",
            hourly_metrics=[
                HourlyFocusMetric(9, 90, 1.0, 0.8, 0.9, "high", "task"),
                HourlyFocusMetric(10, 60, 1.0, 0.8, 0.9, "high", "task"),
                HourlyFocusMetric(14, 70, 1.0, 0.8, 0.9, "high", "task"),
            ],
        )
        suggestions = generate_rule_suggestions(analysis)
        assert any("9" in s for s in suggestions)

    def test_max_5_suggestions(self):
        analysis = AnalysisResult(
            total_hours=6.0, effective_hours=3.0, deep_work_hours=0.3,
            focus_score=30, switch_count=30,
            activity_breakdown={"programming": 2.0, "entertainment": 3.0, "social": 1.0},
            hourly_scores=[(9, 90), (10, 20)],
            focus_confidence="medium",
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

    def test_locked_visual_samples_disqualify_best_hour(self):
        analysis = AnalysisResult(
            total_hours=2.0,
            effective_hours=1.5,
            deep_work_hours=0.5,
            focus_score=70,
            switch_count=2,
            activity_breakdown={"programming": 1.5},
            hourly_scores=[(13, 90)],
            focus_confidence="high",
            hourly_metrics=[
                HourlyFocusMetric(13, 90, 1.0, 0.8, 0.9, "high", "task")
            ],
        )
        events = [
            {
                "timestamp": f"2026-05-30T13:{minute}:00",
                "vision_status": "ok",
                "vision": {"screen_state": "locked", "confidence": 0.9},
            }
            for minute in ("05", "25")
        ]

        suggestions = generate_rule_suggestions(analysis, visual_events=events)

        assert not any("13:00" in suggestion for suggestion in suggestions)


def test_weekly_report_weights_scores_and_uses_task_switches(generator):
    short = AnalysisResult(
        total_hours=1,
        effective_hours=1,
        deep_work_hours=0,
        focus_score=100,
        productivity_score=100,
        switch_count=100,
        task_switch_count=1,
        activity_breakdown={"programming": 1},
        hourly_scores=[],
        task_coverage=0.9,
        focus_confidence="high",
        focus_switch_source="task",
    )
    long = AnalysisResult(
        total_hours=9,
        effective_hours=9,
        deep_work_hours=0,
        focus_score=50,
        productivity_score=50,
        switch_count=200,
        task_switch_count=2,
        activity_breakdown={"programming": 9},
        hourly_scores=[],
        task_coverage=0.9,
        focus_confidence="high",
        focus_switch_source="task",
    )
    report = generator.generate_weekly(date(2026, 7, 20), [short, long])
    assert "平均专注得分 | 55/100" in report
    assert "总任务切换 | 3 次" in report
    assert "总活动类型切换 | 300 次" in report
    assert "2026-07-20" in report and "2026-07-21" in report


def test_weekly_report_keeps_all_days_when_analysis_versions_differ(generator):
    older = AnalysisResult(
        total_hours=8,
        effective_hours=8,
        deep_work_hours=2,
        focus_score=90,
        productivity_score=90,
        switch_count=5,
        task_switch_count=2,
        activity_breakdown={"programming": 8},
        hourly_scores=[],
        analysis_version=1,
        task_coverage=0.9,
        focus_confidence="high",
        focus_switch_source="task",
        report_date=date(2026, 7, 20),
    )
    newest = AnalysisResult(
        total_hours=8,
        effective_hours=8,
        deep_work_hours=2,
        focus_score=60,
        productivity_score=60,
        switch_count=6,
        task_switch_count=3,
        activity_breakdown={"research": 8},
        hourly_scores=[],
        analysis_version=2,
        task_coverage=0.9,
        focus_confidence="high",
        focus_switch_source="task",
        report_date=date(2026, 7, 21),
    )

    report = generator.generate_weekly(date(2026, 7, 20), [older, newest])

    assert "有效工作总时长 | 16.0h" in report
    assert "工作天数 | 2 天" in report
    assert "programming" in report
    assert "research" in report
    assert "暂无可信结果" in report


def test_weekly_report_hides_misleading_low_confidence_scores(generator):
    low_days = [
        AnalysisResult(
            total_hours=8,
            effective_hours=8,
            deep_work_hours=1,
            focus_score=31 + index,
            productivity_score=45,
            switch_count=10,
            task_switch_count=4,
            activity_breakdown={"programming": 8},
            hourly_scores=[],
            analysis_version=2,
            task_coverage=0.04,
            focus_confidence="low",
            focus_switch_source="activity",
            report_date=date(2026, 7, 20 + index),
        )
        for index in range(2)
    ]

    report = generator.generate_weekly(date(2026, 7, 20), low_days)

    assert "平均专注得分 | 暂无可信结果" in report
    assert "最佳/最差工作日" not in report
    assert "本周表现稳定" not in report
    assert "任务归属覆盖" in report


def test_weekly_report_includes_cached_projects_outcomes_and_next_steps(generator):
    analysis = AnalysisResult(
        total_hours=8,
        effective_hours=8,
        deep_work_hours=2,
        focus_score=70,
        productivity_score=72,
        switch_count=5,
        task_switch_count=2,
        activity_breakdown={"programming": 8},
        hourly_scores=[],
        task_coverage=0.9,
        focus_confidence="high",
        focus_switch_source="task",
        report_date=date(2026, 7, 20),
    )

    report = generator.generate_weekly(
        date(2026, 7, 20),
        [analysis],
        project_breakdown={"aw-coach": 6.5, "未归属项目": 1.5},
        work_content_items=[
            {
                "date": "2026-07-20",
                "task_id": "repo:aw-coach",
                "project": "aw-coach",
                "title": "修复周报聚合",
                "summary": "修复跨分析版本的周报时长统计",
                "outcome": "progressed",
                "next_step": "补充混合置信度回归测试",
                "duration_sec": 7200,
                "confidence": 0.9,
            }
        ],
        work_content_days=1,
    )

    assert "## 项目投入" in report
    assert "aw-coach: 6.5h" in report
    assert "修复跨分析版本的周报时长统计" in report
    assert "补充混合置信度回归测试" in report
    assert "工作内容覆盖 1/1 天" in report
