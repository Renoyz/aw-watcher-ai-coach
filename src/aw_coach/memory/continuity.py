"""Date-bounded comparisons. Only stable evidence IDs establish continuity."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path

from . import journal, workitems
from .semantic import Data, clean

REOPENED = {"重新打开", "已重新打开", "重新激活", "已重开"}


def _visible(db: sqlite3.Connection, root: Path, project: str, until: float, web: bool) -> Data:
    snapshot = workitems.snapshot(db, root, project, until)
    current = workitems.snapshot(db, root, project, journal.current_cutoff(db))
    items = {}
    for key, item in snapshot["items"].items():
        live = current["items"].get(key)
        if not live or live.get("deleted") or item.get("deleted"):
            continue
        if web and item["type"] == "issue" and (live["closed"] or item["closed"]):
            continue
        # Don't recycle a recalled or edited notification from a historical snapshot.
        available = {
            (e["evidence"], e["revision"])
            for e in live["events"]
            if "evidence" in e and "revision" in e
        }
        if all((e.get("evidence"), e.get("revision")) in available for e in item["events"]):
            items[key] = item
    partial = any(s["hidden"] or s["error"] for s in current["sources"])
    return dict(items=items, partial=partial, configured=bool(current["sources"]))


def changes(
    db: sqlite3.Connection, root: Path, project: str, start: date, end: date, *, web: bool = False
) -> Data:
    """Compare local states at the end of two dates. Absence never implies completion."""
    if start >= end or end > date.today():
        raise ValueError("Expected two increasing local dates through today")
    if not db.in_transaction:
        db.execute("BEGIN")
    repo = journal.project(db, root, project)["id"]
    left, right = journal.cutoff(start.isoformat()), journal.cutoff(end.isoformat())
    after = journal.groups(db, repo, right)
    before = journal.groups(db, repo, left)
    rows: list[Data] = []
    for key, events in after.items():
        if key in before and before[key] == events:
            continue
        a = journal.describe(before[key], key) if key in before else {}
        b = journal.describe(events, key)
        old, new = a.get("state"), b["state"]
        kinds = []
        if not a:
            kinds.append("started")
        if old == "blocked" and new != "blocked":
            kinds.append("unblocked" if new != "needs_validation" else "needs_validation")
        if old != new and new in {"blocked", "done", "needs_validation"}:
            kinds.append(new)
        if old == "done" and new != "done":
            kinds.append("resumed")
        if a and a["version"] != b["version"]:
            kinds.append("version_changed")
        base = dict(
            id=key,
            source="task",
            title=clean(b["title"]),
            at=b["updated"],
            evidence=b["refs"][-1],
            next_step=clean(b["next_step"]),
            gap=b["gap"],
            version=b["version"],
        )
        for kind in dict.fromkeys(kinds or ["continued"]):
            rows.append(dict(base, kind=kind, before=old, after=new))
        for scope, check in b["verification"].items():
            prior = a.get("verification", {}).get(scope, {})
            if prior.get("result") != check["result"] or prior.get("version") != check["version"]:
                rows.append(
                    dict(
                        base,
                        kind="verification",
                        scope=clean(scope),
                        before=prior.get("result"),
                        after=check["result"],
                        evidence=check["source"],
                        tested_version=check["version"],
                    )
                )
    partial = False
    try:
        late = _visible(db, root, project, right, web)
        early = _visible(db, root, project, left, web)
        partial = late["partial"] or early["partial"]
        for key, item in late["items"].items():
            prior = early["items"].get(key, {})
            for field, kind in (
                ("status", "status"),
                ("retest", "retest"),
                ("fix_version", "fix_version"),
                ("tasks", "links"),
            ):
                oldval, newval = prior.get(field), item[field]
                if oldval == newval or (not prior and not newval):
                    continue
                last = next((e for e in reversed(item["events"]) if field in e), None)
                rows.append(
                    dict(
                        id=key,
                        source="work_item",
                        kind=kind,
                        title=clean(item["title"]),
                        at=item["updated"],
                        before=oldval if field == "tasks" else clean(str(oldval or "")),
                        after=newval if field == "tasks" else clean(str(newval or "")),
                        evidence=last["evidence"] if last else key,
                    )
                )
    except (ValueError, OSError, sqlite3.Error):
        partial = True
    rows.sort(key=lambda r: r["at"], reverse=True)
    return dict(
        view="changes",
        project=project,
        start=start.isoformat(),
        end=end.isoformat(),
        changes=rows,
        unchanged=sum(before.get(k) == v for k, v in after.items()),
        work_items_partial=partial,
    )


def _task_events(
    key: str,
    events: list[Data],
    first: int,
    stop: int,
    days: Data,
    intervals: list[tuple[int, int]],
) -> None:
    # A test may have been recorded before the owning commit was linked.
    # For equal timestamps resolve the version first, as journal.describe does.
    version = None
    previous: dict[str, Data] = {}
    checks: dict[tuple[str, str], str] = {}
    failed: set[str] = set()
    since = None
    for e in sorted(events, key=lambda r: (r["ts"], r["kind"] != "git")):
        ts = e["ts"]
        if ts >= stop:
            break
        day = days.get(date.fromtimestamp(ts).isoformat())
        if day is not None:
            day["tasks"].add(key)
        if e["kind"] == "git" and e["role"] == "self":
            version = e["version"]
            failed = {s for (s, v), status in checks.items() if v == version and status == "failed"}
        elif e["kind"] == "junit" and e.get("version"):
            scope = e["scope"]
            checks[scope, e["version"]] = e["result"]
            if version != e["version"]:
                continue
            if e["result"] == "failed":
                failed.add(scope)
            else:
                failed.discard(scope)
            last = previous.get(scope)
            if day is not None:
                day["tests"] += 1
                if last and last["result"] == "passed" and e["result"] == "failed":
                    day["events"].append(
                        dict(
                            kind="regression",
                            id=key,
                            scope=clean(scope),
                            before=last["id"],
                            evidence=e["id"],
                            version=version,
                            prior_version=last["version"],
                            at=datetime.fromtimestamp(ts).isoformat(),
                        )
                    )
            previous[scope] = e
        if failed and since is None:
            since = ts
        elif not failed and since is not None:
            if ts > first:
                intervals.append((max(first, since), ts))
            since = None
    if since is not None:
        intervals.append((max(first, since), stop))


def _period(rows: list[Data], external: bool) -> Data:
    sampled = [r for r in rows if r["observed"]]
    events = [e for r in rows for e in r["events"]]
    return dict(
        start=rows[0]["date"],
        end=rows[-1]["date"],
        sample_days=len(sampled),
        missing_days=[r["date"] for r in rows if not r["observed"]],
        tasks=len({t for r in sampled for t in r["tasks"]}) if sampled else None,
        regressions=sum(e["kind"] == "regression" for e in events)
        if any(r["tests"] for r in rows)
        else None,
        reopens=sum(e["kind"] == "reopen" for e in events)
        if external and any(r["notices"] for r in rows)
        else None,
        blocked_seconds=sum(r["blocked_seconds"] for r in rows)
        if sampled or any(r["blocked_seconds"] for r in rows)
        else None,
        daily=rows,
    )


def trends(
    db: sqlite3.Connection, root: Path, project: str, end: date, days: int, *, web: bool = False
) -> Data:
    if days not in (7, 30) or end > date.today() or end.toordinal() < 2 * days:
        raise ValueError("Choose a 7 or 30 day period ending no later than today")
    if not db.in_transaction:
        db.execute("BEGIN")
    repo = journal.project(db, root, project)["id"]
    start = end - timedelta(days=days * 2 - 1)
    first = journal.bound(start)
    stop = min(journal.bound(end + timedelta(days=1)), int(datetime.now().timestamp()) + 1)
    rows: Data = {}
    for i in range(days * 2):
        key = (start + timedelta(days=i)).isoformat()
        rows[key] = dict(date=key, tasks=set(), events=[], tests=0, notices=0, blocked_seconds=0)
    intervals: list[tuple[int, int]] = []
    for key, events in journal.groups(db, repo, stop).items():
        if events[-1]["ts"] < first and not any(e["kind"] == "junit" for e in events):
            continue
        _task_events(key, events, first, stop, rows, intervals)
    for left, right in intervals:
        while left < right:
            day = date.fromtimestamp(left)
            boundary = min(right, journal.bound(day + timedelta(days=1)))
            rows[day.isoformat()]["blocked_seconds"] += boundary - left
            left = boundary
    try:
        visible = _visible(db, root, project, stop, web)
    except (OSError, sqlite3.Error, ValueError):
        visible = dict(items={}, partial=True, configured=False)
    for key, item in visible["items"].items():
        if item["type"] != "issue":
            continue
        prior_status = ""
        seen = set()
        for ev in item["events"]:
            day_row = rows.get(ev["at"][:10])
            if day_row:
                day_row["notices"] += 1
            status = ev.get("status")
            if not status:
                continue
            identity = (ev["at"][:16], ev.get("previous"), status)
            if (
                day_row
                and status in REOPENED
                and prior_status not in REOPENED
                and identity not in seen
            ):
                day_row["events"].append(
                    dict(kind="reopen", id=key, at=ev["at"], evidence=ev["evidence"])
                )
            seen.add(identity)
            prior_status = status
    values = list(rows.values())
    for row in values:
        row.update(tasks=sorted(row["tasks"]), observed=bool(row["tasks"] or row["notices"]))
    return dict(
        view="trends",
        project=project,
        as_of=end.isoformat(),
        days=days,
        work_items_partial=visible["partial"],
        work_items_configured=visible["configured"],
        previous=_period(values[:days], visible["configured"]),
        current=_period(values[days:], visible["configured"]),
    )
