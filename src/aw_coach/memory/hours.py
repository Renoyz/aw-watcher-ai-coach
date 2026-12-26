"""Disjoint active intervals. An agent running in the background does not own time."""

from __future__ import annotations

import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from aw_coach.analyzer import DISTRACTION_TYPES, PatternAnalyzer
from aw_coach.collector import DataCollector
from aw_coach.config import DEFAULT_CONFIG_PATH, Config, tomllib
from aw_coach.rules.engine import RuleEngine

from . import journal
from .audit import LocalReader
from .store import connect as journal_db


def partition(
    active: list[tuple[int, int]], claims: list[tuple[int, int, str]]
) -> list[tuple[int, int, str | None]]:
    edges: dict[int, Counter[str]] = defaultdict(Counter)
    for a, b, owner in [(a, b, "") for a, b in active] + claims:
        if b > a:
            edges[a][owner] += 1
            edges[b][owner] -= 1
    out: list[tuple[int, int, str | None]] = []
    state: Counter[str] = Counter()
    prev = 0
    for point, delta in sorted(edges.items()):
        if point > prev and state[""]:
            owners = set(state) - {""}
            task = next(iter(owners)) if len(owners) == 1 else None
            if out and (out[-1][1], out[-1][2]) == (prev, task):
                out[-1] = (out[-1][0], point, task)
            else:
                out.append((prev, point, task))
        state += delta
        prev = point
    return out


class ActivityReader(LocalReader):
    """Keep original AFK intervals before heartbeat truncation in the collector."""

    presence: list[tuple[int, int, str]]

    def get_events(self, bucket: str, *, start: Any, end: Any) -> list[Any]:
        rows = super().get_events(bucket, start=start, end=end)
        if bucket.startswith("aw-watcher-afk_"):
            self.presence = [
                (
                    round(e.timestamp.timestamp() * 1e6),
                    round((e.timestamp + e.duration).timestamp() * 1e6),
                    e.data.get("status") or "unknown",
                )
                for e in rows
            ]
        return rows


_APPS = {
    "VS Code": "code code-insiders codium vscodium",
    "Cursor": "cursor",
    "Chrome": "chrome chromium google-chrome google-chrome-stable chromium-browser",
    "Firefox": "firefox firefox_firefox firefox-esr",
    "飞书": "feishu lark bytedance-feishu",
    "终端": (
        "gnome-terminal gnome-terminal-server konsole alacritty kitty wezterm "
        "tilix terminal xterm terminator"
    ),
    "ChatGPT": "chatgpt",
    "Codex": "codex codex-cli",
    "文件管理": "nautilus org.gnome.nautilus",
    "文档": "libreoffice wps",
    "文本编辑器": "gedit org.gnome.texteditor",
}
APP_LABELS = {name: label for label, names in _APPS.items() for name in names.split()}
CATEGORIES = {
    "programming": "编程",
    "terminal": "终端",
    "ai_assisted": "AI 辅助",
    "communication": "沟通协作",
    "meeting": "沟通协作",
    "research": "资料查阅",
    "writing": "文档",
    "admin": "管理",
    "design": "设计",
}


def _day(
    collector: DataCollector,
    analyzer: PatternAnalyzer,
    engine: RuleEngine,
    day: date,
    path: Path,
    windows: list[tuple[int, int, str]],
) -> tuple[list[tuple[int, int, str | None]], list[tuple[int, int, str, str]]]:
    begin = datetime.combine(day, datetime.min.time())
    end = min(begin + timedelta(days=1), datetime.now())
    active = []
    claims = []
    reader = collector.client
    reader.counts.clear()
    reader.errors.clear()
    slices = collector.fetch_range(begin, end)
    left, right = round(begin.timestamp() * 1e6), round(end.timestamp() * 1e6)
    presence = partition([(left, right)], getattr(reader, "presence", [(left, right, "not-afk")]))
    allowed = [(a, b) for a, b, state in presence if state == "not-afk"]
    spans = [
        (a, b, "离开" if state == "afk" else "未知", "")
        for a, b, state in presence
        if state != "not-afk"
    ]
    apps: list[tuple[int, int, str]] = []
    for s in slices:
        rule = engine.classify(s.primary_app, s.primary_title, s.web_url)
        if analyzer._activity_type(s, rule) in DISTRACTION_TYPES:
            continue
        for seg in analyzer._analysis_segments(s, rule):
            a = max(int(begin.timestamp() * 1e6), round(seg.start.timestamp() * 1e6))
            b = min(int(end.timestamp() * 1e6), round(seg.end.timestamp() * 1e6))
            if b <= a:
                continue
            label = APP_LABELS.get(s.primary_app.lower(), "其他应用")
            cat = CATEGORIES.get(analyzer._activity_type(s, rule), "其他")
            for x, y in allowed:
                if x < b and a < y:
                    active.append((max(a, x), min(b, y)))
                    apps.append((*active[-1], cat + "|" + label))
            if s.ssh_target or not s.process_cwd or not Path(s.process_cwd).is_relative_to(path):
                continue
            if s.process_name not in ("codex", "codex-cli"):
                continue
            for x, y, t in windows:
                if x < b and a < y:
                    claims.append((max(a, x), min(b, y), t))
    if reader.errors or (
        reader.counts["aw-watcher-window"] and not reader.counts["aw-watcher-afk"]
    ):
        raise ValueError(f"Incomplete activity data for {day}")
    for a, b, tag in partition(active, apps):
        cat, label = (tag or "其他|其他应用").split("|")
        spans.append((a, b, cat, label))
    return partition(active, claims), sorted(spans)


