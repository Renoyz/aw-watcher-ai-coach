"""Tests for DataCollector - merge logic and slice generation."""

import os
import time
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

from aw_coach.collector import (
    ActivitySlice,
    DataCollector,
    _local_to_utc,
    merge_events,
)
from aw_coach.git_context import GitContext


def test_collector_closes_owned_activitywatch_resources(monkeypatch):
    lock_file = Mock()
    request_queue = Mock()
    request_queue.is_alive.return_value = True
    client = Mock(
        instance=SimpleNamespace(fp=lock_file),
        request_queue=request_queue,
    )
    monkeypatch.setattr("aw_coach.collector._bounded_client", lambda _name: client)

    with DataCollector() as collector:
        assert collector.client is client

    client.disconnect.assert_called_once_with()
    lock_file.close.assert_called_once_with()


def test_collector_does_not_close_injected_client():
    client = Mock()

    with DataCollector(client=client):
        pass

    client.disconnect.assert_not_called()


def _make_window_event(ts: datetime, duration_sec: float, app: str, title: str):
    """Helper to create a mock window event."""
    return {
        "timestamp": ts,
        "duration": timedelta(seconds=duration_sec),
        "data": {"app": app, "title": title},
    }


def _make_afk_event(ts: datetime, duration_sec: float, status: str = "not-afk"):
    """Helper to create a mock AFK event."""
    return {
        "timestamp": ts,
        "duration": timedelta(seconds=duration_sec),
        "data": {"status": status},
    }


