"""Tests for PatternAnalyzer - focus score, deep work, switches."""

from datetime import datetime, timedelta

import pytest

from aw_coach.analyzer import PatternAnalyzer
from aw_coach.collector import ActivitySlice
from aw_coach.config import AnalysisConfig
from aw_coach.rules.engine import RuleResult


def _slice(start_hour, start_min, duration_min, app="vscode", is_afk=False):
    """Helper to create a slice at a given time with duration in minutes."""
    start = datetime(2026, 5, 30, start_hour, start_min)
    end = start + timedelta(minutes=duration_min)
    return ActivitySlice(
        start=start, end=end, duration=duration_min * 60,
        is_afk=is_afk, primary_app=app, primary_title=f"{app} window",
    )


def _rule(activity_type, confidence=0.9):
    return RuleResult(activity_type=activity_type, confidence=confidence, method="rule_app_exact")


@pytest.fixture
def analyzer():
    return PatternAnalyzer(AnalysisConfig())


class TestEffectiveHours:
    def test_all_active_work(self, analyzer):
        slices = [_slice(9, 0, 60), _slice(10, 0, 60)]
        rules = [_rule("programming"), _rule("programming")]
        result = analyzer.analyze(slices, rules)
        assert result.effective_hours == pytest.approx(2.0, abs=0.01)

    def test_afk_excluded(self, analyzer):
        slices = [_slice(9, 0, 60), _slice(10, 0, 60, is_afk=True)]
        rules = [_rule("programming"), _rule("programming")]
        result = analyzer.analyze(slices, rules)
        assert result.effective_hours == pytest.approx(1.0, abs=0.01)

    def test_entertainment_excluded(self, analyzer):
        slices = [_slice(9, 0, 60), _slice(10, 0, 60, app="chrome")]
        rules = [_rule("programming"), _rule("entertainment")]
        result = analyzer.analyze(slices, rules)
        assert result.effective_hours == pytest.approx(1.0, abs=0.01)


