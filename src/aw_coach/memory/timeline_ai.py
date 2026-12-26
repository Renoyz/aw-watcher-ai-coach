"""Optional derived timeline. The journal and its ownership are read-only."""

from __future__ import annotations

import fcntl
import json
import re
import sqlite3
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from . import semantic, timeline_recovery
from . import timeline_facts as facts
from . import timeline_model as model
from .semantic import Data, checksum
from .timeline_projection import project_event

CACHE = "timeline-ai-v7.sqlite"
VERSION = checksum([7, model.MODEL, model.BRIEF, model.LINK])
SCHEMA = """
CREATE TABLE IF NOT EXISTS briefing(
 key TEXT PRIMARY KEY, body TEXT NOT NULL, stamp TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS association(
 a TEXT,b TEXT,reason TEXT NOT NULL,PRIMARY KEY(a,b));
CREATE INDEX IF NOT EXISTS reverse_link ON association(b);
CREATE TABLE IF NOT EXISTS calls(
 project TEXT, stamp TEXT, mode TEXT, prompt INTEGER, completion INTEGER,
 hit INTEGER, miss INTEGER,error TEXT);
CREATE TABLE IF NOT EXISTS rejected(key TEXT PRIMARY KEY,stamp TEXT);
CREATE TABLE IF NOT EXISTS runs(project TEXT PRIMARY KEY, result TEXT);
"""


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def db_open(root: Path, write: bool = False) -> sqlite3.Connection:
    path = root / CACHE
    if write and not path.exists():
        path.touch(mode=0o600, exist_ok=False)
    db = sqlite3.connect(path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True)
    db.row_factory = sqlite3.Row
    if write:
        db.executescript(SCHEMA)
    return db


# Distinct, high-specificity signals create hard boundaries. Ambiguous
# follow-ups stay with the preceding turn and may be split by the model.
SIGNALS = (
    r"DeepSeek|语义优化|LLM|任务连续性",
    r"时间线|工作台|AW Coach|ChatGPT|Codex",
    r"步进|连续模式|点动",
    r"WebSocket|发送队列",
    r"网口|网卡|wired[ _-]?ip|IPv4|IP 地址|显示 IP",
    r"日志采集|日志解析|管道|执行器|journalctl|内核日志",
    r"日志类型|日志筛选|日志查询|下拉框",
    r"诊断页面|诊断结果展示",
    r"位姿|笛卡尔|移动速度",
    r"电机|急停|使能",
    r"升级包|打包分支",
    r"内存|分配器",
    r"参数|默认值",
    r"飞书|工单|Bug 的状态",
)


def split(rows: list[Data], inputs: list[Data]):
    start = 0
    previous = None
    for i, (e, payload) in enumerate(zip(rows, inputs)):
        signal = None
        if e["kind"] == "codex":
            text = " ".join(payload.values())
            signal = next((pattern for pattern in SIGNALS if re.search(pattern, text)), None)
        if (
            i - start >= 12
            or (previous and signal and signal != previous)
            or (
                i
                and (
                    not payload
                    or not inputs[i - 1]
                    or e["kind"] != rows[i - 1]["kind"]
                    or any(
                        facts.rollback(x.get("答", ""))
                        or facts.STOP.search(x.get("问", "") + x.get("答", ""))
                        or "本轮中断" in x.get("答", "")
                        for x in (payload, inputs[i - 1])
                    )
                )
            )
        ):
            yield rows[start:i], inputs[start:i]
            start = i
            previous = None
        previous = signal or previous
    yield rows[start:], inputs[start:]


