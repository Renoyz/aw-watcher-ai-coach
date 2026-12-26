from __future__ import annotations

import fcntl
import json
from datetime import date, datetime, timedelta

import pytest

from aw_coach.collector import ActivitySlice, DataCollector
from aw_coach.memory import browsers, hours, journal, refresh, store, timeline
from aw_coach.memory.git import Repository

DAY = date(2026, 1, 3)


@pytest.fixture
def demo(tmp_path):
    (tmp_path / "projects.json").write_text(json.dumps({"demo": str(tmp_path)}))
    with store.connect(tmp_path / "memory.sqlite", write=True) as db:
        db.execute("INSERT INTO repositories VALUES('repo','demo',?)", (str(tmp_path),))
    return tmp_path


def test_overlap_away_and_gaps(demo, monkeypatch):
    begin = datetime.combine(DAY, datetime.min.time())
    zero = journal.bound(DAY) * 1000000

    def fetch(self, start, end):
        self.client.presence = [
            (zero + x * 1000000, zero + y * 1000000, k)
            for x, y, k in [
                (0, 30, "afk"),
                (0, 10, "afk"),
                (25, 50, "not-afk"),
                (60, 80, "not-afk"),
            ]
        ]
        return [
            ActivitySlice(begin, begin + timedelta(seconds=90), 90, False, "Code", "secret title")
        ]

    monkeypatch.setattr(DataCollector, "fetch_range", fetch)
    result = hours.collect(demo, "demo", DAY, DAY)["hours"][0]
    assert result["unassigned"] == result["total"] == 40
    with store.connect(demo / "memory.sqlite") as db:
        rows = timeline.build(db, "repo", DAY, [], [], [], [], [])
        assert rows["tracks"]["active"][0] == 40
        assert rows["tracks"]["away"][0] == 25
        assert rows["tracks"]["unknown"][0] == 900 - 25 - 40
        assert rows["applications"] == [{"name": "VS Code", "seconds": 40}]
        assert "secret" not in str(rows)


def turn(eid, start, end, thread="s"):
    return dict(
        id=eid,
        at="2026-01-03T" + end + ":00",
        start="2026-01-03T" + start + ":00",
        thread=thread,
        kind="codex",
        text="进展",
    )


def test_grouping_unique_git_and_topics(demo):
    tasks = [
        dict(
            id="t1", title="任务", events=[turn("e1", "10:00", "10:20"), dict(kind="git", id="g")]
        ),
        dict(id="t2", title="其他", events=[turn("e2", "10:00", "10:10", "b")]),
    ]
    commits = [
        dict(
            id="g", role="self", updated="2026-01-03T10:10:00", title="修复", authored="2026-01-01"
        )
    ]
    topics = [dict(id="p", members=["t1", "t2"], title="修复专题", next="验证")]
    with store.connect(demo / "memory.sqlite") as db:
        result = timeline.build(db, "repo", DAY, tasks, commits, [], topics, [])
        assert result["summary"]["counts"] == {"git": 1, "codex": 2}
        assert len(result["segments"]) == 1 and result["segments"][0]["title"] == "修复专题"
        assert result["parallel"][40:42] == [2, 1]
        assert result["summary"]["available"] is False
        dup = topics + [dict(topics[0], id="p2")]
        groups = timeline.build(db, "repo", DAY, tasks, commits, [], dup, [])["segments"]
        assert all(g["ambiguous"] and not g["topic"] for g in groups)


def test_midnight_and_recovery(demo):
    first = turn("e1", "00:00", "00:05")
    first["start"] = "2026-01-02T23:30:00"
    tasks = [
        dict(
            id="t",
            title="排查",
            events=[first, turn("e2", "00:25", "00:28"), turn("e3", "00:49", "00:50")],
        )
    ]
    with store.connect(demo / "memory.sqlite") as db:
        tl = timeline.build(db, "repo", DAY, tasks, [], [], [], [])
    assert len(tl["segments"]) == 2 and tl["tracks"]["codex"][0] == 300
    assert tl["segments"][1]["start"] == "2026-01-03T00:00:00"


def test_failed_refresh_and_lock(demo, monkeypatch):
    repo = Repository("demo", demo, "repo", None)

    def failed(*args):
        raise TimeoutError("private")

    monkeypatch.setattr(store, "index", lambda *args: None)
    monkeypatch.setattr(refresh.sources, "codex", lambda *args: None)
    monkeypatch.setattr(hours, "collect", failed)
    with (demo / "refresh.lock").open("a") as fp:
        fcntl.flock(fp, fcntl.LOCK_EX)
        assert refresh.refresh(demo, repo, DAY, DAY) == {"busy": True}
    result = refresh.refresh(demo, repo, DAY, DAY)
    assert result["partial"] and "private" not in str(result)
    with store.connect(demo / "memory.sqlite") as db:
        assert (
            db.execute("SELECT count(*) FROM refresh_days WHERE success IS NOT NULL").fetchone()[0]
            == 2
        )
    monkeypatch.setattr(hours, "collect", lambda *args: None)
    assert not refresh.refresh(demo, repo, DAY, DAY)["partial"]


def test_secure_cookie_and_revoke(demo, monkeypatch):
    cookie = browsers.grant(demo, "demo", "Firefox/123")
    assert all(flag in cookie for flag in ["Secure", "SameSite=Strict", "HttpOnly", "__Host-"])
    token = cookie.split(";")[0].split("=")[1]
    assert browsers.valid(demo, "demo", token) and not browsers.valid(demo, "other", token)
    assert token.encode() not in (demo / "browsers.sqlite").read_bytes()
    browsers.manage(demo, "demo", "1")
    assert not browsers.valid(demo, "demo", token)
    new = browsers.grant(demo, "demo", "Chrome/123").split(";")[0].split("=")[1]
    now = browsers.time.time()
    monkeypatch.setattr(browsers.time, "time", lambda: now + browsers.AGE + 1)
    assert not browsers.valid(demo, "demo", new)


def test_lark_chains_are_separate(demo):
    def item(key, events):
        return dict(
            id=key,
            title="问题 " + key,
            tasks=[],
            events=[
                dict(id=str(i), kind="project_status", text=state, at="2026-01-03T" + at + ":00")
                for i, (state, at) in enumerate(events)
            ],
        )

    items = [
        item("a", [("开放 → 处理中", "08:05"), ("处理中 → 待验证", "11:25")]),
        item("b", [("开放 → 已确认", "08:10")]),
    ]
    with store.connect(demo / "memory.sqlite") as db:
        tl = timeline.build(db, "repo", DAY, [], [], items, [], [])
    assert len(tl["segments"]) == 2
    assert tl["segments"][0]["progress"] == "开放 → 处理中 → 待验证"
    assert len({e["ref"] for e in tl["events"]}) == 3
