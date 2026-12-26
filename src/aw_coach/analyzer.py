"""Pattern analysis - focus score, deep work, activity breakdown."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from typing import Dict, List, Optional, Tuple

from aw_coach.collector import ActivitySlice
from aw_coach.config import AnalysisConfig
from aw_coach.rules.engine import RuleResult
from aw_coach.task_signals import TRUSTED_TASK_CONFIDENCE

ANALYSIS_SCHEMA_VERSION = 7
FOCUS_ANALYSIS_VERSION = 2
TASK_COVERAGE_THRESHOLD = 0.60
DEEP_WORK_TYPES = {"programming", "writing", "design", "research", "terminal"}
CORE_DEEP_WORK_TYPES = {"programming", "writing", "design", "terminal"}
SUPPORT_DEEP_WORK_TYPES = {"ai_assisted"}
DISTRACTION_TYPES = {"entertainment", "social"}
# Non-deep-work types that briefly appear between deep-work blocks
# without resetting the streak (up to this many seconds).
PENETRATION_TOLERANCE = 180  # 3 minutes
SUPPORT_CONTEXT_MIN_SEC = 180  # support tools need 3min of core work first
LOW_CONF_RESEARCH_TOLERANCE = 600  # 10min debugging/docs lookup within a chain
DEEP_RESEARCH_SITE_TYPES = {"docs", "repo", "pr", "issue"}

# Activity clusters: intra-cluster switches do not count as task switches.
_ACTIVITY_CLUSTERS = {
    "making": frozenset({"programming", "ai_assisted", "admin", "writing"}),
    "research": frozenset({"research"}),
    "comm": frozenset({"meeting", "communication", "social"}),
}


@dataclass
class HourlyFocusMetric:
    """One confidence-aware hourly focus sample used by reports."""

    hour: int
    score: int
    total_hours: float
    effective_hours: float
    task_coverage: float
    confidence: str
    switch_source: str


@dataclass
class AnalysisResult:
    total_hours: float
    effective_hours: float
    deep_work_hours: float
    focus_score: int
    switch_count: int
    activity_breakdown: Dict[str, float]
    hourly_scores: List[Tuple[int, int]]
    productivity_score: int = 0
    death_loops: List[Dict] = field(default_factory=list)
    task_switch_count: int = 0
    task_breakdown: Dict[str, float] = field(default_factory=dict)
    task_deep_work_breakdown: Dict[str, float] = field(default_factory=dict)
    continuous_focus_hours: Optional[float] = None
    analysis_version: int = FOCUS_ANALYSIS_VERSION
    task_coverage: float = 0.0
    focus_confidence: str = "low"
    focus_switch_source: str = "activity"
    hourly_metrics: List[HourlyFocusMetric] = field(default_factory=list)
    report_date: Optional[date] = None
    project_breakdown: Dict[str, float] = field(default_factory=dict)
    quality: Dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.continuous_focus_hours is None:
            self.continuous_focus_hours = self.deep_work_hours
        else:
            self.deep_work_hours = self.continuous_focus_hours


class PatternAnalyzer:
    def __init__(self, config: AnalysisConfig):
        self.config = config
        self.deep_work_threshold = config.deep_work_threshold_minutes
        self.work_hours_start = self._parse_clock(config.work_hours_start)
        self.work_hours_end = self._parse_clock(config.work_hours_end)
        self.work_days = set(config.work_days)
        self.distraction_apps = {app.lower() for app in config.distraction_apps}
        self.social_apps = {app.lower() for app in config.social_apps}
        self.restrict_to_work_schedule = config.restrict_to_work_schedule
        self.heartbeat_gap_tolerance = config.heartbeat_gap_tolerance_seconds

    def analyze(self, slices: List[ActivitySlice], rules: List[RuleResult]) -> AnalysisResult:
        if len(slices) != len(rules):
            raise ValueError(
                f"slices/rules length mismatch: {len(slices)} != {len(rules)}"
            )
        if not slices:
            return AnalysisResult(
                total_hours=0.0,
                effective_hours=0.0,
                deep_work_hours=0.0,
                focus_score=0,
                switch_count=0,
                activity_breakdown={},
                hourly_scores=[],
            )

        total = self._total_hours(slices, rules)
        effective = self._effective_hours(slices, rules)
        deep_work, task_deep = self._deep_work_metrics(slices, rules)
        switches = self._count_switches(slices, rules)
        task_switches = self._count_task_switches(slices, rules)
        breakdown = self._activity_breakdown(slices, rules)
        hourly_metrics = self._hourly_metrics(slices, rules)
        hourly = [(item.hour, item.score) for item in hourly_metrics]
        task_coverage = self._task_coverage(slices, rules, effective)
        use_tasks = task_coverage >= TASK_COVERAGE_THRESHOLD
        focus_switches = task_switches if use_tasks else switches
        focus = self._focus_score(deep_work, focus_switches, breakdown, total, effective)
        productivity = self._productivity_score(slices, rules)
        loops = self._detect_death_loops(slices, rules)
        task_breakdown = self._task_breakdown(slices, rules)

        return AnalysisResult(
            total_hours=total,
            effective_hours=effective,
            deep_work_hours=deep_work,
            focus_score=focus,
            switch_count=switches,
            activity_breakdown=breakdown,
            hourly_scores=hourly,
            productivity_score=productivity,
            death_loops=loops,
            task_switch_count=task_switches,
            task_breakdown=task_breakdown,
            task_deep_work_breakdown=task_deep,
            continuous_focus_hours=deep_work,
            task_coverage=task_coverage,
            focus_confidence=self._focus_confidence(task_coverage, effective),
            focus_switch_source="task" if use_tasks else "activity",
            hourly_metrics=hourly_metrics,
        )

    @staticmethod
    def _parse_clock(value: str) -> time:
        try:
            return datetime.strptime(value, "%H:%M").time()
        except ValueError:
            return time(0, 0)

    def _include_in_analysis(self, s: ActivitySlice, r: RuleResult) -> bool:
        return bool(self._analysis_segments(s, r))

    def _analysis_segments(
        self, s: ActivitySlice, r: RuleResult, split_by_hour: bool = False
    ) -> List[ActivitySlice]:
        if s.is_afk or getattr(r, "skip_analysis", False):
            return []

        segments = self._clip_to_work_schedule(s)
        if not split_by_hour:
            return segments

        split_segments: List[ActivitySlice] = []
        for segment in segments:
            split_segments.extend(self._split_slice_by_hour(segment))
        return split_segments

    def _clip_to_work_schedule(self, s: ActivitySlice) -> List[ActivitySlice]:
        if s.end <= s.start or s.duration <= 0:
            return []
        if not self.restrict_to_work_schedule:
            return [s]

        segments: List[ActivitySlice] = []
        current_date = s.start.date() - timedelta(days=1)
        last_date = s.end.date()
        while current_date <= last_date:
            if not self.work_days or current_date.isoweekday() in self.work_days:
                work_start = datetime.combine(current_date, self.work_hours_start)
                end_date = current_date
                if self.work_hours_start > self.work_hours_end:
                    end_date = current_date + timedelta(days=1)
                work_end = datetime.combine(end_date, self.work_hours_end)
                if s.start.tzinfo is not None:
                    work_start = work_start.replace(tzinfo=s.start.tzinfo)
                    work_end = work_end.replace(tzinfo=s.start.tzinfo)

                segment_start = max(s.start, work_start)
                segment_end = min(s.end, work_end)
                if segment_start < segment_end:
                    segments.append(self._copy_segment(s, segment_start, segment_end))

            current_date += timedelta(days=1)

        return segments

    @staticmethod
    def _copy_segment(
        s: ActivitySlice, segment_start: datetime, segment_end: datetime
    ) -> ActivitySlice:
        return replace(
            s,
            start=segment_start,
            end=segment_end,
            duration=(segment_end - segment_start).total_seconds(),
        )

    def _within_work_schedule(self, s: ActivitySlice) -> bool:
        # Kept for callers that only need a boolean. Metrics use
        # _clip_to_work_schedule so partial overlaps are preserved.
        return (
            not self.restrict_to_work_schedule
            or bool(self._clip_to_work_schedule(s))
        )

    def _activity_type(self, s: ActivitySlice, r: RuleResult) -> str:
        if r.activity_type != "unknown":
            return r.activity_type

        app_lower = s.primary_app.lower()
        if any(app in app_lower for app in self.distraction_apps):
            return "entertainment"
        if any(app in app_lower for app in self.social_apps):
            return "social"
        return r.activity_type

    def _total_hours(
        self, slices: List[ActivitySlice], rules: Optional[List[RuleResult]] = None
    ) -> float:
        if rules is None:
            return (
                sum(
                    segment.duration
                    for s in slices
                    if not s.is_afk
                    for segment in self._clip_to_work_schedule(s)
                )
                / 3600
            )
        return sum(
            segment.duration
            for s, r in zip(slices, rules)
            for segment in self._analysis_segments(s, r)
        ) / 3600

    def _effective_hours(self, slices: List[ActivitySlice], rules: List[RuleResult]) -> float:
        total = 0.0
        for s, r in zip(slices, rules):
            if self._activity_type(s, r) in DISTRACTION_TYPES:
                continue
            total += sum(segment.duration for segment in self._analysis_segments(s, r))
        return total / 3600

    def _deep_work_hours(self, slices: List[ActivitySlice], rules: List[RuleResult]) -> float:
        return self._deep_work_metrics(slices, rules)[0]

    def _deep_work_metrics(
        self, slices: List[ActivitySlice], rules: List[RuleResult]
    ) -> Tuple[float, Dict[str, float]]:
        if not slices:
            return 0.0, {}

        deep_seconds = 0.0
        current_streak_sec = 0.0
        current_core_sec = 0.0
        current_task_key: Optional[str] = None
        current_task_label: Optional[str] = None
        penetration_sec = 0.0  # Time in tolerated non-deep-work gaps
        low_conf_research_sec = 0.0
        task_deep_seconds: Dict[str, float] = defaultdict(float)

        def flush_streak() -> None:
            nonlocal deep_seconds, current_streak_sec, current_core_sec
            nonlocal current_task_key, current_task_label
            nonlocal penetration_sec, low_conf_research_sec
            if current_streak_sec >= self.deep_work_threshold * 60:
                deep_seconds += current_streak_sec
                if current_task_label:
                    task_deep_seconds[current_task_label] += current_streak_sec
            current_streak_sec = 0.0
            current_core_sec = 0.0
            current_task_key = None
            current_task_label = None
            penetration_sec = 0.0
            low_conf_research_sec = 0.0

        def align_task(segment: ActivitySlice) -> None:
            nonlocal current_task_key, current_task_label
            key = self._task_key(segment)
            if current_streak_sec > 0 and key != current_task_key:
                flush_streak()
            if current_streak_sec == 0:
                current_task_key = key
                current_task_label = self._task_label(segment) if key else None

        previous_end: Optional[datetime] = None
        ordered = sorted(zip(slices, rules), key=lambda item: item[0].start)
        for s, r in ordered:
            if previous_end is not None and not self._is_continuous(
                previous_end, s.start
            ):
                flush_streak()
            previous_end = max(previous_end, s.end) if previous_end is not None else s.end

            if s.is_afk:
                flush_streak()
                continue

            if getattr(r, "skip_analysis", False):
                flush_streak()
                continue

            segments = self._analysis_segments(s, r)
            if not segments:
                flush_streak()
                continue

            for segment in segments:
                activity_type = self._activity_type(segment, r)

                if self._is_core_deep_work(segment, r, activity_type):
                    align_task(segment)
                    current_streak_sec += segment.duration
                    current_core_sec += segment.duration
                    low_conf_research_sec = 0.0
                    continue

                if self._is_deep_support_work(
                    segment,
                    r,
                    activity_type,
                    current_core_sec=current_core_sec,
                    low_conf_research_sec=low_conf_research_sec,
                ):
                    align_task(segment)
                    current_streak_sec += segment.duration
                    if activity_type == "research" and not self._is_deep_research(segment, r):
                        low_conf_research_sec += segment.duration
                    continue

                # Tolerate brief unknown gaps without breaking a real work chain.
                remaining_penetration = PENETRATION_TOLERANCE - penetration_sec
                if (
                    activity_type == "unknown"
                    and remaining_penetration > 0
                    and segment.duration <= remaining_penetration
                ):
                    penetration_sec += segment.duration
                    continue

                flush_streak()

        flush_streak()

        return (
            deep_seconds / 3600,
            {task: seconds / 3600 for task, seconds in task_deep_seconds.items()},
        )

    def _is_core_deep_work(
        self, s: ActivitySlice, r: RuleResult, activity_type: str
    ) -> bool:
        if activity_type in CORE_DEEP_WORK_TYPES:
            return True
        return activity_type == "research" and self._is_deep_research(s, r)

    @staticmethod
    def _is_deep_research(s: ActivitySlice, r: RuleResult) -> bool:
        site_type = getattr(s, "site_type", None)
        if site_type in DEEP_RESEARCH_SITE_TYPES:
            return True
        return r.activity_type == "research" and r.confidence >= 0.75

    def _is_deep_support_work(
        self,
        s: ActivitySlice,
        r: RuleResult,
        activity_type: str,
        *,
        current_core_sec: float,
        low_conf_research_sec: float,
    ) -> bool:
        if current_core_sec < SUPPORT_CONTEXT_MIN_SEC:
            return False

        if activity_type in SUPPORT_DEEP_WORK_TYPES:
            return True

        if activity_type == "research" and not self._is_deep_research(s, r):
            site_type = getattr(s, "site_type", None)
            if site_type == "search":
                return low_conf_research_sec + s.duration <= LOW_CONF_RESEARCH_TOLERANCE
            return s.duration <= PENETRATION_TOLERANCE

        return False

    @staticmethod
    def _task_key(s: ActivitySlice) -> Optional[str]:
        confidence = float(getattr(s, "task_confidence", 0.0) or 0.0)
        task_id = getattr(s, "task_id", None)
        if (
            confidence >= TRUSTED_TASK_CONFIDENCE
            and task_id
            and not str(task_id).startswith("unknown:")
        ):
            return str(task_id)
        git_repo = getattr(s, "git_repo", None)
        if git_repo:
            git_branch = getattr(s, "git_branch", None) or ""
            return f"repo:{git_repo}:{git_branch}"
        project = getattr(s, "semantic_project", None)
        if project and confidence >= TRUSTED_TASK_CONFIDENCE:
            return f"project:{project}"
        return None

    @staticmethod
    def _task_label(s: ActivitySlice) -> Optional[str]:
        return (
            getattr(s, "task_label", None)
            or getattr(s, "semantic_project", None)
            or getattr(s, "git_repo", None)
            or getattr(s, "task_id", None)
        )

    def _is_continuous(self, previous_end: datetime, current_start: datetime) -> bool:
        return (current_start - previous_end).total_seconds() <= self.heartbeat_gap_tolerance

    def _task_coverage(
        self,
        slices: List[ActivitySlice],
        rules: List[RuleResult],
        effective_hours: float,
    ) -> float:
        if effective_hours <= 0:
            return 0.0
        known_seconds = 0.0
        for s, r in zip(slices, rules):
            if not self._task_key(s) or self._activity_type(s, r) in DISTRACTION_TYPES:
                continue
            known_seconds += sum(
                segment.duration for segment in self._analysis_segments(s, r)
            )
        return max(0.0, min(1.0, known_seconds / (effective_hours * 3600)))

    @staticmethod
    def _focus_confidence(task_coverage: float, effective_hours: float) -> str:
        if effective_hours < 1.0:
            return "low"
        if task_coverage >= 0.80:
            return "high"
        if task_coverage >= TASK_COVERAGE_THRESHOLD:
            return "medium"
        return "low"

    @staticmethod
    def _activity_cluster(activity_type: str) -> str:
        for cluster, types in _ACTIVITY_CLUSTERS.items():
            if activity_type in types:
                return cluster
        return "other"

    def _count_switches(self, slices: List[ActivitySlice], rules: List[RuleResult]) -> int:
        if len(rules) < 2:
            return 0

        # Build sustained segments: merge consecutive same-type entries
        DEBOUNCE_THRESHOLD = 30  # seconds - segments shorter than this are noise
        segments: List[Tuple[int, str, float]] = []
        chain = -1
        previous_end: Optional[datetime] = None

        for s, r in sorted(zip(slices, rules), key=lambda item: item[0].start):
            activity_type = self._activity_type(s, r)
            analysis_segments = self._analysis_segments(s, r)
            if not analysis_segments:
                previous_end = None
                continue
            for segment in analysis_segments:
                if previous_end is None or not self._is_continuous(
                    previous_end, segment.start
                ):
                    chain += 1
                if (
                    segments
                    and segments[-1][0] == chain
                    and segments[-1][1] == activity_type
                ):
                    segments[-1] = (
                        chain,
                        activity_type,
                        segments[-1][2] + segment.duration,
                    )
                else:
                    segments.append((chain, activity_type, segment.duration))
                previous_end = (
                    max(previous_end, segment.end)
                    if previous_end is not None
                    else segment.end
                )

        # Filter noise, map to work clusters, count cluster transitions only
        filtered: List[Tuple[int, str]] = []
        for chain_id, activity_type, duration in segments:
            if duration < DEBOUNCE_THRESHOLD:
                continue
            cluster = self._activity_cluster(activity_type)
            if filtered and filtered[-1] == (chain_id, cluster):
                continue
            filtered.append((chain_id, cluster))

        return sum(
            1
            for previous, current in zip(filtered, filtered[1:])
            if previous[0] == current[0] and previous[1] != current[1]
        )

    def _count_task_switches(
        self, slices: List[ActivitySlice], rules: List[RuleResult]
    ) -> int:
        if len(slices) < 2:
            return 0

        DEBOUNCE_THRESHOLD = 30
        segments: List[Tuple[int, str, float]] = []
        chain = -1
        previous_end: Optional[datetime] = None
        for s, r in sorted(zip(slices, rules), key=lambda item: item[0].start):
            analysis_segments = self._analysis_segments(s, r)
            if not analysis_segments:
                previous_end = None
                continue
            for segment in analysis_segments:
                if previous_end is None or not self._is_continuous(
                    previous_end, segment.start
                ):
                    chain += 1
                key = self._task_key(segment)
                if key:
                    if (
                        segments
                        and segments[-1][0] == chain
                        and segments[-1][1] == key
                    ):
                        segments[-1] = (
                            chain,
                            key,
                            segments[-1][2] + segment.duration,
                        )
                    else:
                        segments.append((chain, key, segment.duration))
                previous_end = (
                    max(previous_end, segment.end)
                    if previous_end is not None
                    else segment.end
                )

        filtered: List[Tuple[int, str]] = []
        for chain_id, key, duration in segments:
            if duration < DEBOUNCE_THRESHOLD:
                continue
            if filtered and filtered[-1] == (chain_id, key):
                continue
            filtered.append((chain_id, key))
        return sum(
            1
            for previous, current in zip(filtered, filtered[1:])
            if previous[0] == current[0] and previous[1] != current[1]
        )

    def _activity_breakdown(
        self, slices: List[ActivitySlice], rules: List[RuleResult]
    ) -> Dict[str, float]:
        totals: Dict[str, float] = defaultdict(float)
        for s, r in zip(slices, rules):
            activity_type = self._activity_type(s, r)
            for segment in self._analysis_segments(s, r):
                totals[activity_type] += segment.duration

        total_sec = sum(totals.values())
        if total_sec == 0:
            return {}

        return {k: v / 3600 for k, v in totals.items()}

    def _task_breakdown(
        self, slices: List[ActivitySlice], rules: List[RuleResult]
    ) -> Dict[str, float]:
        totals: Dict[str, float] = defaultdict(float)
        for s, r in zip(slices, rules):
            if self._activity_type(s, r) in DISTRACTION_TYPES:
                continue
            label = self._task_label(s)
            if not label or str(label).startswith("unknown:"):
                continue
            for segment in self._analysis_segments(s, r):
                totals[str(label)] += segment.duration
        return {k: v / 3600 for k, v in totals.items()}

    def _hourly_metrics(
        self, slices: List[ActivitySlice], rules: List[RuleResult]
    ) -> List[HourlyFocusMetric]:
        hourly: Dict[int, List[Tuple[ActivitySlice, RuleResult]]] = defaultdict(list)
        for s, r in zip(slices, rules):
            for segment in self._analysis_segments(s, r, split_by_hour=True):
                hourly[segment.start.hour].append((segment, r))

        metrics: List[HourlyFocusMetric] = []
        for hour in sorted(hourly.keys()):
            items = hourly[hour]
            h_slices = [s for s, _ in items]
            h_rules = [r for _, r in items]
            deep = self._deep_work_hours(h_slices, h_rules)
            switches = self._count_switches(h_slices, h_rules)
            task_switches = self._count_task_switches(h_slices, h_rules)
            breakdown = self._activity_breakdown(h_slices, h_rules)
            total = self._total_hours(h_slices, h_rules)
            effective = self._effective_hours(h_slices, h_rules)
            task_coverage = self._task_coverage(h_slices, h_rules, effective)
            focus_switches = (
                task_switches
                if task_coverage >= TASK_COVERAGE_THRESHOLD
                else switches
            )
            score = self._focus_score(deep, focus_switches, breakdown, total, effective)
            metrics.append(
                HourlyFocusMetric(
                    hour=hour,
                    score=score,
                    total_hours=total,
                    effective_hours=effective,
                    task_coverage=task_coverage,
                    confidence=self._focus_confidence(task_coverage, effective),
                    switch_source=(
                        "task"
                        if task_coverage >= TASK_COVERAGE_THRESHOLD
                        else "activity"
                    ),
                )
            )

        return metrics

    def _hourly_scores(
        self, slices: List[ActivitySlice], rules: List[RuleResult]
    ) -> List[Tuple[int, int]]:
        """Compatibility projection for callers that only consume hour/score."""
        return [
            (item.hour, item.score)
            for item in self._hourly_metrics(slices, rules)
        ]

    @staticmethod
    def _split_slice_by_hour(s: ActivitySlice) -> List[ActivitySlice]:
        """Split a slice at hour boundaries for accurate hourly aggregation."""
        if s.end <= s.start or s.duration <= 0:
            return []

        segments: List[ActivitySlice] = []
        cursor = s.start
        while cursor < s.end:
            next_hour = cursor.replace(minute=0, second=0, microsecond=0) + timedelta(
                hours=1
            )
            segment_end = min(s.end, next_hour)
            segment_duration = (segment_end - cursor).total_seconds()
            if segment_duration > 0:
                segments.append(
                    replace(
                        s,
                        start=cursor,
                        end=segment_end,
                        duration=segment_duration,
                    )
                )
            cursor = segment_end

        return segments

    def _focus_score(
        self,
        deep_work_hours: float,
        switch_count: int,
        breakdown: Dict[str, float],
        total_hours: float,
        effective_hours: float = 0.0,
    ) -> int:
        score = 60.0

        deep_work_bonus = min(deep_work_hours * 2 * 10, 30)
        score += deep_work_bonus

        if effective_hours > 0:
            switch_rate = switch_count / effective_hours
            switch_penalty = min(switch_rate * 4, 30)
        else:
            switch_penalty = min(switch_count * 3, 30)
        score -= switch_penalty

        if total_hours > 0:
            distraction_hours = sum(
                breakdown.get(t, 0) for t in DISTRACTION_TYPES
            )
            distraction_ratio = distraction_hours / total_hours
            score -= distraction_ratio * 40

        return int(max(0, min(100, score)))

    def _productivity_score(self, slices: List[ActivitySlice], rules: List["RuleResult"]) -> int:
        """Weighted productivity score (0-100). Uses rule weight for nuance."""
        from aw_coach.rules.engine import DEFAULT_WEIGHTS

        total_weighted = 0.0
        total_duration = 0.0

        for s, r in zip(slices, rules):
            activity_type = self._activity_type(s, r)
            weight = (
                r.weight
                if r.weight is not None
                else DEFAULT_WEIGHTS.get(activity_type, 0.0)
            )
            for segment in self._analysis_segments(s, r):
                total_weighted += weight * segment.duration
                total_duration += segment.duration

        if total_duration == 0:
            return 0

        raw = total_weighted / total_duration  # Range: -0.5 to 1.0
        normalized = (raw + 0.5) / 1.5 * 100  # Map to 0-100
        return int(max(0, min(100, normalized)))

    def _detect_death_loops(
        self, slices: List[ActivitySlice], rules: Optional[List[RuleResult]] = None
    ) -> List[Dict]:
        """Detect A↔B repetitive switching patterns (>=3 full alternations)."""
        if len(slices) < 6:
            return []

        loops = []
        chains: List[List[str]] = []
        current: List[str] = []
        previous_end: Optional[datetime] = None
        pairs: List[Tuple[ActivitySlice, Optional[RuleResult]]] = (
            sorted(zip(slices, rules), key=lambda item: item[0].start)
            if rules is not None
            else [(s, None) for s in sorted(slices, key=lambda item: item.start)]
        )
        for s, r in pairs:
            segments = (
                self._analysis_segments(s, r)
                if r is not None
                else ([] if s.is_afk else self._clip_to_work_schedule(s))
            )
            if not segments:
                if current:
                    chains.append(current)
                    current = []
                previous_end = None
                continue
            for segment in segments:
                if previous_end is None or not self._is_continuous(
                    previous_end, segment.start
                ):
                    if current:
                        chains.append(current)
                    current = []
                current.append(segment.primary_app)
                previous_end = (
                    max(previous_end, segment.end)
                    if previous_end is not None
                    else segment.end
                )
        if current:
            chains.append(current)

        offset = 0
        for apps in chains:
            i = 0
            while i < len(apps) - 5:
                a, b = apps[i], apps[i + 1]
                if a == b:
                    i += 1
                    continue

                alternations = 0
                j = i
                while j < len(apps):
                    expected_a = a if (j - i) % 2 == 0 else b
                    if apps[j] == expected_a:
                        if (j - i) % 2 == 1:
                            alternations += 1
                        j += 1
                    else:
                        break

                if alternations >= 3:
                    loops.append(
                        {
                            "apps": [a, b],
                            "alternations": alternations,
                            "start_index": offset + i,
                        }
                    )
                    i = j
                else:
                    i += 1
            offset += len(apps)

        return loops
