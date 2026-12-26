"""Explicit read-only browser collection for already-visible Feishu Project issues."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from . import journal, lark, store
from .lark import Data

SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots (
 id INTEGER PRIMARY KEY, scope TEXT NOT NULL, item TEXT NOT NULL,
 observed INTEGER NOT NULL, body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS snapshot_item ON snapshots(scope,item,observed);
"""
FIELDS = {
    "根因分析与解决方案": "resolution",
    "计划版本": "plan",
    "当前状态授权角色": "authorized_role",
}
STATE = re.compile(r"[\w \-（）()]{1,40}")


def parse_page(record: Data) -> Data:
    if record.get("deleted") is True:
        return dict(status="已删除", priority="", history="unavailable", deleted=True, changes=[])
    status = record["status"].strip()
    if not STATE.fullmatch(status) or status in ("登录", "加载中", "未知"):
        raise ValueError("Unrecognized status badge")
    priority = record.get("priority") or ""
    page: Data = dict(
        status=status,
        priority=priority if re.fullmatch(r"P[0-9]+", priority) else "",
        history="partial" if record.get("count") else "unavailable",
    )
    transitions: set[tuple[str, str, str]] = set()
    # Only structured fields are retained. A description can also contain arbitrary user text.
    for stamp, text in sorted(record["rows"], key=lambda row: row[0], reverse=True):
        try:
            at = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S").isoformat()
        except ValueError:
            continue
        field = re.match(r'^修改了字段["“]([^"”]+)["”]。', text)
        name = field[1] if field else ""
        if name == "缺陷状态" or re.match(r"^修改了工作项.+的工作项状态。", text):
            change = re.search(r"。\s*([^。\n]+?)\s*修改为\s*([^。\n]+?)\s*。?$", text)
            if change and all(STATE.fullmatch(s.strip()) for s in change.groups()):
                transitions.add((at, change[1].strip(), change[2].strip()))
        elif field and name in FIELDS:
            key = FIELDS[name]
            if key in page:
                continue
            value = text[field.end() :].strip().rstrip("。").strip()
            if "修改为" in value:
                value = value.split("修改为", 1)[1].strip()
            elif value.startswith("新增了"):
                value = value[3:].strip()
            else:
                value = ""
            page[key] = lark.clean(value) if value != "「空」" else ""
    page["changes"] = [
        dict(at=at, previous=before, status=after) for at, before, after in sorted(transitions)
    ]
    if record.get("created"):
        page["history"] = "creation_seen"
    return page


