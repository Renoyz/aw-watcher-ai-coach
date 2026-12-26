"""Synthetic project only. Never call a real notification or model endpoint."""

from datetime import date

from test_lark_memory import bugs, run, sync
from test_lark_memory import env as env
from test_topics import cli, packet
from test_topics import root as root

from aw_coach.memory import journal, store

WINDOW = ("--from", "2026-01-01", "--to", "2026-01-06")


def test_rejected_bug_is_not_a_topic_member(env, tmp_path):
    sync()
    item = bugs()[0]["id"]
    doc = cli("understand", *WINDOW)
    refs = {row["id"]: row["ref"] for row in doc["nodes"]}
    topic = dict(
        anchor=refs["t-0"],
        title="升级",
        module="OTA",
        kind="排障",
        goal="恢复升级",
        progress="",
        next_step="",
        members=[dict(ref=refs[item], relation="direct", reason="同一升级问题")],
    )
    cli("import-analysis", "-", data=dict(**doc["header"], topics=[topic]))
    run("lark", "link", item, "t-0")
    change = run("lark", "reject", item, "t-0")
    assert not bugs()[0]["tasks"]
    assert cli("review")["pairs"][0]["rejected"]
    assert item not in cli("trace", "t-0")["members"]
    assert item not in cli("resume")["topics"][0]["members"]
    run("lark", "undo", str(change["change"]))
    assert item in cli("trace", "t-0")["members"]


def test_complete_selection_and_paging(root):
    p = packet()
    ids = [f"t-extra-{i}" for i in range(30)]
    with store.connect(root / "memory.sqlite", write=True) as db:
        for task in ids:
            journal.add(
                db,
                "repo",
                task,
                "e-" + task,
                "codex",
                journal.bound(date(2026, 1, 2)),
                dict(title="断电恢复", summary="分析", next_step=""),
            )
    args = [a for k in ids for a in ("--only", k)]
    result = cli("understand", *WINDOW, *args)
    assert len(result["nodes"]) == result["total"] == 30
    assert cli("understand", *WINDOW, *args, "--limit", "25")["next_offset"] == 25
    assert len(cli("understand", *WINDOW, *args, "--offset", "25")["nodes"]) == 5
    cli("import-analysis", "-", data=p)
    full = cli("understand", "--from", "2026-01-06", "--complete", "t-0", "--only", "t-2")
    assert full["header"]["start"] == "2026-01-01"
    assert {x["id"] for x in full["nodes"]} == {"t-0", "t-1", "t-2", "git:x"}


def test_no_silent_shrink_and_read_only_preview(root):
    path = root / "memory.sqlite"
    before = path.read_bytes()
    p = packet()
    first = cli("import-analysis", "-", "--dry-run", data=p)
    assert path.read_bytes() == before
    cli("import-analysis", "-", "--expect", first["token"], data=p)
    p["topics"][0]["members"].pop()
    diff = cli("import-analysis", "-", "--dry-run", data=p)
    assert diff["changes"][0]["removed"] == ["git:x"]
    cli("import-analysis", "-", data=p, fail=True)
    cli("import-analysis", "-", "--allow-remove", "--expect", first["token"], data=p, fail=True)
    assert cli("review")["total"] == 2
    cli("import-analysis", "-", "--allow-remove", "--expect", diff["token"], data=p)
    assert cli("review")["total"] == 1


def test_concurrent_replacement_invalidates_preview(root):
    p = packet()
    cli("import-analysis", "-", data=p)
    p["topics"][0]["title"] = "更新甲"
    preview = cli("import-analysis", "-", "--dry-run", data=p)
    cli("import-analysis", "-", data={**p, "topics": [{**p["topics"][0], "title": "更新乙"}]})
    cli("import-analysis", "-", "--expect", preview["token"], data=p, fail=True)
    assert cli("topics")["topics"][0]["title"] == "更新乙"