def collect(root: Path, name: str, start: date, end: date) -> dict[str, Any]:
    config = root / "baseline" / DEFAULT_CONFIG_PATH.name
    cfg = (
        Config.model_validate({"analysis": tomllib.loads(config.read_text()).get("analysis", {})})
        if config.exists()
        else Config()
    )
    analyzer = PatternAnalyzer(cfg.analysis)
    engine = RuleEngine.with_all_rules()
    dbpath = root / "memory.sqlite"
    until = journal.bound(end + timedelta(days=1))
    with journal_db(dbpath) as db:
        repo = journal.project(db, root, name)
        tasks = journal.load(db, repo["id"], until)
        windows = [
            (e["start"] * 1000000, e["end"] * 1000000, t)
            for t, rows in tasks.items()
            for e in rows
            if e["kind"] == "codex" and "start" in e and "end" in e
        ]
    prepared = {}
    with DataCollector(client=ActivityReader()) as collector:
        for n in range((end - start).days + 1):
            day = start + timedelta(days=n)
            prepared[day.isoformat()] = _day(
                collector, analyzer, engine, day, Path(repo["worktree"]), windows
            )
    with journal_db(dbpath, write=True) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS activity_spans(
            day TEXT,start INTEGER,stop INTEGER,category TEXT,app TEXT,PRIMARY KEY(day,start))""")
        for key, (segments, spans) in prepared.items():
            if (
                not segments
                and db.execute("SELECT 1 FROM allocations WHERE day=?", (key,)).fetchone()
            ):
                raise ValueError(f"Refusing to erase active intervals for {key}")
            db.execute("DELETE FROM activity_spans WHERE day=?", (key,))
            db.executemany(
                "INSERT INTO activity_spans VALUES(?,?,?,?,?)", [(key, *s) for s in spans]
            )
            db.execute("DELETE FROM allocations WHERE day=?", (key,))
            db.executemany("INSERT INTO allocations VALUES(?,?,?,?)", [(key, *s) for s in segments])
            db.execute("INSERT OR REPLACE INTO hour_days VALUES(?,strftime('%s','now'))", (key,))
        return totals(db, start, end)


def intervals(db: sqlite3.Connection, day: date) -> list[tuple[int, int, str | None]]:
    key = day.isoformat()
    active = []
    claims = []
    for a, b, t in db.execute("SELECT start,stop,task FROM allocations WHERE day=?", (key,)):
        active.append((a, b))
        if t:
            claims.append((a, b, t))
    edits = list(
        db.execute(
            """SELECT start,stop,task FROM time_edits WHERE revoked=0
         AND start<? AND stop>?""",
            (journal.bound(day + timedelta(days=1)) * 1000000, journal.bound(day) * 1000000),
        )
    )
    # Manual corrections replace automatic claims only inside their own interval.
    for a, b, t in edits:
        clipped = []
        for left, right, old in claims:
            if left < a:
                clipped.append((left, min(right, a), old))
            if right > b:
                clipped.append((max(left, b), right, old))
        claims = clipped + [(a, b, t)]
    return partition(active, claims)


def totals(db: sqlite3.Connection, start: date, end: date) -> dict[str, Any]:
    days = []
    for n in range((end - start).days + 1):
        day = start + timedelta(days=n)
        key = day.isoformat()
        if not db.execute("SELECT 1 FROM hour_days WHERE day=?", (key,)).fetchone():
            days.append(dict(day=key, available=False))
            continue
        counts: Counter[str] = Counter()
        for left, right, owner in intervals(db, day):
            counts[owner or "unassigned"] += right - left
        total = sum(counts.values()) // 1000000
        # Round once across the day, preserving the integer total.
        seconds = {k: v // 1000000 for k, v in counts.items()}
        for k in sorted(counts, key=lambda k: -(counts[k] % 1000000))[
            : total - sum(seconds.values())
        ]:
            seconds[k] += 1
        days.append(
            dict(
                day=key,
                available=True,
                total=total,
                unassigned=seconds.pop("unassigned", 0),
                tasks=seconds,
            )
        )
    return {"hours": days}


def assign(db: sqlite3.Connection, root: Path, task: str, start: str, stop: str) -> dict[str, Any]:
    db.execute("BEGIN IMMEDIATE")
    journal.lookup(db, root, task)
    a, b = [int(datetime.fromisoformat(s).timestamp() * 1e6) for s in (start, stop)]
    if b <= a:
        raise ValueError("End must follow start")
    if db.execute(
        "SELECT 1 FROM time_edits WHERE revoked=0 AND start<? AND stop>?", (b, a)
    ).fetchone():
        raise ValueError("Undo overlapping assignment first")
    if not db.execute("SELECT 1 FROM allocations WHERE start<? AND stop>?", (b, a)).fetchone():
        raise ValueError("No recorded active time in this range")
    cur = db.execute("INSERT INTO time_edits(start,stop,task) VALUES(?,?,?)", (a, b, task))
    return {"assignment": cur.lastrowid, "task": task}
