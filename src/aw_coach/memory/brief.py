"""Read-only, date bounded evidence for daily review and validation queries."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from pathlib import Path

from . import journal, semantic, topics, workitems
from .semantic import Data, clean
from .timeline import refresh_status

SCOPES = ("build", "unit", "mock", "device", "motion")


def _check(task: Data) -> Data:
    checks = {s: dict(result="unknown", source=None, version=None) for s in SCOPES}
    for scope, row in task["verification"].items():
        name = clean(scope)
        if name:
            checks[name] = row
    return checks


def _task(key: str, rows: list[Data], first: int | None) -> Data:
    task = journal.describe(rows, key)
    checks = _check(task)
    events = []
    for e in rows:
        if first is None or e["ts"] < first:
            continue
        event = dict(id=e["id"], at=datetime.fromtimestamp(e["ts"]).isoformat(), kind=e["kind"])
        if e["kind"] == "junit":
            event.update(scope=clean(e["scope"]), result=e["result"], version=e.get("version"))
        elif e["kind"] == "git":
            event.update(role=e["role"], version=e["version"])
        else:
            event.update(text=clean(e.get("summary") or e.get("text") or e.get("title") or ""))
        events.append(event)
    return dict(
        id=key,
        title=clean(task["title"]),
        state=task["state"],
        version=task["version"],
        checks=checks,
        gap=task["gap"],
        next_step=clean(task["next_step"]),
        updated=task["updated"],
        events=events,
        unknown=[s for s, v in checks.items() if v["result"] == "unknown"],
        recheck=[s for s, v in checks.items() if v["result"] in ("stale", "failed")],
    )


def report(db: sqlite3.Connection, root: Path, project: str, day: str, *, daily: bool) -> Data:
    target = date.fromisoformat(day)
    until = journal.cutoff(day)
    first = journal.bound(target) if daily else None
    db.execute("BEGIN")
    repo = journal.project(db, root, project)["id"]
    groups = journal.groups(db, repo, until)
    tasks = [
        _task(k, rows, first)
        for k, rows in groups.items()
        if first is None or rows[-1]["ts"] >= first
    ]
    tasks.sort(key=lambda t: t["updated"], reverse=True)
    commits = []
    if first is not None:
        commits = [
            dict(
                id=k,
                sha=g["version"],
                title=clean(g["title"]),
                role=g["role"],
                at=datetime.fromtimestamp(g["ts"]).isoformat(),
            )
            for k, g in journal.git_rows(db, repo, until).items()
            if g["ts"] >= first
        ]
        commits.sort(key=lambda c: c["at"])
    errors = []
    try:
        external = workitems.snapshot(db, root, project, until)
        current = (
            workitems.snapshot(db, root, project, journal.current_cutoff(db))
            if target < date.today()
            else external
        )
    except (OSError, ValueError, sqlite3.Error):
        errors.append("work_items_unavailable")
        external = current = dict(items={}, sources=[])
    ids = {v["id"] for v in tasks + commits}
    items = []
    for key, item in external["items"].items():
        if (
            item.get("deleted")
            or key not in current["items"]
            or current["items"][key].get("deleted")
        ):
            continue
        events = [
            dict(id=e["evidence"], at=e["at"], kind=e["kind"])
            for e in item["events"]
            if not daily or e["at"][:10] == day
        ]
        if daily and not events and not ids.intersection(item["tasks"]):
            continue
        items.append(
            dict(
                id=key,
                title=clean(item["title"]),
                tasks=item["tasks"],
                status=clean(item["status"] or ""),
                closed=item["closed"],
                retest=clean(item["retest"] or "") or "unknown",
                fix_version=clean(item["fix_version"] or ""),
                origin=item.get("status_source", "notice"),
                updated=item["updated"],
                events=events,
                waiting=item["status"] in ("待验证", "待测试", "待复测", "待回归"),
            )
        )
        ids.add(key)
    try:
        data = topics.projections(db, root, project, target)
    except (OSError, ValueError, sqlite3.Error):
        errors.append("topics_unavailable")
        data = dict(topics=[], unavailable=None)
    related = [
        dict(
            id=t["id"],
            title=clean(t["title"]),
            as_of=t["as_of"],
            needs_refresh=t["needs_refresh"],
            members=sorted(ids.intersection(t["members"])),
        )
        for t in data["topics"]
        if ids.intersection(t["members"])
    ]
    coverage = dict(
        local=refresh_status(db, repo, day),
        lark_sources=external["sources"],
        unavailable=data["unavailable"],
        errors=errors,
    )
    return dict(
        view="daily" if daily else "validation",
        project=project,
        as_of=day,
        tasks=tasks,
        total=len(tasks),
        commits=commits,
        work_items=items,
        topics=related,
        coverage=coverage,
        fingerprint=semantic.checksum([project, day, tasks, commits, items, related, coverage]),
    )
