"""Read Git metadata only. Never fetch, check out files or inspect a patch."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Optional


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _git(repo: Path, *args: str, optional: bool = False) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_LAZY_FETCH="1",
        GIT_ALLOW_PROTOCOL="",
    )
    try:
        done = subprocess.run(
            ["git", "--no-replace-objects", "-C", str(repo), *args],
            capture_output=True,
            timeout=30,
            env=env,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Git {args[0]} timed out") from exc
    if done.returncode and not (optional and done.returncode == 1):
        raise RuntimeError(f"Git {args[0]} failed ({done.returncode})")
    return done.stdout.decode("utf-8", errors="replace")


def _clean(text: str) -> str:
    text = re.sub(
        r"(?i)\b(?:https?|ssh)://\S+|[\w.+-]+@[\w.-]+|\b(?:\d+\.){3}\d+\b", "[redacted]", text
    )
    text = re.sub(r"(?i)\b(?:password|token|secret|api[_-]?key)\s*[:=]\s*\S+", "[redacted]", text)
    return " ".join(text.split())[:300]


@dataclass(frozen=True)
class Repository:
    project: str
    path: Path
    key: str
    owner: Optional[str]

    @classmethod
    def open(cls, project: str, path: Path) -> Repository:
        path = path.resolve(strict=True)
        top = Path(_git(path, "rev-parse", "--show-toplevel").strip()).resolve()
        if path != top:
            raise ValueError("Configure the exact repository root")
        common = _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
        key = digest(str(Path(common).resolve()))
        email = _git(path, "config", "--get", "user.email", optional=True).strip().casefold()
        return cls(project, path, key, digest(email) if email else None)


@dataclass(frozen=True)
class Commit:
    oid: str
    parents: list[str]
    authored: int
    committed: int
    author: str
    role: str
    title: str
    title_key: str
    module: str


def scan(repo: Repository, start: date, end: date) -> list[Commit]:
    first = int(datetime.combine(start, time.min).timestamp())
    stop = int(datetime.combine(end + timedelta(days=1), time.min).timestamp())
    raw = _git(
        repo.path,
        "log",
        "HEAD",
        "--branches",
        "--no-show-signature",
        "--format=%H%x00%P%x00%at%x00%ct%x00%ae%x00%s",
        "-z",
        f"--since-as-filter=@{first}",
        f"--until=@{stop - 1}",
    )
    fields = raw.removesuffix("\0").split("\0") if raw else []
    if len(fields) % 6:
        raise ValueError("Malformed Git metadata")
    result = []
    for i in range(0, len(fields), 6):
        sha, parents, authored, committed, email, title = fields[i : i + 6]
        if not first <= int(committed) < stop:
            continue
        author = digest(email.strip().casefold()) if email.strip() else ""
        role = "unknown"
        if repo.owner and author:
            role = "self" if repo.owner == author else "other"
        clean = _clean(title)
        scope = re.match(r"^[a-z]+\s*\(([^)]*)\)!?[:：]", clean)
        result.append(
            Commit(
                sha,
                parents.split(),
                int(authored),
                int(committed),
                author,
                role,
                clean,
                digest(title),
                scope[1] if scope else "",
            )
        )
    return result


def changed_paths(repo: Repository, commit: Commit) -> tuple[list[str], int]:
    # Merge paths are relative to the first parent, never summed across parents.
    revisions = [*commit.parents[:1], commit.oid]
    raw = _git(
        repo.path,
        "diff-tree",
        "--no-commit-id",
        "--no-renames",
        "--root",
        "--name-only",
        "-r",
        "-z",
        *revisions,
    )
    paths = raw.removesuffix("\0").split("\0") if raw else []
    return [_clean(path) for path in paths[:30]], len(paths)
