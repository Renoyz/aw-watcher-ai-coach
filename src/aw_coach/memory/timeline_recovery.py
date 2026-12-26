"""Seven-day read model. Relationships here never bind a task or a version."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Callable

from .semantic import Data, checksum
from .timeline_facts import FINISHED, STOP, pending

DOMAINS = (
    (
        "AW Coach",
        r"AW Coach|工作台|时间线|研发记忆|任务连续性|工作恢复|"
        r"第[五六七]阶段|语义准确性|DeepSeek|结构化采集|ChatGPT 客户端",
    ),
    ("运动控制", r"点动|Jog|步进|位姿|笛卡尔|关节|运动控制|运动停止"),
    ("网络配置", r"网口|有线网|wired[ _-]?ip|IPv4|NetworkManager|网卡"),
    ("状态推送", r"WebSocket|发送队列|发送完成回调|状态替换|实时反馈"),
    ("诊断与日志", r"日志|诊断|diagnostics"),
    ("升级与打包", r"升级|OTA|打包|升级槽"),
    ("录制与打点", r"打点|录包|记录包|recorder"),
    ("参数管理", r"参数|默认值"),
    ("存储管理", r"磁盘|存储|挂载|U盘|NVMe"),
    ("设备启动", r"使能|急停|电机|首启|启动失败"),
    ("资源占用", r"内存|CPU|分配器"),
    ("版本管理", r"rebase|变基|分支|合并提交"),
)
OBJECTIVES = (
    ("工作恢复", r"工作恢复|任务连续性|语义准确性"),
    ("语义整理", r"语义优化|语义整理|DeepSeek|第六阶段|LLM"),
    ("飞书接入", r"飞书|Bug.*状态|结构化采集"),
    ("会话跳转", r"ChatGPT|会话跳转"),
    ("时间线调研", r"开源|调研"),
    ("时间线开发", r"时间线|第五阶段"),
)


def classify(card: Data, aliases: Data) -> tuple[str, str]:
    title = card["title"]
    text = " ".join([title, *[v for row in card["inputs"] for v in row.values()], card["progress"]])
    if card.get("batch"):
        return "仓库动态", ""
    for key, values in aliases.items():
        if any(v.casefold() in text.casefold() for v in values):
            text += " " + key
    for label, pattern in DOMAINS:
        if re.search(pattern, text, re.I):
            if label == "AW Coach" and "codex" in card["counts"] and card["category"] != "协作沟通":
                return label, next((k for k, v in OBJECTIVES if re.search(v, text, re.I)), "")
            if label != "AW Coach":
                return label, ""
    return card["category"], ""


def relation(a: Data, b: Data, reason: str, grounded: Callable) -> tuple[str, str] | None:
    cited = set(a["cited"]) & set(b["members"]) or set(b["cited"]) & set(a["members"])
    if a.get("batch") or b.get("batch"):
        return ("相关背景", f"引用其中 {len(cited)} 条提交，仅作背景") if cited else None
    if set(a["tasks"]) & set(b["tasks"]):
        return "同一任务", "本地任务一致"
    if "lark" in a["counts"] and "lark" in b["counts"] and set(a["members"]) & set(b["members"]):
        return "同一任务", "同一工单"
    if a["topic"] and a["topic"] == b["topic"]:
        return "同一任务", "同一研发专题"
    if cited:
        return "相关背景", "会话引用该提交，未据此认定交付"
    kind, sep, why = reason.partition("|")
    if not sep:
        kind, why = "同一任务", reason
    if kind == "同一任务" and "中断" in (a["stage"], b["stage"]):
        # An interrupted request can be a continuation, never evidence of delivery.
        if "codex" not in a["counts"] or "codex" not in b["counts"]:
            kind = "相关背景"
    if kind not in {"同一任务", "同一方向", "相关背景"} or not why or not grounded(why, a, b):
        return None
    if (
        kind == "同一任务"
        and a["objective"]
        and b["objective"]
        and a["objective"] != b["objective"]
    ):
        kind = "同一方向"
    return kind, why


def period(c: Data) -> Data:
    return dict(
        id=c["id"],
        ref=c["refs"][0],
        start=c["start"],
        updated=c["updated"],
        title=c["title"],
        stage=c["stage"],
        counts=c["counts"],
    )


def clusters(
    entries: list[Data], edges: dict, feedback: dict, permitted: Callable, grounded: Callable
) -> list[list[Data]]:
    # Every member must relate directly to the anchor. A-B and B-C do not imply A-C.
    groups: list[list[Data]] = []
    direct: dict[str, set[str]] = defaultdict(set)
    for i, c in enumerate(entries):
        sig = c["signature"]
        for other in entries[:i]:
            pair = tuple(sorted((sig, other["signature"])))
            if pair not in edges and not (
                c["topic"]
                and c["topic"] == other["topic"]
                or set(c["members"]) & set(other["members"])
                or set(c["cited"]) & set(other["members"])
                or set(other["cited"]) & set(c["members"])
            ):
                continue
            if not permitted(c, other, feedback):
                continue
            link = relation(c, other, edges.get(pair, ""), grounded)
            if not link:
                continue
            kind, why = link
            for src, target in ((c, other), (other, c)):
                src["related"].append(dict(**period(target), relation=kind, reason=why))
            if kind == "同一任务":
                direct[sig].add(other["signature"])
        for group in groups:
            if group[0]["signature"] in direct[sig] and all(
                permitted(c, x, feedback) for x in group
            ):
                group.append(c)
                break
        else:
            groups.append([c])
    return groups


def describe(group: list[Data], context: Data, threads: dict[str, str]) -> Data:
    latest = group[-1]
    work = [c for c in group if "codex" in c["counts"]]
    focus = work[-1] if work else latest
    ids = list(dict.fromkeys(t for c in reversed(group) for t in reversed(c["tasks"])))
    tasks = [context["tasks_by_id"][t] for t in ids if t in context["tasks_by_id"]]
    events = sorted((e for task in tasks for e in task["events"]), key=lambda e: e["at"])
    actions = [e for e in events if e["kind"] in ("next", "done", "codex", "git")]
    last = actions[-1] if actions else {}
    manual = last.get("kind") == "next"
    answer = focus["answer"]
    interrupted = focus["stage"] == "中断"
    resumed = interrupted and any(threads.get(th, "") > focus["updated"] for th in focus["threads"])
    step = ""
    if manual:
        step = last["text"]
    elif work and focus is latest and last.get("id") in focus["event_ids"]:
        note = context["notes"].get(last["id"], "")
        step = (pending(note, answer, answer) if note and note in answer else "") or focus["next"]
    if (
        step
        and not manual
        and any(threads.get(th, "") > focus["updated"] for th in focus["threads"])
    ):
        step = ""
    if interrupted and not manual:
        step = ""
    evidence = next(
        (t for state in ("blocked", "needs_validation") for t in tasks if t["state"] == state), None
    )
    status = "history"
    reason = ""
    if last.get("kind") == "done" or (tasks and all(t["state"] == "done" for t in tasks)):
        reason = "已标记完成"
    elif not manual and ("回退" in focus["stage"] or "撤销" in focus["stage"]):
        reason = "会话报告已撤销变更"
    elif evidence:
        status = evidence["state"]
        reason = evidence["gap"]
    elif manual and step:
        status, reason = "manual", "人工指定下一步"
    elif not work or resumed or all(c["ambiguous"] for c in work):
        reason = "已有后续会话" if resumed else "仅供回顾"
    elif interrupted and focus is latest:
        status, reason = "interrupted", "会话中断，未找到后续答复"
    elif step:
        status, reason = "next", "记录中有明确下一步"
    elif FINISHED.search(answer) or re.search(r"已(?:经)?(?:推送|提交|实现|修复)|推送成功", answer):
        reason = "会话已报告结果"
    elif (
        focus is latest
        and focus["stage"] in {"方案分析", "讨论"}
        and focus["ai"]
        and focus["confidence"] != "low"
        and not STOP.search(answer)
        and not any(threads.get(th, "") > focus["updated"] for th in focus["threads"])
    ):
        status, reason = "recent", "近期讨论，可回顾"
    else:
        reason = "仅供回顾"
    if status == "history":
        step = ""
    for c in group:
        if c is not latest or not step:
            c["next"] = ""
    uid = "work-" + checksum([context["repo"], group[0]["refs"][0]])[:20]
    for card in group:
        card["work_id"] = uid
    return dict(
        id=uid,
        direction=focus["direction"],
        category=focus["category"],
        title=focus["title"],
        progress=latest["progress"] or focus["progress"],
        stage=latest["stage"],
        updated=latest["updated"],
        start=group[0]["start"],
        status=status,
        reason=reason,
        next=step,
        tasks=ids,
        periods=[period(c) for c in reversed(group)],
        events=[
            e for e in events if e.get("thread") and any(e["id"] in c["event_ids"] for c in work)
        ],
        decisions=[e["text"] for e in events if e["kind"] == "decision"][-3:],
        versions=list(dict.fromkeys(t["version"] for t in tasks if t.get("version"))),
        gaps=list(dict.fromkeys(t["gap"] for t in tasks if t.get("gap"))),
        checks=[
            dict(scope=k, result=v, task=t["id"]) for t in tasks for k, v in t["checks"].items()
        ],
    )


def build(
    entries: list[Data],
    edges: dict,
    context: Data,
    day: str,
    permitted: Callable,
    grounded: Callable,
) -> Data:
    ordered = sorted(entries, key=lambda c: (c["updated"], c["id"]))
    threads: dict[str, str] = {}
    for c in ordered:
        c["direction"], c["objective"] = classify(c, context.get("aliases", {}))
        if c["direction"] == "AW Coach":
            c["category"] = "研发工具"
        if c["stage"] != "中断":
            for th in c["threads"]:
                threads[th] = c["updated"]
    groups = clusters(ordered, edges, context["feedback"], permitted, grounded)
    work = sorted(
        (describe(g, context, threads) for g in groups), key=lambda x: x["updated"], reverse=True
    )
    today = [w for w in work if w["updated"][:10] == day]
    counts = Counter(w["direction"] for w in today)
    highlights: dict[str, str] = {}
    for item in today:
        if item["stage"] not in {"中断", "请求"} and item["direction"] != "未分类":
            highlights.setdefault(item["direction"], item["title"])
    top: list[str] = []
    seen: set[str] = set()
    for state in ("interrupted", "manual", "next", "recent"):
        for w in work:
            if len(top) < 3 and w["status"] == state and w["direction"] not in seen:
                top.append(w["id"])
                seen.add(w["direction"])
    return dict(
        groups=work,
        recovery=dict(
            resume=top,
            blocked=[w["id"] for w in work if w["status"] == "blocked"],
            needs_validation=[w["id"] for w in work if w["status"] == "needs_validation"],
            daily=dict(
                tasks=len(today),
                highlights=[highlights[k] for k, _ in counts.most_common() if k in highlights][:3],
                directions=dict(counts.most_common()),
                periods=sum(c["updated"][:10] == day for c in entries),
            ),
        ),
    )
