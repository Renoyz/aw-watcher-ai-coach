"""Read-time projections of external evidence. Never change local task ownership."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import cast

from . import journal, lark, project_pages, sources, store
from .git import _git, digest
from .lark import Data


def rebuild(
    root: Path,
    project: str,
    start: date,
    end: date,
    with_wiki: bool = False,
    git_only: bool = False,
) -> Data:
    """Recover only references for previously indexed evidence, including old Git bodies."""
    cfg = lark.config(root, project)
    if not cfg:
        raise ValueError("Lark not configured")
    path = root / "memory.sqlite"
    first = journal.bound(start)
    stop = journal.bound(end + timedelta(days=1))
    with store.connect(path) as db:
        info = journal.project(db, root, project)
        repo = info["id"]
        events = journal.event_rows(db, repo, stop)
        commits = {
            g["version"]: g for g in journal.git_rows(db, repo, stop).values() if g["ts"] >= first
        }
    rows = set()
    wiki: dict[str, str] = {}

    def refs(text: str) -> set[str]:
        if with_wiki:
            for kind, token in lark.DOC.findall(text):
                if kind == "wiki":
                    wiki["doc-" + lark.code(cfg, kind + "/" + token)] = token
        return lark.references(cfg, text)

    def record(ev: Data, keys: set[str]) -> None:
        for k in keys:
            rows.add((repo, ev["id"], k, ev["ts"]))

    code = Path(info["worktree"])
    folder = Path.home() / ".codex/sessions"
    stats: Counter[str] = Counter()
    for f in [] if git_only else folder.glob("????/??/??/*.jsonl"):
        if (
            f.is_symlink()
            or not f.resolve().is_relative_to(folder.resolve())
            or f.stat().st_mtime < first
        ):
            continue
        for r in sources.turns(f, code, stats, refs):
            eid = "codex:" + digest(f"{repo}:{r['session']}:{r['turn']}")[:24]
            if eid in events and events[eid]["ts"] >= first:
                record(events[eid], r["external"])
    shas = list(commits)
    for i in range(0, len(shas), 100):
        parts = _git(
            code,
            "log",
            "--no-walk=unsorted",
            "--no-show-signature",
            "-z",
            "--format=%H%x00%B",
            *shas[i : i + 100],
        ).split("\0")
        for sha, body in zip(parts[::2], parts[1::2]):
            record(commits[sha], refs(body))
    metadata: dict[str, str] = {}
    errors: dict[str, str] = {}
    if with_wiki:
        try:
            lark.identity(cfg)
        except lark.Failure as exc:
            raise ValueError(f"Wiki authentication: {exc}") from None
        for ref in sorted({row[2] for row in rows} & wiki.keys()):
            try:
                node = lark.call("wiki", "+node-get", "--as", "user", "--node-token", wiki[ref])
                if not node.get("title"):
                    raise lark.Failure("missing_title")
                metadata[ref] = lark.clean(node["title"])
            except lark.Failure as exc:
                errors[ref] = str(exc)
    with store.connect(path, write=True) as db:
        db.executescript(lark.SCHEMA)
        inserted = db.executemany(
            "INSERT OR IGNORE INTO external_refs VALUES(?,?,?,?)", sorted(rows)
        ).rowcount
        db.executemany(
            "INSERT OR REPLACE INTO wiki_metadata VALUES(?,?,?,?)",
            [(repo, k, v, int(time.time())) for k, v in metadata.items()],
        )
        for k, error in errors.items():
            if error == "denied":
                db.execute("DELETE FROM wiki_metadata WHERE repo=? AND ref=?", (repo, k))
    return dict(
        references=len(rows),
        inserted=inserted,
        wiki=len(metadata),
        errors=dict(Counter(errors.values())),
    )


def _time(ts: int) -> str:
    return datetime.fromtimestamp(ts).isoformat()


def phrases(text: str) -> set[str]:
    return set(re.findall(r"(?=([\u4e00-\u9fff]{4}))", text)) | set(
        re.findall(r"[a-z][a-z0-9_]{4,}", text.casefold())
    )


def snapshot(db: sqlite3.Connection, root: Path, project: str, until: float) -> Data:
    cache = journal.query_cache(db)
    key = ("workitems", root, project, until)
    if key not in cache:
        cache[key] = _snapshot(db, root, project, until)
    return cast(Data, cache[key])


def _snapshot(db: sqlite3.Connection, root: Path, project: str, until: float) -> Data:
    cfg = lark.config(root, project)
    repo = journal.project(db, root, project)["id"]
    items: dict[str, Data] = {}
    result: Data = dict(items=items, sources=[], suggestions=[], doc_links=[], message_clues=[])
    if not cfg or not lark.available(db):
        return result
    cursors = lark.cursors(db, repo)
    srcs = {}
    for i, src in enumerate(lark.sources(cfg)):
        row = cursors.get(src, {})
        label = f"group-{i}" if i else "bot"
        result["sources"].append(
            dict(
                source=label,
                error=row.get("error"),
                synced_through=_time(row["until"]) if row.get("until") else None,
                hidden=bool(row.get("hidden")),
            )
        )
        if not row.get("hidden"):
            srcs[src] = label
    # Edits replace the earlier projection only once they have taken effect.
    messages = {}
    for r in db.execute(
        """SELECT * FROM external_events WHERE repo=? AND revision<?
                       ORDER BY revision,recorded,rowid""",
        (repo, until),
    ):
        if r["source"] in srcs:
            messages[r["msg"]] = dict(
                **json.loads(r["body"]),
                src=srcs[r["source"]],
                msg=r["msg"],
                ts=r["happened"],
                revision=r["revision"],
                recorded=r["recorded"],
            )
    evs = journal.groups(db, repo, until)
    owners = {e["id"]: t for t, es in evs.items() for e in es}
    refs: dict[str, set[str]] = defaultdict(set)
    for e, k in db.execute(
        "SELECT evidence,ref FROM external_refs WHERE repo=? AND happened<?", (repo, until)
    ):
        refs[k].add(e)
    hints: dict[tuple[str, str], set[str]] = defaultdict(set)
    docs: dict[str, set[str]] = defaultdict(set)
    local = [
        (t, e.get("start", e["ts"]), e["ts"], set(lark.tags(e["title"] + " " + e["summary"])))
        for t, es in evs.items()
        for e in es
        if e["kind"] == "codex"
    ]

    # Shared phrases are review hints only. Ignore common fragments and distant matches.
    by_phrase: dict[str, set[tuple[str, int]]] = defaultdict(set)
    for task, events in evs.items():
        for event in events:
            if event["kind"] == "codex":
                for phrase in phrases(event["title"] + " " + event["summary"]):
                    by_phrase[phrase].add((task, event["ts"]))

    def nearby(terms: set[str], ts: int) -> dict[str, list[str]]:
        return {
            t: sorted(terms & words)
            for t, begin, end, words in local
            if begin - 1859 <= ts <= end + 1800 and len(terms & words) >= 2
        }

    for m in sorted(messages.values(), key=lambda m: (m["ts"], m["revision"], m["msg"])):
        if m["deleted"]:
            continue
        for doc in m["docs"]:
            docs[doc].add(m["msg"])
        objects = m["objects"]
        # Only a single unambiguous ancestor may supply conversational context.
        p = m
        seen = set()
        while not objects and p.get("parent") in messages and p["parent"] not in seen:
            seen.add(p["parent"])
            p = messages[p["parent"]]
            if p["src"] != m["src"] or p["deleted"] or len(p["objects"]) > 1:
                break
            if p["objects"]:
                objects = {
                    k: dict(type=v["type"], number=v["number"], kind="reply", title="")
                    for k, v in p["objects"].items()
                }
        if not objects and m["personal"]:
            matches = nearby(set(m["terms"]), m["ts"])
            if matches:
                result["message_clues"].append(
                    dict(evidence=m["msg"], at=_time(m["ts"]), source=m["src"], tasks=matches)
                )
        for item, v in objects.items():
            obj = items.setdefault(
                item,
                dict(
                    id=item,
                    type=v["type"],
                    number=v["number"],
                    title="",
                    priority=None,
                    created=None,
                    owner_count=None,
                    created_mine=False,
                    confirmed=False,
                    last_notice_mine=None,
                    submitted=None,
                    participated=False,
                    status=None,
                    events=[],
                    tasks=[],
                    versions=[],
                    verification=[],
                    origin="通知记录",
                    fix_version=None,
                    retest=None,
                    closed=None,
                ),
            )
            if v["title"] and (not obj["title"] or v["kind"] == "create"):
                obj["title"] = v["title"]
            if v["kind"] == "create":
                obj.update(
                    created=_time(m["ts"]),
                    priority=v.get("priority"),
                    created_mine=v.get("mine", False),
                    owner_count=len(v["owners"]) if "owners" in v else None,
                )
            if "mine" in v:
                obj["last_notice_mine"] = v["mine"]
                obj["last_notice_owner_count"] = len(v["owners"])
            if v["kind"] in ("transition", "create", "notice", "change") and v.get("status"):
                obj["status"] = v["status"]
                obj["closed"] = lark.is_closed(v["status"])
                if v["status"] in ("重新打开", "已重新打开", "重新激活", "已重开"):
                    obj["reopened"] = _time(m["ts"])
                    obj.update(retest=None, submitted=None, fix_version=None)
            for attr in ("fix_version", "retest", "submitted"):
                if attr in v:
                    obj[attr] = v[attr]
            obj["participated"] |= m["personal"]
            obj["updated"] = _time(m["ts"])
            obj["events"].append(
                dict(
                    **v,
                    source=m["src"],
                    at=obj["updated"],
                    recorded=_time(m["recorded"]),
                    revision=_time(m["revision"]),
                    evidence=m["msg"],
                    parent=m["parent"],
                )
            )
            obj["versions"] = sorted(
                set(obj["versions"])
                | {k for k in objects if k.startswith("version-") and k != item}
            )
            for doc in m["docs"]:
                for eid in refs[doc]:
                    if eid in owners:
                        hints[item, owners[eid]].add("共同文档")
            if v["type"] == "version":
                continue
            if v["title"]:
                for phrase in phrases(v["title"]):
                    hits = by_phrase.get(phrase, set())
                    if len(hits) <= 5:
                        for task, ts in hits:
                            if abs(m["ts"] - ts) <= 7 * 86400:
                                hints[item, task].add("相同片段 · " + phrase)
            terms = set(m["terms"]) | set(lark.tags(obj["title"]))
            for task, common in nearby(terms, m["ts"]).items():
                hints[item, task].add("时间相邻 · " + "、".join(common))
    project_pages.overlay(root, cfg, repo, items, until)
    titles = (
        dict(
            db.execute(
                "SELECT ref,title FROM wiki_metadata WHERE repo=? AND observed<?", (repo, until)
            )
        )
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='wiki_metadata'").fetchone() and srcs
        else {}
    )
    for doc, eids in refs.items():
        if doc.startswith("doc-") and (docs[doc] or len(eids) > 1):
            result["doc_links"].append(
                dict(
                    document=doc,
                    title=titles.get(doc),
                    evidence=sorted(eids),
                    tasks=sorted({owners[e] for e in eids if e in owners}),
                    messages=sorted(docs[doc]),
                )
            )
    choices = {}
    for row in db.execute(
        "SELECT * FROM association_feedback WHERE repo=? AND recorded<? ORDER BY id", (repo, until)
    ):
        choices[row["item"], row["task"]] = row["action"]
    for item, obj in items.items():
        obj["confirmed"] = choices.get((item, "")) == "confirm"
        obj["role"] = (
            "confirmed"
            if obj["confirmed"]
            else "created_mine"
            if obj["created_mine"]
            else "participated"
            if obj["participated"]
            else "unconfirmed"
        )
        obj["refs"] = sorted(refs[item])
        auto = {owners[e] for e in refs[item] if e in owners}
        for task in sorted(evs):
            choice = choices.get((item, task))
            if choice == "reject":
                continue
            if choice == "link" or task in auto:
                obj["tasks"].append(task)
                details = journal.describe(evs[task], task)
                if details["verification"]:
                    obj["verification"].append(dict(task=task, checks=details["verification"]))
            elif (item, task) in hints:
                result["suggestions"].append(
                    dict(
                        item=item,
                        task=task,
                        title=journal.describe(evs[task], task)["title"],
                        reasons=sorted(hints[item, task])[:4],
                    )
                )
    return result


def compact(item: Data) -> Data:
    return {k: v for k, v in item.items() if k != "events"}


def listing(
    root: Path,
    project: str,
    kind: str | None,
    first: date | None,
    last: date | None,
    as_of: str | None,
    created: bool = False,
    review: bool = False,
) -> Data:
    until = journal.cutoff(as_of)
    if last:
        until = min(until, journal.bound(last + timedelta(days=1)))
    with store.connect(root / "memory.sqlite") as db:
        data = snapshot(db, root, project, until)
    rows = []
    for obj in data.pop("items").values():
        if kind and obj["type"] != kind:
            continue
        when = obj["created"] if created else obj["updated"]
        if not when or first and when[:10] < first.isoformat():
            continue
        rows.append(compact(obj))
    rows.sort(key=lambda r: r["updated"], reverse=True)
    if review:
        allowed = {r["id"] for r in rows}
        data["suggestions"] = [x for x in data["suggestions"] if x["item"] in allowed]
        if first:
            data["message_clues"] = [
                x for x in data["message_clues"] if x["at"][:10] >= first.isoformat()
            ]
    if not review:
        data.pop("message_clues")
        data.pop("suggestions")
        data.pop("doc_links")
    return dict(project=project, total=len(rows), items=rows, **data)


def show(db: sqlite3.Connection, root: Path, item: str, as_of: str | None) -> tuple[str, Data]:
    if not lark.available(db):
        raise ValueError("Sync first")
    hits: list[tuple[str, Data]] = []
    for repo, name in db.execute(
        """SELECT DISTINCT i.repo,r.project FROM external_items i
      JOIN repositories r ON i.repo=r.id WHERE item=? OR number=?""",
        (item, item),
    ):
        snap = snapshot(db, root, name, journal.cutoff(as_of))
        hits.extend((repo, obj) for k, obj in snap["items"].items() if item in (k, obj["number"]))
    if len(hits) != 1:
        raise ValueError("Unknown or ambiguous work item")
    return hits[0]


def edit(
    root: Path, action: str, item: str = "", task: str = "", change: int | None = None
) -> Data:
    with store.connect(root / "memory.sqlite", write=True) as db:
        db.executescript(lark.SCHEMA)
        db.execute("BEGIN IMMEDIATE")
        if change is not None:
            row = db.execute("SELECT * FROM task_associations WHERE id=?", (change,)).fetchone()
            if not row:
                raise ValueError("Only the latest action can be undone")
            item, task = row["item"], row["task"]
            old = db.execute(
                """SELECT action FROM association_feedback WHERE repo=? AND item=?
              AND task=? AND id<? ORDER BY id DESC LIMIT 1""",
                (row["repo"], item, task, change),
            ).fetchone()
            action = old[0] if old else "reset"
        repo, obj = show(db, root, item, None)
        if task and journal.lookup(db, root, task)["id"] != repo:
            raise ValueError("Different project")
        cur = db.execute(
            "INSERT INTO association_feedback(repo,item,task,action,recorded,reverts) "
            "VALUES(?,?,?,?,?,?)",
            (repo, obj["id"], task, action, int(time.time()), change),
        )
        return dict(change=cur.lastrowid, item=obj["id"], task=task, action=action)


def enrich(
    db: sqlite3.Connection,
    root: Path,
    project: str,
    output: Data,
    until: float,
    mode: str,
    query: str = "",
    limit: int = 20,
) -> Data:
    if not (root / "lark.json").exists() or not lark.available(db):
        return output
    try:
        data = snapshot(db, root, project, until)
    except (OSError, ValueError, sqlite3.Error):
        output["lark_error"] = "cache_unavailable"
        return output
    objects = list(data["items"].values())
    output["lark_sources"] = data["sources"]
    for t in [output] if mode == "show" else output["tasks"]:
        t["work_items"] = [compact(x) for x in objects if t["id"] in x["tasks"]]
        t["documents"] = [d for d in data["doc_links"] if t["id"] in d["tasks"]]
    if mode == "search":
        output["work_items"] = [
            compact(x)
            for x in objects
            if query.casefold()
            in (x["id"] + " " + x["title"] + " " + (x["status"] or "")).casefold()
        ][:limit]
    if mode == "weekly":
        output["work_items"] = [compact(x) for x in objects if x["updated"][:10] >= output["start"]]
    if mode == "resume":
        pending = pending_bugs(objects, until)
        output["pending_bugs"] = pending[:5]
        output["pending_count"] = len(pending)
        output["waiting"] = [
            compact(x)
            for x in objects
            if x["tasks"] and x["status"] in ("待验证", "待复测", "待回归", "待测试")
        ]
    return output


def pending_bugs(objects: list[Data], until: float) -> list[Data]:
    first = (date.fromtimestamp(until - 1) - timedelta(days=6)).isoformat()
    pending = [
        compact(x)
        for x in objects
        if x["type"] == "issue"
        and x["created_mine"]
        and x["last_notice_mine"] is not False
        and not x["confirmed"]
        and not x["closed"]
        and not x.get("deleted")
        and x["created"][:10] >= first
    ]
    pending.sort(key=lambda x: x["created"], reverse=True)
    pending.sort(key=lambda x: x["priority"] or "Z")
    return pending
