"""Versioned, reversible semantic projections. No writes to the task journal."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import date
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import journal, lark, semantic, store
from .semantic import VERSION, Data, checksum

SCHEMA = """
CREATE TABLE IF NOT EXISTS topic_batches(
 id INTEGER PRIMARY KEY,repo TEXT NOT NULL REFERENCES repositories(id),fingerprint TEXT NOT NULL,
 start TEXT NOT NULL,end TEXT NOT NULL,version INTEGER NOT NULL,
 created INTEGER NOT NULL,revoked INTEGER);
CREATE UNIQUE INDEX IF NOT EXISTS topic_active
 ON topic_batches(repo,fingerprint) WHERE revoked IS NULL;
CREATE TABLE IF NOT EXISTS topic_versions(
 batch INTEGER REFERENCES topic_batches(id),anchor TEXT,body TEXT NOT NULL,
 PRIMARY KEY(batch,anchor));
CREATE TABLE IF NOT EXISTS topic_feedback(
 id INTEGER PRIMARY KEY,repo TEXT NOT NULL,anchor TEXT NOT NULL,target TEXT NOT NULL,
 label TEXT NOT NULL,created INTEGER NOT NULL,revoked INTEGER);
"""

LABELS = ["direct", "indirect", "unrelated", "insufficient"]


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Member(Record):
    ref: str
    relation: Literal["direct", "indirect", "unrelated", "insufficient"]
    reason: str = Field(min_length=4, max_length=160)
    conflict: str = ""


class Topic(Record):
    anchor: str
    title: str
    module: str
    kind: str
    goal: str
    progress: str
    next_step: str
    members: list[Member] = Field(max_length=100)


class Analysis(Record):
    version: int
    project: str
    start: str
    end: str
    expanded: bool
    topics: list[Topic] = Field(min_length=1, max_length=100)


def node_id(ref: str) -> str:
    return ref.partition("@")[0]


def available(db: sqlite3.Connection) -> bool:
    return bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='topic_batches'").fetchone())


def valid_text(value: str, optional: bool = False) -> None:
    if (not value and not optional) or len(value) > 160 or semantic.SENSITIVE.search(value):
        raise ValueError("Missing, unsafe or overlong analysis field")


def previous(db: sqlite3.Connection, repo: str, anchor: str, end: date) -> Data:
    if not available(db):
        return {}
    row = db.execute(
        """SELECT v.body,b.id FROM topic_versions v JOIN topic_batches b ON b.id=v.batch
        WHERE b.repo=? AND v.anchor=? AND b.end<=? AND b.version=? AND b.revoked IS NULL
        ORDER BY b.end DESC,b.id DESC LIMIT 1""",
        (repo, anchor, end.isoformat(), VERSION),
    ).fetchone()
    if not row:
        return {}
    return dict(batch=row["id"], **json.loads(row["body"]))


def evidence_ids(node: Data) -> list[str]:
    if node["type"] == "task":
        return [e["id"] for e in node["records"] if e["kind"] != "git"]
    return list(node.get("events", [node["id"]]))


def compare(
    anchor: str, prior: Data, topic: Topic, snap: Data, latest: Data, rebuild_stale: bool = False
) -> Data:
    stale = []
    for k, deps in prior.get("deps", {}).items():
        for view in (snap, latest):
            node = view["nodes"].get(k)
            if node is None or view["external"]["items"].get(k, {}).get("deleted"):
                raise ValueError("Previous topic unavailable. Check source access and history.")
            if not set(deps).issubset(dependencies(node)):
                previous_ids = prior.get("evidence_ids", {}).get(k)
                if (
                    not rebuild_stale
                    or (previous_ids is None and node["type"] not in ("task", "git"))
                    or not set(previous_ids or ()).issubset(evidence_ids(node))
                ):
                    raise ValueError("Previous topic unavailable. Check source access and history.")
                stale.append(k)
        if rebuild_stale and not set(dependencies(snap["nodes"][k])).issubset(
            dependencies(latest["nodes"][k])
        ):
            raise ValueError("Source changed. Export current evidence.")
    old = {node_id(m["ref"]): m["relation"] for m in prior.get("topic", {}).get("members", [])}
    new = {node_id(m.ref): m.relation for m in topic.members}
    both = sorted(old.keys() & new.keys())
    return dict(
        anchor=anchor,
        batch=prior.get("batch"),
        rebuild=sorted(set(stale)),
        added=sorted(new.keys() - old.keys()),
        kept=[k for k in both if old[k] == new[k]],
        removed=sorted(old.keys() - new.keys()),
        changed=[dict(id=k, before=old[k], after=new[k]) for k in both if old[k] != new[k]],
        conflicts=[node_id(m.ref) for m in topic.members if m.conflict],
    )


def ingest(
    root: Path,
    project: str,
    raw: bytes,
    *,
    dry_run: bool = False,
    expect: str | None = None,
    allow_remove: bool = False,
    rebuild_stale: bool = False,
) -> Data:
    if rebuild_stale and (allow_remove or not (dry_run or expect)):
        raise ValueError("Use --rebuild-stale with --dry-run then --expect, without removals.")
    if len(raw) > 2000000:
        raise ValueError("Analysis too large")
    try:
        doc = Analysis.model_validate_json(raw)
    except ValidationError as ex:
        loc = ".".join(
            str(s)
            for s in ex.errors(include_input=False)[0]["loc"]
            if isinstance(s, int)
            or s
            in {"topics", "members", "anchor", "reason", "relation", "title", "project", "version"}
        )
        raise ValueError("Invalid analysis structure " + loc) from None
    start, end = date.fromisoformat(doc.start), date.fromisoformat(doc.end)
    if (
        doc.version != VERSION
        or doc.project != project
        or start > end
        or end > date.today()
        or doc.start != start.isoformat()
        or doc.end != end.isoformat()
    ):
        raise ValueError("Invalid analysis scope")
    path = root / "memory.sqlite"
    with store.connect(path, write=not dry_run) as db:
        if not dry_run:
            db.executescript(SCHEMA)
        before = db.execute("PRAGMA data_version").fetchone()[0]
        snap = semantic.snapshot(db, root, project, end)
        repo = snap["info"]["id"]
        refs = [r for t in doc.topics for r in [t.anchor, *(m.ref for m in t.members)]]
        keys = {node_id(r) for r in refs}
        nodes = semantic.window(snap, start, end, doc.expanded, keys)
        if any(nodes[node_id(ref)]["ref"] != ref for ref in refs):
            raise ValueError("Stale evidence. Export a new packet.")
        latest = semantic.snapshot(db, root, project, date.today()) if end < date.today() else snap
        rows: dict[str, str] = {}
        changes = []
        decisions = actions(db, repo)
        decisions.update({pair: "reject" for pair in rejections(db, repo)})
        for t in doc.topics:
            a = node_id(t.anchor)
            if nodes[a]["type"] != "task" or a in rows:
                raise ValueError("Invalid or duplicate anchor")
            for s in [t.title, t.kind, t.goal]:
                valid_text(s)
            for s in [t.module, t.progress, t.next_step]:
                valid_text(s, True)
            seen = {a}
            for m in t.members:
                valid_text(m.reason)
                valid_text(m.conflict, True)
                k = node_id(m.ref)
                if k in seen or (m.relation == "direct" and m.conflict):
                    raise ValueError("Duplicate or conflicting evidence")
                seen.add(k)
                if nodes[k]["type"] not in ("task", "git") and k not in latest["nodes"]:
                    raise ValueError("Evidence no longer available")
            prior = previous(db, repo, a, end)
            change = compare(a, prior, t, snap, latest, rebuild_stale)
            if rebuild_stale and change["removed"]:
                raise ValueError("Rebuild requires all prior members.")
            change["overrides"] = {
                k: decisions[pair_key(a, k)]
                for k in seen | set(prior.get("deps", {}))
                if pair_key(a, k) in decisions
            }
            changes.append(change)
            rows[a] = json.dumps(
                dict(
                    topic=t.model_dump(),
                    deps={k: dependencies(nodes[k]) for k in seen},
                    evidence_ids={k: evidence_ids(nodes[k]) for k in seen},
                )
            )
        fingerprint = checksum(doc.model_dump())
        token = checksum(
            [
                repo,
                fingerprint,
                changes,
                rebuild_stale,
                {k: latest["nodes"].get(k, {}).get("ref") for k in keys},
                {k: snap["nodes"][k]["ref"] for change in changes for k in change["removed"]},
            ]
        )
        if expect is not None and token != expect:
            raise ValueError("Preview changed. Run --dry-run again.")
        if dry_run:
            return dict(token=token, changes=changes, inserted=0)
        db.execute("BEGIN IMMEDIATE")
        if db.execute("PRAGMA data_version").fetchone()[0] != before:
            raise ValueError("Index changed, retry")
        old = db.execute(
            "SELECT id FROM topic_batches WHERE repo=? AND fingerprint=? AND revoked IS NULL",
            (repo, fingerprint),
        ).fetchone()
        if old:
            return dict(batch=old[0], inserted=0)
        if any(c["removed"] for c in changes) and not (allow_remove and expect):
            raise ValueError("Missing prior members. Use --complete or preview explicit removals.")
        batch = db.execute(
            "INSERT INTO topic_batches(repo,fingerprint,start,end,version,created) "
            "VALUES(?,?,?,?,?,?)",
            (repo, fingerprint, doc.start, doc.end, VERSION, int(time.time())),
        ).lastrowid
        db.executemany(
            "INSERT INTO topic_versions VALUES(?,?,?)", [(batch, k, s) for k, s in rows.items()]
        )
        return dict(batch=batch, inserted=len(rows))


def pair_key(a: str, b: str) -> tuple[str, str]:
    return (a, b) if a <= b else (b, a)


def rejections(db: sqlite3.Connection, repo: str) -> set[tuple[str, str]]:
    if not lark.available(db):
        return set()
    return {
        pair_key(task, item)
        for item, task in db.execute(
            "SELECT item,task FROM task_associations WHERE repo=? AND action='reject'", (repo,)
        )
    }


def cached(db: sqlite3.Connection, repo: str, end: date) -> set[str]:
    if not available(db):
        return set()
    latest = {}
    for anchor, body in db.execute(
        """SELECT v.anchor,v.body FROM topic_versions v
        JOIN topic_batches b ON b.id=v.batch WHERE b.repo=? AND b.end<=?
        AND b.revoked IS NULL AND b.version=? ORDER BY b.end,b.id""",
        (repo, end.isoformat(), VERSION),
    ):
        latest[anchor] = json.loads(body)["topic"]
    decisions = actions(db, repo)
    decisions.update({key: "unrelated" for key in rejections(db, repo)})
    return {
        ref.split(".")[0]
        for anchor, t in latest.items()
        if not any(
            decisions.get(pair_key(anchor, node_id(m["ref"])), m["relation"]) != m["relation"]
            for m in t["members"]
        )
        for ref in [t["anchor"], *(m["ref"] for m in t["members"])]
    }


def metrics(db: sqlite3.Connection, root: Path, project: str) -> Data:
    snap = semantic.snapshot(db, root, project, date.today())
    labels = actions(db, snap["info"]["id"])
    rows = projections(db, root, project, date.today())
    visible = set(snap["nodes"])
    known = {k: v for k, v in labels.items() if set(k) <= visible and v != "insufficient"}
    predicted = {pair_key(p["anchor"], p["target"]) for p in rows["pairs"] if p["ai"] == "direct"}
    positives = {k for k, v in known.items() if v == "direct"}
    scored = len(predicted.intersection(known))
    hits = len(predicted & positives)
    return dict(
        predicted=len(predicted),
        labeled=len(known),
        positive=len(positives),
        scored=scored,
        correct=hits,
        precision=hits / scored if scored else None,
        recall=hits / len(positives) if positives else None,
        enough_for_precision=scored >= 50,
        precision_status=(
            "insufficient_samples"
            if scored < 50
            else "met"
            if hits / scored >= 0.95
            else "below_target"
        ),
        recall_sample=len(positives),
        recall_status="needs_independent_review" if positives else "insufficient_samples",
        unavailable=rows["unavailable"],
    )


def actions(db: sqlite3.Connection, repo: str) -> dict[tuple[str, str], str]:
    if not available(db):
        return {}
    return {
        pair_key(a, b): v
        for a, b, v in db.execute(
            "SELECT anchor,target,label FROM topic_feedback "
            "WHERE repo=? AND revoked IS NULL ORDER BY id",
            (repo,),
        )
    }


def feedback(
    root: Path,
    project: str,
    pair: tuple[str, str] | None,
    label: str | None,
    undo: int | None,
    rollback: int | None,
) -> Data:
    with store.connect(root / "memory.sqlite", write=True) as db:
        db.executescript(SCHEMA)
        repo = journal.project(db, root, project)["id"]
        db.execute("BEGIN IMMEDIATE")
        now = int(time.time())
        if rollback is not None or undo is not None:
            table = "topic_batches" if rollback is not None else "topic_feedback"
            number = rollback if rollback is not None else undo
            if not db.execute(
                f"UPDATE {table} SET revoked=? WHERE id=? AND repo=? AND revoked IS NULL",
                (now, number, repo),
            ).rowcount:
                raise ValueError("Unknown or revoked change")
            return dict(revoked=number)
        if not pair or label not in LABELS:
            raise ValueError("Expected pair and label")
        a, b = pair
        nodes = semantic.snapshot(db, root, project, date.today())["nodes"]
        if a not in nodes or nodes[a]["type"] != "task" or b not in nodes or a == b:
            raise ValueError("Invalid pair")
        change = db.execute(
            "INSERT INTO topic_feedback(repo,anchor,target,label,created) VALUES(?,?,?,?,?)",
            (repo, a, b, label, now),
        ).lastrowid
        return dict(change=change, label=label)


def dependencies(node: Data) -> list[str]:
    # New tests, assignments and notices may arrive. Retain a view only while
    # all original primary evidence can still be displayed.
    if node["type"] == "task":
        return [checksum(r) for r in node["records"] if r["kind"] != "git"] or [
            node["ref"].split(".")[0]
        ]
    if node["type"] == "git":
        return [node["ref"].split(".")[0]]
    return list(node["revisions"])


def projections(
    db: sqlite3.Connection, root: Path, project: str, end: date, detail: bool = False
) -> Data:
    out: Data = dict(topics=[], pairs=[], unavailable=0)
    if not available(db):
        return out
    repo = journal.project(db, root, project)["id"]
    latest = {}
    for row in db.execute(
        """SELECT b.id,b.end,v.anchor,v.body
         FROM topic_versions v JOIN topic_batches b ON v.batch=b.id
       WHERE b.repo=? AND b.revoked IS NULL AND b.end<=? AND b.version=? ORDER BY b.end,b.id""",
        (repo, end.isoformat(), VERSION),
    ):
        latest[row["anchor"]] = row
    if not latest:
        return out
    required = {k for row in latest.values() for k in json.loads(row["body"])["deps"]}
    snap = semantic.snapshot(db, root, project, end, only=required)
    nodes, groups = snap["nodes"], snap["groups"]
    current = (
        semantic.snapshot(db, root, project, date.today(), only=required)["nodes"]
        if end < date.today()
        else nodes
    )
    choices = actions(db, repo)
    veto = rejections(db, repo)
    for anchor, row in latest.items():
        saved = json.loads(row["body"])
        t = Topic.model_validate(saved["topic"])
        if any(
            k not in current
            or k not in nodes
            or current[k].get("deleted")
            or nodes[k].get("deleted")
            or not set(deps).issubset(dependencies(nodes[k]))
            or not set(deps).issubset(dependencies(current[k]))
            for k, deps in saved["deps"].items()
        ):
            out["unavailable"] += 1
            continue
        corrected = False
        direct = [anchor]
        background = []
        topic_id = "topic-" + checksum([repo, anchor])[:16]
        for m in t.members:
            key = node_id(m.ref)
            human = choices.get(pair_key(anchor, key))
            rejected = pair_key(anchor, key) in veto
            relation = "unrelated" if rejected else human or m.relation
            corrected |= relation != m.relation
            out["pairs"].append(
                dict(
                    topic=topic_id,
                    anchor=anchor,
                    target=key,
                    relation=relation,
                    ai=m.relation,
                    human=human,
                    rejected=rejected,
                    reason=m.reason,
                    conflict=m.conflict,
                )
            )
            if relation == "direct":
                direct.append(key)
            elif relation == "indirect":
                background.append(key)
        tasks = [journal.describe(groups[k], k) for k in direct if k in groups]
        items = snap["external"]["items"]
        notices = [
            dict(
                item=k,
                status=nodes[k]["status"],
                role=nodes[k]["role"],
                retest=items[k]["retest"],
                closed=items[k]["closed"],
                fix_version=items[k]["fix_version"],
                submitted=items[k]["submitted"],
            )
            for k in direct
            if k in items
        ]
        checks = {
            x["id"]: {
                s: x["verification"].get(s, {}).get("result", "unknown")
                for s in sorted(
                    {"build", "unit", "mock", "device", "motion"} | set(x["verification"])
                )
            }
            for x in tasks
        }
        blocked = any(x["state"] == "blocked" for x in tasks)
        done = all(x["state"] == "done" for x in tasks)
        state = "blocked" if blocked else "done" if done else "open"
        gaps = list(dict.fromkeys(x["gap"] for x in tasks if x["state"] != "done"))
        timeline = []
        if detail:
            for k in direct:
                v = nodes[k]
                if k in groups:
                    for e, rec in zip(groups[k], v["records"]):
                        timeline.append(dict(at=datetime_iso(e["ts"]), source=k, **rec))
                elif k in items:
                    for ev in items[k]["events"]:
                        timeline.append(
                            dict(
                                at=ev["at"],
                                source=k,
                                kind=ev["kind"],
                                id=ev["evidence"],
                                excerpt=semantic.clean(ev.get("status", "")),
                            )
                        )
                else:
                    timeline.append(
                        dict(at=v["at"], source=k, kind="git-candidate", id=k, excerpt=v["title"])
                    )
        topic = dict(
            id=topic_id,
            batch=row["id"],
            as_of=row["end"],
            anchor=anchor,
            title=t.title,
            module=t.module,
            kind=t.kind,
            goal=t.goal,
            ai_progress=t.progress,
            ai_next=t.next_step,
            members=direct,
            background=background,
            state=state,
            gaps=gaps,
            checks=checks,
            needs_refresh=corrected
            or any(
                nodes[node_id(r)]["ref"] != r.split(".")[0]
                for r in [t.anchor, *(m.ref for m in t.members)]
            ),
            notices=notices,
            updated=max(nodes[k]["at"] for k in direct),
        )
        if topic["needs_refresh"]:
            topic.update(ai_progress="", ai_next="")
        if corrected:
            topic.update(title=nodes[anchor]["title"], goal="", module="", kind="")
        if detail:
            topic.update(
                tasks=tasks,
                timeline=sorted(timeline, key=lambda e: e["at"]),
                evidence=[nodes[k] for k in direct + background],
                pairs=[x for x in out["pairs"] if x["topic"] == topic_id],
            )
        out["topics"].append(topic)
    out["topics"].sort(key=lambda t: (t["state"] == "blocked", t["updated"]), reverse=True)
    return out


def datetime_iso(ts: int) -> str:
    from datetime import datetime

    return datetime.fromtimestamp(ts).isoformat()


def resume(
    db: sqlite3.Connection, root: Path, project: str, as_of: str | None, result: Data
) -> Data:
    if not available(db):
        return result
    try:
        data = projections(db, root, project, date.fromisoformat(as_of) if as_of else date.today())
        result["topics"] = [t for t in data["topics"] if t["state"] != "done"][:3]
        result["unavailable"] = data["unavailable"]
    except (ValueError, OSError, sqlite3.Error):
        result["topic_error"] = "cache_unavailable"
    return result
