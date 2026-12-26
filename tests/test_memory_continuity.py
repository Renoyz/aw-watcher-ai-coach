import json
from datetime import date

import pytest
import test_topics
from test_topics import cli, packet

from aw_coach.memory import journal, store, topics

memory_root = test_topics.root


@pytest.fixture
def root(memory_root):
    return memory_root


def test_correction_and_rebuild(root):
    cli("import-analysis", "-", data=packet())
    change = cli("review", "--pair", "t-0", "t-1", "--label", "unrelated")
    t = cli("resume")["topics"][0]
    assert t["needs_refresh"] and not t["ai_progress"] and not t["ai_next"]
    cli("review", "--undo", str(change["change"]))
    with store.connect(root / "memory.sqlite", write=True) as db:
        db.execute("update task_events set body=replace(body,'断电','断网') where id='e-1'")
    assert cli("topics")["unavailable"] == 1
    fresh = packet()
    with pytest.raises(ValueError):
        topics.ingest(root, "demo", json.dumps(fresh).encode(), dry_run=True)
    result = cli("import-analysis", "-", "--rebuild-stale", "--dry-run", data=fresh)
    cli("import-analysis", "-", "--rebuild-stale", "--expect", result["token"], data=fresh)
    assert cli("topics")["unavailable"] == 0


def test_changes_trends(root):
    with store.connect(root / "memory.sqlite", write=True) as db:
        for i, v in enumerate(("passed", "failed", "failed")):
            journal.add(
                db,
                "repo",
                "t-1",
                f"test-{i}",
                "junit",
                journal.bound(date(2026, 1, 3 + i)),
                dict(scope="mock", version="a" * 40, result=v),
            )
    with store.connect(root / "memory.sqlite", write=True) as db:
        journal.change(db, root, "git:x", "t-1")
    result = cli("changes", "--from", "2026-01-03", "--to", "2026-01-04")
    assert "t-1" in [x["id"] for x in result["changes"] if x["kind"] == "blocked"]
    result = cli("trends", "--as-of", "2026-01-06", "--days", "7")
    assert result["current"]["regressions"] == 1


def test_resume_no_overview(root, monkeypatch):
    cli("import-analysis", "-", data=packet())
    monkeypatch.setattr(
        "aw_coach.memory.workbench.overview", lambda *a, **kw: pytest.fail("full view")
    )
    assert cli("resume", "--as-of", "2026-01-04")["recovery_status"] != "unavailable"


def test_rebuild_stale_rechecks_review_and_missing_sources(root):
    cli("import-analysis", "-", data=packet())
    with store.connect(root / "memory.sqlite", write=True) as db:
        db.execute("update task_events set body=replace(body,'断电','断网') where id='e-1'")
    fresh = packet()
    args = ("import-analysis", "-", "--rebuild-stale")
    cli(*args, data=fresh, fail=True)
    preview = cli(*args, "--dry-run", data=fresh)
    assert preview["changes"][0]["rebuild"] == ["t-1"]
    cli("review", "--pair", "t-0", "t-1", "--label", "unrelated")
    cli(*args, "--expect", preview["token"], data=fresh, fail=True)
    with store.connect(root / "memory.sqlite", write=True) as db:
        db.execute("delete from task_events where id='e-1'")
    fresh["topics"][0]["members"].pop(0)
    cli(*args, "--dry-run", data=fresh, fail=True)
    assert not cli("topics")["topics"]


def test_empty_windows_are_unknown_and_versions_do_not_mix(root):
    empty = cli("trends", "--as-of", "2026-03-12", "--days", "30")
    assert empty["current"]["sample_days"] == 0
    assert empty["current"]["regressions"] is None and empty["current"]["reopens"] is None
    with store.connect(root / "memory.sqlite", write=True) as db:
        journal.change(db, root, "git:x", "t-1")
    with store.connect(root / "memory.sqlite", write=True) as db:
        for i, (scope, v, outcome) in enumerate(
            [("mock", "a", "passed"), ("unit", "a", "failed"), ("mock", "b", "failed")]
        ):
            journal.add(
                db,
                "repo",
                "t-1",
                f"test-{i}",
                "junit",
                journal.bound(date(2026, 1, 4 + i)),
                dict(scope=scope, version=v * 40, result=outcome),
            )
    data = cli("trends", "--as-of", "2026-01-07")
    assert data["current"]["regressions"] == 0
    assert data["current"]["blocked_seconds"] == 3 * 86400
    assert "NEVER" not in json.dumps(data)
    cli("changes", "--from", "2026-01-07", "--to", "2026-01-03", fail=True)


def test_reopen_needs_direct_evidence_and_respects_revocation(root):
    from aw_coach.memory import lark

    cfg = dict(user="user", bot_chat="bot", bot_sender="s", key="k" * 40, groups=[], space="demo")
    (root / "lark.json").write_text(json.dumps({"demo": cfg}))
    source = next(iter(lark.sources(cfg)))
    with store.connect(root / "memory.sqlite", write=True) as db:
        db.executescript(lark.SCHEMA)
        for i, status in enumerate(("已关闭", "重新打开", "重新打开", "处理中")):
            ts = journal.bound(date(2026, 1, 1 + i))
            item = dict(
                type="issue", number="9", title="验收异常", kind="transition", status=status
            )
            body = dict(
                objects={"issue-9": item},
                personal=False,
                parent=None,
                docs=[],
                deleted=False,
                terms=[],
            )
            db.execute(
                "insert into external_events values(?,?,?,?,?,?,?)",
                ("repo", source, f"msg-{i}", ts, ts, ts, json.dumps(body)),
            )
    cli("import-analysis", "-", data=packet())
    result = cli("trends", "--as-of", "2026-01-06")
    assert result["current"]["reopens"] == 1
    delta = cli("changes", "--from", "2026-01-01", "--to", "2026-01-02")
    assert any(r["after"] == "重新打开" for r in delta["changes"])
    with store.connect(root / "memory.sqlite", write=True) as db:
        db.execute("insert into source_cursors values(?,?,NULL,NULL,'denied',1)", ("repo", source))
    result = cli("trends", "--as-of", "2026-01-06")
    assert result["work_items_partial"] and result["current"]["reopens"] is None
    assert "issue-9" not in str(result)
    assert "issue-9" not in str(cli("changes", "--from", "2026-01-01", "--to", "2026-01-02"))