def read_pages(directory: Path, project: str, targets: list[Data], login: bool) -> list[Data]:
    if not re.fullmatch(r"[\w-]+", project) or project == "runtime":
        raise ValueError("Invalid profile name")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    profile = directory / project
    profile.mkdir(mode=0o700, exist_ok=True)
    if profile.is_symlink() or profile.stat().st_mode & 0o077:
        raise ValueError("A private browser profile is required")
    runtime = directory / "runtime" / "node_modules"
    if not (runtime / "playwright-core").is_dir():
        raise ValueError("Install playwright-core in project-browser/runtime (doc/MEMORY_WEB.md)")
    request = json.dumps(dict(profile=str(profile.resolve()), targets=targets, login=login))
    try:
        proc = subprocess.run(
            ["node", str(Path(__file__).with_name("project_browser.cjs"))],
            env=dict(os.environ, NODE_PATH=str(runtime.resolve())),
            input=request,
            text=True,
            capture_output=True,
            timeout=380 if login else 60 + 50 * len(targets),
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("Project browser timed out") from None
    if proc.returncode:
        raise RuntimeError(
            "Browser unavailable. Check Chrome and whether the project profile is busy."
        )
    return [json.loads(line) for line in proc.stdout.splitlines()]


def scope(cfg: Data, repo: str) -> str:
    return lark.code(cfg, json.dumps([repo, cfg["user"], cfg["space"]]))


def sync(root: Path, project: str, issues: tuple[str, ...], login: bool, dry_run: bool) -> Data:
    from . import workitems

    cfg = lark.config(root, project)
    with store.connect(root / "memory.sqlite") as db:
        repo = journal.project(db, root, project)["id"]
        snapshot = workitems.snapshot(db, root, project, time.time() + 1)
    selected = {
        x["number"]: x
        for x in snapshot["items"].values()
        if x["type"] == "issue" and (not issues or x["number"] in issues)
    }
    if not selected or set(issues) - selected.keys():
        raise ValueError("No visible issue or unknown issue number")
    if login and len(selected) != 1:
        raise ValueError("Use --login with one --issue NUMBER")
    targets = []
    for number, item in selected.items():
        url = lark.project_link(cfg, item)
        if not url:
            raise ValueError("Issue does not belong to the configured space")
        targets.append(dict(number=number, url=url))
    directory = root / "project-browser"
    rows = read_pages(directory, project, targets, login)
    by_number = {r["number"]: r for r in rows}
    if len(by_number) != len(rows) or by_number.keys() != selected.keys():
        raise ValueError("Browser results did not match requested issues")
    results = []
    writes = []
    for number, item in selected.items():
        row = by_number[number]
        observed = row.get("observed", int(time.time()))
        error = row.get("error")
        if not error:
            try:
                page = parse_page(row)
            except (KeyError, ValueError, TypeError, AttributeError):
                error = "invalid_page"
        if error:
            results.append(dict(number=number, error=error))
            if error != "denied":
                continue
            page = dict(error=error)
        else:
            results.append(
                dict(
                    number=number,
                    status=page["status"],
                    changes=len(page["changes"]),
                    history=page["history"],
                )
            )
        writes.append(
            (scope(cfg, repo), item["id"], observed, json.dumps(page, ensure_ascii=False))
        )
    if writes and not dry_run:
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        path = directory / "snapshots.sqlite"
        path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(path, timeout=5)) as db, db:
            db.executescript(SCHEMA)
            db.executemany(
                "INSERT INTO snapshots(scope,item,observed,body) VALUES (?,?,?,?)", writes
            )
    saved = sum("error" not in r for r in results)
    return dict(
        project=project,
        dry_run=dry_run,
        saved=0 if dry_run else saved,
        partial=saved != len(results),
        results=results,
    )


def overlay(root: Path, cfg: Data, repo: str, items: dict[str, Data], until: float) -> None:
    path = root / "project-browser" / "snapshots.sqlite"
    if not path.is_file() or not items:
        return
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)) as db:
        records = db.execute(
            """SELECT item,observed,body FROM snapshots WHERE scope=?
            AND (observed<? OR json_extract(body,'$.error')='denied')
            ORDER BY observed DESC,id DESC""",
            (scope(cfg, repo), until),
        )
        seen: set[str] = set()
        for key, observed, body in records:
            if key in seen or key not in items:
                continue
            seen.add(key)
            page = json.loads(body)
            if "error" in page:
                continue
            x = items[key]
            at = datetime.fromtimestamp(observed).isoformat()
            page["observed"] = at
            x["page"] = page
            later = any(
                e.get("status") and e["kind"] != "node" and e["at"] > at for e in x["events"]
            )
            if not later:
                x["status"] = page["status"]
                x["deleted"] = bool(page.get("deleted"))
                x["closed"] = None if x["deleted"] else lark.is_closed(x["status"])
                x["status_source"] = "project"
            if page["priority"]:
                x["priority"] = page["priority"]
            for change in page["changes"]:
                if change["at"] > at:
                    continue
                evidence = "page-" + lark.code(cfg, json.dumps([key, change], sort_keys=True))
                x["events"].append(
                    dict(
                        **change,
                        kind="project_status",
                        source="project",
                        evidence=evidence,
                        revision=change["at"],
                        recorded=at,
                    )
                )
                x["updated"] = max(x["updated"], change["at"])
            x["events"].sort(key=lambda e: e["at"])
