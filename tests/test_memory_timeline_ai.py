from __future__ import annotations

import json
from contextlib import closing
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from aw_coach.memory import journal, store
from aw_coach.memory import timeline_ai as ai
from aw_coach.memory import timeline_model as model
from aw_coach.memory.timeline_projection import project_event, project_text
from aw_coach.memory.workbench import overview


def brief(end, **overrides):
    return dict(
        dict(
            title="核对网口地址显示",
            summary="讨论网口地址未显示的原因",
            category="产品研发",
            next_step="",
            confidence="high",
            end=end,
        ),
        **overrides,
    )


def test_projection():
    text = project_text(
        "分析网口地址问题。张三 Alice Example 12345 https://example.invalid a@example.test"
    )
    assert text == "分析网口地址问题"
    for secret in (
        "sk-secret credentials",
        "ssh host",
        "API_KEY=0000",
        "curl https://example.com",
        "token=123",
        "def test():",
        "private_key",
        "工程师张三",
        "192.0.2.1",
        "private_service_abc",
        "demo-internal-repo",
    ):
        assert not project_text(secret)
    for kind in ("manual", "app", "decision", "away", "tool"):
        assert not project_event(dict(kind=kind, source=kind, text="更新工作台"), {}, {})
    assert project_event(dict(kind="junit", source="manual", text="unit · pass"), {}, {})
    assert not project_event(
        dict(kind="project_status", source="lark", target="x", text="待验证"),
        {"x": dict(closed=True, title="飞书工单")},
        {},
    )
    assert project_event(
        dict(kind="git", source="git", id="g", text="fix: display IP", author="A"),
        {},
        {"g": "network"},
    ) == {"提交": "fix display IP", "模块": "network"}


def test_strict_boundaries():
    for values in (
        [],
        [brief(1)],
        [brief(3)],
        [brief(2), brief(2)],
        [brief(2, who="fake")],
        [brief(2, summary="已修复")],
        [brief(2, title="登录 https://link")],
        [brief(2, category="other")],
        [brief("2")],
    ):
        with pytest.raises(ValueError):
            model.validate(values, 2)
    assert len(model.validate([brief(1), brief(2)], 2)) == 2
    rows = [dict(kind="codex")] * 4
    parts = list(ai.split(rows, [{"问": s} for s in ("网口", "继续", "日志采集", "网口")]))
    assert [len(r) for r, p in parts] == [2, 1, 1]


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    (tmp_path / "projects.json").write_text(json.dumps({"demo": str(tmp_path)}))
    with store.connect(tmp_path / "memory.sqlite", write=True) as db:
        db.execute("INSERT INTO repositories VALUES ('repo','demo',?)", (str(tmp_path),))
        for n in range(3):
            d = date.today() - timedelta(days=n)
            start = journal.bound(d)
            journal.add(
                db,
                "repo",
                "task" + str(n),
                "event" + str(n),
                "codex",
                start + 2,
                dict(
                    start=start,
                    title="网口地址显示",
                    summary="网口地址未显示",
                    next_step="",
                    session="PRIVATE",
                    turn="NEVER-SEND",
                ),
            )

    class Fake:
        client = SimpleNamespace(close=lambda: None)

        def __init__(self, record):
            self.record = record

        def request(self, mode, inputs):
            assert "PRIVATE" not in str(inputs) and "task" not in str(inputs)
            self.record(mode, {"prompt_tokens": 12, "completion_tokens": 5}, "")
            return (
                [[brief(len(g))] for g in inputs]
                if mode == "groups"
                else ["网口地址显示"] * len(inputs)
            )

    monkeypatch.setattr(model, "Engine", Fake)
    return tmp_path


def test_incremental_readonly_and_links(pilot):
    today = date.today()
    before = (pilot / "memory.sqlite").read_bytes()
    assert len(ai.run(pilot, "demo", 3, dry_run=True)["preview_inputs"]) == 3
    assert not (pilot / ai.CACHE).exists()
    stats = ai.run(pilot, "demo", 3)
    assert stats["last"]["generated"] == 3 and stats["last"]["links"] == 3
    assert stats["usage"]["prompt_tokens"] == 24
    assert ai.run(pilot, "demo", 3)["last"]["requests"] == 0
    assert before == (pilot / "memory.sqlite").read_bytes()
    result = overview(pilot, "demo", today.isoformat())["timeline"]
    assert len(result["ai"]["segments"][0]["related"]) == 2
    assert "inputs" not in str(result) and "signature" not in str(result)
    previous = overview(pilot, "demo", (today - timedelta(days=1)).isoformat())["timeline"]
    assert len(previous["ai"]["segments"][0]["related"]) == 1
    with store.connect(pilot / "memory.sqlite", write=True) as db:
        db.execute("DELETE FROM task_events WHERE id='event1'")
    result = overview(pilot, "demo", today.isoformat())["timeline"]
    assert len(result["ai"]["segments"][0]["related"]) == 1
    assert not ai.permitted(
        {"category": "a", "ambiguous": False, "topic": "", "members": ["a"]},
        {"category": "a", "ambiguous": False, "topic": "", "members": ["b"]},
        {("a", "b"): "reject"},
    )


