"""Independent, replayable local index. Source history and coach data stay read-only."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import date
from pathlib import Path
from typing import Any, Iterator

from . import journal
from .git import Repository, changed_paths, scan

SCHEMA = """
CREATE TABLE IF NOT EXISTS repositories(
  id TEXT PRIMARY KEY, project TEXT NOT NULL, worktree TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS evidence(
  id TEXT PRIMARY KEY, repo_id TEXT NOT NULL REFERENCES repositories(id),
  oid TEXT NOT NULL, committed INTEGER NOT NULL, title TEXT NOT NULL,
  indexed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, UNIQUE(repo_id,oid));
CREATE INDEX IF NOT EXISTS evidence_time ON evidence(repo_id,committed);
CREATE TABLE IF NOT EXISTS git_commits(
  id TEXT PRIMARY KEY REFERENCES evidence(id), parents TEXT NOT NULL, authored INTEGER NOT NULL,
  author TEXT NOT NULL, role TEXT NOT NULL, title_key TEXT NOT NULL, module TEXT NOT NULL,
  paths TEXT NOT NULL, path_count INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS cursors(
  repo_id TEXT PRIMARY KEY REFERENCES repositories(id), until_day TEXT, version INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS import_runs(
  id INTEGER PRIMARY KEY, repo_id TEXT, first_day TEXT, last_day TEXT, scanned INTEGER,
  inserted INTEGER, status TEXT, finished TEXT DEFAULT CURRENT_TIMESTAMP);
"""


@contextmanager
def connect(path: Path, *, write: bool = False) -> Iterator[sqlite3.Connection]:
    if write:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not path.exists():
            path.touch(mode=0o600, exist_ok=False)
    db = sqlite3.connect(
        path.resolve().as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True, timeout=5,
        factory=sqlite3.Connection if write else journal.ReadConnection
    )
    try:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        if write:
            db.executescript(SCHEMA + journal.SCHEMA)
            journal.prepare_search(db)
        with db:
            yield db
    finally:
        db.close()


def index(path: Path, repo: Repository, start: date, end: date, dry: bool) -> dict[str, Any]:
    span = (repo.key, start.isoformat(), end.isoformat())
    try:
        commits = scan(repo, start, end)
        # Always rescan metadata: a newly reachable branch can contain old commits.
        known = set()
        if path.exists():
            with connect(path) as db:
                known = {
                    r[0]
                    for r in db.execute("SELECT oid FROM evidence WHERE repo_id=?", (repo.key,))
                }
        fresh = [c for c in commits if c.oid not in known]
        result: dict[str, Any] = dict(
            project=repo.project,
            start=span[1],
            end=span[2],
            scanned=len(commits),
            new=len(fresh),
            inserted=0,
            dry_run=dry,
        )
        if dry:
            return result
        # Never hold a DB lock during Git I/O.
        paths = {c.oid: changed_paths(repo, c) for c in fresh}
        with connect(path, write=True) as db:
            db.execute(
                "INSERT INTO repositories VALUES(?,?,?) ON CONFLICT(id) DO UPDATE SET "
                "project=excluded.project,worktree=excluded.worktree",
                (repo.key, repo.project, str(repo.path)),
            )
            for c in commits:
                key = f"git:{repo.key}:{c.oid}"
                if c.oid in paths:
                    cur = db.execute(
                        "INSERT INTO evidence(id,repo_id,oid,committed,title) VALUES(?,?,?,?,?) "
                        "ON CONFLICT(repo_id,oid) DO NOTHING",
                        (key, repo.key, c.oid, c.committed, c.title),
                    )
                    if cur.rowcount:
                        names, count = paths[c.oid]
                        db.execute(
                            "INSERT INTO git_commits VALUES(?,?,?,?,?,?,?,?,?)",
                            (
                                key,
                                json.dumps(c.parents),
                                c.authored,
                                c.author,
                                c.role,
                                c.title_key,
                                c.module,
                                json.dumps(names),
                                count,
                            ),
                        )
                        result["inserted"] += 1
                        continue
                db.execute(
                    "UPDATE git_commits SET role=? WHERE id=? AND role<>?", (c.role, key, c.role)
                )
            db.execute(
                "INSERT INTO cursors VALUES(?,?,1) ON CONFLICT(repo_id) DO UPDATE "
                "SET until_day=max(until_day,excluded.until_day),version=1",
                (repo.key, span[2]),
            )
            db.execute(
                "INSERT INTO import_runs(repo_id,first_day,last_day,scanned,inserted,status)"
                " VALUES(?,?,?,?,?,'ok')",
                (*span, len(commits), result["inserted"]),
            )
        return result
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        if not dry:
            try:
                with connect(path, write=True) as db:
                    db.execute(
                        "INSERT INTO import_runs(repo_id,first_day,last_day,status)"
                        " VALUES(?,?,?,?)",
                        (*span, type(error).__name__),
                    )
            except (OSError, sqlite3.Error):
                pass
        raise


def status(path: Path) -> dict[str, Any]:
    if not path.exists():
        return dict(total=0, repositories=[], last_run=None)
    with connect(path) as db:
        last = db.execute("SELECT * FROM import_runs ORDER BY id DESC LIMIT 1").fetchone()
        repos = db.execute(
            """SELECT r.project,r.id,c.until_day,c.version,count(e.id) AS total,
              coalesce(sum(g.role='self'),0) AS own,coalesce(sum(g.role='other'),0) AS other,
              coalesce(sum(g.role='unknown'),0) AS unattributed
              FROM repositories r JOIN cursors c ON c.repo_id=r.id
              LEFT JOIN evidence e ON e.repo_id=r.id
              LEFT JOIN git_commits g ON e.id=g.id GROUP BY r.id"""
        )
        rows = [dict(row) for row in repos]
        return dict(
            total=sum(item["total"] for item in rows),
            repositories=rows,
            last_run=dict(last) if last else None,
        )


def evidence(
    path: Path, repo: Repository, start: date, end: date, author: str, grouped: bool
) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    if not path.exists():
        return {"items": [], "total": 0}
    with connect(path) as db:
        records = db.execute(
            """SELECT e.id,e.oid,e.committed,e.title,g.* FROM evidence e
               JOIN git_commits g ON g.id=e.id WHERE e.repo_id=?
               AND date(e.committed,'unixepoch','localtime') BETWEEN ? AND ?
               AND (?='all' OR role=?) ORDER BY committed DESC,oid""",
            (repo.key, start.isoformat(), end.isoformat(), author, author),
        )
        for raw in records:
            row = dict(raw)
            row["parents"] = json.loads(row["parents"])
            row["merge"] = len(row["parents"]) > 1
            row["paths"] = json.loads(row["paths"])
            identity = row["author"] or row["oid"]
            row["author"] = identity[:12]
            title_key = row.pop("title_key")
            items.append(row)
            if grouped:
                group = groups.setdefault(
                    (identity, title_key),
                    dict(author=row["author"], role=row["role"], title=row["title"], commits=[]),
                )
                group["commits"].append(row)
    return dict(total=len(items), items=list(groups.values()) if grouped else items)
