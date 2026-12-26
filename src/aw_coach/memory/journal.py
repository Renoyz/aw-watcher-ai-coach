"""Event journal and reversible ownership of evidence, independent of the Coach DB."""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from .git import _clean, digest

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks(
 id TEXT PRIMARY KEY, repo TEXT NOT NULL REFERENCES repositories(id), created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS task_events(
 id TEXT PRIMARY KEY, task TEXT NOT NULL REFERENCES tasks(id), kind TEXT NOT NULL,
 happened INTEGER NOT NULL, body TEXT NOT NULL, recorded TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE INDEX IF NOT EXISTS by_task ON task_events(task,happened);
CREATE TABLE IF NOT EXISTS overrides(
 id INTEGER PRIMARY KEY, repo TEXT NOT NULL, evidence TEXT NOT NULL, task TEXT, previous TEXT,
 effective INTEGER NOT NULL, recorded TEXT DEFAULT CURRENT_TIMESTAMP, reverts INTEGER UNIQUE);
CREATE TABLE IF NOT EXISTS allocations(
 day TEXT NOT NULL, start INTEGER NOT NULL, stop INTEGER NOT NULL, task TEXT,
 PRIMARY KEY(day,start), CHECK(stop>start));
CREATE TABLE IF NOT EXISTS hour_days(day TEXT PRIMARY KEY, observed INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS time_edits(
 id INTEGER PRIMARY KEY,start INTEGER NOT NULL,stop INTEGER NOT NULL,task TEXT NOT NULL,
 revoked INTEGER DEFAULT 0);
"""


class ReadConnection(sqlite3.Connection):
    """Memoize projections only inside a single read transaction."""

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.cache: dict[tuple[Any, ...], Any] = {}


def query_cache(db: sqlite3.Connection) -> dict[tuple[Any, ...], Any]:
    if isinstance(db, ReadConnection) and db.in_transaction:
        return db.cache
    return {}


def current_cutoff(db: sqlite3.Connection) -> float:
    cache = query_cache(db)
    return float(cache.setdefault(("now",), cutoff(None)))


def bound(d: date) -> int:
    return int(datetime.combine(d, datetime.min.time()).timestamp())


def cutoff(as_of: str | None) -> float:
    if as_of:
        day = date.fromisoformat(as_of)
        if day > date.today():
            raise ValueError("Future date")
        return bound(day + timedelta(days=1))
    return time.time() + 1


def project(db: sqlite3.Connection, root: Path, name: str) -> sqlite3.Row:
    mapping = json.loads((root / "projects.json").read_text())
    if not isinstance(mapping, dict) or not isinstance(mapping.get(name), str):
        raise ValueError("Project not registered")
    path = Path(mapping[name]).expanduser()
    if not path.is_absolute():
        raise ValueError("Absolute path required")
    row = db.execute(
        "SELECT * FROM repositories WHERE project=? AND worktree=?", (name, str(path.resolve()))
    ).fetchone()
    if not row:
        raise ValueError("Index this project first")
    return cast(sqlite3.Row, row)


def lookup(db: sqlite3.Connection, root: Path, task: str) -> sqlite3.Row:
    row = db.execute(
        "SELECT r.* FROM repositories r JOIN tasks t ON t.repo=r.id WHERE t.id=?", (task,)
    ).fetchone()
    if not row or project(db, root, row["project"])["id"] != row["id"]:
        raise ValueError("Task not found")
    return cast(sqlite3.Row, row)


def add(
    db: sqlite3.Connection, repo: str, task: str, eid: str, kind: str, ts: int, data: dict[str, Any]
) -> int:
    db.execute(
        "INSERT INTO tasks VALUES(?,?,?) ON CONFLICT(id) DO UPDATE "
        "SET created=min(created,excluded.created)",
        (task, repo, ts),
    )
    return db.execute(
        "INSERT OR IGNORE INTO task_events(id,task,kind,happened,body) VALUES(?,?,?,?,?)",
        (eid, task, kind, ts, json.dumps(data, ensure_ascii=False)),
    ).rowcount


def git_rows(db: sqlite3.Connection, repo: str, until: float) -> dict[str, dict[str, Any]]:
    cache = query_cache(db)
    key = ("git", repo, until)
    if key in cache:
        return cast(dict[str, dict[str, Any]], cache[key])
    cache[key] = {
        r["id"]: dict(r)
        for r in db.execute(
            """SELECT e.id,e.oid AS version,e.title,e.committed AS ts,g.role,g.module
        FROM evidence e JOIN git_commits g ON g.id=e.id
        WHERE e.repo_id=? AND e.committed<?""",
            (repo, until),
        )
    }
    return cast(dict[str, dict[str, Any]], cache[key])


def event_rows(db: sqlite3.Connection, repo: str, until: float) -> dict[str, dict[str, Any]]:
    return {
        r["id"]: dict(
            id=r["id"], task=r["task"], ts=r["happened"], kind=r["kind"], **json.loads(r["body"])
        )
        for r in db.execute(
            """SELECT e.* FROM task_events e JOIN tasks t ON e.task=t.id
            WHERE t.repo=? AND e.happened<? ORDER BY e.happened,e.rowid""",
            (repo, until),
        )
    }


def owners(
    db: sqlite3.Connection, repo: str, until: float, events: dict[str, dict[str, Any]]
) -> dict[str, str | None]:
    by_id: dict[str, str | None] = {key: e["task"] for key, e in events.items()}
    for row in db.execute(
        "SELECT evidence,task FROM overrides WHERE repo=? AND effective<? ORDER BY id",
        (repo, until),
    ):
        by_id[row["evidence"]] = row["task"]
    claims: dict[str, set[str]] = {}
    for eid, e in events.items():
        task = by_id.get(eid)
        if task:
            for key in e.get("refs", []):
                claims.setdefault(key, set()).add(task)
    for key, ids in claims.items():
        if len(ids) == 1:
            by_id.setdefault(key, next(iter(ids)))
    return by_id


def change(
    db: sqlite3.Connection, root: Path, eid: str, task: str, unlink: bool = False
) -> dict[str, Any]:
    db.execute("BEGIN IMMEDIATE")
    repo = lookup(db, root, task)["id"]
    events = event_rows(db, repo, cutoff(None))
    if eid not in events and eid not in git_rows(db, repo, cutoff(None)):
        raise ValueError("Evidence unavailable for this project")
    old = owners(db, repo, cutoff(None), events).get(eid)
    if unlink and task != old:
        raise ValueError("Evidence does not belong to this task")
    new = None if unlink else task
    if old == new:
        raise ValueError("Already linked")
    return _record(db, repo, eid, old, new)


def _record(
    db: sqlite3.Connection,
    repo: str,
    eid: str,
    old: str | None,
    new: str | None,
    reverts: int | None = None,
) -> dict[str, Any]:
    ts = db.execute(
        "SELECT happened FROM task_events WHERE id=? UNION ALL "
        "SELECT committed FROM evidence WHERE id=?",
        (eid, eid),
    ).fetchone()[0]
    if new:
        ts = max(ts, db.execute("SELECT created FROM tasks WHERE id=?", (new,)).fetchone()[0])
    cur = db.execute(
        """INSERT INTO overrides(repo,evidence,previous,task,effective,reverts)
        VALUES(?,?,?,?,?,?)""",
        (repo, eid, old, new, ts, reverts),
    )
    return dict(change=cur.lastrowid, evidence=eid, previous=old, task=new)


def undo(db: sqlite3.Connection, root: Path, number: int) -> dict[str, Any]:
    db.execute("BEGIN IMMEDIATE")
    r = db.execute("SELECT * FROM overrides WHERE id=?", (number,)).fetchone()
    if (
        not r
        or db.execute(
            "SELECT 1 FROM overrides WHERE evidence=? AND id>?", (r["evidence"], number)
        ).fetchone()
    ):
        raise ValueError("Only the latest change to this evidence can be reverted")
    lookup(db, root, r["task"] or r["previous"])
    return _record(db, r["repo"], r["evidence"], r["task"], r["previous"], number)


def describe(events: list[dict[str, Any]], task: str) -> dict[str, Any]:
    events = sorted(events, key=lambda e: e["ts"])
    title = next(
        (e["title"] for e in events if e.get("title") and e["kind"] != "git"),
        events[0].get("title", task),
    )
    version = None
    checks: dict[str, Any] = {}
    decisions = []
    progress = ""
    step = ""
    manual_step = ""
    state = "open"
    progress_source = None
    for e in events:
        kind = e["kind"]
        if kind == "git" and e["role"] == "self":
            version = e["version"]
            progress = e["title"]
            progress_source = "git"
            if state == "done":
                state = "open"
        elif kind == "codex":
            progress = e["summary"] or "未取得本轮结果"
            progress_source = "codex"
            step = e["next_step"]
            state = "open"
        elif kind == "decision":
            decisions.append(dict(text=e["text"], source=e["id"]))
        elif kind == "next":
            manual_step = e["text"]
            state = "open"
        elif kind == "done":
            state = "done"
            step = manual_step = ""
        elif kind == "junit":
            checks.setdefault(e["scope"], []).append(e)
    verification = {}
    for scope, results in checks.items():
        same = [e for e in results if version and e["version"] == version]
        matched = (same or results)[-1]
        outcome = matched["result"]
        if not same and outcome != "unknown":
            outcome = "stale" if version and matched["version"] else "unknown"
        verification[scope] = dict(result=outcome, source=matched["id"], version=matched["version"])
    grades = {v["result"] for v in verification.values()}
    if "failed" in grades:
        state = "blocked"
    elif grades - {"passed"}:
        state = "needs_validation"
    gap = (
        "存在未通过的验证"
        if state == "blocked"
        else "当前版本缺少有效复验"
        if state == "needs_validation"
        else "没有关联版本"
        if not version
        else "没有该版本的验证记录"
        if not grades
        else "仅确认所列测试范围"
    )
    return dict(
        id=task,
        title=title,
        updated=datetime.fromtimestamp(events[-1]["ts"]).isoformat(),
        state=state,
        progress=progress,
        progress_source=progress_source,
        version=version,
        verification=verification,
        decisions=decisions,
        next_step=manual_step or step,
        gap=gap,
        refs=[e["id"] for e in events],
        context_refs=sorted(
            {k for e in events for k in e.get("context_refs", [])} - {e["id"] for e in events}
        ),
    )


def load(db: sqlite3.Connection, repo: str, until: float) -> dict[str, list[dict[str, Any]]]:
    events = event_rows(db, repo, until)
    query_cache(db)["events", repo] = (until, events)
    return _group(db, repo, until, events)


def groups(db: sqlite3.Connection, repo: str, until: float) -> dict[str, list[dict[str, Any]]]:
    cache = query_cache(db)
    key = ("groups", repo, until)
    if key not in cache:
        through, events = cache.get(("events", repo), (-1, {}))
        if through >= until:
            # Recompute overrides and implicit Git ownership at the historical cutoff.
            subset = {k: v for k, v in events.items() if v["ts"] < until}
            cache[key] = _group(db, repo, until, subset)
        else:
            cache[key] = load(db, repo, until)
    return cast(dict[str, list[dict[str, Any]]], cache[key])


def _group(
    db: sqlite3.Connection, repo: str, until: float, events: dict[str, dict[str, Any]]
) -> dict[str, list[dict[str, Any]]]:
    mapping = owners(db, repo, until, events)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for key, ev in events.items():
        target = mapping.get(key)
        if target:
            grouped.setdefault(target, []).append({**ev, "task": target})
    for key, git in git_rows(db, repo, until).items():
        target = mapping.get(key)
        if target:
            grouped.setdefault(target, []).append({**git, "kind": "git", "task": target})
    return {t: sorted(rows, key=lambda r: r["ts"]) for t, rows in grouped.items()}


def note(db: sqlite3.Connection, root: Path, task: str, kind: str, text: str) -> dict[str, Any]:
    repo = lookup(db, root, task)["id"]
    clean = _clean(text)
    if not clean:
        raise ValueError("Empty note")
    key = "note:" + digest(f"{task}:{time.time_ns()}")[:24]
    add(db, repo, task, key, kind, int(time.time()), dict(text=clean))
    return dict(id=key, task=task, kind=kind)


def split(db: sqlite3.Connection, root: Path, eid: str, task: str) -> dict[str, Any]:
    db.execute("BEGIN IMMEDIATE")
    repo = lookup(db, root, task)["id"]
    events = event_rows(db, repo, cutoff(None))
    if owners(db, repo, cutoff(None), events).get(eid) != task or eid not in events:
        raise ValueError("Select a linked task event")
    new = "t-" + digest(eid + str(time.time_ns()))[:16]
    db.execute("INSERT INTO tasks VALUES(?,?,?)", (new, repo, events[eid]["ts"]))
    return _record(db, repo, eid, task, new)


def prepare_search(db: sqlite3.Connection) -> None:
    # Search is derived. Older SQLite builds can still use the substring fallback.
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_terms'").fetchone():
        return
    try:
        db.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS memory_terms USING fts5("
            "eid UNINDEXED,words,tokenize='trigram')"
        )
    except sqlite3.OperationalError as exc:
        if "no such module" in str(exc) or "no such tokenizer" in str(exc):
            return
        raise
    db.executescript("""
        CREATE TRIGGER IF NOT EXISTS term_insert AFTER INSERT ON task_events BEGIN
          INSERT INTO memory_terms(eid,words) VALUES(new.id,new.body);
        END;
        INSERT INTO memory_terms(eid,words) SELECT id,body FROM task_events
        WHERE NOT EXISTS(SELECT 1 FROM memory_terms);
    """)


def matches(db: sqlite3.Connection, needle: str) -> set[str] | None:
    if (
        len(needle) < 3
        or not db.execute("SELECT 1 FROM sqlite_master WHERE name='memory_terms'").fetchone()
    ):
        return None
    phrase = '"' + needle.replace('"', '""') + '"'
    return {r[0] for r in db.execute("SELECT eid FROM memory_terms WHERE words MATCH ?", (phrase,))}