class TestMergeEvents:
    def test_single_window_not_afk(self):
        """Single window event during not-afk period produces one slice."""
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [_make_window_event(t0, 300, "vscode", "main.py - project")]
        afk = [_make_afk_event(t0, 300, "not-afk")]

        slices = merge_events(windows, afk)

        assert len(slices) == 1
        assert slices[0].primary_app == "vscode"
        assert slices[0].primary_title == "main.py - project"
        assert slices[0].is_afk is False
        assert slices[0].duration == 300

    def test_single_window_afk(self):
        """Window event during AFK period is marked as AFK."""
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [_make_window_event(t0, 300, "vscode", "main.py")]
        afk = [_make_afk_event(t0, 300, "afk")]

        slices = merge_events(windows, afk)

        assert len(slices) == 1
        assert slices[0].is_afk is True

    def test_multiple_consecutive_apps(self):
        """Multiple consecutive window events produce multiple slices."""
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [
            _make_window_event(t0, 600, "vscode", "main.py"),
            _make_window_event(t0 + timedelta(seconds=600), 300, "chrome", "Google"),
        ]
        afk = [_make_afk_event(t0, 900, "not-afk")]

        slices = merge_events(windows, afk)

        assert len(slices) == 2
        assert slices[0].primary_app == "vscode"
        assert slices[0].duration == 600
        assert slices[1].primary_app == "chrome"
        assert slices[1].duration == 300

    def test_afk_splits_slice(self):
        """AFK event in the middle splits a window event into non-afk and afk parts."""
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [_make_window_event(t0, 600, "vscode", "main.py")]
        afk = [
            _make_afk_event(t0, 300, "not-afk"),
            _make_afk_event(t0 + timedelta(seconds=300), 300, "afk"),
        ]

        slices = merge_events(windows, afk)

        assert len(slices) == 2
        assert slices[0].is_afk is False
        assert slices[0].duration == 300
        assert slices[1].is_afk is True
        assert slices[1].duration == 300

    def test_empty_events(self):
        """No events produces empty slice list."""
        slices = merge_events([], [])
        assert slices == []

    def test_no_afk_events_defaults_to_active(self):
        """If no AFK data, window events default to not-afk."""
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [_make_window_event(t0, 300, "vscode", "main.py")]

        slices = merge_events(windows, [])

        assert len(slices) == 1
        assert slices[0].is_afk is False

    def test_overlapping_windows_last_wins(self):
        """If windows overlap, the later event takes priority for overlapping time."""
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [
            _make_window_event(t0, 300, "vscode", "main.py"),
            _make_window_event(t0 + timedelta(seconds=120), 300, "chrome", "Google"),
        ]
        afk = [_make_afk_event(t0, 600, "not-afk")]

        slices = merge_events(windows, afk)

        # vscode 0-120s, chrome 120-420s
        assert len(slices) == 2
        assert slices[0].primary_app == "vscode"
        assert slices[0].duration == 120
        assert slices[1].primary_app == "chrome"
        assert slices[1].duration == 300

    def test_short_new_window_permanently_supersedes_old_heartbeat(self):
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [
            _make_window_event(t0, 600, "vscode", "old.py"),
            _make_window_event(t0 + timedelta(seconds=120), 60, "chrome", "new"),
        ]
        afk = [_make_afk_event(t0, 600, "not-afk")]

        slices = merge_events(windows, afk)

        assert [(item.primary_app, item.duration) for item in slices] == [
            ("vscode", 120),
            ("chrome", 60),
        ]

    def test_same_timestamp_later_window_event_wins(self):
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [
            _make_window_event(t0, 300, "vscode", "old.py"),
            _make_window_event(t0, 120, "chrome", "new"),
        ]

        slices = merge_events(windows, [])

        assert len(slices) == 1
        assert slices[0].primary_app == "chrome"
        assert slices[0].duration == 120

    def test_web_url_in_slice(self):
        """Window event with url data is captured in slice."""
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [{
            "timestamp": t0,
            "duration": timedelta(seconds=300),
            "data": {"app": "chrome", "title": "GitHub", "url": "https://github.com"},
        }]
        afk = [_make_afk_event(t0, 300, "not-afk")]

        slices = merge_events(windows, afk)

        assert slices[0].web_url == "https://github.com"

    def test_google_chrome_gets_web_url_enrichment(self):
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [_make_window_event(t0, 300, "Google-chrome", "ChatGPT")]
        afk = [_make_afk_event(t0, 300, "not-afk")]
        web = [{
            "timestamp": t0,
            "duration": timedelta(seconds=300),
            "data": {"url": "https://chatgpt.com/c/abc"},
        }]

        slices = merge_events(windows, afk, web_events=web)

        assert slices[0].web_url == "https://chatgpt.com/c/abc"

    def test_context_events_enrich_slices_by_overlap(self):
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [_make_window_event(t0, 300, "gnome-terminal", "pytest")]
        afk = [_make_afk_event(t0, 300, "not-afk")]
        context = [{
            "timestamp": t0 + timedelta(seconds=30),
            "duration": timedelta(seconds=120),
            "data": {
                "type": "context_snapshot",
                "process_name": "pytest",
                "process_cwd": "/home/user/code/aw-coach",
                "git_repo": "aw-coach",
                "git_branch": "feat/context",
                "terminal_command_summary": "pytest tests",
                "terminal_action": "testing",
            },
        }]

        slices = merge_events(windows, afk, context_events=context)

        assert len(slices) == 3
        assert slices[0].process_name is None
        enriched = slices[1]
        assert enriched.process_name == "pytest"
        assert enriched.process_cwd == "/home/user/code/aw-coach"
        assert enriched.git_repo == "aw-coach"
        assert enriched.git_branch == "feat/context"
        assert enriched.terminal_command == "pytest tests"
        assert enriched.terminal_action == "testing"
        assert slices[2].process_name is None

    def test_context_git_snapshot_is_not_overwritten_by_current_cwd(self, monkeypatch):
        monkeypatch.setattr(
            "aw_coach.git_context.get_git_context_from_path",
            lambda _: GitContext(repo_name="current-repo", branch="current-branch"),
        )

        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [_make_window_event(t0, 300, "gnome-terminal", "pytest")]
        afk = [_make_afk_event(t0, 300, "not-afk")]
        context = [{
            "timestamp": t0,
            "duration": timedelta(seconds=300),
            "data": {
                "type": "context_snapshot",
                "process_cwd": "/home/user/code/aw-coach",
                "git_repo": "historical-repo",
                "git_branch": "historical-branch",
            },
        }]

        slices = merge_events(windows, afk, context_events=context)

        assert slices[0].git_repo == "historical-repo"
        assert slices[0].git_branch == "historical-branch"

    def test_context_not_attached_to_browser_or_im_slices(self):
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [
            _make_window_event(t0, 60, "gnome-terminal", "pytest"),
            _make_window_event(t0 + timedelta(seconds=60), 60, "firefox", "GitLab"),
            _make_window_event(t0 + timedelta(seconds=120), 60, "Bytedance-feishu", "飞书"),
        ]
        afk = [_make_afk_event(t0, 180, "not-afk")]
        context = [{
            "timestamp": t0,
            "duration": timedelta(seconds=180),
            "data": {
                "type": "context_snapshot",
                "git_repo": "demo_app",
                "git_branch": "feature/1.2.3",
            },
        }]

        slices = merge_events(windows, afk, context_events=context)

        by_app = {s.primary_app: s for s in slices}
        assert by_app["gnome-terminal"].git_repo == "demo_app"
        assert by_app["firefox"].git_repo is None
        assert by_app["Bytedance-feishu"].git_repo is None

    def test_context_not_attached_to_afk_slices(self):
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [_make_window_event(t0, 120, "gnome-terminal", "vim")]
        afk = [
            _make_afk_event(t0, 60, "not-afk"),
            _make_afk_event(t0 + timedelta(seconds=60), 60, "afk"),
        ]
        context = [{
            "timestamp": t0,
            "duration": timedelta(seconds=120),
            "data": {"type": "context_snapshot", "git_repo": "demo_app"},
        }]

        slices = merge_events(windows, afk, context_events=context)

        active = [s for s in slices if not s.is_afk]
        idle = [s for s in slices if s.is_afk]
        assert active and active[0].git_repo == "demo_app"
        assert idle and idle[0].git_repo is None

    def test_context_v2_requires_source_app_match(self):
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [
            _make_window_event(t0, 60, "gnome-terminal", "make"),
            _make_window_event(t0 + timedelta(seconds=60), 60, "kitty", "ssh server"),
        ]
        afk = [_make_afk_event(t0, 120, "not-afk")]
        context = [{
            "timestamp": t0,
            "duration": timedelta(seconds=120),
            "data": {
                "schema_version": 2,
                "type": "context_snapshot",
                "source_app": "gnome-terminal",
                "source_title": "make",
                "git_repo": "demo_app",
            },
        }]

        slices = merge_events(windows, afk, context_events=context)

        by_app = {s.primary_app: s for s in slices}
        assert by_app["gnome-terminal"].git_repo == "demo_app"
        assert by_app["kitty"].git_repo is None

    def test_context_ssh_target_enriches_terminal_slices(self):
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [_make_window_event(t0, 120, "gnome-terminal", "ssh server")]
        afk = [_make_afk_event(t0, 120, "not-afk")]
        context = [{
            "timestamp": t0,
            "duration": timedelta(seconds=120),
            "data": {
                "schema_version": 2,
                "type": "context_snapshot",
                "source_app": "gnome-terminal",
                "source_title": "ssh server",
                "process_name": "ssh",
                "ssh_target": "tester@server",
            },
        }]

        slices = merge_events(windows, afk, context_events=context)

        assert slices[0].ssh_target == "tester@server"

    def test_missing_context_bucket_does_not_fetch_events(self):
        class FakeClient:
            def __init__(self):
                self.event_calls = 0
                self.bucket_calls = 0

            def get_buckets(self):
                self.bucket_calls += 1
                return {
                    "aw-watcher-window_host": {},
                    "aw-watcher-afk_host": {},
                }

            def get_events(self, *args, **kwargs):
                self.event_calls += 1
                raise AssertionError("context bucket should not be fetched")

        client = FakeClient()
        collector = DataCollector(client=client)
        collector._hostname = "host"

        t0 = datetime(2026, 5, 30, 9, 0)
        assert collector._fetch_context_events(t0, t0 + timedelta(minutes=1)) == []
        assert collector._fetch_context_events(t0, t0 + timedelta(minutes=1)) == []
        assert client.event_calls == 0
        assert client.bucket_calls == 1

    def test_web_bucket_fetch_ignores_other_host(self):
        class Event:
            def __init__(self, timestamp, url):
                self.timestamp = timestamp
                self.duration = timedelta(minutes=1)
                self.data = {"url": url}

        class FakeClient:
            def __init__(self):
                self.calls = []

            def get_buckets(self):
                return {
                    "aw-watcher-window_local": {"hostname": "local"},
                    "aw-watcher-window_remote": {"hostname": "remote"},
                    "aw-watcher-web-chrome_local": {"hostname": "local"},
                    "aw-watcher-web-firefox_remote": {"hostname": "remote"},
                }

            def get_events(self, bucket_id, **kwargs):
                self.calls.append(bucket_id)
                return [Event(t0, f"https://{bucket_id}.example")]

        t0 = datetime(2026, 5, 30, 9, 0)
        client = FakeClient()
        collector = DataCollector(client=client)
        collector._hostname = "local"

        events = collector._fetch_web_events(t0, t0 + timedelta(minutes=1))

        assert client.calls == ["aw-watcher-web-chrome_local"]
        assert len(events) == 1
        assert events[0]["data"]["browser_app"] == "chrome"


