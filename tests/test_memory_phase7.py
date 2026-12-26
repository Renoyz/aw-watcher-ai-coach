"""Offline regressions for the seven-day evidence and recovery read model."""

from __future__ import annotations

import json
from datetime import date, timedelta

import pytest

from aw_coach.memory import journal, store
from aw_coach.memory import timeline_ai as ai
from aw_coach.memory import timeline_facts as facts
from aw_coach.memory import timeline_model as model
from aw_coach.memory import timeline_recovery as recovery
from aw_coach.memory.timeline_projection import project_text
from aw_coach.memory.workbench import overview


@pytest.mark.parametrize(
    "text",
    [
        "请勿重启",
        "禁止推送远端",
        "取消删除数据",
        "已回退并推送",
        "连续模式和步进模式",
        "只有受理后才能上传",
        "不要删除文件",
    ],
)
def test_projection_keeps_intent(text):
    assert project_text(text) == text


def test_source_and_unsupported_claims():
    assert not project_text("● system.service - 系统启动")
    assert not project_text("用户名 张三，请勿重启")
    assert not project_text("const int test() { return 0; }")
    with pytest.raises(ValueError):
        model.safe("全部回归用例成功，版本顺利交付")
    brief = dict(
        title="检查网口",
        summary="讨论网口地址",
        next_step="",
        category="产品研发",
        confidence="high",
        end=2,
    )
    for refs in ([], [2], [2, 1], [1, 1], [1, 3]):
        with pytest.raises(ValueError):
            model.validate([dict(brief, refs=refs)], 2)
    assert model.validate([dict(brief, refs=[1, 2])], 2)
    assert not facts.pending("推送到远端", "已回退并推送至远端")
    assert not facts.pending("重启", "下一步请勿重启", "下一步请勿重启")
    assert not facts.pending("推送", "复盘", "复盘中提到推送")
    assert facts.pending("复测", "下一步复测", "下一步复测") == "复测"


def test_git_folding():
    rows = [
        dict(
            id=str(i), ref=str(i), role="self", text="doc(network): fix IP examples", earlier=False
        )
        for i in range(107)
    ]
    ctx = dict(modules={"0": "network"}, git_meta={"1": {"merge": True}, "2": {"duplicate": True}})
    assert facts.git_groups(rows[:1], ctx)[0]["heading"] == "network 文档变更"
    rows[0]["earlier"] = True
    rows[2]["role"] = "other"
    (burst,) = facts.git_groups(rows, ctx)
    assert burst["batch"]
    assert [d["ref"] for d in burst["details"]] == [r["ref"] for r in rows]
    assert burst["details"][0]["origin"] == "早期撰写"
    assert burst["details"][1]["kind"] == "合并"
    assert burst["details"][2]["duplicate"]
    assert burst["details"][2]["origin"] == "其他或未知作者"


def card(k, title="网口地址显示", **kw):
    return dict(
        dict(
            signature=k,
            id=k,
            refs=[k],
            event_ids=[k],
            inputs=[{"问": title}],
            title=title,
            stage="讨论",
            updated="2026-01-07T11:0" + k,
            start="2026-01-07T10:00",
            counts={"codex": 1},
            category="产品研发",
            tasks=[k],
            members=[k],
            ambiguous=False,
            ai=True,
            confidence="high",
            answer="讨论网口地址",
            threads=[],
            next="",
            progress="进展",
            topic="",
            related=[],
            cited=[],
            objective="",
        ),
        **kw,
    )


def test_no_transitive_merge_or_veto_bypass():
    edges = {("1", "2"): "同一任务|网口地址", ("2", "3"): "同一任务|网口地址"}

    def groups(feedback):
        return recovery.clusters(
            [card(k) for k in "123"], edges, feedback, ai.permitted, ai.grounded
        )

    assert [len(g) for g in groups({})] == [2, 1]
    assert [len(g) for g in groups({("1", "2"): "reject"})] == [1, 2]
    a = card("1", objective="语义整理")
    b = card("2", objective="飞书接入")
    assert recovery.relation(a, b, edges[("1", "2")], ai.grounded)[0] == "同一方向"
    a["cited"] = ["2"]
    assert recovery.relation(a, b, edges[("1", "2")], ai.grounded)[0] == "相关背景"
    assert not ai.permitted(a, dict(b, ambiguous=True), {})


