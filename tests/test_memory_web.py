from __future__ import annotations

import json
from datetime import date
from http.client import HTTPConnection
from threading import Thread
from urllib.parse import urlsplit

import pytest
from click.testing import CliRunner

from aw_coach.cli import main
from aw_coach.memory import journal, store
from aw_coach.memory.workbench import Workbench, overview


@pytest.fixture
def root(tmp_path):
    (tmp_path / "projects.json").write_text(json.dumps({"demo": str(tmp_path)}))
    with store.connect(tmp_path / "memory.sqlite", write=True) as db:
        db.execute("insert into repositories values ('repo','demo',?)", (str(tmp_path),))
        for i in range(5):
            journal.add(
                db,
                "repo",
                f"t-{i}",
                f"e-{i}",
                "codex",
                journal.bound(date(2026, 1, i + 1)),
                dict(
                    title="恢复队列",
                    summary="跳过 token=BADSECRET",
                    session="SENSITIVE_SESSION",
                    turn="raw",
                    next_step="复测" if i == 0 else "",
                ),
            )
    return tmp_path


def test_local_project_selection(root, monkeypatch):
    monkeypatch.setenv("AW_COACH_MEMORY_DIR", str(root))
    monkeypatch.delenv("AW_COACH_PROJECT", raising=False)
    runner = CliRunner()
    service = ["memory", "service-project"]
    browsers = ["memory", "browsers", "--json"]
    assert runner.invoke(main, service).output.strip() == "demo"
    assert runner.invoke(main, browsers).exit_code == 0
    projects = {"demo": str(root), "second": str(root), "bad%name": str(root)}
    (root / "projects.json").write_text(json.dumps(projects))
    for args in (service, browsers, ["memory", "web"]):
        result = runner.invoke(main, args)
        assert result.exit_code == 2 and "AW_COACH_PROJECT" in result.output
    monkeypatch.setenv("AW_COACH_PROJECT", "second")
    assert runner.invoke(main, service).output.strip() == "second"
    for name in ("unknown", "bad%name"):
        monkeypatch.setenv("AW_COACH_PROJECT", name)
        assert runner.invoke(main, service).exit_code == 2
    assert runner.invoke(main, browsers + ["--project", "demo"]).exit_code == 0


def test_day(root):
    data = overview(root, "demo", "2026-01-03")
    assert data["resume"] == ["t-0", "t-2", "t-1"]
    assert "SENSITIVE_SESSION" not in str(data) and "BADSECRET" not in str(data)
    assert not data["topics"] and not data["items"]
    assert "t-4" not in str(data)
    with pytest.raises(ValueError):
        overview(root, "other", "2026-01-03")
    assert CliRunner().invoke(main, ["memory", "web", "--help"]).exit_code == 0