def test_local_to_utc_uses_timezone_rules_for_target_date(monkeypatch):
    if not hasattr(time, "tzset"):
        return
    old_tz = os.environ.get("TZ")
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        winter = _local_to_utc(datetime(2026, 1, 15, 12, 0))
        summer = _local_to_utc(datetime(2026, 7, 15, 12, 0))
    finally:
        if old_tz is None:
            monkeypatch.delenv("TZ", raising=False)
        else:
            monkeypatch.setenv("TZ", old_tz)
        time.tzset()

    assert winter.isoformat() == "2026-01-15T17:00:00+00:00"
    assert summer.isoformat() == "2026-07-15T16:00:00+00:00"


class TestHeartbeatMerging:
    """Tests for merging adjacent same-app events (heartbeat consolidation)."""

    def test_adjacent_same_app_merged(self):
        """Adjacent events with same app and <2min gap are merged."""
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [
            _make_window_event(t0, 5, "vscode", "main.py"),
            _make_window_event(t0 + timedelta(seconds=5), 3, "vscode", "main.py"),
            _make_window_event(t0 + timedelta(seconds=8), 4, "vscode", "main.py"),
        ]
        afk = [_make_afk_event(t0, 20, "not-afk")]

        slices = merge_events(windows, afk)

        # All 3 heartbeats merged into 1 slice
        assert len(slices) == 1
        assert slices[0].primary_app == "vscode"
        assert slices[0].duration == 12  # 5+3+4

    def test_same_app_with_large_gap_not_merged(self):
        """Same app events with gap > 2min stay separate."""
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [
            _make_window_event(t0, 60, "vscode", "main.py"),
            _make_window_event(t0 + timedelta(seconds=200), 60, "vscode", "util.py"),
        ]
        afk = [_make_afk_event(t0, 300, "not-afk")]

        slices = merge_events(windows, afk)

        assert len(slices) == 2

    def test_same_app_does_not_fill_a_positive_gap(self):
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [
            _make_window_event(t0, 10, "vscode", "main.py"),
            _make_window_event(t0 + timedelta(seconds=100), 10, "vscode", "main.py"),
        ]
        afk = [_make_afk_event(t0, 120, "not-afk")]

        slices = merge_events(windows, afk)

        assert len(slices) == 2
        assert sum(item.duration for item in slices) == 20

    def test_same_app_title_change_remains_a_boundary(self):
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [
            _make_window_event(t0, 10, "chrome", "YouTube"),
            _make_window_event(t0 + timedelta(seconds=10), 10, "chrome", "GitHub"),
        ]
        afk = [_make_afk_event(t0, 20, "not-afk")]

        slices = merge_events(windows, afk)

        assert [item.primary_title for item in slices] == ["YouTube", "GitHub"]

    def test_different_app_not_merged(self):
        """Adjacent events with different apps stay separate."""
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [
            _make_window_event(t0, 5, "vscode", "main.py"),
            _make_window_event(t0 + timedelta(seconds=5), 5, "chrome", "Google"),
        ]
        afk = [_make_afk_event(t0, 20, "not-afk")]

        slices = merge_events(windows, afk)

        assert len(slices) == 2
        assert slices[0].primary_app == "vscode"
        assert slices[1].primary_app == "chrome"

    def test_realistic_heartbeat_pattern(self):
        """Simulate realistic heartbeat: 30 events of 3s each for same app."""
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [
            _make_window_event(t0 + timedelta(seconds=i * 3), 3, "Cursor", "app.tsx")
            for i in range(30)
        ]
        afk = [_make_afk_event(t0, 100, "not-afk")]

        slices = merge_events(windows, afk)

        # All 30 heartbeats should merge into 1 slice of 90s
        assert len(slices) == 1
        assert slices[0].primary_app == "Cursor"
        assert slices[0].duration == 90