def test_invalid_or_changed_results_restore_evidence(pilot, monkeypatch):
    ai.run(pilot, "demo")
    with closing(ai.db_open(pilot, True)) as db, db:
        db.execute("UPDATE briefing SET body='invalid'")
    monkeypatch.setattr(model.Engine, "request", lambda *args: [])
    assert ai.run(pilot, "demo")["last"]["failed"] == 1
    day = overview(pilot, "demo", date.today().isoformat())["timeline"]
    assert day["ai"]["status"] == "partial"
    assert day["ai"]["segments"][0]["refs"] == day["segments"][0]["refs"]
    assert not day["ai"]["segments"][0]["ai"]


def test_cache_failure_keeps_original(pilot):
    (pilot / ai.CACHE).write_text("damaged")
    day = overview(pilot, "demo", date.today().isoformat())["timeline"]
    assert day["ai"]["status"] == "unavailable" and day["events"]


def test_cross_module_and_reasons():
    def entry(module):
        return {"inputs": [{"模块": module}], "title": "网口地址显示"}

    assert not ai.grounded("网口地址", entry("diagnostics"), entry("network"))
    assert not ai.grounded("同一任务", entry("network"), entry("network"))


def test_rejected_group_does_not_repeat(pilot, monkeypatch):
    requests = []

    def invalid(self, mode, inputs, **kw):
        requests.append(kw.get("repair", False))
        return [[brief(1, summary="已完成")]]

    monkeypatch.setattr(model.Engine, "request", invalid)
    assert ai.run(pilot, "demo")["last"]["rejected"] == 1
    assert ai.run(pilot, "demo")["last"]["rejected"] == 1
    assert requests == [False, True]


def test_api_retry_and_usage(monkeypatch):
    pytest.importorskip("openai")
    from types import SimpleNamespace as Box

    calls = []

    def respond(**kw):
        calls.append(kw)
        return Box(
            usage=Box(model_dump=lambda: {"completion_tokens": 11}),
            choices=[
                Box(
                    finish_reason="stop",
                    message=Box(content='{"matches":["无"]}' if len(calls) > 1 else ""),
                )
            ],
        )

    engine = model.Engine.__new__(model.Engine)
    engine.blocked = False
    engine.consecutive_errors = 0
    engine.client = Box(chat=Box(completions=Box(create=respond)))
    records = []
    engine.record = lambda *args: records.append(args)
    monkeypatch.setattr(model.time, "sleep", lambda _: None)
    assert engine.request("matches", [{}]) == ["无"]
    assert len(records) == 2 and records[0][2] == "invalid_response"
    assert records[1][1]["completion_tokens"] == 11
    assert calls[0]["response_format"] == {"type": "json_object"}


def test_hidden_issue_invalidates_cached_ai(pilot, monkeypatch):
    from aw_coach.memory import workbench

    yesterday = (date.today() - timedelta(days=1)).isoformat()
    item = dict(
        id="issue",
        type="issue",
        title="网口地址",
        status="处理中",
        closed=False,
        updated=yesterday + "T09:10:00",
        tasks=[],
        events=[dict(id="status", kind="transition", at=yesterday + "T09:10:00", text="处理中")],
    )
    closed = False

    def snapshot(db, root, project, until):
        return dict(
            items={"issue": dict(item, closed=closed and until > journal.cutoff(yesterday))},
            sources=[],
        )

    monkeypatch.setattr(workbench.workitems, "snapshot", snapshot)
    monkeypatch.setattr(workbench, "notice", lambda x, cfg: x)
    monkeypatch.setattr(workbench.workitems, "pending_bugs", lambda *args: [])
    monkeypatch.setattr(workbench.views, "find", lambda *args: dict(tasks=[]))
    ai.run(pilot, "demo", 2)

    def visible():
        return [
            c
            for c in overview(pilot, "demo", yesterday)["timeline"]["ai"]["segments"]
            if c["counts"].get("lark")
        ]

    assert visible()
    closed = True
    assert not visible()
