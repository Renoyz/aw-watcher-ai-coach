"""Shared historical projections for CLI queries and weekly previews."""

from __future__ import annotations

import sqlite3
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from . import hours, journal, workitems


def show(db: sqlite3.Connection, root: Path, task: str, as_of: str | None) -> dict[str, Any]:
    repo = journal.lookup(db, root, task)
    events = journal.groups(db, repo["id"], journal.cutoff(as_of)).get(task)
    if not events:
        raise ValueError("No evidence for task at this date")
    result = dict(
        **journal.describe(events, task), events=events, project=repo["project"], as_of=as_of
    )
    return workitems.enrich(db, root, repo["project"], result, journal.cutoff(as_of), "show")


def find(
    db: sqlite3.Connection,
    root: Path,
    name: str,
    query: str,
    as_of: str | None,
    limit: int,
    resume: bool = False,
) -> dict[str, Any]:
    repo = journal.project(db, root, name)
    until = journal.cutoff(as_of) if as_of else journal.current_cutoff(db)
    groups = journal.groups(db, repo["id"], until)
    tasks = []
    needle = query.casefold().strip()
    git = journal.git_rows(db, repo["id"], until)
    commits = []
    found = journal.matches(db, needle)
    if not resume:
        for g in git.values():
            if any(needle in g[k].casefold() for k in ("title", "version", "module", "id")):
                commits.append(g)
        commits.sort(key=lambda g: g["ts"], reverse=True)
    for t, ev in groups.items():
        if (
            needle
            and needle not in t
            and not any(
                needle in event["id"].casefold()
                or (
                    (found is None or event["kind"] == "git" or event["id"] in found)
                    and any(
                        needle in str(event.get(field, "")).casefold()
                        for field in (
                            "title",
                            "text",
                            "summary",
                            "next_step",
                            "scope",
                            "module",
                            "version",
                            "context_refs",
                        )
                    )
                )
                for event in ev
            )
        ):
            continue
        row = journal.describe(ev, t)
        if resume and row["state"] == "done":
            continue
        tasks.append(row)
    tasks.sort(
        key=lambda t: (resume and bool(t["next_step"] or t["state"] == "blocked"), t["updated"]),
        reverse=True,
    )
    result = dict(
        project=name,
        total=len(tasks),
        commits=commits[:limit],
        commit_matches=len(commits),
        tasks=tasks[:limit],
        as_of=as_of,
        latest_event=max((r["updated"] for r in tasks), default=None),
    )
    return workitems.enrich(
        db, root, name, result, until, "resume" if resume else "search", needle, limit
    )


def weekly(db: sqlite3.Connection, root: Path, name: str, start: date) -> dict[str, Any]:
    repo = journal.project(db, root, name)
    end = min(start + timedelta(days=6), date.today())
    if end < start:
        raise ValueError("Future week")
    first = journal.bound(start)
    groups = journal.groups(db, repo["id"], journal.cutoff(end.isoformat()))
    daily = hours.totals(db, start, end)["hours"]
    tasks = []
    for t, events in groups.items():
        changes = [e for e in events if e["ts"] >= first]
        duration = sum(d.get("tasks", {}).get(t, 0) for d in daily)
        if not changes and not duration:
            continue
        row = journal.describe(events, t)
        row.update(seconds=duration, changes=[e["id"] for e in changes])
        tasks.append(row)
    tasks.sort(
        key=lambda r: (
            bool(r["decisions"] or r["verification"]),
            bool(r["next_step"]),
            bool(r["version"]),
            r["updated"],
        ),
        reverse=True,
    )
    git = [
        g
        for g in journal.git_rows(db, repo["id"], journal.cutoff(end.isoformat())).values()
        if g["ts"] >= first
    ]
    result = dict(
        project=name,
        start=start.isoformat(),
        end=end.isoformat(),
        tasks=tasks,
        hours=daily,
        preview=True,
        commit_counts={
            role: sum(g["role"] == role for g in git) for role in ("self", "other", "unknown")
        },
        active_seconds=sum(d.get("total", 0) for d in daily),
        unassigned_seconds=sum(d.get("unassigned", 0) for d in daily),
        missing_days=[d["day"] for d in daily if not d["available"]],
        total=len(tasks),
    )
    return workitems.enrich(db, root, name, result, journal.cutoff(end.isoformat()), "weekly")