def test_validation_includes_done_and_day_is_scoped(root):
    with store.connect(root / "memory.sqlite", write=True) as db:
        journal.add(
            db, "repo", "t-0", "marked", "done", journal.bound(date(2026, 1, 4)), dict(text="完成")
        )
    before = (root / "memory.sqlite").read_bytes()
    rows = cli("validation", "--as-of", "2026-01-04")["tasks"]
    task = next(t for t in rows if t["id"] == "t-0")
    assert task["state"] == "done" and task["checks"]["motion"]["result"] == "unknown"
    daily = cli("daily", "--date", "2026-01-01")
    assert [t["id"] for t in daily["tasks"]] == ["t-0"]
    assert not daily["commits"] and "NEVER" not in str(daily)
    assert "marked" not in str(daily)
    assert (root / "memory.sqlite").read_bytes() == before


def test_missing_and_stale_checks_are_distinct(root):
    with store.connect(root / "memory.sqlite", write=True) as db:
        journal.change(db, root, "git:x", "t-0")
        for day, ver, result in [(4, "b", "passed"), (5, "a", "failed"), (6, "a", "passed")]:
            journal.add(
                db,
                "repo",
                "t-0",
                "check-" + str(day),
                "junit",
                journal.bound(date(2026, 1, day)),
                dict(scope="mock", version=ver * 40, result=result),
            )
    for day, expected in [(4, "stale"), (5, "failed"), (6, "passed")]:
        day_id = f"2026-01-0{day}"
        task = cli("daily", "--date", day_id)["tasks"][0]
        assert task["checks"]["mock"]["result"] == expected
        assert task["checks"]["device"]["result"] == "unknown"
        assert [e["id"] for e in task["events"]] == ["check-" + str(day)]


def test_today_does_not_backfill_later_status(env):
    from test_lark_memory import URL, message

    env.append(
        message(
            "b",
            f'<card title="缺陷通知">\n[OTA]({URL}) 状态变更\n**状态:** 处理中 👉 待复测\n</card>',
            3,
        )
    )
    sync()
    today = cli("daily", "--date", "2026-01-03")
    assert today["work_items"][0]["waiting"]
    assert not cli("daily", "--date", "2026-01-01")["work_items"][0]["waiting"]
    assert not cli("daily", "--date", "2026-01-02")["work_items"]
    assert cli("validation", "--as-of", "2026-01-03")["work_items"][0]["retest"] == "unknown"


def test_refresh_health_is_shared_with_resume(root):
    with store.connect(root / "memory.sqlite", write=True) as db:
        db.execute("CREATE TABLE refresh_days(repo,day,source,success,error)")
        db.execute("INSERT INTO refresh_days VALUES('repo','2026-01-01','codex',NULL,'pending')")
    state = cli("daily", "--date", "2026-01-01")["coverage"]["local"]
    assert state["codex"]["error"] == "pending"
    assert cli("resume", "--as-of", "2026-01-01")["local_sources"] == state


def test_feedback_invalidates_preview(root):
    p = packet()
    cli("import-analysis", "-", data=p)
    p["topics"][0]["goal"] = "分析调整"
    preview = cli("import-analysis", "-", "--dry-run", data=p)
    cli("review", "--pair", "t-0", "t-1", "--label", "unrelated")
    cli("import-analysis", "-", "--expect", preview["token"], data=p, fail=True)
    preview = cli("import-analysis", "-", "--dry-run", data=p)
    assert preview["changes"][0]["overrides"] == {"t-1": "unrelated"}


def test_no_accuracy_claim_without_manual_samples(root):
    cli("import-analysis", "-", data=packet())
    m = cli("review", "--metrics")
    assert m["precision_status"] == "insufficient_samples"
    assert m["recall_status"] == "insufficient_samples"
    assert m["precision"] is None and m["recall"] is None


def test_hidden_notifications_do_not_appear_in_daily_views(env, tmp_path):
    from aw_coach.memory import lark

    sync()
    item = bugs()[0]["id"]
    with store.connect(tmp_path / "memory.sqlite", write=True) as db:
        assert lark.available(db)
        db.execute("UPDATE source_cursors SET hidden=1,error='denied'")
    for view in [cli("daily", "--date", "2026-01-01"), cli("validation")]:
        assert item not in str(view)
        assert view["coverage"]["lark_sources"][0]["hidden"]
