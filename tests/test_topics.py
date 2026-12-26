from __future__ import annotations

import json
from datetime import date

import pytest
from click.testing import CliRunner

from aw_coach.cli import main
from aw_coach.memory import journal, store


def cli(name, *args, data=None, fail=False):
    out = CliRunner().invoke(
        main,
        ["memory", name, "--project", "demo", "--json", *args],
        input=json.dumps(data) if data else None,
    )
    if fail:
        assert out.exit_code != 0, out.output
        return
    assert out.exit_code == 0, (out.output, out.exception)
    return json.loads(out.output)


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AW_COACH_MEMORY_DIR", str(tmp_path))
    (tmp_path / "projects.json").write_text(json.dumps(dict(demo=str(tmp_path))))
    with store.connect(tmp_path / "memory.sqlite", write=True) as db:
        db.execute("insert into repositories values ('repo','demo',?)", (str(tmp_path),))
        for i in range(3):
            ts = journal.bound(date(2026, 1, i + 1))
            journal.add(
                db,
                "repo",
                f"t-{i}",
                f"e-{i}",
                "codex",
                ts,
                dict(title="异常断电恢复", summary="检查恢复记录 token=NEVER", next_step=""),
            )
        db.execute(
            "insert into evidence(id,repo_id,oid,committed,title) "
            "values ('git:x','repo',?,?,'fix(usb): 异常断电恢复')",
            ("a" * 40, ts),
        )
        db.execute("insert into git_commits values ('git:x','[]',0,'x','self','a','usb','[]',0)")
    return tmp_path


def packet():
    doc = cli("understand", "--from", "2026-01-01", "--to", "2026-01-03")
    assert "NEVER" not in str(doc)
    refs = {r["id"]: r["ref"] for r in doc["nodes"]}
    return dict(
        **doc["header"],
        topics=[
            dict(
                anchor=refs["t-0"],
                title="断电恢复",
                module="USB",
                kind="排障",
                goal="恢复记录异常",
                progress="检查恢复记录",
                next_step="验证断电",
                members=[
                    dict(ref=refs[k], relation=rel, reason="排查异常断电恢复记录")
                    for k, rel in [("t-1", "direct"), ("git:x", "indirect")]
                ],
            )
        ],
    )


def test_projection_and_rollback(root):
    initial = cli("resume")
    assert cli("match", "--from", "2026-01-01", "--to", "2026-01-03")["pairs"]
    data = packet()
    result = cli("import-analysis", "-", data=data)
    assert cli("import-analysis", "-", data=data)["inserted"] == 0
    assert not cli("topics", "--as-of", "2026-01-02")["topics"]
    assert cli("resume")["tasks"] == initial["tasks"]
    assert cli("resume")["topics"]
    topic = cli("pending")["topics"][0]
    trace = cli("trace", topic["id"])
    assert len(trace["timeline"]) == 2 and len(trace["background"]) == 1
    assert all(t["version"] is None for t in trace["tasks"])
    assert len(cli("review")["pairs"]) == 2
    cli("review", "--rollback", str(result["batch"]))
    assert not cli("topics")["topics"]


def test_reject_survives_new_batch(root):
    p = packet()
    cli("import-analysis", "-", data=p)
    change = cli("review", "--pair", "t-0", "t-1", "--label", "unrelated")
    p["topics"][0]["title"] = "重启恢复"
    cli("import-analysis", "-", data=p)
    assert cli("topics")["topics"][0]["members"] == ["t-0"]
    cli("review", "--undo", str(change["change"]))
    assert cli("topics")["topics"][0]["members"] == ["t-0", "t-1"]


def test_invalid_or_stale(root):
    p = packet()
    with store.connect(root / "memory.sqlite", write=True) as db:
        db.execute("update task_events set body=replace(body,'断电','断网') where id='e-1'")
    cli("import-analysis", "-", data=p, fail=True)
    p = packet()
    p["topics"][0]["members"][0]["ref"] = "made-up"
    cli("import-analysis", "-", data=p, fail=True)
    assert not cli("topics")["topics"]