def windows(view: Data, items: list[Data], context: Data) -> list[Data]:
    events = {e["ref"]: e for e in view["events"]}
    visible = {x["id"]: x for x in items}
    modules = context["modules"]
    groups = []
    for seg in view["segments"]:
        if set(seg["counts"]) <= {"app", "away"}:
            continue
        original = [events[ref] for ref in seg["refs"]]
        parts: list[Data | None] = [None]
        if set(seg["counts"]) == {"git"}:
            parts = list(facts.git_groups(original, context))
        for git in parts:
            entries = git["rows"] if git else original
            projected = [project_event(e, visible, modules) for e in entries]
            chunks = [(entries, projected)] if git else split(entries, projected)
            for rows, payload in chunks:
                local = ""
                if git and (
                    git["batch"]
                    or git["details"][0]["kind"] in {"文档", "测试", "构建", "格式", "维护", "回退"}
                ):
                    local = "git"
                elif not all(payload):
                    local = "insufficient"
                elif any(
                    facts.rollback(x.get("答", ""))
                    or facts.STOP.search(x.get("问", "") + x.get("答", ""))
                    or ("本轮中断" in x.get("答", "") and not x.get("问"))
                    for x in payload
                ):
                    local = "constraint"
                key = checksum([VERSION, context["repo"], rows, payload, local])
                groups.append(
                    dict(
                        key=key,
                        rows=rows,
                        source=seg,
                        inputs=payload,
                        git=git,
                        local=local,
                        references=context.get("references", {}),
                    )
                )
    return groups


def materialize(group: Data, rows: list[Data], brief: Data, stamp: str) -> Data:
    refs = [e["ref"] for e in rows]
    members = list(
        dict.fromkeys(k for e in rows for k in (e["target"], e["task"], e["topic"]) if k)
    )
    tasks = list(dict.fromkeys(e["task"] for e in rows if e["task"]))
    kinds = Counter(e["source"] for e in rows)
    git = [e for e in rows if e["source"] == "git"]
    details = []
    if git:
        mine = sum(e["role"] == "self" for e in git)
        early = sum(e["earlier"] for e in git)
        details.append(
            f"本人署名 {mine} 条 · 其他或未知 {len(git) - mine} 条 · 早于当天撰写 {early} 条"
        )
    states = [e["text"] for e in rows if e["source"] == "lark" and e["text"]]
    if states:
        details.append(" → ".join([states[0]] + [s.split(" → ")[-1] for s in states[1:]]))
    material = " ".join(
        text
        for e, obj in zip(group["rows"], group["inputs"])
        if e["ref"] in refs
        for text in obj.values()
    )
    category = brief["category"]
    if "聊天记录" in material and "查询" in material and "工作台" not in material:
        category = "协作沟通"
    if re.search(r"AW Coach|DeepSeek|研发工作台|工作时间线", material, re.I):
        category = "研发工具"
    card = dict(
        id="ai-" + refs[0],
        refs=refs,
        title=brief["title"],
        progress=brief["summary"],
        category=category,
        next=brief["next_step"],
        confidence=brief["confidence"],
        start=min(e["start_at"] for e in rows),
        updated=max(e["at"] for e in rows),
        counts=dict(kinds),
        seconds=0,
        members=members,
        tasks=tasks,
        topic=rows[0]["topic"],
        ambiguous=any(e["ambiguous"] for e in rows),
        ai=bool(stamp),
        facts=details,
        related=[],
        stamp=stamp,
    )
    card["cited"] = [v for e in rows for v in group["references"].get(e["id"], [])]
    card.update(
        event_ids=[e["id"] for e in rows],
        threads=list({e["thread"] for e in rows if e.get("thread")}),
        answer=rows[-1]["text"] if rows[-1]["text"] != rows[-1].get("prompt") else "",
    )
    facts.annotate(card, group, rows)
    if "codex" in kinds and brief.get("action") == "会话陈述" and card["stage"] == "讨论":
        card["stage"] = "会话陈述"
    if not stamp:
        card.update(id="local-" + refs[0])
    return card


