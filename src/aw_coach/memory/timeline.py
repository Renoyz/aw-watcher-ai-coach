"""One day of visible evidence. Grouping never changes journal ownership."""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from typing import Any

from . import hours
from .git import digest

Data = dict[str, Any]


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts).isoformat(timespec="seconds")


def refresh_status(db: sqlite3.Connection, repo: str, day: str) -> Data:
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='refresh_days'").fetchone():
        return {}
    return {
        row["source"]: dict(
            success=datetime.fromtimestamp(row["success"]).isoformat() if row["success"] else None,
            error=row["error"],
        )
        for row in db.execute(
            "SELECT source, success, error FROM refresh_days WHERE repo=? AND day=?", (repo, day)
        )
    }


def build(
    db: sqlite3.Connection,
    repo: str,
    day: date,
    tasks: list[Data],
    commits: list[Data],
    items: list[Data],
    topics: list[Data],
    sources: list[Data],
) -> Data:
    key = day.isoformat()
    tables = {x[0] for x in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    coverage = refresh_status(db, repo, key)
    synced = min((x.get("synced_through") or "" for x in sources), default="")
    coverage["lark"] = dict(success=synced, error=any(x["error"] for x in sources))
    summary = (
        hours.totals(db, day, day)["hours"][0] if "hour_days" in tables else dict(available=False)
    )
    if summary["available"] and "activity" not in coverage:
        coverage["activity"] = dict(
            success=iso(
                db.execute("SELECT observed FROM hour_days WHERE day=?", (key,)).fetchone()[0]
            ),
            error="legacy",
        )
    tracks: dict[str, list[float]] = {
        k: [0] * 96
        for k in (
            "active",
            "applications",
            "unassigned",
            "away",
            "unknown",
            "codex",
            "git",
            "lark",
            "manual",
        )
    }
    cats: list[dict[str, float]] = [defaultdict(float) for _ in range(96)]
    apps: dict[str, float] = defaultdict(float)

    def span(name: str, left: float, right: float, cat: str = "") -> None:
        while left < right:
            at = datetime.fromtimestamp(left)
            n = at.hour * 4 + at.minute // 15
            stop = min(right, left + 900 - (at.minute % 15 * 60 + at.second + at.microsecond / 1e6))
            if stop <= left:
                break
            tracks[name][n] += stop - left
            if cat:
                cats[n][cat] += stop - left
            left = stop

    owners = hours.intervals(db, day) if summary.get("available") else []
    for a, b, owner in owners:
        span("active", a / 1e6, b / 1e6)
        if not owner:
            span("unassigned", a / 1e6, b / 1e6)
    records = {r["id"]: r for r in [*tasks, *items, *topics, *commits]}
    members: dict[str, list[str]] = defaultdict(list)
    for topic in topics:
        for member in topic["members"]:
            members[member].append(topic["id"])
    git_owner = {e["id"]: t["id"] for t in tasks for e in t["events"] if e["kind"] == "git"}
    linked = set(git_owner.values()) | {k for t in items for k in t["tasks"]}
    linked.update(
        t["id"] for t in tasks if any(e["kind"] not in ("codex", "git") for e in t["events"])
    )
    events: list[Data] = []
    edges: list[tuple[datetime, int, str]] = []

    def add(ev: Data, target: str, src: str, task: str = "") -> None:
        if ev["at"][:10] != key:
            return
        at = datetime.fromisoformat(ev["at"])
        start = max(key + "T00:00:00", ev.get("start") or ev["at"])
        n = at.hour * 4 + at.minute // 15
        options = set(members[target] + members[task])
        topic = next(iter(options)) if len(options) == 1 else ""
        if src == "codex":
            span(src, datetime.fromisoformat(start).timestamp(), at.timestamp())
            fallback = ev.get("thread") or target
            if ev.get("thread") and start < ev["at"]:
                edges.extend([(datetime.fromisoformat(start), 1, fallback), (at, -1, fallback)])
        else:
            tracks[src][n] += 1
            fallback = ("bucket-" + str(n)) if src == "git" else target
        if src == "lark" and len(records[target]["tasks"]) > 1:
            topic = ""
        ambiguous = len(options) > 1 or (src == "lark" and len(records[target]["tasks"]) > 1)
        group = target if ambiguous else topic or (task if task in linked else fallback)
        events.append(
            dict(
                **ev,
                start_at=start,
                target=target,
                source=src,
                group=group,
                task=task,
                topic=topic,
                ambiguous=ambiguous,
                ref=digest(target + "|" + ev["id"])[:24],
            )
        )

    for t in tasks:
        for ev in t["events"]:
            if ev["kind"] != "git":
                add(ev, t["id"], "codex" if ev["kind"] == "codex" else "manual", t["id"])
    for g in commits:
        add(
            dict(
                id=g["id"],
                at=g["updated"],
                kind="git",
                text=g["title"],
                role=g["role"],
                earlier=g.get("authored", "")[:10] < key,
            ),
            g["id"],
            "git",
            git_owner.get(g["id"], ""),
        )
    for item in items:
        for ev in item["events"]:
            add(ev, item["id"], "lark", item["tasks"][0] if len(item["tasks"]) == 1 else "")
    summary.update(
        counts=dict(Counter(e["source"] for e in events)),
        sessions=len({e["thread"] for e in events if e.get("thread")}),
    )
    # Count distinct concurrently running sessions, not completed turns.
    parallel = [0] * 96
    running: Counter[str] = Counter()
    previous = None
    for instant, delta, thread in sorted(edges):
        if previous and instant > previous and running:
            stop = instant - timedelta(microseconds=1)
            for i in range(
                previous.hour * 4 + previous.minute // 15, stop.hour * 4 + stop.minute // 15 + 1
            ):
                parallel[i] = max(parallel[i], len(running))
        running[thread] += delta
        if not running[thread]:
            del running[thread]
        previous = instant
    breaks = []
    if "activity_spans" in tables:
        for a, b, cat, app in db.execute(
            "SELECT start,stop,category,app FROM activity_spans WHERE day=? ORDER BY start", (key,)
        ):
            x, y = a / 1e6, b / 1e6
            away = cat == "离开"
            if not app:
                span("away" if away else "unknown", x, y)
                if not away or y - x < 600:
                    continue
                breaks.append((iso(x), iso(y)))
            else:
                apps[app] += y - x
                # Category weights use the same clipped seconds as foreground applications.
                span("applications", x, y, cat)
            if int(x) == int(y):
                continue
            ref = digest(f"{key}|{a}|{cat}")[:24]
            events.append(
                dict(
                    ref=ref,
                    id=ref,
                    kind="away" if away else "app",
                    source="away" if away else "app",
                    at=iso(y),
                    start_at=iso(x),
                    target="",
                    task="",
                    topic="",
                    group=cat,
                    text=app or cat,
                    category=cat,
                    seconds=y - x,
                    ambiguous=False,
                )
            )
    events.sort(key=lambda e: (e["start_at"], e["at"], e["ref"]))
    # Consecutive foreground slices can alternate rapidly. Keep their raw evidence.
    batches: list[list[Data]] = []
    latest: dict[str, list[Data]] = {}
    last_app = ""
    for e in events:
        group = e["group"]
        prev = latest.get(group, [])
        if e["source"] == "app":
            if group != last_app:
                prev = []
            last_app = group
        # All transitions of the same issue stay together. Do not join
        # unrelated issues just because they have one topic in common.
        if e["source"] == "lark":
            group = "item:" + e["target"]
            prev = latest.get(group, [])
        if prev and e["source"] != "lark":
            end = prev[-1]["at"]
            gap = datetime.fromisoformat(e["start_at"]) - datetime.fromisoformat(end)
            if gap > timedelta(minutes=2 if e["source"] == "app" else 20) or any(
                end <= a and b <= e["start_at"] for a, b in breaks
            ):
                prev = []
        if not prev or e["source"] == "away":
            prev = []
            batches.append(prev)
            latest[group] = prev
        prev.append(e)
    for batch in list(batches):
        first = batch[0]
        if first["source"] != "lark" or first["group"] == first["target"]:
            continue
        near = [
            other
            for other in batches
            if other[0]["source"] != "lark"
            and other[0]["group"] == first["group"]
            and any(
                abs(datetime.fromisoformat(ev["at"]) - datetime.fromisoformat(work["at"]))
                <= timedelta(minutes=20)
                for ev in batch
                for work in other
            )
        ]
        if len(near) == 1:
            near[0].extend(batch)
            batches.remove(batch)
    segments = []
    for batch in batches:
        batch.sort(key=lambda e: e["at"])
        first = batch[0]
        rec = records.get(first["group"])
        topic = first["topic"]
        ids = list(
            dict.fromkeys(k for e in batch for k in (e["target"], e["task"], e["topic"]) if k)
        )
        ts = list(dict.fromkeys(e["task"] for e in batch if e["task"]))
        if all(e["source"] == "lark" for e in batch):
            title = records[first["target"]]["title"]
        elif rec:
            title = rec["title"]
        elif first["source"] == "git":
            title = "仓库提交" if len(batch) > 1 else first["text"]
        elif first["source"] in ("away", "app"):
            title = first["category"]
        else:
            title = records[first["target"]]["title"]
        start = min(e["start_at"] for e in batch)
        end = batch[-1]["at"]
        kinds = Counter(e["source"] for e in batch)
        if "git" in kinds and len(kinds) == 1:
            progress = " · ".join(
                [
                    f"本人署名 {sum(e['role'] == 'self' for e in batch)} 条",
                    f"其他或未知 {sum(e['role'] != 'self' for e in batch)} 条",
                    f"作者日期早于当天 {sum(e['earlier'] for e in batch)} 条",
                ]
            )
        elif first["source"] in ("app", "away"):
            progress = " · ".join(dict.fromkeys(e["text"] for e in batch if e["kind"] == "app"))
        else:
            progress = " → ".join(
                e["text"].split(" → ")[-1] for e in batch if e["source"] == "lark" and e["text"]
            )
            if not progress:
                progress = next((e["text"] for e in reversed(batch) if e["text"]), "")
        if first["source"] == "lark" and " → " in first["text"]:
            progress = first["text"].split(" → ")[0] + " → " + progress
        step = next((records[t]["next"] for t in reversed(ts) if records[t].get("next")), "")
        segments.append(
            dict(
                id="seg-" + first["ref"],
                title=title,
                progress=progress,
                next=step or (records[topic]["next"] if topic else ""),
                topic=topic,
                start=start,
                updated=end,
                members=ids,
                tasks=ts,
                counts=dict(kinds),
                ambiguous=any(e["ambiguous"] for e in batch),
                seconds=round(sum(e.get("seconds", 0) for e in batch)),
                refs=[e["ref"] for e in batch],
            )
        )
    for row in tracks.values():
        row[:] = [round(v, 2) for v in row]
    return dict(
        summary=summary,
        events=sorted(events, key=lambda e: e["at"], reverse=True),
        segments=sorted(segments, key=lambda s: s["updated"], reverse=True),
        coverage=coverage,
        tracks=tracks,
        parallel=parallel,
        categories=[max(c, key=c.__getitem__) if c else "" for c in cats],
        applications=[
            dict(name=k, seconds=round(v)) for k, v in sorted(apps.items(), key=lambda kv: -kv[1])
        ],
    )
