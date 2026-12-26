"""Local evidence rules shared by the timeline and work recovery."""

from __future__ import annotations

import re
from collections import Counter

from .semantic import Data, checksum
from .timeline_projection import NEG, REPORT, UNCERTAIN

REVERT = re.compile(
    r"(?:已经|已|完成|成功)(?:经|将.{0,20})?(回退|撤销|撤回|回滚|取消)|(?:回退|回滚|撤销|取消)(?:成功|完成)"
)
STOP = re.compile(
    r"禁止|不要|切勿|请勿|不得|暂缓|不应|不可(?!用)|勿重试|不建议|不允许|取消(?:删除|推送|重启|上传|发布|部署)|(?:未|无需|不要|不再|暂不|不能)(?:执行|推送|重启|发布|上传|部署|删除)"
)
FINISHED = re.compile(r"已(?:经)?(?:完成|解决|交付|发布|上线|关闭)|全部通过|验收成功")
ACTION = re.compile(
    r"推送|提交|回退|回滚|重启|发布|删除|取消|升级|部署|合并|验证|复测|修复|上传|安装|执行|测试"
)
NEXT = re.compile(r"下一步|后续需|还需要|建议|待验证|仍需|尚需|需要再|待确认")
TYPES = {
    "doc": "文档",
    "docs": "文档",
    "test": "测试",
    "tests": "测试",
    "build": "构建",
    "ci": "构建",
    "chore": "维护",
    "style": "格式",
    "refactor": "重构",
    "revert": "回退",
    "perf": "性能",
    "fix": "修复",
    "feat": "功能",
}


def git_info(ev: Data, meta: Data) -> tuple[str, str]:
    tag = re.match(r"^([a-zA-Z]+)(?:\([^)]*\))?!?[:： ]", ev["text"])
    kind = TYPES.get(tag[1].lower(), "其他") if tag else "其他"
    if meta.get("merge") or ev["text"].lower().startswith("merge "):
        kind = "合并"
    origin = (
        "其他或未知作者"
        if ev.get("role") != "self"
        else "早期撰写"
        if ev.get("earlier")
        else "本人当日"
    )
    return kind, origin


def git_groups(rows: list[Data], context: Data) -> list[Data]:
    """Fold a burst for display only. Every distinct commit stays addressable."""
    buckets: dict[tuple[str, ...], list[Data]] = {}
    for e in rows:
        meta = context.get("git_meta", {}).get(e["id"], {})
        kind, origin = git_info(e, meta)
        module = context["modules"].get(e["id"], "")
        key: tuple[str, ...]
        if len(rows) >= 8:
            key = ("批量",)
        elif origin != "本人当日" or kind == "合并":
            key = ("归档",)
        else:
            key = (module, kind)
        buckets.setdefault(key, []).append(e)
    result = []
    for key, events in buckets.items():
        types: Counter[str] = Counter()
        origins: Counter[str] = Counter()
        modules: Counter[str] = Counter()
        details = []
        for e in events:
            meta = context.get("git_meta", {}).get(e["id"], {})
            typ, origin = git_info(e, meta)
            module = context["modules"].get(e["id"], "")
            types[typ] += 1
            origins[origin] += 1
            modules[module or "其他"] += 1
            details.append(
                dict(
                    ref=e["ref"],
                    kind=typ,
                    origin=origin,
                    module=module,
                    duplicate=bool(meta.get("duplicate")),
                )
            )

        def counts(values: Counter) -> str:
            return " · ".join(f"{k} {n}" for k, n in values.most_common())

        batch = len(key) == 1
        heading = "批量提交" if key == ("批量",) else "历史、合并与其他提交"
        if not batch:
            heading = (key[0] + " " if key[0] else "") + key[1] + "变更"
        dup = sum(x["duplicate"] for x in details)
        result.append(
            dict(
                rows=events,
                batch=batch,
                heading=heading,
                details=details,
                description=counts(types),
                breakdown=[counts(origins), counts(modules)]
                + ([f"疑似重复 {dup} 条，版本分别保留"] if dup else []),
            )
        )
    return result


def rollback(text: str) -> bool:
    return bool(
        REVERT.search(text) and not re.search(r"回退失败|回滚失败|取消失败|未回退|未回滚", text)
    )


def pending(step: str, answer: str, evidence: str = "") -> str:
    if not step or STOP.search(step) or STOP.search(answer) or rollback(answer):
        return ""
    for action in ACTION.findall(step):
        if re.search(rf"已[^，。]{{0,35}}{action}|{action}(?:成功|完成)|无需{action}", answer):
            return ""
    if evidence and (
        not NEXT.search(evidence) or not all(a in evidence for a in ACTION.findall(step))
    ):
        return ""
    return step