class TestDeepWork:
    def test_15min_continuous_counts(self, analyzer):
        """15+ minutes of same type counts as deep work."""
        slices = [_slice(9, 0, 30)]
        rules = [_rule("programming")]
        result = analyzer.analyze(slices, rules)
        assert result.deep_work_hours >= 30 / 60

    def test_short_session_not_deep(self, analyzer):
        """Less than 15 minutes does not count as deep work."""
        slices = [_slice(9, 0, 10)]
        rules = [_rule("programming")]
        result = analyzer.analyze(slices, rules)
        assert result.deep_work_hours == 0.0

    def test_two_consecutive_same_type(self, analyzer):
        """Two consecutive slices of same type combine for deep work."""
        slices = [_slice(9, 0, 10), _slice(9, 10, 10)]
        rules = [_rule("programming"), _rule("programming")]
        result = analyzer.analyze(slices, rules)
        assert result.deep_work_hours >= 20 / 60
        assert result.continuous_focus_hours == result.deep_work_hours

    def test_real_wall_clock_gap_breaks_focus_streak(self, analyzer):
        slices = [_slice(9, 0, 10), _slice(17, 0, 10)]
        rules = [_rule("programming"), _rule("programming")]

        result = analyzer.analyze(slices, rules)

        assert result.continuous_focus_hours == 0.0

    def test_unknown_segment_must_fit_entire_penetration_tolerance(self, analyzer):
        slices = [_slice(9, 0, 10), _slice(9, 10, 10), _slice(9, 20, 10)]
        rules = [_rule("programming"), _rule("unknown"), _rule("programming")]

        result = analyzer.analyze(slices, rules)

        assert result.continuous_focus_hours == 0.0

    def test_deep_work_chain_allows_workflow_transitions(self, analyzer):
        """Coding with docs/research in between stays one deep work chain."""
        slices = [_slice(9, 0, 10), _slice(9, 10, 8), _slice(9, 18, 7)]
        rules = [_rule("programming"), _rule("research"), _rule("programming")]
        result = analyzer.analyze(slices, rules)
        assert result.deep_work_hours >= 25 / 60

    def test_ai_assisted_extends_existing_deep_chain(self, analyzer):
        """AI support counts when attached to an existing coding context."""
        slices = [_slice(9, 0, 5), _slice(9, 5, 12), _slice(9, 17, 5)]
        rules = [_rule("programming"), _rule("ai_assisted"), _rule("programming")]
        result = analyzer.analyze(slices, rules)
        assert result.deep_work_hours >= 22 / 60

    def test_isolated_ai_assisted_not_deep(self, analyzer):
        """A standalone AI chat should not start a deep work block by itself."""
        slices = [_slice(9, 0, 30, app="chrome")]
        rules = [_rule("ai_assisted")]
        result = analyzer.analyze(slices, rules)
        assert result.deep_work_hours == 0.0

    def test_low_confidence_research_not_deep_by_itself(self, analyzer):
        """Generic browser research should not become deep work alone."""
        slices = [_slice(9, 0, 30, app="chrome")]
        rules = [_rule("research", confidence=0.5)]
        result = analyzer.analyze(slices, rules)
        assert result.deep_work_hours == 0.0

    def test_search_research_can_support_existing_deep_chain(self, analyzer):
        """A brief troubleshooting search can support an active coding chain."""
        search = _slice(9, 5, 8, app="chrome")
        search.site_type = "search"
        slices = [_slice(9, 0, 5), search, _slice(9, 13, 5)]
        rules = [
            _rule("programming"),
            _rule("research", confidence=0.5),
            _rule("programming"),
        ]
        result = analyzer.analyze(slices, rules)
        assert result.deep_work_hours >= 18 / 60

    def test_different_task_breaks_deep_chain(self, analyzer):
        slices = [_slice(9, 0, 10), _slice(9, 10, 10)]
        slices[0].task_id = "api:implement"
        slices[0].task_label = "api"
        slices[0].task_confidence = 0.9
        slices[1].task_id = "web:implement"
        slices[1].task_label = "web"
        slices[1].task_confidence = 0.9
        rules = [_rule("programming"), _rule("programming")]

        result = analyzer.analyze(slices, rules)

        assert result.deep_work_hours == 0.0

    def test_same_task_tracks_deep_breakdown(self, analyzer):
        slices = [_slice(9, 0, 10), _slice(9, 10, 10, app="chrome")]
        for s in slices:
            s.task_id = "api:implement"
            s.task_label = "api"
            s.task_confidence = 0.9
        rules = [_rule("programming"), _rule("research")]

        result = analyzer.analyze(slices, rules)

        assert result.deep_work_hours >= 20 / 60
        assert result.task_deep_work_breakdown["api"] >= 20 / 60

    def test_entertainment_not_deep(self, analyzer):
        """Entertainment never counts as deep work."""
        slices = [_slice(9, 0, 60)]
        rules = [_rule("entertainment")]
        result = analyzer.analyze(slices, rules)
        assert result.deep_work_hours == 0.0

    def test_afk_breaks_streak(self, analyzer):
        """An explicit AFK interval ends the active heartbeat chain."""
        slices = [
            _slice(9, 0, 10),                              # programming
            _slice(9, 10, 4, is_afk=True),                 # 4min AFK (short)
            _slice(9, 14, 10),                             # programming
        ]
        rules = [_rule("programming"), _rule("programming"), _rule("programming")]
        result = analyzer.analyze(slices, rules)
        assert result.deep_work_hours == 0.0

    def test_long_afk_breaks_streak(self, analyzer):
        """AFK > 5 minutes breaks deep work streak."""
        slices = [
            _slice(9, 0, 10),                              # programming 10min (< threshold)
            _slice(9, 10, 6, is_afk=True),                 # 6min AFK (long)
            _slice(9, 16, 10),                             # programming 10min (< threshold)
        ]
        rules = [_rule("programming"), _rule("programming"), _rule("programming")]
        result = analyzer.analyze(slices, rules)
        # Neither 10min segment meets 15min threshold alone
        assert result.deep_work_hours == 0.0

    def test_consecutive_short_afk_segments_use_cumulative_tolerance(self, analyzer):
        slices = [
            _slice(9, 0, 8),
            _slice(9, 8, 3, is_afk=True),
            _slice(9, 11, 3, is_afk=True),
            _slice(9, 14, 8),
        ]
        rules = [_rule("programming") for _ in slices]

        result = analyzer.analyze(slices, rules)

        assert result.continuous_focus_hours == 0.0

    def test_unknown_penetration_is_cumulative_across_core_work(self, analyzer):
        slices = [
            _slice(9, 0, 8),
            _slice(9, 8, 2),
            _slice(9, 10, 4),
            _slice(9, 14, 2),
            _slice(9, 16, 8),
        ]
        rules = [
            _rule("programming"),
            _rule("unknown"),
            _rule("programming"),
            _rule("unknown"),
            _rule("programming"),
        ]

        result = analyzer.analyze(slices, rules)

        assert result.continuous_focus_hours == 0.0

    def test_unknown_penetration_is_cumulative_across_support_work(self, analyzer):
        slices = [
            _slice(9, 0, 5),
            _slice(9, 5, 2),
            _slice(9, 7, 4),
            _slice(9, 11, 2),
            _slice(9, 13, 8),
        ]
        rules = [
            _rule("programming"),
            _rule("unknown"),
            _rule("ai_assisted"),
            _rule("unknown"),
            _rule("programming"),
        ]

        result = analyzer.analyze(slices, rules)

        assert result.continuous_focus_hours == 0.0

    @pytest.mark.parametrize("first_task, second_task", [("api", None), (None, "api")])
    def test_anonymous_task_boundary_breaks_focus_streak(
        self, analyzer, first_task, second_task
    ):
        slices = [_slice(9, 0, 10), _slice(9, 10, 10)]
        for segment, task_id in zip(slices, (first_task, second_task)):
            segment.task_id = task_id
            segment.task_label = task_id
            segment.task_confidence = 0.9 if task_id else 0.0
        rules = [_rule("programming"), _rule("programming")]

        result = analyzer.analyze(slices, rules)

        assert result.continuous_focus_hours == 0.0


