from __future__ import annotations

import json
from datetime import date

import pytest
from click.testing import CliRunner

from aw_coach.cli import main
from aw_coach.memory import journal, lark, store

URL = "https://project.feishu.cn/demo/issue/detail/12345"
CREATE = f"""<card title="🆕 缺陷创建通知">
测试空间 · 缺陷管理 · #12345
[OTA 重新打开页面]({URL}) 创建成功
**优先级**: P1
**责任人**: @张三(ou_me)@李四(ou_other)
</card>"""


def message(id="a", content=CREATE, day=1):
    return dict(
        message_id=id,
        content=content,
        chat_id="bot",
        sender={"id": "service", "sender_type": "app"},
        msg_type="interactive",
        create_time=f"2026-01-0{day} 10:10",
    )


def run(*args):
    r = CliRunner().invoke(main, ["memory", *args, "--json"])
    assert r.exit_code == 0, (r.output, r.exception)
    return json.loads(r.output)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("AW_COACH_MEMORY_DIR", str(tmp_path))
    cfg = dict(
        bot_chat="bot",
        bot_sender="service",
        groups=["group"],
        key="aa" * 32,
        user="ou_me",
        space="demo",
    )
    (tmp_path / "lark.json").write_text(json.dumps({"demo": cfg}))
    (tmp_path / "projects.json").write_text(json.dumps({"demo": str(tmp_path)}))
    with store.connect(tmp_path / "memory.sqlite", write=True) as db:
        db.execute("INSERT INTO repositories VALUES ('repo','demo',?)", (str(tmp_path),))
        for i in range(4):
            journal.add(
                db,
                "repo",
                f"t-{i}",
                f"e-{i}",
                "codex",
                journal.bound(date(2026, 1, 1)),
                dict(title="OTA 录包", summary="分析", next_step="检查"),
            )
    msgs = [message()]

    def mock(*args):
        if args[0] == "auth":
            return {"identities": {"user": {"openId": "ou_me", "status": "ready", "scope": ""}}}
        return dict(messages=msgs if args[1] == "+messages-search" else [], has_more=False)

    monkeypatch.setattr(lark, "call", mock)
    return msgs


def sync(*args):
    return run(
        "lark", "sync", "--project", "demo", "--from", "2026-01-01", "--to", "2026-01-06", *args
    )


def bugs(*args):
    return run("lark", "bugs", "--project", "demo", *args)["items"]


def test_replay(env, tmp_path):
    env.extend(
        [
            {**message("bad"), "chat_id": "evil"},
            {**message("wrong"), "sender": {"id": "other", "sender_type": "app"}},
        ]
    )
    db = tmp_path / "memory.sqlite"
    before = db.read_bytes()
    sync("--dry-run")
    assert db.read_bytes() == before
    assert sync()["inserted"] == 1
    assert sync()["inserted"] == 0
    (item,) = bugs()
    assert item["priority"] == "P1" and item["created_mine"] and item["owner_count"] == 2
    assert not item["status"] and not item["confirmed"]
    assert b"ou_me" not in db.read_bytes() and b"project.feishu.cn" not in db.read_bytes()
    assert len(run("search", "12345", "--project", "demo")["work_items"]) == 1
    resume = run("resume", "--project", "demo", "--as-of", "2026-01-02")
    assert len(resume["tasks"]) == 3 and len(resume["pending_bugs"]) == 1


def test_history(env):
    def change(i, old, new):
        return message(
            str(i),
            f'<card title="缺陷通知">\n[OTA]({URL}) 状态变更\n**状态:** {old} 👉 {new}\n</card>',
            i,
        )

    env.extend([change(3, "待验证", "软件发布确认"), change(2, "处理中", "待验证")])
    sync()
    assert bugs("--as-of", "2026-01-02")[0]["status"] == "待验证"
    assert bugs()[0]["status"] == "软件发布确认"
    assert not bugs("--as-of", "2025-12-31")
    assert len(run("weekly", "--project", "demo", "--from", "2026-01-01")["work_items"]) == 1