def rule_card(group: Data) -> Data:
    rows = group["rows"]
    source = group["source"]
    e = rows[0]
    title = e.get("prompt") or source["title"] or "本地记录"
    progress = rows[-1]["text"]
    category = "未分类"
    if git := group.get("git"):
        title = git["heading"]
        if git["batch"]:
            title += f" · {len(rows)} 条"
        progress = git["description"] if git["batch"] else e["text"]
        category = "产品研发"
    elif e["kind"] == "codex":
        answer = e["text"]
        if rollback(answer):
            subject = re.split(r"[。；,，]", title)[0]
            subject = re.sub(r"^(增加|新增|添加|实现|修改|回退|撤销|取消|请)", "", subject)
            title = ("回退" if "取消" not in answer else "取消") + subject[:36]
            progress = "会话回复提到" + ("取消" if "取消" in answer else "回退")
            if "推送" in answer and not UNCERTAIN.search(answer):
                progress += "并推送"
        elif STOP.search(title + answer):
            limit = title if STOP.search(title) else answer
            title = next((x for x in re.split("[。；]", limit) if STOP.search(x)), limit)[:38]
            if "OTA" in limit and "禁止" in limit and "录包" in limit and "打点" in limit:
                title = "OTA 受理后禁止新增录包和打点"
            elif "步进" in limit and "连续" in limit and "禁用" in limit:
                title = "区分步进与连续模式的禁用条件"
            progress = answer if STOP.search(answer) else "提问要求，" + limit
            if "不建议" in limit and "发送水位" in limit:
                title = "评估发送水位调整的风险"
            if "关闭" in limit and re.search("bug", limit, re.I):
                title = "隐藏已关闭的 Bug"
        elif not title or re.fullmatch("Implement the plan.?", title, re.I):
            title = "会话记录"
    if "本轮中断" in progress:
        progress = title
        title = "中断的讨论" if len(title) > 42 else title
    return dict(title=title, summary=progress, category=category, next_step="", confidence="low")


def annotate(card: Data, group: Data, rows: list[Data]) -> None:
    kind = rows[-1]["kind"]
    last = card["answer"]
    text = " ".join((e.get("prompt", "") + " " + e["text"]) for e in rows)
    state = "讨论"
    if git := group.get("git"):
        details = [d for d in git["details"] if d["ref"] in card["refs"]]
        card.update(git_details=details, batch=git["batch"])
        if git["batch"]:
            card["facts"].extend(git["breakdown"])
        state = "仓库提交"
    elif kind == "junit":
        state = "验证记录"
    elif rows[-1]["source"] == "lark":
        state = "工单动态"
    elif kind == "codex":
        if rollback(last):
            state = "会话报告撤销" if "取消" in last else "会话报告回退"
        elif "本轮中断" in last:
            state = "中断"
        elif REPORT.search(last):
            state = "会话报告修改"
        elif STOP.search(text):
            state = "操作限制"
        elif re.search("建议|计划|方案", text):
            state = "方案分析"
    else:
        state = "人工记录"
    if kind == "codex":
        if state == "中断":
            card["progress"] = rows[-1].get("prompt") or "未取得本轮结果"
        elif not last and state != "操作限制":
            state = "请求"
        if card["ai"] and state != "中断":
            if not last:
                card["progress"] = "仅见提问，未取得执行结果"
                if not card["title"].startswith(("分析", "询问", "讨论", "请求", "评估")):
                    card["title"] = "请求" + card["title"]
            elif last:
                reported = re.search(r"已|完成|通过|成功|上线|修复了|验证了", card["progress"])
                if reported and not re.match("会话|答复", card["progress"]):
                    card["progress"] = "会话称，" + card["progress"]
                if reported and state == "讨论":
                    state = "会话陈述"
    if state == "操作限制" and last and not card["progress"].startswith(("提问要求", "会话")):
        card["progress"] = "会话称，" + card["progress"]
    if kind == "codex" and not last and state == "请求" and not card["ai"]:
        card["progress"] = "仅见提问，未取得执行结果"
    card["stage"] = state
    card["next"] = (
        pending(card["next"], last, last)
        if kind == "codex" and card["next"].rstrip("。") in last
        else ""
    )
    if state in {"操作限制", "中断", "请求"} or NEG.search(text) and STOP.search(text):
        card["next"] = ""
    card["signature"] = checksum([group["key"], card["refs"], card["title"], card["progress"]])