class TestSwitchCount:
    def test_five_second_heartbeat_gap_is_continuous(self, analyzer):
        first = _slice(9, 0, 1)
        second = ActivitySlice(
            start=first.end + timedelta(seconds=5),
            end=first.end + timedelta(seconds=65),
            duration=60,
            is_afk=False,
            primary_app="chrome",
            primary_title="meeting",
        )
        result = analyzer.analyze(
            [first, second], [_rule("programming"), _rule("meeting")]
        )
        assert result.switch_count == 1

    def test_eleven_second_heartbeat_gap_breaks_chain(self, analyzer):
        first = _slice(9, 0, 1)
        second = ActivitySlice(
            start=first.end + timedelta(seconds=11),
            end=first.end + timedelta(seconds=71),
            duration=60,
            is_afk=False,
            primary_app="chrome",
            primary_title="meeting",
        )
        result = analyzer.analyze(
            [first, second], [_rule("programming"), _rule("meeting")]
        )
        assert result.switch_count == 0

    def test_no_switches(self, analyzer):
        slices = [_slice(9, 0, 30), _slice(9, 30, 30)]
        rules = [_rule("programming"), _rule("programming")]
        result = analyzer.analyze(slices, rules)
        assert result.switch_count == 0

    def test_one_switch(self, analyzer):
        slices = [_slice(9, 0, 30), _slice(9, 30, 30)]
        rules = [_rule("programming"), _rule("meeting")]
        result = analyzer.analyze(slices, rules)
        assert result.switch_count == 1

    def test_multiple_switches(self, analyzer):
        slices = [_slice(9, 0, 15), _slice(9, 15, 15), _slice(9, 30, 15), _slice(9, 45, 15)]
        rules = [_rule("programming"), _rule("meeting"), _rule("programming"), _rule("social")]
        result = analyzer.analyze(slices, rules)
        assert result.switch_count == 3

    def test_same_cluster_not_counted(self, analyzer):
        """programming ↔ ai_assisted are the same work cluster."""
        slices = [_slice(9, 0, 30), _slice(9, 30, 30)]
        rules = [_rule("programming"), _rule("ai_assisted")]
        result = analyzer.analyze(slices, rules)
        assert result.switch_count == 0

    def test_same_task_workflow_has_no_semantic_switch(self, analyzer):
        slices = [_slice(9, 0, 10), _slice(9, 10, 10, app="chrome")]
        for s in slices:
            s.task_id = "api:implement"
            s.task_label = "api"
            s.task_confidence = 0.9
        rules = [_rule("programming"), _rule("research")]

        result = analyzer.analyze(slices, rules)

        assert result.switch_count >= 1
        assert result.task_switch_count == 0
        assert result.task_breakdown["api"] == pytest.approx(20 / 60, abs=0.01)

    def test_different_tasks_count_semantic_switch(self, analyzer):
        slices = [_slice(9, 0, 10), _slice(9, 10, 10)]
        slices[0].task_id = "api:implement"
        slices[0].task_label = "api"
        slices[0].task_confidence = 0.9
        slices[1].task_id = "web:implement"
        slices[1].task_label = "web"
        slices[1].task_confidence = 0.9
        rules = [_rule("programming"), _rule("programming")]

        result = analyzer.analyze(slices, rules)

        assert result.switch_count == 0
        assert result.task_switch_count == 1

    def test_brief_flicker_not_counted(self, analyzer):
        """A brief (<30s) type change should not count as a real switch."""
        # programming 5min, then 10s of 'research', then back to programming 5min
        slices = [
            _slice(9, 0, 5),       # programming 5min
            ActivitySlice(
                start=datetime(2026, 5, 30, 9, 5),
                end=datetime(2026, 5, 30, 9, 5, 10),
                duration=10, is_afk=False,
                primary_app="chrome", primary_title="quick glance",
            ),
            _slice(9, 6, 5),       # programming 5min
        ]
        rules = [_rule("programming"), _rule("research"), _rule("programming")]
        result = analyzer.analyze(slices, rules)
        # The 10s research flicker should not count as 2 switches
        assert result.switch_count <= 1

    def test_wall_clock_gap_does_not_count_as_switch(self, analyzer):
        slices = [_slice(9, 0, 30), _slice(17, 0, 30)]
        slices[0].task_id = "morning:task"
        slices[1].task_id = "evening:task"
        slices[0].task_confidence = 0.9
        slices[1].task_confidence = 0.9
        rules = [_rule("programming"), _rule("meeting")]

        result = analyzer.analyze(slices, rules)

        assert result.switch_count == 0
        assert result.task_switch_count == 0