def test_web(root, monkeypatch):
    from aw_coach.memory import workbench
    from aw_coach.memory.git import digest

    session = "0190f194-1111-7111-8111-111111111111"
    monkeypatch.setenv("HOME", str(root))
    directory = root / ".codex/sessions/2026/01/02"
    directory.mkdir(parents=True)
    rollout = directory / f"rollout-2026-01-02T12-00-00-{session}.jsonl"
    rollout.touch()
    opened = []
    monkeypatch.setattr(workbench, "launch_thread", opened.append)
    eid = "codex:" + digest(f"repo:{session}:turn1")[:24]
    with store.connect(root / "memory.sqlite", write=True) as db:
        journal.add(
            db,
            "repo",
            "t-1",
            eid,
            "codex",
            journal.bound(date(2026, 1, 2)),
            dict(title="恢复队列", summary="继续分析", session=session, turn="turn1", next_step=""),
        )

    original = (root / "memory.sqlite").read_bytes()
    with Workbench(root, "demo", 0) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()

        def req(path, method="GET", **headers):
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=3)
            conn.request(method, path, headers=headers)
            r = conn.getresponse()
            body = r.read()
            conn.close()
            return r, body

        try:
            assert req("/api/day")[0].status == 401
            assert req("/api/trends")[0].status == 401
            assert req("/", Host="evil")[0].status == 421
            key = urlsplit(server.entry.read_text().strip()).query
            r, _ = req("/?" + key)
            assert r.status == 303 and r.headers["Location"] == "/"
            assert req("/?" + key)[0].status == 401
            cookie = r.headers["Set-Cookie"].split(";")[0]
            auth = dict(Cookie=cookie)
            r, body = req("/", **auth)
            assert b"workbench.js" in body and r.headers["Cache-Control"] == "no-store"
            assert req("/memory.sqlite", **auth)[0].status == 404
            assert req("/api/day?date=2099-01-01", **auth)[0].status == 400
            assert req("/api/day?date=bad", **auth)[0].status == 400
            assert req("/api/day?date=2026-01-03", **auth)[0].status == 200
            assert req("/api/trends?days=365", **auth)[0].status == 400
            result, body = req("/api/trends?days=7&date=2026-01-03", **auth)
            assert result.status == 200 and json.loads(body)["current"]["sample_days"] == 3
            assert b"NEVER" not in body
            assert req("/api/day", "POST", **auth)[0].status == 405
            path = f"/api/open-thread?date=2026-01-03&event={eid}"
            trusted = dict(auth, Origin=server.origin)
            assert req(path, "POST", Origin=server.origin)[0].status == 401
            assert req(path, "POST", **auth)[0].status == 403
            assert req(path, "POST", **auth, Origin="https://other")[0].status == 403
            assert req(path, "PUT", **trusted)[0].status == 405
            assert req(path, **trusted)[0].status == 405
            assert req(path.replace("01-03", "01-01"), "POST", **trusted)[0].status == 404
            assert req(path.replace(eid, "e-1"), "POST", **trusted)[0].status == 404
            assert req(path.replace(eid, session), "POST", **trusted)[0].status == 404
            assert (
                req(path.replace(eid, "codex://new?prompt=x"), "POST", **trusted)[0].status == 404
            )
            payload = req("/api/day?date=2026-01-03", **auth)[1].decode()
            assert session not in payload and "turn1" not in payload
            assert any(e.get("thread") for t in json.loads(payload)["tasks"] for e in t["events"])
            assert not opened
            assert req(path, "POST", **trusted)[0].status == 204
            assert opened == [session]

            def unavailable(_):
                raise OSError("missing desktop")

            monkeypatch.setattr(workbench, "launch_thread", unavailable)
            assert req(path, "POST", **trusted)[0].status == 503
            rollout.unlink()
            assert req(path, "POST", **trusted)[0].status == 410
            assert opened == [session]
            assert req("/api/day", **auth, Origin="http://evil")[0].status == 403
        finally:
            server.shutdown()
            worker.join(2)
    assert original == (root / "memory.sqlite").read_bytes()


def test_web_titles(root):
    from aw_coach.memory.workbench import public_title

    assert public_title("启动失败 /home/private/config.yaml 缺失") == "启动失败 … 缺失"
    assert not public_title("访问 https://internal.example/private")
    assert not public_title("检查 /home/file token=BADSECRET")
    (root / "web-labels.json").write_text(json.dumps({"demo": {"t-0": "队列分析"}}))
    data = overview(root, "demo", "2026-01-03")
    assert data["tasks"][-1]["title"] == "队列分析"
    (root / "web-labels.json").write_text("{")
    assert overview(root, "demo", "2026-01-03")["tasks"][-1]["title"] == "恢复队列"


def test_work_item_link_is_bound_to_the_configured_space():
    from aw_coach.memory import lark
    from aw_coach.memory.workbench import project_link

    cfg = {"space": "demo", "key": "a" * 32}
    item = dict(id=lark.key(cfg, "issue", "12345"), type="issue", number="12345")
    assert project_link(cfg, item) == "https://project.feishu.cn/demo/issue/detail/12345"
    assert not project_link({}, item)
    assert not project_link(dict(cfg, space="other"), item)
    for space, kind, number in [
        ("../other", "issue", "12345"),
        ("demo", "doc", "12345"),
        ("demo", "issue", "12345?token=bad"),
    ]:
        bad = dict(cfg, space=space)
        assert not project_link(bad, dict(id=lark.key(bad, kind, number), type=kind, number=number))


def test_launch_thread(monkeypatch):
    from aw_coach.memory import workbench

    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert kwargs["check"] and 0 < kwargs["timeout"] <= 10
        assert not kwargs.get("shell")

    monkeypatch.setattr(workbench.subprocess, "run", run)
    sid = "0190f194-1111-7111-8111-111111111111"
    workbench.launch_thread(sid)
    assert calls == [
        [
            "/usr/bin/gio",
            "launch",
            "/usr/share/applications/chatgpt.desktop",
            f"codex://threads/{sid}",
        ]
    ]
