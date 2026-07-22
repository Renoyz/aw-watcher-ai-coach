"""Tests for task signals, fusion, and tracker."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from aw_coach.collector import ActivitySlice
from aw_coach.config import TasksConfig
from aw_coach.enriched_state import SemanticWorkState
from aw_coach.rules.engine import RuleResult
from aw_coach.task_fusion import TaskFusionEngine
from aw_coach.task_signals import TaskSignalExtractor, annotate_task_slices
from aw_coach.task_tracker import TaskSessionTracker


def _state(**kwargs) -> SemanticWorkState:
    defaults = dict(
        updated_at=datetime.now(),
        current_app="Code",
        current_title="main.py - aw-coach",
        likely_mode="coding",
        activity_type="programming",
        semantic_project="aw-coach",
        semantic_filename="main.py",
    )
    defaults.update(kwargs)
    return SemanticWorkState(**defaults)


class TestTaskSignals:
    def test_file_and_project_task_id(self):
        ext = TaskSignalExtractor(TasksConfig())
        task = ext.extract(
            app="Code",
            title="scheduler.py - aw-coach",
            url=None,
            likely_mode="coding",
            activity_type="programming",
            project="aw-coach",
            filename="scheduler.py",
        )
        # Filenames are evidence only; opening a file is not a task switch.
        assert task.task_id == "aw-coach"
        assert task.intent == "implement"
        assert any(e.value == "scheduler.py" for e in task.evidence)

    def test_github_issue_url(self):
        ext = TaskSignalExtractor(TasksConfig())
        task = ext.extract(
            app="Chrome",
            title="Issue #42",
            url="https://github.com/org/repo/issues/42",
            likely_mode="researching",
            activity_type="research",
        )
        assert task.task_id == "github:repo#42"

    def test_github_and_gitlab_list_pages_are_not_issue_tasks(self):
        ext = TaskSignalExtractor(TasksConfig())

        github = ext.extract(
            app="Chrome",
            title="Issues",
            url="https://github.com/org/repo/issues",
            likely_mode="researching",
            activity_type="research",
        )
        gitlab = ext.extract(
            app="Chrome",
            title="Merge requests",
            url="https://gitlab.com/org/repo/-/merge_requests",
            likely_mode="reviewing",
            activity_type="research",
        )

        assert github.task_id == "unknown:research"
        assert gitlab.task_id == "unknown:research"

    def test_gitlab_canonical_issue_url(self):
        ext = TaskSignalExtractor(TasksConfig())

        task = ext.extract(
            app="Chrome",
            title="Issue 42",
            url="https://gitlab.com/org/repo/-/issues/42",
            likely_mode="researching",
            activity_type="research",
        )

        assert task.task_id == "gitlab:repo#42"

    def test_expired_user_task_override_is_ignored(self):
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        ext = TaskSignalExtractor(
            TasksConfig(
                user_task_id="user:old",
                user_task_label="Old override",
                user_task_date=yesterday,
            )
        )

        task = ext.extract(
            app="Code",
            title="main.py - aw-coach",
            url=None,
            likely_mode="coding",
            activity_type="programming",
            project="aw-coach",
            filename="main.py",
        )

        assert task.task_id != "user:old"

    def test_ssh_remote_task_signal(self, monkeypatch):
        monkeypatch.setattr(
            "aw_coach.task_signals.socket.gethostname", lambda: "local-laptop"
        )
        cfg = TasksConfig(aliases={"ubuntu": "机器人主控"})
        ext = TaskSignalExtractor(cfg)
        task = ext.extract(
            app="gnome-terminal",
            title="sunrise@ubuntu: ~/x_system",
            url=None,
            likely_mode="terminal",
            activity_type="programming",
        )
        assert task.task_id == "x_system"
        assert task.label == "x_system"
        assert task.confidence == 0.45

    def test_local_prompt_no_ssh_signal(self, monkeypatch):
        monkeypatch.setattr(
            "aw_coach.task_signals.socket.gethostname", lambda: "local-laptop"
        )
        ext = TaskSignalExtractor(TasksConfig())
        task = ext.extract(
            app="gnome-terminal",
            title="yz@local-laptop: ~/projects",
            url=None,
            likely_mode="terminal",
            activity_type="programming",
        )
        assert not task.task_id.startswith("ssh:")

    def test_project_only_candidate_avoids_unknown_activity(self):
        ext = TaskSignalExtractor(TasksConfig())
        task = ext.extract(
            app="Code",
            title="x_system",
            url=None,
            likely_mode="coding",
            activity_type="programming",
            project="x_system",
        )
        assert task.task_id == "x_system"
        assert task.project == "x_system"

    def test_mode_change_does_not_change_task_id(self):
        ext = TaskSignalExtractor(TasksConfig())
        coding = ext.extract(
            app="Code",
            title="hotspot.sh",
            url=None,
            likely_mode="coding",
            activity_type="programming",
            project="x_system",
        )
        testing = ext.extract(
            app="gnome-terminal",
            title="pytest",
            url=None,
            likely_mode="testing",
            activity_type="programming",
            project="x_system",
        )
        assert coding.task_id == testing.task_id == "x_system"
        assert coding.intent == "implement"
        assert testing.intent == "test"

    def test_host_suffixed_project_normalizes_via_alias_or_base(self):
        aliased = TaskSignalExtractor(
            TasksConfig(aliases={"x_system@drobot": "x_system"})
        )
        task = aliased.extract(
            app="Code",
            title="main.cpp",
            url=None,
            likely_mode="coding",
            activity_type="programming",
            project="x_system@drobot",
        )
        assert task.task_id == "x_system"

        plain = TaskSignalExtractor(TasksConfig())
        task = plain.extract(
            app="Code",
            title="main.cpp",
            url=None,
            likely_mode="coding",
            activity_type="programming",
            project="x_system@drobot",
        )
        assert task.task_id == "x_system"

    def test_slash_compound_project_resolves_via_segment_alias(self):
        ext = TaskSignalExtractor(
            TasksConfig(aliases={"X System": "x_system"})
        )
        task = ext.extract(
            app="firefox",
            title="X-Robot / X System · GitLab",
            url=None,
            likely_mode="browsing",
            activity_type="programming",
            project="X-Robot / X System",
        )
        assert task.project == "x_system"
        assert task.task_id == "x_system"

    def test_generic_dir_falls_back_to_git_repo_or_none(self):
        from aw_coach.git_context import GitContext

        ext = TaskSignalExtractor(TasksConfig())
        with_repo = ext.extract(
            app="gnome-terminal",
            title="make",
            url=None,
            likely_mode="building",
            activity_type="programming",
            git_ctx=GitContext(repo_name="x_system", branch="main"),
            project="build",
        )
        assert with_repo.task_id == "x_system"

        without_repo = ext.extract(
            app="gnome-terminal",
            title="sunrise@drobot: ~/build",
            url=None,
            likely_mode="terminal",
            activity_type="programming",
            project="build@drobot",
        )
        assert without_repo.task_id == "unknown:programming"
        assert without_repo.project is None

    def test_branch_becomes_work_item_in_task_id(self):
        from aw_coach.git_context import GitContext

        ext = TaskSignalExtractor(TasksConfig())
        task = ext.extract(
            app="gnome-terminal",
            title="git status",
            url=None,
            likely_mode="coding",
            activity_type="programming",
            git_ctx=GitContext(repo_name="x_system", branch="feature/2.7.1"),
        )
        assert task.task_id == "x_system:feature/2.7.1"
        assert task.project == "x_system"
        assert task.intent == "implement"

    def test_ssh_target_adds_evidence_without_identity_change(self):
        ext = TaskSignalExtractor(TasksConfig())
        task = ext.extract(
            app="gnome-terminal",
            title="htop",
            url=None,
            likely_mode="terminal",
            activity_type="programming",
            project="x_system",
            ssh_target="sunrise@drobot",
        )
        assert task.task_id == "x_system"
        ssh_ev = [e for e in task.evidence if e.source == "ssh"]
        assert ssh_ev and ssh_ev[0].value == "sunrise@drobot"

    def test_ssh_target_matching_title_host_boosts_confidence(self, monkeypatch):
        monkeypatch.setattr(
            "aw_coach.task_signals.socket.gethostname", lambda: "local-laptop"
        )
        ext = TaskSignalExtractor(TasksConfig())
        task = ext.extract(
            app="gnome-terminal",
            title="sunrise@drobot: ~/x_system",
            url=None,
            likely_mode="terminal",
            activity_type="programming",
            ssh_target="sunrise@drobot",
        )
        assert task.task_id == "x_system"
        assert task.confidence == 0.85

    def test_ssh_target_mismatched_title_host_keeps_base_confidence(self, monkeypatch):
        monkeypatch.setattr(
            "aw_coach.task_signals.socket.gethostname", lambda: "local-laptop"
        )
        ext = TaskSignalExtractor(TasksConfig())
        task = ext.extract(
            app="gnome-terminal",
            title="sunrise@drobot: ~/x_system",
            url=None,
            likely_mode="terminal",
            activity_type="programming",
            ssh_target="ops@other-host",
        )
        assert task.task_id == "x_system"
        assert task.confidence == 0.45

    def test_conflicting_git_context_is_dropped_in_favor_of_title(self):
        start = datetime(2026, 6, 11, 10, 0)
        slices = [
            ActivitySlice(
                start=start,
                end=start + timedelta(minutes=2),
                duration=120,
                is_afk=False,
                primary_app="gnome-terminal",
                primary_title="aw-watcher-ai-coach",
                git_repo="x_system",
                git_branch="feature/yangzhe/pose_validate",
            )
        ]
        rules = [RuleResult("programming", 0.9, "rule")]

        annotate_task_slices(slices, rules, TasksConfig())

        # The context snapshot described another terminal window; the focused
        # window's title wins and the foreign branch must not leak in.
        assert slices[0].semantic_project == "aw-watcher-ai-coach"
        assert slices[0].task_id == "aw-watcher-ai-coach"

    def test_consistent_git_context_still_drives_work_item(self):
        start = datetime(2026, 6, 11, 10, 0)
        slices = [
            ActivitySlice(
                start=start,
                end=start + timedelta(minutes=2),
                duration=120,
                is_afk=False,
                primary_app="gnome-terminal",
                primary_title="⠇ x_system",
                git_repo="x_system",
                git_branch="feature/2.7.1",
            )
        ]
        rules = [RuleResult("programming", 0.9, "rule")]

        annotate_task_slices(slices, rules, TasksConfig())

        assert slices[0].task_id == "x_system:feature/2.7.1"

    def test_annotate_task_slices_prefers_git_repo(self):
        start = datetime(2026, 6, 11, 10, 0)
        slices = [
            ActivitySlice(
                start=start,
                end=start + timedelta(minutes=10),
                duration=600,
                is_afk=False,
                primary_app="gnome-terminal",
                primary_title="pytest",
                git_repo="aw-coach",
                git_branch="feat/context",
                terminal_action="testing",
            )
        ]
        rules = [RuleResult("programming", 0.9, "rule")]

        annotate_task_slices(slices, rules, TasksConfig())

        assert slices[0].semantic_project == "aw-coach"
        assert slices[0].task_id == "aw-coach:feat/context"
        assert slices[0].task_confidence >= 0.75

    def test_support_activity_inherits_confirmed_project(self):
        start = datetime(2026, 6, 11, 10, 0)
        slices = [
            ActivitySlice(
                start=start,
                end=start + timedelta(minutes=5),
                duration=300,
                is_afk=False,
                primary_app="Code",
                primary_title="main.py - aw-coach",
            ),
            ActivitySlice(
                start=start + timedelta(minutes=5),
                end=start + timedelta(minutes=12),
                duration=420,
                is_afk=False,
                primary_app="Chrome",
                primary_title="Python docs",
                web_url="https://docs.python.org/3/",
            ),
        ]
        rules = [
            RuleResult("programming", 0.9, "rule"),
            RuleResult("research", 0.5, "rule"),
        ]

        annotate_task_slices(slices, rules, TasksConfig())

        assert slices[1].semantic_project is None
        assert slices[1].task_id == "unknown:research"

    def test_browser_webmail_no_ssh_signal(self):
        ext = TaskSignalExtractor(TasksConfig())
        task = ext.extract(
            app="firefox",
            title="yz@gmail.com: Re: 会议 — Mozilla Firefox",
            url=None,
            likely_mode="browsing",
            activity_type="admin",
        )
        assert not task.task_id.startswith("ssh:")


class TestTaskFusion:
    def test_hysteresis_prevents_jitter_split(self):
        from aw_coach.task_models import WorkTask

        engine = TaskFusionEngine()
        t1 = WorkTask("aw-coach", "aw-coach", "aw-coach", "implement", 0.8)
        r1 = engine.resolve(t1, 30)
        assert r1.task_id == "aw-coach"

        t2 = WorkTask("other-repo", "other-repo", "other-repo", "implement", 0.8)
        r2 = engine.resolve(t2, 0.5)
        assert r2.task_id == "aw-coach"  # sub-second slices cannot confirm

        r3 = engine.resolve(t2, 30)
        assert r3.task_id == "aw-coach"  # 30.5s < 75s default

        r4 = engine.resolve(t2, 50)
        assert r4.task_id == "other-repo"  # 80.5s >= 75s confirms switch

    def test_strong_signal_switches_immediately(self):
        from aw_coach.task_models import WorkTask

        engine = TaskFusionEngine()
        engine.resolve(WorkTask("aw-coach", "aw-coach", "aw-coach", "implement", 0.65), 30)

        issue = WorkTask("github:repo#42", "GitHub issue #42", None, "research", 0.92)
        result = engine.resolve(issue, 0.5)
        assert result.task_id == "github:repo#42"

    def test_weak_signal_never_switches(self):
        from aw_coach.task_models import WorkTask

        engine = TaskFusionEngine()
        engine.resolve(WorkTask("x_system", "x_system", "x_system", "implement", 0.8), 30)

        weak = WorkTask("unknown:programming", "programming", None, "unknown", 0.2)
        for _ in range(10):
            result = engine.resolve(weak, 60)
        assert result.task_id == "unknown:programming"

    def test_reset_pending_discards_accumulated_time(self):
        from aw_coach.task_models import WorkTask

        engine = TaskFusionEngine()
        engine.resolve(WorkTask("a", "a", "a", "implement", 0.8), 30)
        candidate = WorkTask("b", "b", "b", "implement", 0.8)
        engine.resolve(candidate, 60)
        engine.reset_pending()  # AFK gap
        result = engine.resolve(candidate, 30)
        assert result.task_id == "a"  # 30s < 75s after reset

    def test_same_project_weaker_candidate_keeps_confirmed(self):
        from aw_coach.task_models import WorkTask

        engine = TaskFusionEngine()
        engine.resolve(
            WorkTask(
                "x_system:feature/2.7.1",
                "x_system (feature/2.7.1)",
                "x_system",
                "implement",
                0.82,
            ),
            30,
        )
        weaker = WorkTask("x_system", "x_system", "x_system", "research", 0.5)
        for _ in range(5):
            result = engine.resolve(weaker, 60)
        assert result.task_id == "x_system"

    def test_spinner_title_changes_do_not_switch_task(self):
        start = datetime(2026, 6, 11, 10, 0)
        slices = [
            ActivitySlice(
                start=start + timedelta(seconds=30 * i),
                end=start + timedelta(seconds=30 * (i + 1)),
                duration=30,
                is_afk=False,
                primary_app="gnome-terminal",
                primary_title=f"{spinner} x_system",
                git_repo="x_system",
                git_branch="main",
            )
            for i, spinner in enumerate("⠇⠧⠴⠇")
        ]
        rules = [RuleResult("programming", 0.9, "rule") for _ in slices]

        annotate_task_slices(slices, rules, TasksConfig())

        assert {s.task_id for s in slices} == {"x_system"}

    def test_replay_respects_slice_durations(self):
        start = datetime(2026, 6, 11, 10, 0)

        def make_slice(offset_sec, duration, project):
            return ActivitySlice(
                start=start + timedelta(seconds=offset_sec),
                end=start + timedelta(seconds=offset_sec + duration),
                duration=duration,
                is_afk=False,
                primary_app="Code",
                primary_title=f"{project} work",
                git_repo=project,
                git_branch="main",
            )

        slices = [
            make_slice(0, 60, "proj-a"),
            make_slice(60, 2, "proj-b"),   # brief flicker
            make_slice(62, 2, "proj-b"),
            make_slice(64, 120, "proj-a"),
        ]
        rules = [RuleResult("programming", 0.9, "rule") for _ in slices]

        annotate_task_slices(slices, rules, TasksConfig())

        assert [s.task_id for s in slices] == ["proj-a", "proj-a", "proj-a", "proj-a"]

    def test_afk_slice_resets_pending_in_replay(self):
        start = datetime(2026, 6, 11, 10, 0)

        def make_slice(offset_sec, duration, project, afk=False):
            return ActivitySlice(
                start=start + timedelta(seconds=offset_sec),
                end=start + timedelta(seconds=offset_sec + duration),
                duration=duration,
                is_afk=afk,
                primary_app="Code",
                primary_title=f"{project} work",
                git_repo=None if afk else project,
                git_branch=None if afk else "main",
            )

        slices = [
            make_slice(0, 60, "proj-a"),
            make_slice(60, 60, "proj-b"),      # pending 60s
            make_slice(120, 300, "proj-a", afk=True),  # AFK resets pending
            make_slice(420, 30, "proj-b"),     # only 30s after reset
        ]
        rules = [RuleResult("programming", 0.9, "rule") for _ in slices]

        annotate_task_slices(slices, rules, TasksConfig())

        assert slices[1].task_id == "proj-a"
        assert slices[3].task_id == "proj-b"


class TestTaskTracker:
    def test_duplicate_observation_end_does_not_accumulate(self):
        from aw_coach.task_models import WorkTask

        tracker = TaskSessionTracker()
        observed_end = datetime(2026, 6, 11, 10, 0)
        task = WorkTask("aw-coach:main.py", "main.py", "aw-coach", "implement", 0.7)
        session = tracker.update(
            task,
            _state(),
            observed_end,
            observation_duration_sec=30,
        )
        tracker.update(task, _state(), observed_end, observation_duration_sec=30)
        assert session.accumulated_sec == 30

    def test_pause_prevents_offline_gap_from_accumulating(self):
        from aw_coach.task_models import WorkTask

        tracker = TaskSessionTracker()
        start = datetime(2026, 6, 11, 10, 0)
        task = WorkTask("aw-coach:main.py", "main.py", "aw-coach", "implement", 0.7)
        tracker.update(task, _state(), start, observation_duration_sec=30)
        tracker.pause(start)
        resumed = tracker.update(
            task,
            _state(),
            start + timedelta(hours=1),
            observation_duration_sec=20,
        )
        assert sum(s.accumulated_sec for s in tracker.completed_sessions) == 30
        assert resumed.accumulated_sec == 20

    def test_tracks_session_duration(self):
        tracker = TaskSessionTracker()
        now = datetime(2026, 6, 11, 10, 0)
        from aw_coach.task_models import WorkTask

        task = WorkTask("aw-coach:main.py", "main.py", "aw-coach", "implement", 0.7)
        session = tracker.update(task, _state(), now)
        later = now + timedelta(minutes=2)
        tracker.update(task, _state(), later)
        assert session.accumulated_sec >= 60

    def test_tracker_snapshot_restores_active_session(self):
        from aw_coach.task_models import WorkTask

        tracker = TaskSessionTracker()
        start = datetime(2026, 6, 11, 10, 0)
        task = WorkTask("aw-coach:main.py", "main.py", "aw-coach", "implement", 0.7)
        tracker.update(task, _state(), start)
        tracker.update(task, _state(), start + timedelta(minutes=2))

        restored = TaskSessionTracker.from_json(tracker.to_json())
        session = restored.update(task, _state(), start + timedelta(minutes=4))

        assert session.started_at == start
        assert session.accumulated_sec >= 300

    def test_tracker_restore_caps_offline_gap(self):
        from aw_coach.task_models import WorkTask

        tracker = TaskSessionTracker()
        start = datetime(2026, 6, 11, 10, 0)
        task = WorkTask("aw-coach:main.py", "main.py", "aw-coach", "implement", 0.7)
        tracker.update(task, _state(), start)

        restored = TaskSessionTracker.from_json(tracker.to_json())
        session = restored.update(task, _state(), start + timedelta(hours=1))

        assert session.accumulated_sec == 360

    def test_tracker_restores_from_active_session(self):
        from aw_coach.task_models import TaskSession, WorkTask

        start = datetime(2026, 6, 11, 10, 0)
        active = TaskSession(
            task_id="aw-coach:main.py",
            label="main.py",
            project="aw-coach",
            intent="implement",
            started_at=start,
            accumulated_sec=180,
            confidence=0.7,
        )

        tracker = TaskSessionTracker.from_active_session(
            active,
            last_update=start + timedelta(minutes=3),
        )
        task = WorkTask("aw-coach:main.py", "main.py", "aw-coach", "implement", 0.7)
        session = tracker.update(task, _state(), start + timedelta(minutes=4))

        assert session.started_at == start
        assert session.accumulated_sec == 240

    def test_focused_signal_is_not_a_blocker(self):
        from aw_coach.task_models import WorkTask

        tracker = TaskSessionTracker()
        start = datetime(2026, 6, 11, 10, 0)
        task = WorkTask("aw-coach:main.py", "main.py", "aw-coach", "implement", 0.7)

        session = tracker.update(
            task,
            _state(detected_signal="focused", risk_level="normal"),
            start,
        )

        assert session.blockers == []

    def test_quality_risks_are_not_blockers_but_stuck_is(self):
        from aw_coach.task_models import WorkTask

        task = WorkTask("aw-coach:main.py", "main.py", "aw-coach", "implement", 0.7)
        for risk in ("fragmented", "distracted"):
            tracker = TaskSessionTracker()
            session = tracker.update(
                task,
                _state(detected_signal=None, risk_level=risk),
                datetime(2026, 6, 11, 10, 0),
            )
            assert session.blockers == []

        tracker = TaskSessionTracker()
        stuck = tracker.update(
            task,
            _state(detected_signal=None, risk_level="stuck"),
            datetime(2026, 6, 11, 10, 0),
        )
        assert stuck.blockers == ["stuck"]

    def test_tracker_handles_aware_restore_and_naive_live_time(self):
        from aw_coach.task_models import TaskSession, WorkTask

        naive_now = datetime(2026, 6, 11, 10, 4)
        aware_last_update = (naive_now - timedelta(minutes=1)).astimezone(timezone.utc)
        start = aware_last_update - timedelta(minutes=3)
        active = TaskSession(
            task_id="aw-coach:main.py",
            label="main.py",
            project="aw-coach",
            intent="implement",
            started_at=start,
            accumulated_sec=180,
            confidence=0.7,
        )
        tracker = TaskSessionTracker.from_active_session(
            active,
            last_update=aware_last_update,
        )
        task = WorkTask("aw-coach:main.py", "main.py", "aw-coach", "implement", 0.7)

        session = tracker.update(
            task,
            _state(),
            naive_now,
        )

        assert session.accumulated_sec == 240

    def test_tracker_splits_same_task_at_local_midnight(self):
        from aw_coach.task_models import WorkTask

        tracker = TaskSessionTracker()
        task = WorkTask("aw-coach:main.py", "main.py", "aw-coach", "implement", 0.7)
        before_midnight = datetime(2026, 6, 11, 23, 59)
        after_midnight = datetime(2026, 6, 12, 0, 1)

        tracker.update(task, _state(), before_midnight)
        current = tracker.update(task, _state(), after_midnight)

        completed = tracker.completed_sessions
        assert len(completed) == 1
        assert completed[0].ended_at == datetime(2026, 6, 12, 0, 0)
        assert completed[0].local_date == "2026-06-11"
        assert current.started_at == datetime(2026, 6, 12, 0, 0)
        assert current.local_date == "2026-06-12"
        assert current.last_observed_at == after_midnight
        assert current.accumulated_sec == 60

        tracker.flush(datetime(2026, 6, 12, 0, 2))

        assert len(tracker.completed_sessions) == 2
        assert [session.local_date for session in tracker.completed_sessions] == [
            "2026-06-11",
            "2026-06-12",
        ]