def cards(db: sqlite3.Connection, group: Data) -> list[Data]:
    if group["local"]:
        return []
    cached = db.execute("SELECT * FROM briefing WHERE key=?", (group["key"],)).fetchone()
    if not cached:
        return []
    rows = group["rows"]
    result = []
    try:
        start = 0
        for brief in model.validate(json.loads(cached["body"]), len(rows), group["inputs"]):
            end = brief["end"]
            entry = materialize(group, rows[start:end], brief, cached["stamp"])
            entry["inputs"] = group["inputs"][start:end]
            result.append(entry)
            start = end
    except (ValueError, TypeError):
        return []
    return result


def render(db: sqlite3.Connection, view: Data, items: list[Data], context: Data) -> Data:
    partial: dict[str, list[Data]] = defaultdict(list)
    for group in windows(view, items, context):
        source = group["source"]
        series = cards(db, group)
        if not series:
            fallback = materialize(group, group["rows"], facts.rule_card(group), "")
            rejected = db.execute("SELECT 1 FROM rejected WHERE key=?", (group["key"],)).fetchone()
            fallback["local_reason"] = group["local"] or ("rejected" if rejected else "pending")
            fallback["inputs"] = group["inputs"]
            series = [fallback]
        partial[source["id"]].extend(series)
    output = [card for series in partial.values() for card in series]
    return dict(
        segments=sorted(output, key=lambda x: x["updated"], reverse=True),
        as_of=max((c["stamp"] for c in output), default=""),
        covered=sum(len(c["refs"]) for c in output if c["ai"]),
        total=sum(len(c["refs"]) for c in output),
    )


def source(root: Path, project: str, day: str, db: sqlite3.Connection | None = None) -> Data:
    from .workbench import day_view

    return day_view(root, project, day, with_ai=False, connection=db)


def reader(root: Path) -> sqlite3.Connection:
    if (root / CACHE).is_file():
        return db_open(root)
    db = sqlite3.connect(":memory:")
    db.executescript(SCHEMA)
    return db


def prior(
    root: Path,
    project: str,
    day: str,
    journal_db: sqlite3.Connection | None,
    db: sqlite3.Connection,
) -> dict[str, Data]:
    data = source(root, project, day, journal_db)
    view = data["timeline"]
    return {c["signature"]: c for c in render(db, view, data["items"], view)["segments"]}


def permitted(a: Data, b: Data, feedback: dict) -> bool:
    if a["ambiguous"] or b["ambiguous"]:
        return False
    if a["category"] != b["category"] and not (
        set(a.get("tasks", ())) & set(b.get("tasks", ()))
        or (a["topic"] and a["topic"] == b["topic"])
        or set(a.get("cited", ())) & set(b["members"])
        or set(b.get("cited", ())) & set(a["members"])
    ):
        return False
    if a["topic"] and b["topic"] and a["topic"] != b["topic"]:
        return False
    return not any(
        feedback.get(tuple(sorted((x, y)))) in {"unrelated", "indirect", "insufficient", "reject"}
        for x in a["members"]
        for y in b["members"]
    )


def attach(
    root: Path,
    project: str,
    day: str,
    view: Data,
    items: list[Data],
    context: Data,
    journal_db: sqlite3.Connection | None = None,
    observed: set[str] | None = None,
) -> None:
    view["ai"] = dict(segments=[], as_of="", covered=0, total=0, status="empty")
    try:
        with closing(reader(root)) as db:
            result = render(db, view, items, context)
            result["local"] = sum(
                len(c["refs"])
                for c in result["segments"]
                if not c["ai"] and c["local_reason"] != "pending"
            )
            result["status"] = (
                "ready" if result["total"] == result["covered"] + result["local"] else "partial"
            )
            edges = {
                (a, b): reason
                for a, b, reason in db.execute(
                    "SELECT a,b,reason FROM association WHERE reason!=''"
                )
            }
            available = list(result["segments"])
            for i in range(1, 7):
                prev = (date.fromisoformat(day) - timedelta(days=i)).isoformat()
                if observed is not None and prev not in observed:
                    continue
                available.extend(
                    dict(v, related=[]) for v in prior(root, project, prev, journal_db, db).values()
                )
            try:
                context["aliases"] = semantic.terms(root, project)
            except (ValueError, OSError):
                context["aliases"] = {}
            result.update(
                timeline_recovery.build(available, edges, context, day, permitted, grounded)
            )
            for card in result["segments"]:
                card["related"].sort(key=lambda x: x["updated"], reverse=True)
                for k in (
                    "signature",
                    "inputs",
                    "cited",
                    "threads",
                    "answer",
                    "event_ids",
                    "objective",
                ):
                    card.pop(k, None)
            view["ai"] = result
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
        view["ai"]["status"] = "unavailable"