def test_feedback(env):
    sync()
    i = bugs()[0]["id"]
    confirm = run("lark", "confirm", i)
    assert bugs()[0]["confirmed"]
    run("lark", "link", i, "t-0")
    run("lark", "link", i, "t-1")
    n = run("lark", "reject", i, "t-0")
    sync()
    assert bugs()[0]["tasks"] == ["t-1"]
    run("lark", "undo", str(n["change"]))
    assert bugs()[0]["tasks"] == ["t-0", "t-1"]
    run("lark", "undo", str(confirm["change"]))
    assert not bugs()[0]["confirmed"]
    assert run("resume", "--project", "demo")["total"] == 4


def test_permission_and_partial(env, monkeypatch):
    sync()

    def fail(*args):
        if args[0] == "auth":
            return {"identities": {"user": {"openId": "ou_me"}}}
        raise lark.Failure("timeout")

    monkeypatch.setattr(lark, "call", fail)
    assert sync()["partial"] and bugs()
    monkeypatch.setattr(
        lark, "call", lambda *args: {"identities": {"user": {"openId": "switched"}}}
    )
    assert sync()["partial"] and not bugs()


def test_node_comment_not_closed_and_transfer(env):
    env.extend(
        [
            message(
                "com", f'<card title="缺陷评论通知">\n[OTA]({URL})\n**状态:** 待验证 👉 已关闭', 2
            ),
            message(
                "node",
                f'<card title="需求已流转">\n[OTA]({URL})\n'
                "**节点名称:** 自测\n**状态:** 待验证 👉 已完成",
                3,
            ),
            message(
                "move",
                f'<card title="缺陷转单通知">\n[OTA]({URL})\n**“责任人”角色变更:**\n\n'
                "@张三(ou_me) 👉 @李四(ou_other)",
                4,
            ),
        ]
    )
    sync()
    x = bugs()[0]
    assert x["status"] is None and x["created_mine"] and x["last_notice_mine"] is False
    assert not run("resume", "--project", "demo", "--as-of", "2026-01-05")["pending_count"]


def test_no_false_version_and_references(env, tmp_path):
    cfg = lark.config(tmp_path, "demo")
    assert not lark.references(
        cfg, "version: 1.0.2 https://project.feishu.cn/other/issue/detail/12345"
    )
    assert lark.references(cfg, "Bug #12345") == lark.references(cfg, URL)
    sync()
    assert run("lark", "rebuild", "--project", "demo", "--from", "2026-01-01")["inserted"] == 0


def test_edited_notice_and_reply(env):
    edit = {**message(content=CREATE.replace("P1", "P0")), "update_time": "2026-01-03 12:00"}
    env.extend([edit, {**message("reply", "@张三", 4), "reply_to": "a"}])
    sync()
    assert bugs("--as-of", "2026-01-02")[0]["priority"] == "P1"
    assert bugs()[0]["priority"] == "P0"
    x = run("lark", "show", "12345")["item_detail"]
    assert [row["kind"] for row in x["events"]] == ["create", "reply"]


def test_bounded_page_failure(env, monkeypatch):
    def incomplete(*args):
        if args[0] == "auth":
            return {"identities": {"user": {"openId": "ou_me"}}}
        return dict(messages=env, has_more=True, page_token="repeated")

    monkeypatch.setattr(lark, "call", incomplete)
    assert sync()["partial"] and not bugs()


def test_explicit_refs_and_reopen(env, tmp_path):
    env.extend(
        [
            message(
                "close",
                f'<card title="状态通知">\n[OTA]({URL}) 状态变更\n状态: 待验证 👉 已关闭',
                2,
            ),
            message(
                "reopen",
                f'<card title="状态通知">\n[OTA]({URL}) 状态变更\n状态: 已关闭 👉 重新打开',
                3,
            ),
        ]
    )
    sync()
    item = bugs()[0]
    with store.connect(tmp_path / "memory.sqlite", write=True) as db:
        db.execute("INSERT INTO external_refs VALUES ('repo','e-0',?,1)", (item["id"],))
    assert bugs()[0]["tasks"] == ["t-0"]
    assert not bugs()[0]["closed"] and bugs()[0]["reopened"]
    assert bugs("--as-of", "2026-01-02")[0]["closed"]
    run("lark", "reject", "12345", "t-0")
    assert not bugs()[0]["tasks"]