class TestActivitySlice:
    def test_slice_fields(self):
        """ActivitySlice holds all expected fields."""
        s = ActivitySlice(
            start=datetime(2026, 5, 30, 9, 0),
            end=datetime(2026, 5, 30, 9, 5),
            duration=300,
            is_afk=False,
            primary_app="vscode",
            primary_title="main.py",
            web_url=None,
        )
        assert s.primary_app == "vscode"
        assert s.web_url is None
        assert s.duration == 300

    def test_slice_domain_extraction(self):
        from aw_coach.collector import _enrich_slice_from_url
        s = ActivitySlice(
            start=datetime(2026, 5, 30, 9, 0),
            end=datetime(2026, 5, 30, 9, 5),
            duration=300,
            is_afk=False,
            primary_app="chrome",
            primary_title="GitHub",
            web_url="https://github.com/user/repo/issues/42",
        )
        _enrich_slice_from_url(s)
        assert s.domain == "github.com"
        assert s.url_path == "/user/repo/issues/42"
        assert s.site_type == "issue"

    def test_slice_site_type_github_repo(self):
        from aw_coach.collector import _enrich_slice_from_url
        s = ActivitySlice(
            start=datetime(2026, 5, 30, 9, 0),
            end=datetime(2026, 5, 30, 9, 5),
            duration=300,
            is_afk=False,
            primary_app="chrome",
            primary_title="repo/blob/main.py",
            web_url="https://github.com/user/repo/blob/main/src/main.py",
        )
        _enrich_slice_from_url(s)
        assert s.site_type == "repo"

    def test_slice_site_type_docs(self):
        from aw_coach.collector import _enrich_slice_from_url
        s = ActivitySlice(
            start=datetime(2026, 5, 30, 9, 0),
            end=datetime(2026, 5, 30, 9, 5),
            duration=300,
            is_afk=False,
            primary_app="chrome",
            primary_title="Python docs",
            web_url="https://docs.python.org/3/library/os.html",
        )
        _enrich_slice_from_url(s)
        assert s.site_type == "docs"

    def test_slice_enrich_in_merge_events(self):
        t0 = datetime(2026, 5, 30, 9, 0)
        windows = [{
            "timestamp": t0,
            "duration": timedelta(seconds=300),
            "data": {"app": "chrome", "title": "GitHub", "url": "https://github.com/user/repo/pull/1"},
        }]
        afk = [_make_afk_event(t0, 300, "not-afk")]

        slices = merge_events(windows, afk)
        assert len(slices) == 1
        assert slices[0].domain == "github.com"
        assert slices[0].site_type == "pr"