def terms(card: Data) -> set[str]:
    words = " ".join([card["title"]] + [s for row in card["inputs"] for s in row.values()])
    return (
        set(re.findall(r"[a-z][a-z0-9_-]+", words.lower()))
        | set(re.findall(r"(?=([一-龥]{2}))", words))
    ) - {
        "提交",
        "修复",
        "优化",
        "已在",
        "当前",
        "测试",
        "问题",
        "确认",
        "处理",
        "工作",
        "讨论",
        "补充",
        "记录",
        "修改",
        "支持",
        "新增",
        "test",
        "fix",
        "feat",
        "cover",
        "实现",
        "分析",
        "配置",
        "功能",
        "仓库",
        "验证",
        "排查",
        "陈述",
        "会话",
        "回复",
        "提问",
        "建议",
        "本地",
        "下一",
        "一步",
        "方案",
        "使用",
        "直接",
        "需要",
        "代码",
        "限制",
        "失败",
        "否定",
        "中断",
        "禁止",
        "可以",
        "已经",
        "请求",
        "结果",
        "是否",
        "执行",
        "计划",
        "进行",
        "原因",
        "待办",
        "状态",
        "调整",
        "复现",
        "操作",
        "这个",
        "工作台",
        "阶段",
        "多个",
        "文件",
    }


def grounded(reason: str, a: Data, b: Data) -> bool:
    # Require a specific shared concept in both records and the explanation.
    left = {v["模块"] for v in a["inputs"] if v.get("模块")}
    right = {v["模块"] for v in b["inputs"] if v.get("模块")}
    if left and right and not left & right:
        return False
    return bool(terms(a) & terms(b) & terms({"title": reason, "inputs": []}))


def candidates(entries: list[Data], feedback: dict) -> dict[tuple[str, str], list[Any]]:
    keys = [terms(entry) for entry in entries]
    result = {}
    for i, a in enumerate(entries):
        if a["ambiguous"] or a["confidence"] == "low":
            continue
        scored = []
        for j, b in enumerate(entries[:i]):
            if "git" in a["counts"] and "git" in b["counts"]:
                continue
            if a["category"] != b["category"] or b["ambiguous"] or b["confidence"] == "low":
                continue
            if a["topic"] and b["topic"] and a["topic"] != b["topic"]:
                continue
            if not permitted(a, b, feedback):
                continue
            common = len(keys[i] & keys[j])
            direct = bool(set(a["members"]) & set(b["members"]))
            if (
                direct
                or common >= 4
                or (common >= 2 and any(len(w) > 4 for w in keys[i] & keys[j]))
            ):
                scored.append(
                    (
                        int(direct) + common / max(1, len(keys[i] | keys[j])),
                        j,
                        set(a["counts"]) != set(b["counts"]),
                    )
                )
        ranked = sorted(scored, reverse=True)
        choices = ranked[:2]
        if choices and not any(row[2] for row in choices):
            choices += [row for row in ranked if row[2]][:1]
        for _, j, _ in choices:
            b = entries[j]
            pair = tuple(sorted([a["signature"], b["signature"]]))
            result[(pair[0], pair[1])] = [
                x["inputs"][:2] + (x["inputs"][-1:] if len(x["inputs"]) > 2 else []) for x in (a, b)
            ]
    return result