def test_keyword_only_clues(env):
    env.append(
        {
            **message("clue", "OTA 录包"),
            "msg_type": "text",
            "mentions": [{"id": "ou_me"}],
            "create_time": "2026-01-01 00:05",
        }
    )
    sync()
    review = run("lark", "review", "--project", "demo")
    assert len(review["message_clues"]) == 1 and len(review["message_clues"][0]["tasks"]) == 4
    assert not bugs()[0]["tasks"]


def test_existing_codex_reference_rebuild(env, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    folder = tmp_path / ".codex/sessions/2026/01/01"
    folder.mkdir(parents=True)
    config = {"id": "s", "cwd": str(tmp_path)}
    events = [
        ("session_meta", config),
        ("event_msg", dict(type="task_started", turn_id="one")),
        ("turn_context", dict(turn_id="one", cwd=str(tmp_path))),
        ("event_msg", dict(type="user_message", message="分析最近的启动问题")),
        (
            "event_msg",
            dict(
                type="user_message",
                message="处理 " + URL + " https://example.feishu.cn/wiki/privatetoken",
            ),
        ),
        ("event_msg", dict(type="task_complete", turn_id="one", last_agent_message="收到")),
    ]
    (folder / "log.jsonl").write_text(
        "".join(
            json.dumps(dict(type=k, payload=v, timestamp="2026-01-01T10:20:00")) + "\n"
            for k, v in events
        )
    )
    sync()
    run("codex", "--project", "demo", "--from", "2026-01-01")
    assert len(bugs()[0]["tasks"]) == 1

    def mock(*args):
        if args[0] == "auth":
            return {"identities": {"user": {"openId": "ou_me"}}}
        return dict(obj_type="docx", title="参数文档")

    monkeypatch.setattr(lark, "call", mock)
    data = run("lark", "rebuild", "--project", "demo", "--from", "2026-01-01", "--with-wiki")
    assert data["inserted"] == 0 and data["wiki"] == 1
    assert b"privatetoken" not in (tmp_path / "memory.sqlite").read_bytes()


def test_refresh_timeout(env, monkeypatch):
    sync()

    def offline(*args):
        raise lark.Failure("timeout")

    monkeypatch.setattr(lark, "call", offline)
    assert "lark_error" not in run("resume", "--project", "demo")
    assert run("resume", "--project", "demo", "--refresh")["lark_error"] == "partial"
    assert len(bugs()) == 1


def test_cross_day_phrase_is_suggestion_only(env, tmp_path):
    env.append(
        message(
            "phrase",
            CREATE.replace("12345", "45678").replace("OTA 重新打开页面", "事件容量异常"),
            5,
        )
    )
    with store.connect(tmp_path / "memory.sqlite", write=True) as db:
        journal.add(
            db,
            "repo",
            "t-0",
            "phrase",
            "codex",
            journal.bound(date(2026, 1, 2)),
            dict(title="分析事件容量问题", summary="已排查", next_step=""),
        )
    sync()
    matched = run("lark", "review", "--project", "demo")["suggestions"]
    assert len(matched) == 1 and matched[0]["task"] == "t-0"
    assert not bugs()[0]["tasks"]
    run("lark", "reject", "45678", "t-0")
    assert not run("lark", "review", "--project", "demo")["suggestions"]


def test_first_sync_includes_today(env, monkeypatch):
    from datetime import datetime

    env[0]["create_time"] = datetime.combine(date.today(), datetime.min.time()).isoformat()
    fixed = datetime.combine(date.today(), datetime.min.time()).timestamp() + 60
    monkeypatch.setattr(lark.time, "time", lambda: fixed)
    assert run("lark", "sync", "--project", "demo")["inserted"] == 1
    assert len(bugs("--today")) == 1


def test_denied_user_status_hides_cache(env, monkeypatch):
    sync()
    monkeypatch.setattr(
        lark,
        "call",
        lambda *args: {
            "verified": False,
            "identities": {"user": {"openId": "ou_me", "status": "expired"}},
        },
    )
    assert run("lark", "sync", "--project", "demo")["partial"]
    assert not bugs()


def test_web_project_links(env, tmp_path):
    from aw_coach.memory.workbench import overview

    links = {URL.replace("/issue/", f"/{kind}/") for kind in ("issue", "gnxq", "version")}
    env.append(message("related", " ".join(sorted(links)), 2))
    sync()
    early = overview(tmp_path, "demo", "2026-01-01")["items"]
    assert [item["source_url"] for item in early] == [URL]
    items = overview(tmp_path, "demo", "2026-01-02")["items"]
    assert {item["source_url"] for item in items} == links
    assert "ou_me" not in str(items)
    assert "source_url" not in bugs()[0]
    assert b"project.feishu.cn" not in (tmp_path / "memory.sqlite").read_bytes()


def test_closed_bug_hidden_in_web_until_reopened(env, tmp_path):
    from aw_coach.memory.workbench import overview

    def day(n):
        return overview(tmp_path, "demo", f"2026-01-0{n}")

    def change(kind, status, url=URL):
        return f'<card title="{kind}">\n[OTA]({url})\n**状态:** {status}\n</card>'

    env.extend(
        [
            message("closed", change("缺陷状态变更通知", "处理中 → 已关闭"), 2),
            message("comment", change("缺陷评论通知", "已关闭 → 重新打开"), 3),
            message(
                "requirement",
                change("状态通知", "待验证 → 已关闭", URL.replace("/issue/", "/gnxq/")),
                2,
            ),
            message("reopen", change("缺陷已流转", "已关闭 → 重新打开"), 4),
        ]
    )
    sync()
    before = day(1)
    assert before["pending"] and before["items"][0]["closed"] is None
    for n in (2, 3):
        data = day(n)
        assert [x["type"] for x in data["items"]] == ["gnxq"]
        assert not data["pending"] and data["hidden_closed"] == 1
    assert bugs("--as-of", "2026-01-03")[0]["closed"]
    after = day(4)
    assert after["pending"] == before["pending"] and after["hidden_closed"] == 0
    assert next(x for x in after["items"] if x["type"] == "issue")["status"] == "重新打开"


def test_bug_status_field_requires_a_trusted_item_card(env, tmp_path):
    from aw_coach.memory.workbench import overview

    env[0] = message(content=CREATE.replace("**优先级**", "**状态**: 处理中\n**优先级**"))
    env.extend(
        [
            message("comment", f'<card title="缺陷评论通知">\n[OTA]({URL})\n状态: 已关闭', 2),
            message(
                "node",
                f'<card title="缺陷状态通知">\n[OTA]({URL})\n节点名称: 自测\n状态: 已关闭',
                2,
            ),
            message("done", f'<card title="缺陷状态变更通知">\n[OTA]({URL})\n当前状态: 已关闭', 3),
        ]
    )
    sync()
    assert bugs("--as-of", "2026-01-02")[0]["status"] == "处理中"
    assert not overview(tmp_path, "demo", "2026-01-03")["items"]


def test_project_log_parser():
    from aw_coach.memory.project_pages import parse_page

    at = "2026-01-01 12:23:56"
    page = parse_page(
        dict(
            status="待验证",
            priority="P1",
            rows=[
                [at, '修改了字段"缺陷状态"。\n处理中 修改为 待验证 。'],
                [at, '修改了工作项"标题"的工作项状态。\n处理中 修改为 待验证。'],
                [at, '修改了字段"计划版本"。新增了release-2.0 。'],
                [at, '修改了字段"根因分析与解决方案"。\n「空」 修改为 修复并发问题 。'],
                [at, '修改了字段"当前状态授权角色"。\n责任人、测试QA 修改为 测试QA 。'],
                [at, '修改了字段"描述"。\npassword=test 修改为 已关闭 。'],
            ],
        )
    )
    assert page["status"] == "待验证" and page["priority"] == "P1"
    assert page["changes"] == [
        {"at": at.replace(" ", "T"), "previous": "处理中", "status": "待验证"}
    ]
    assert page["plan"] == "release-2.0" and page["resolution"] == "修复并发问题"
    assert page["authorized_role"] == "测试QA" and "password" not in str(page)
    with pytest.raises(ValueError):
        parse_page(dict(status="", rows=[]))


def test_project_snapshot_overrides_and_recovery(env, tmp_path, monkeypatch):
    from aw_coach.memory import project_pages
    from aw_coach.memory.workbench import overview

    sync()
    reply = dict(status="已关闭", priority="P1", rows=[])
    monkeypatch.setattr(project_pages, "read_pages", lambda *args: [dict(reply, number="12345")])

    def collect():
        return run("lark", "project-sync", "--project", "demo", "--issue", "12345")

    assert collect()["saved"] == 1
    assert bugs()[0]["closed"]
    assert not overview(tmp_path, "demo", date.today().isoformat())["items"]
    assert bugs("--as-of", "2026-01-02")[0]["closed"] is None
    reply.clear()
    reply["error"] = "timeout"
    assert collect()["partial"] and bugs()[0]["closed"]
    reply.clear()
    reply.update(status="重新打开", rows=[], priority="P1")
    assert collect()["saved"] == 1 and not bugs()[0]["closed"]
    assert (
        overview(tmp_path, "demo", date.today().isoformat())["items"][0]["page"]["status"]
        == "重新打开"
    )
    reply.clear()
    reply["error"] = "denied"
    assert collect()["partial"] and bugs()[0]["status"] is None
    assert (
        CliRunner()
        .invoke(main, ["memory", "lark", "project-sync", "--project", "demo", "--issue", "999"])
        .exit_code
        != 0
    )


def test_deleted_page_is_not_a_closed_bug(env, tmp_path, monkeypatch):
    from aw_coach.memory import project_pages
    from aw_coach.memory.workbench import overview

    sync()
    monkeypatch.setattr(
        project_pages, "read_pages", lambda *args: [dict(number="12345", deleted=True)]
    )
    args = ("lark", "project-sync", "--project", "demo")
    assert run(*args, "--dry-run")["saved"] == 0 and not (tmp_path / "project-browser").exists()
    assert run(*args)["saved"] == 1
    x = bugs()[0]
    assert x["status"] == "已删除" and x["closed"] is None
    data = overview(tmp_path, "demo", date.today().isoformat())
    assert data["hidden_deleted"] == 1 and data["hidden_closed"] == 0 and not data["items"]


def test_page_and_notice_overlap_and_newer_reopen(env, tmp_path, monkeypatch):
    from aw_coach.memory import project_pages
    from aw_coach.memory.workbench import overview

    env.extend(
        [
            message("first", f'<card title="状态通知">\n[OTA]({URL})\n状态: 处理中 → 待验证', 2),
            message("last", f'<card title="状态通知">\n[OTA]({URL})\n状态: 已关闭 → 重新打开', 4),
        ]
    )
    sync()
    monkeypatch.setattr(
        project_pages,
        "read_pages",
        lambda *args: [
            dict(
                number="12345",
                status="已关闭",
                observed=journal.bound(date(2026, 1, 3)),
                rows=[["2026-01-02 10:10:40", '修改了字段"缺陷状态"。\n处理中 修改为 待验证 。']],
            )
        ],
    )
    run("lark", "project-sync", "--project", "demo")
    assert not overview(tmp_path, "demo", "2026-01-03")["items"]
    x = overview(tmp_path, "demo", "2026-01-04")["items"][0]
    assert x["status"] == "重新打开" and x["status_source"] == "notice"
    assert [e["text"] for e in x["events"]].count("处理中 → 待验证") == 1