@pytest.mark.parametrize(
    "bad", ["https://secret.test", "token=abc", "/home/somepath", "```python", "ou_user12345"]
)
def test_unsafe(root, bad):
    p = packet()
    p["topics"][0]["title"] = bad
    cli("import-analysis", "-", data=p, fail=True)


def test_lifecycle_updates_and_history(root):
    cli("import-analysis", "-", data=packet())
    with store.connect(root / "memory.sqlite", write=True) as db:
        journal.change(db, root, "git:x", "t-0")
    with store.connect(root / "memory.sqlite", write=True) as db:
        journal.add(
            db,
            "repo",
            "t-0",
            "test-1",
            "junit",
            journal.bound(date(2026, 1, 4)),
            dict(scope="mock", version="a" * 40, result="passed"),
        )
    t = cli("trace", "t-0")
    assert t["checks"]["t-0"]["mock"] == "passed"
    assert t["checks"]["t-0"]["device"] == "unknown"
    assert t["state"] != "done"
    assert cli("trace", "t-0", "--as-of", "2026-01-03")["checks"]["t-0"]["mock"] == "unknown"
    assert not cli("review", "--label", "unrelated", "--pair", "t-0", "made-up", fail=True)


def test_expansion_and_unsafe_input(root):
    from aw_coach.memory.semantic import clean

    assert not clean("git add -- .")
    assert not clean("int main()")
    assert not clean("echo BADSECRET")
    p = packet()
    p["topics"].append(dict(p["topics"][0], anchor="t-9@fake"))
    cli("import-analysis", "-", data=p, fail=True)
    assert not cli("topics")["topics"]


def test_lark_loss_hides_derived_text(root):
    from aw_coach.memory import lark

    cfg = dict(user="user", bot_chat="bot", bot_sender="s", key="k" * 40, groups=[], space="demo")
    (root / "lark.json").write_text(json.dumps({"demo": cfg}))
    with store.connect(root / "memory.sqlite", write=True) as db:
        db.executescript(lark.SCHEMA)
        source = next(iter(lark.sources(cfg)))
        body = dict(
            objects={"issue-1": dict(type="issue", number="1", title="断电恢复", kind="notice")},
            personal=False,
            parent=None,
            docs=[],
            deleted=False,
            terms=[],
        )
        ts = journal.bound(date(2026, 1, 1))
        db.execute(
            "insert into external_events values(?,?,?,?,?,?,?)",
            ("repo", source, "msg", ts, ts, ts, json.dumps(body)),
        )
    p = packet()
    node = next(
        n
        for n in cli("understand", "--from", "2026-01-01", "--to", "2026-01-03")["nodes"]
        if n["id"] == "issue-1"
    )
    p["topics"][0]["members"].append(
        dict(ref=node["ref"], relation="direct", reason="同一断电恢复故障")
    )
    cli("import-analysis", "-", data=p)
    assert cli("topics")["total"] == 1
    from aw_coach.memory.workbench import overview

    assert "issue-1" in overview(root, "demo", "2026-01-03")["topics"][0]["members"]
    with store.connect(root / "memory.sqlite", write=True) as db:
        body["objects"]["issue-1"].update(kind="transition", status="已关闭")
        ts = journal.bound(date(2026, 1, 4))
        db.execute(
            "insert into external_events values(?,?,?,?,?,?,?)",
            ("repo", source, "closed-msg", ts, ts, ts, json.dumps(body)),
        )
    view = overview(root, "demo", "2026-01-04")
    assert "issue-1" not in str(view)
    assert len(view["topics"][0]["events"]) == 2
    assert len(view["pairs"]) == 2
    with store.connect(root / "memory.sqlite", write=True) as db:
        db.execute("insert into source_cursors values(?,?,NULL,NULL,'denied',1)", ("repo", source))
    assert not cli("topics")["topics"]
    assert not cli("review")["pairs"]
    cli("import-analysis", "-", data=p, fail=True)


