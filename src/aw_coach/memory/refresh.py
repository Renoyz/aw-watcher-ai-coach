"""Local-only, restartable pilot updates."""

from __future__ import annotations

import fcntl
import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from . import hours, lark, sources, store, workitems
from .git import Repository


def refresh(root: Path, repo: Repository, start: date | None, end: date | None) -> dict[str, Any]:
    path = root / "memory.sqlite"
    today = date.today()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / "refresh.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"busy": True}
        with store.connect(path, write=True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS refresh_days(
              repo TEXT,day TEXT,source TEXT,attempt INTEGER,success INTEGER,error TEXT,
              PRIMARY KEY(repo,day,source))""")
            if start is None:
                last = db.execute(
                    "SELECT max(day) FROM refresh_days WHERE repo=?", (repo.key,)
                ).fetchone()[0]
                start = (
                    min(today - timedelta(days=1), date.fromisoformat(last))
                    if last
                    else today - timedelta(days=6)
                )
                end = today
                failed = db.execute(
                    "SELECT min(day) FROM refresh_days WHERE repo=? AND error IS NOT NULL",
                    (repo.key,),
                ).fetchone()[0]
                if failed:
                    start = min(start, date.fromisoformat(failed))
            assert end
            days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
            db.executemany(
                """INSERT INTO refresh_days(repo,day,source,attempt,error)
              VALUES(?,?,?,?,'pending') ON CONFLICT(repo,day,source) DO UPDATE SET
              attempt=excluded.attempt,error='pending'""",
                [
                    (repo.key, d.isoformat(), k, int(time.time()))
                    for d in days
                    for k in ("git", "codex", "activity")
                ],
            )
        errors = []

        def run(source: str, dates: list[date], fn: Any) -> None:
            error = None
            try:
                fn()
            except (
                OSError,
                ValueError,
                RuntimeError,
                sqlite3.Error,
                OverflowError,
                KeyError,
            ) as exc:
                error = type(exc).__name__
                errors.append(dict(source=source, day=dates[0].isoformat(), reason=error))
            with store.connect(path, write=True) as db:
                db.executemany(
                    """UPDATE refresh_days SET error=?,success=coalesce(?,success)
                  WHERE repo=? AND day=? AND source=?""",
                    [
                        (
                            error,
                            None if error else int(time.time()),
                            repo.key,
                            d.isoformat(),
                            source,
                        )
                        for d in dates
                    ],
                )

        def git() -> None:
            store.index(path, repo, start, end, False)
            if lark.config(root, repo.project):
                workitems.rebuild(root, repo.project, start, end, git_only=True)

        def codex() -> None:
            with store.connect(path, write=True) as db:
                sources.codex(db, root, repo.project, start, end, False)

        run("git", days, git)
        run("codex", days, codex)
        for day in days:
            run("activity", [day], lambda: hours.collect(root, repo.project, day, day))
        return dict(
            first=start.isoformat(), last=end.isoformat(), partial=bool(errors), errors=errors
        )