def test_recovery_priority_thread_continuation_and_status():
    cards = [
        card("1", "时间线研究", stage="中断", threads=["old"]),
        card("2", "DeepSeek 语义整理", threads=["old"]),
        card("3", "时间线开发"),
        card("4", "升级包", stage="中断"),
        card("5", "系统启动"),
        card("6", "诊断"),
        card("7", "录包"),
        card("8", "状态替换", stage="会话报告回退"),
        card("9", "参数管理"),
    ]
    tasks = {}
    for c in cards:
        k = c["id"]
        state = {"5": "blocked", "6": "needs_validation", "7": "done"}.get(k, "open")
        e = dict(id=k, kind="next" if k == "9" else "codex", at=c["updated"], text="复测")
        tasks[k] = dict(id=k, state=state, gap=state, events=[e], checks={}, version=None)
    result = recovery.build(
        cards,
        {},
        dict(repo="r", tasks_by_id=tasks, feedback={}, notes={"3": "推送"}),
        "2026-01-07",
        ai.permitted,
        ai.grounded,
    )
    by_id = {g["id"]: g for g in result["groups"]}
    r = result["recovery"]
    assert [by_id[k]["status"] for k in r["resume"]] == ["interrupted", "manual", "recent"]
    assert len({by_id[k]["direction"] for k in r["resume"]}) == 3
    assert len(r["blocked"]) == len(r["needs_validation"]) == 1
    assert by_id[cards[0]["work_id"]]["status"] == "history"
    assert by_id[cards[7]["work_id"]]["status"] == "history"
    assert not by_id[cards[2]["work_id"]]["next"]


def test_offline_rollback_latest_and_window(tmp_path):
    (tmp_path / "projects.json").write_text(json.dumps({"demo": str(tmp_path)}))
    today = date.today()
    with store.connect(tmp_path / "memory.sqlite", write=True) as db:
        db.execute("INSERT INTO repositories VALUES ('r','demo',?)", (str(tmp_path),))
        for n, question, answer in (
            (7, "网口问题", "本轮中断"),
            (6, "开始OTA时应该禁止录包和打点", "禁止新录包和新打点"),
            (1, "增加 WBC PID 校验。请回退", "已回退并推送至远端"),
            (0, "分析语义准确性", "本轮中断"),
        ):
            stamp = journal.bound(today - timedelta(days=n)) + 20
            journal.add(
                db,
                "r",
                f"task{n}",
                str(n),
                "codex",
                stamp,
                dict(
                    title=question,
                    summary=answer,
                    session="secret",
                    turn="hidden",
                    start=stamp - 2,
                    next_step="推送到远端",
                ),
            )
    before = (tmp_path / "memory.sqlite").read_bytes()
    data = overview(tmp_path, "demo", today.isoformat())
    work = data["timeline"]["ai"]["groups"]
    assert len(work) == 3
    assert data["recovery"]["resume"] == [work[0]["id"]]
    assert "回退" in work[1]["title"] and "推送" in work[1]["progress"] and not work[1]["next"]
    assert "禁止" in work[2]["title"]
    assert not any(
        k in str(work) for k in ("task7", "secret", "hidden", "signature", "inputs", "cited")
    )
    assert not (tmp_path / ai.CACHE).exists()
    assert before == (tmp_path / "memory.sqlite").read_bytes()


@pytest.mark.parametrize("claim", ["已重启设备", "删除成功", "已推送", "已部署", "已上线"])
def test_query_cannot_certify_execution(claim):
    brief = dict(
        title="核对操作", summary=claim, next_step="", category="产品研发", confidence="high", end=1
    )
    with pytest.raises(ValueError):
        model.validate([brief], 1, [{"问": "是否可以执行", "答": "需要先讨论方案"}])


def test_conversation_about_git_keeps_source():
    brief = dict(
        title="核对回退",
        summary="答复提到回退",
        next_step="",
        category="产品研发",
        confidence="high",
        end=1,
        action="仓库",
    )
    result = model.validate([brief], 1, [{"问": "是否要回退", "答": "建议回退"}])
    assert result[0]["action"] == "会话陈述"
