"""Revocable browser grants. Raw credentials only live in HTTPS cookies."""

from __future__ import annotations

import hashlib
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any

DOMAIN = "https://awcoach.com"
COOKIE = "__Host-awcoach"
AGE = 180 * 86400


def hashed(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def grant(root: Path, project: str, agent: str) -> str:
    token = secrets.token_urlsafe(32)
    path = root / "browsers.sqlite"
    path.touch(mode=0o600, exist_ok=True)
    now = int(time.time())
    browser = next((s for s in ["Firefox", "Chrome", "Safari"] if s + "/" in agent), "浏览器")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS grants(
        id INTEGER PRIMARY KEY AUTOINCREMENT,project TEXT,browser TEXT,created INTEGER,
        expires INTEGER,token TEXT UNIQUE)""")
        db.execute("DELETE FROM grants WHERE expires<=?", (now,))
        db.execute(
            "INSERT INTO grants(project,browser,created,expires,token) VALUES(?,?,?,?,?)",
            (project, browser, now, now + AGE, hashed(token)),
        )
    return f"{COOKIE}={token}; Path=/; Max-Age={AGE}; HttpOnly; Secure; SameSite=Strict"


def valid(root: Path, project: str, token: str) -> bool:
    path = root / "browsers.sqlite"
    if not path.is_file() or len(token) != 43:
        return False
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return bool(
            db.execute(
                "SELECT 1 FROM grants WHERE project=? AND token=? AND expires>?",
                (project, hashed(token), int(time.time())),
            ).fetchone()
        )


def manage(root: Path, project: str, revoke: str | None) -> dict[str, Any]:
    path = root / "browsers.sqlite"
    if not path.exists():
        return {"browsers": []}
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        if revoke:
            if revoke != "all" and not revoke.isdecimal():
                raise ValueError("Expected a browser number or all")
            db.execute(
                "DELETE FROM grants WHERE project=? AND (?='all' OR id=?)",
                (project, revoke, revoke),
            )
        return {
            "browsers": [
                dict(row)
                for row in db.execute(
                    """SELECT id,browser,
        datetime(created,'unixepoch','localtime') AS created,
        datetime(expires,'unixepoch','localtime') AS expires FROM grants
        WHERE project=? AND expires>? ORDER BY id""",
                    (project, int(time.time())),
                )
            ]
        }