def quality(groups: list[Data]) -> Data:
    counts = Counter(g["local"] or "eligible" for g in groups for e in g["rows"])
    return dict(
        total=sum(counts.values()),
        by_reason=dict(counts),
        empty=sum(not v for g in groups for v in g["inputs"]),
        folded=sum(bool(g["git"] and g["git"]["batch"]) for g in groups),
    )


def summary(db: sqlite3.Connection, project: str) -> Data:
    usage = db.execute(
        """SELECT count(*) requests,coalesce(sum(prompt),0) prompt_tokens,
        coalesce(sum(completion),0) completion_tokens,coalesce(sum(hit),0) cache_hit_tokens,
        coalesce(sum(miss),0) cache_miss_tokens,coalesce(sum(error!=''),0) errors
        FROM calls WHERE project=?""",
        (project,),
    ).fetchone()
    last = db.execute("SELECT result FROM runs WHERE project=?", (project,)).fetchone()
    return dict(
        project=project,
        model=model.MODEL,
        usage=dict(usage),
        last=json.loads(last[0]) if last else {},
    )


def process(
    root: Path, project: str, groups: list[Data], feedback: dict, days: int, db: sqlite3.Connection
) -> Data:
    stats: Data = dict(
        started=now(),
        quality=quality(groups),
        window_days=days,
        generated=0,
        cached=0,
        failed=0,
        rejected=0,
        local=0,
        comparisons=0,
        links=0,
        requests=0,
        last_error="",
    )

    def record(mode: str, usage: Data, error: str) -> None:
        stats["requests"] += 1
        if error:
            stats["last_error"] = error
        with db:
            db.execute(
                "INSERT INTO calls VALUES(?,?,?,?,?,?,?,?)",
                (
                    project,
                    now(),
                    mode,
                    *(
                        usage.get(k) or 0
                        for k in (
                            "prompt_tokens",
                            "completion_tokens",
                            "prompt_cache_hit_tokens",
                            "prompt_cache_miss_tokens",
                        )
                    ),
                    error,
                ),
            )

    pending = []
    for g in groups:
        if g["local"]:
            stats["local"] += 1
        elif cards(db, g):
            stats["cached"] += 1
        elif db.execute("SELECT 1 FROM rejected WHERE key=?", (g["key"],)).fetchone():
            stats["rejected"] += 1
        else:
            pending.append(g)
    engine = None
    try:
        for offset in range(0, len(pending), 6):
            batch = pending[offset : offset + 6]
            engine = engine or model.Engine(record)
            packets = [[dict(n=i + 1, **row) for i, row in enumerate(g["inputs"])] for g in batch]
            outputs = engine.request("groups", packets)
            for i, g in enumerate(batch):
                try:
                    doc = model.validate(outputs[i], len(g["rows"]), g["inputs"])
                except (IndexError, ValueError, TypeError):
                    if not outputs and stats["last_error"] != "invalid_response":
                        stats["failed"] += 1
                        continue
                    retry = engine.request("groups", [packets[i]], repair=True)
                    if not retry and stats["last_error"] != "invalid_response":
                        stats["failed"] += 1
                        continue
                    try:
                        doc = model.validate(retry[0], len(g["rows"]), g["inputs"])
                    except (IndexError, ValueError, TypeError):
                        # Do not repeatedly charge for the same ungrounded generation.
                        with db:
                            db.execute(
                                "INSERT OR REPLACE INTO rejected VALUES(?,?)", (g["key"], now())
                            )
                        stats["rejected"] += 1
                        continue
                with db:
                    db.execute(
                        "INSERT OR REPLACE INTO briefing VALUES(?,?,?)",
                        (g["key"], json.dumps(doc, ensure_ascii=False), now()),
                    )
                stats["generated"] += len(doc)
        entries = [c for g in groups for c in cards(db, g)]
        pairs = candidates(entries, feedback)
        known = {(a, b): reason for a, b, reason in db.execute("SELECT * FROM association")}
        work = [pair for pair in pairs if pair not in known]
        for offset in range(0, len(work), 4):
            chunk = work[offset : offset + 4]
            engine = engine or model.Engine(record)
            answers = engine.request(
                "matches",
                [
                    dict(pair=i + 1, left=pairs[p][0], right=pairs[p][1])
                    for i, p in enumerate(chunk)
                ],
            )
            if (
                not answers
                and len(chunk) > 1
                and stats["last_error"] == "invalid_response"
                and not getattr(engine, "blocked", False)
            ):
                # Some batches return too few decisions. Never shift their indices.
                for p in chunk:
                    single = engine.request(
                        "matches", [dict(pair=1, left=pairs[p][0], right=pairs[p][1])]
                    )
                    if not single:
                        if stats["last_error"] == "invalid_response":
                            answers.append(None)
                            continue
                        break
                    answers.extend(single)
            if len(chunk) == 1 and not answers and stats["last_error"] == "invalid_response":
                answers = [None]
            stats["failed"] += len(chunk) - len(answers)
            with db:
                for pair, reason in zip(chunk, answers):
                    try:
                        if (
                            not isinstance(reason, str)
                            or len(reason) > 40
                            or (
                                "|" in reason
                                and reason.partition("|")[0]
                                not in {"同一方向", "同一任务", "相关背景", "无"}
                            )
                        ):
                            raise ValueError()
                        known[pair] = (
                            ""
                            if reason.strip().partition("|")[0]
                            in ("无", "否", "不关联", "不同", "-")
                            else model.safe(reason.strip())
                        )
                    except ValueError:
                        # A malformed verdict cannot link tasks or justify billing it again.
                        known[pair] = ""
                        stats["invalid_verdicts"] = stats.get("invalid_verdicts", 0) + 1
                    stats["comparisons"] += 1
                    db.execute(
                        "INSERT OR REPLACE INTO association VALUES(?,?,?)", (*pair, known[pair])
                    )
        lookup = {entry["signature"]: entry for entry in entries}
        stats["links"] = sum(
            bool(reason)
            and permitted(lookup[a], lookup[b], feedback)
            and grounded(reason, lookup[a], lookup[b])
            for (a, b), reason in known.items()
            if a in lookup and b in lookup
        )
        stats["cards"] = len(entries)
        stats["quality"]["covered"] = sum(len(e["refs"]) for e in entries)
        stats["quality"]["retained_local"] = stats["quality"]["total"] - stats["quality"]["covered"]
    finally:
        if engine:
            engine.client.close()
    stats["finished"] = now()
    with db:
        db.execute("INSERT OR REPLACE INTO runs VALUES(?,?)", (project, json.dumps(stats)))
    return summary(db, project)


def run(
    root: Path, project: str, days: int = 1, dry_run: bool = False, status: bool = False
) -> Data:
    if not 1 <= days <= 7:
        raise ValueError("Timeline window must be 1 to 7 days")
    if status:
        if not (root / CACHE).exists():
            return {"project": project, "status": "empty"}
        with closing(db_open(root)) as db:
            return summary(db, project)
    if dry_run:
        groups, feedback = prepare(root, project, days)
        return dict(
            project=project,
            preview_inputs=[g["inputs"] for g in groups if not g["local"]],
            quality=quality(groups),
        )
    with (root / "timeline-ai.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"busy": True}
        groups, feedback = prepare(root, project, days)
        with closing(db_open(root, True)) as db:
            return process(root, project, groups, feedback, days, db)


def prepare(root: Path, project: str, days: int) -> tuple[list[Data], dict]:
    groups = []
    today = date.today()
    for i in reversed(range(days)):
        data = source(root, project, (today - timedelta(days=i)).isoformat())
        view = data["timeline"]
        groups.extend(windows(view, data["items"], view))
    return groups, view["feedback"]