class TestFocusScore:
    def test_focus_v2_uses_task_switches_at_sufficient_coverage(self, analyzer):
        slices = [_slice(9, 0, 30), _slice(9, 30, 30, app="chrome")]
        for item in slices:
            item.task_id = "same:task"
            item.task_confidence = 0.9
            item.task_label = "same task"
        result = analyzer.analyze(
            slices, [_rule("programming"), _rule("meeting")]
        )
        assert result.analysis_version == 2
        assert result.task_coverage == pytest.approx(1.0)
        assert result.focus_switch_source == "task"
        assert result.focus_confidence == "high"
        assert result.task_switch_count == 0
        assert result.switch_count == 1
    def test_perfect_focus(self, analyzer):
        """Long deep work, no switches, no distractions → high score."""
        slices = [_slice(9, 0, 120)]
        rules = [_rule("programming")]
        result = analyzer.analyze(slices, rules)
        assert result.focus_score >= 80

    def test_many_switches_lower_score(self, analyzer):
        """Frequent switches lower the score."""
        slices = [_slice(9, 0 + i * 5, 5) for i in range(12)]
        rules = [_rule("programming") if i % 2 == 0 else _rule("meeting") for i in range(12)]
        result = analyzer.analyze(slices, rules)
        assert result.focus_score < 60

    def test_all_entertainment_low_score(self, analyzer):
        """All entertainment → low score."""
        slices = [_slice(9, 0, 60)]
        rules = [_rule("entertainment")]
        result = analyzer.analyze(slices, rules)
        assert result.focus_score < 30

    def test_score_clamped_0_100(self, analyzer):
        """Score is always between 0 and 100."""
        slices = [_slice(9, 0, 5)]
        rules = [_rule("programming")]
        result = analyzer.analyze(slices, rules)
        assert 0 <= result.focus_score <= 100


