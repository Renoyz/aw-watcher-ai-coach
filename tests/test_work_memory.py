from __future__ import annotations

import json
from datetime import datetime, timedelta

import pytest
from click.testing import CliRunner

from aw_coach.cli import main


def call(*args, fail=False):
    res = CliRunner().invoke(main, ["memory", *args, "--json"])
    if fail:
        assert res.exit_code != 0
        return
    assert res.exit_code == 0, (res.output, res.exception)
    return json.loads(res.output)


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    from aw_coach.memory import store

    monkeypatch.setenv("AW_COACH_MEMORY_DIR", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "work"
    root.mkdir()
    (tmp_path / "projects.json").write_text(json.dumps({"demo": str(root)}))
    with store.connect(tmp_path / "memory.sqlite", write=True) as db:
        db.execute("insert into repositories values('repo','demo',?)", (str(root),))
        for day, ch in [(1, "a"), (3, "b")]:
            oid = ch * 40
            key = "git:repo:" + oid
            db.execute(
                "insert into evidence(id,repo_id,oid,committed,title) values(?,?,?,?,?)",
                (key, "repo", oid, datetime(2026, 1, day, 10).timestamp(), "fix(usb): 导入"),
            )
            db.execute(
                "insert into git_commits values(?,?,?,?,?,?,?,?,?)",
                (key, "[]", 0, "id", "self", ch, "usb", "[]", 0),
            )
    f = tmp_path / ".codex/sessions/2026/01/01/rollout-demo.jsonl"
    f.parent.mkdir(parents=True)
    return root, f


def lines(root):
    def row(t, **data):
        return json.dumps(dict(timestamp="2026-01-01T11:00:00", type=t, payload=data)) + "\n"

    return [
        row("session_meta", cwd=str(root), id="s"),
        row("event_msg", type="task_started", turn_id="t"),
        row("turn_context", cwd=str(root), turn_id="t"),
        row(
            "response_item",
            type="message",
            role="user",
            content=[dict(type="input_text", text="修复异常断电 token=BADSECRET")],
        ),
        row(
            "event_msg",
            type="task_complete",
            turn_id="t",
            last_agent_message="已提交 aaaaaaaa。下一步：真机复测。",
        ),
    ]


def ingest():
    return call("codex", "--project", "demo", "--from", "2026-01-01")


def test_import_replay_and_privacy(pilot):
    root, f = pilot
    content = lines(root)
    f.write_text("".join(content)[:-3])
    assert ingest()["inserted"] == 0
    f.write_text("".join(content))
    assert ingest()["inserted"] == 1
    assert ingest()["inserted"] == 0
    f.rename(f.with_name("copy.jsonl"))
    f.write_text("".join(lines(root.parent)))
    assert ingest()["inserted"] == 0
    found = call("search", "异常断电", "--project", "demo")
    assert found["total"] == 1 and "BADSECRET" not in str(found)
    assert call("resume", "--project", "demo")["tasks"][0]["next_step"]
    assert not call("search", "异常断电", "--project", "demo", "--as-of", "2025-12-31")["tasks"]


def test_version_and_overrides(pilot):
    root, f = pilot
    f.write_text("".join(lines(root)))
    ingest()
    task = call("search", "异常断电", "--project", "demo")["tasks"][0]["id"]
    report = root / "junit.xml"
    report.write_text('<testsuite tests="1"><testcase name="a"/></testsuite>')
    args = (
        "junit",
        task,
        str(report),
        "--scope",
        "unit",
        "--commit",
        "a" * 40,
        "--clean",
        "--at",
        "2026-01-02T13:00:00",
    )
    call(*args)
    assert call("show", task)["verification"]["unit"]["result"] == "passed"
    eid = "git:repo:" + "b" * 40
    change = call("link", eid, task)
    assert call("show", task)["verification"]["unit"]["result"] == "stale"
    assert call("show", task, "--as-of", "2026-01-02")["verification"]["unit"]["result"] == "passed"
    call("undo", str(change["change"]))
    assert call("show", task)["verification"]["unit"]["result"] == "passed"
    call("link", eid, task)
    call("unlink", eid, task)
    ingest()
    assert call("show", task)["version"] == "a" * 40
    assert call("weekly", "--project", "demo", "--from", "2026-01-01")["tasks"][0]["id"] == task


def test_overlap():
    from aw_coach.memory.hours import partition

    assert partition([(0, 40), (5, 35)], [(0, 30, "a"), (25, 40, "b")]) == [
        (0, 25, "a"),
        (25, 30, None),
        (30, 40, "b"),
    ]


def test_cross_day_recovery_and_other_task(pilot):
    root, f = pilot
    rows = lines(root)

    def segment(day, turn, prompt):
        out = []
        for line in rows[1:]:
            item = json.loads(line)
            item["timestamp"] = f"2026-01-{day:02}T11:00:00"
            p = item["payload"]
            if "turn_id" in p:
                p["turn_id"] = turn
            if p.get("role") == "user":
                p["content"][0]["text"] = prompt
            if p.get("type") == "task_complete":
                p["last_agent_message"] = "分析方案"
            out.append(json.dumps(item) + "\n")
        return "".join(out)

    f.write_text(
        rows[0]
        + segment(1, "one", "DEV-45 修复断电")
        + segment(2, "two", "增加配网模块")
        + segment(3, "three", "DEV-45 明确断电恢复")
    )
    call("codex", "--project", "demo", "--from", "2026-01-01", "--to", "2026-01-03")
    tasks = call("weekly", "--project", "demo", "--from", "2026-01-01")["tasks"]
    assert len(tasks) == 2
    t = tasks[0]["id"]
    assert len(call("show", t, "--as-of", "2026-01-01")["events"]) == 1
    assert len(call("show", t)["events"]) == 2
    call("note", t, "decision", "采用方案B，保留 USB_FALLBACK")
    assert call("search", "usb_fallback", "--project", "demo")["tasks"][0]["id"] == t
    assert not call("show", t, "--as-of", "2026-01-02")["decisions"]
    assert call("search", "断电", "--project", "demo")["total"] == 1


@pytest.mark.parametrize(
    "xml,clean,expected",
    [
        ("<testsuite tests='0'/>", True, "unknown"),
        ("<testsuite tests='1'><testcase/></testsuite>", False, "unknown"),
        ("<testsuite tests='1'><testcase><failure/></testcase></testsuite>", True, "failed"),
        ("<testsuite tests='1'><testcase><skipped/></testcase></testsuite>", True, "unknown"),
        ("<testsuite tests='1'><testcase status='fail'/></testsuite>", True, "failed"),
        ("<testsuite tests='1'><testcase status='unknown'/></testsuite>", True, "unknown"),
    ],
)
def test_verification(pilot, xml, clean, expected):
    root, f = pilot
    f.write_text("".join(lines(root)))
    ingest()
    task = call("resume", "--project", "demo")["tasks"][0]["id"]
    path = root / "x.xml"
    path.write_text(xml)
    args = [
        "junit",
        task,
        str(path),
        "--scope",
        "unit",
        "--commit",
        "a" * 40,
        "--at",
        "2026-01-02T09:00:00",
    ]
    if clean:
        args.append("--clean")
    assert call(*args)["result"] == expected
    assert call("show", task)["verification"]["unit"]["result"] == expected


def test_active_time_excludes_gaps_and_manual_undo(pilot, monkeypatch):
    from aw_coach.collector import ActivitySlice, DataCollector

    root, f = pilot
    f.write_text("".join(lines(root)))
    ingest()
    task = call("resume", "--project", "demo")["tasks"][0]["id"]

    def fetch(self, start, end):
        return [
            ActivitySlice(
                start=start + timedelta(seconds=a),
                end=start + timedelta(seconds=b),
                duration=b - a,
                is_afk=idle,
                primary_app="Code",
                primary_title="main.py",
            )
            for a, b, idle in [(-10, 30, False), (20, 40, False), (40, 50, True), (50, 60, False)]
        ]

    monkeypatch.setattr(DataCollector, "fetch_range", fetch)
    args = ["hours", "--project", "demo", "--from", "2026-01-02"]
    assert call(*args, "--refresh")["hours"][0]["total"] == 50
    n = call("assign", task, "--start", "2026-01-02T00:00:10", "--stop", "2026-01-02T00:01:00")
    row = call(*args, "--refresh")["hours"][0]
    assert row["tasks"] == {task: 40} and row["unassigned"] == 10
    call("unassign", str(n["assignment"]))
    assert call(*args)["hours"][0]["unassigned"] == 50


def test_query_unlinked_git(pilot):
    root, f = pilot
    f.write_text("".join(lines(root)))
    ingest()
    result = call("search", "bbbbbbb", "--project", "demo")
    assert result["commits"][0]["version"] == "b" * 40
    assert not call("search", "bbbbbbb", "--project", "demo", "--as-of", "2026-01-01")["commits"]
    assert call("search", "导入", "--project", "demo")["commits"]


def test_split_undo(pilot):
    root, f = pilot
    f.write_text("".join(lines(root)))
    ingest()
    task = call("resume", "--project", "demo")["tasks"][0]["id"]
    original = call("show", task)
    event = next(e for e in original["events"] if e["kind"] == "codex")
    result = call("split", event["id"], task)
    assert call("show", result["task"])["version"] == "a" * 40
    call("undo", str(result["change"]))
    assert call("show", task) == original


def test_git_discussion_is_only_context(pilot):
    root, f = pilot
    data = lines(root)
    msg = json.loads(data[-1])
    msg["payload"]["last_agent_message"] = "已对比旧版本 aaaaaaaa 的实现。"
    f.write_text("".join(data[:-1]) + json.dumps(msg) + "\n")
    ingest()
    card = call("resume", "--project", "demo")["tasks"][0]
    assert card["version"] is None
    assert card["context_refs"] == ["git:repo:" + "a" * 40]


def test_other_directory_in_same_session(pilot):
    root, f = pilot
    data = lines(root)
    data[2] = lines(root.parent)[2]
    f.write_text("".join(data))
    assert ingest()["inserted"] == 0


def test_human_history(pilot):
    root, f = pilot
    f.write_text("".join(lines(root)))
    ingest()
    task = call("resume", "--project", "demo")["tasks"][0]["id"]
    call("note", task, "decision", "保留恢复入口")
    res = CliRunner().invoke(main, ["memory", "show", task])
    assert res.exit_code == 0
    assert "证据时间线" in res.output and "2026-01-01T11:00:00" in res.output
    assert "已确认决策" in res.output and "保留恢复入口" in res.output
    assert "codex:" in res.output and "BADSECRET" not in res.output


def test_unrecognized_session_header_is_ignored(pilot):
    root, f = pilot
    rows = lines(root)
    rows[0] = rows[0].replace("session_meta", "unknown")
    f.write_text("".join(rows))
    assert ingest()["inserted"] == 0


def test_summary_skips_headings_and_vague_followups(pilot):
    root, f = pilot
    data = lines(root)
    msg = json.loads(data[-1])
    msg["payload"]["last_agent_message"] = "## 一、排查结论\n发现重复写入。还需要注意一个边界。"
    f.write_text("".join(data[:-1]) + json.dumps(msg) + "\n")
    ingest()
    item = call("search", "重复写入", "--project", "demo")["tasks"][0]
    assert item["progress"].startswith("发现重复写入")
    assert not item["next_step"]


def test_manual_step_takes_priority_over_agent():
    from aw_coach.memory.journal import describe

    events = [
        dict(kind="next", id="a", ts=10, text="核实版本"),
        dict(kind="codex", id="b", ts=20, title="检查", summary="有改动", next_step="进行部署"),
    ]
    assert describe(events, "t")["next_step"] == "核实版本"