def test_review_metrics_and_incremental(root):
    cli("import-analysis", "-", data=packet())
    assert cli("review", "--metrics")["precision"] is None
    cli("review", "--pair", "t-0", "t-1", "--label", "direct")
    cli("review", "--pair", "t-0", "t-2", "--label", "direct")
    score = cli("review", "--metrics")
    assert score["precision"] == 1 and score["recall"] == 0.5
    assert not score["enough_for_precision"]
    assert [
        n["id"]
        for n in cli("understand", "--from", "2026-01-01", "--to", "2026-01-03", "--changed-only")[
            "nodes"
        ]
    ] == ["t-2"]
    cli("review", "--pair", "t-1", "t-0", "--label", "unrelated")
    assert cli("topics")["topics"][0]["members"] == ["t-0"]


def test_rollback_restores_previous(root):
    p = packet()
    cli("import-analysis", "-", data=p)
    p["topics"][0]["goal"] = "更新恢复策略"
    batch = cli("import-analysis", "-", data=p)["batch"]
    assert cli("topics")["topics"][0]["goal"] == "更新恢复策略"
    cli("review", "--rollback", str(batch))
    assert cli("topics")["topics"][0]["goal"] == "恢复记录异常"
    cli("review", "--rollback", str(batch), fail=True)


def test_selected_turns_only_and_no_tool_messages(root):
    from collections import Counter

    from aw_coach.memory import sources

    rows = [("session_meta", dict(id="session", cwd=str(root)))]
    for key in ("other", "wanted"):
        rows.extend(
            [
                ("event_msg", dict(type="task_started", turn_id=key)),
                ("turn_context", dict(turn_id=key, cwd=str(root))),
                ("event_msg", dict(type="user_message", message=key)),
                ("response_item", dict(type="function_call_output", output="PRIVATE")),
                ("event_msg", dict(type="task_complete", turn_id=key, last_agent_message="结果")),
            ]
        )
    f = root / "raw.jsonl"
    f.write_text(
        "".join(
            json.dumps(dict(timestamp="2026-01-01T12:30:00", type=k, payload=v)) + "\n"
            for k, v in rows
        )
    )
    seen = []

    def capture(text):
        seen.append(text)
        return {text}

    turns = list(sources.turns(f, root, Counter(), capture, selected={"session": {"wanted"}}))
    assert [row["turn"] for row in turns] == ["wanted"]
    assert seen == ["wanted", "结果"]


def test_focus_and_ambiguous_id(root):
    args = ["--from", "2026-01-01", "--to", "2026-01-03", "--focus", "t-2"]
    pairs = cli("match", *args)["pairs"]
    assert pairs and all("t-2" in (x["anchor"], x["target"]) for x in pairs)
    cli("match", *args[:-1], "invalid", fail=True)
    data = packet()
    data["topics"][0]["members"][0]["conflict"] = "无法核对归属"
    cli("import-analysis", "-", data=data, fail=True)
    cli("import-analysis", "-", data={**packet(), "project": "other"}, fail=True)
    assert not cli("topics")["topics"]


def test_mid_transaction_failure(root):
    from aw_coach.memory import topics

    p = packet()
    with store.connect(root / "memory.sqlite", write=True) as db:
        db.executescript(topics.SCHEMA)
        db.execute(
            "CREATE TRIGGER fail BEFORE INSERT ON topic_versions "
            "BEGIN SELECT RAISE(ABORT,'simulated'); END"
        )
    cli("import-analysis", "-", data=p, fail=True)
    with store.connect(root / "memory.sqlite", write=True) as db:
        assert not db.execute("SELECT 1 FROM topic_batches").fetchone()
        db.execute("DROP TRIGGER fail")
    assert cli("import-analysis", "-", data=p)["inserted"] == 1