class TestActivityBreakdown:
    def test_single_type(self, analyzer):
        slices = [_slice(9, 0, 60)]
        rules = [_rule("programming")]
        result = analyzer.analyze(slices, rules)
        assert "programming" in result.activity_breakdown
        assert result.activity_breakdown["programming"] == pytest.approx(1.0, abs=0.01)

    def test_multiple_types(self, analyzer):
        slices = [_slice(9, 0, 30), _slice(9, 30, 30)]
        rules = [_rule("programming"), _rule("meeting")]
        result = analyzer.analyze(slices, rules)
        assert result.activity_breakdown["programming"] == pytest.approx(0.5, abs=0.01)
        assert result.activity_breakdown["meeting"] == pytest.approx(0.5, abs=0.01)

    def test_configured_distraction_apps_fallback(self):
        analyzer = PatternAnalyzer(AnalysisConfig(distraction_apps=["videoapp"]))
        slices = [_slice(9, 0, 60, app="videoapp-player")]
        rules = [_rule("unknown", confidence=0.0)]
        result = analyzer.analyze(slices, rules)
        assert result.activity_breakdown["entertainment"] == pytest.approx(1.0, abs=0.01)
        assert result.effective_hours == pytest.approx(0.0, abs=0.01)

    def test_optional_work_schedule_filter(self):
        analyzer = PatternAnalyzer(
            AnalysisConfig(
                work_hours_start="09:00",
                work_hours_end="18:00",
                work_days=[5],
                restrict_to_work_schedule=True,
            )
        )
        friday = datetime(2026, 5, 29, 8, 30)
        slices = [
            ActivitySlice(friday, friday + timedelta(hours=1), 3600, False, "vscode", ""),
            ActivitySlice(
                friday + timedelta(hours=1),
                friday + timedelta(hours=2),
                3600,
                False,
                "vscode",
                "",
            ),
        ]
        rules = [_rule("programming"), _rule("programming")]
        result = analyzer.analyze(slices, rules)
        assert result.total_hours == pytest.approx(1.5, abs=0.01)


class TestHourlyScores:
    def test_has_scores_for_active_hours(self, analyzer):
        slices = [_slice(9, 0, 60), _slice(10, 0, 60)]
        rules = [_rule("programming"), _rule("programming")]
        result = analyzer.analyze(slices, rules)
        hours = [h for h, _ in result.hourly_scores]
        assert 9 in hours
        assert 10 in hours

    def test_cross_hour_slice_is_split(self, analyzer):
        slices = [_slice(9, 45, 30)]
        rules = [_rule("programming")]
        result = analyzer.analyze(slices, rules)
        hours = [h for h, _ in result.hourly_scores]
        assert hours == [9, 10]

    def test_empty_slices(self, analyzer):
        result = analyzer.analyze([], [])
        assert result.total_hours == 0.0
        assert result.focus_score == 0
        assert result.hourly_scores == []

    def test_mismatched_slices_and_rules_are_rejected(self, analyzer):
        with pytest.raises(ValueError, match="length mismatch"):
            analyzer.analyze([_slice(9, 0, 10)], [])
