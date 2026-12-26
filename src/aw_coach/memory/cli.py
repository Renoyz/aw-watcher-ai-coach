"""CLI for the isolated local memory database."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import date, datetime, timedelta
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Optional

import click

from aw_coach.config import DEFAULT_DATA_DIR

from . import hours, journal, lark, lark_cli, sources, store, topic_cli, topics, views, workitems
from .audit import audit
from .git import Repository


@click.group()
def memory() -> None:
    """Audit work history and index local Git evidence."""


def _range(first: Optional[str], last: Optional[str], days: Optional[int]) -> tuple[date, date]:
    if first and days:
        raise click.UsageError("Choose --from or --days.")
    if first:
        start = date.fromisoformat(first)
        end = date.fromisoformat(last) if last else start
    else:
        end = date.fromisoformat(last) if last else date.today() - timedelta(days=1)
        start = end - timedelta(days=(days or 7) - 1)
    if end < start or end > date.today():
        raise click.UsageError("Invalid date range or future day.")
    return start, end


def _card(t: dict[str, Any]) -> None:
    click.echo(f"\n### {t['title']}  [{t['id']}]")
    click.echo(f"{t['updated']} · {t['state']} · {t['gap']}")
    if t["progress"]:
        label = "助手摘要" if t["progress_source"] == "codex" else "提交"
        click.echo(label + " · " + t["progress"])
    if t["version"]:
        click.echo("关联版本 · " + t["version"][:12])
    for k, v in t["verification"].items():
        click.echo(f"{k} · {v['result']}")
    if t["next_step"]:
        click.echo("下一步线索 · " + t["next_step"])
    for d in t["decisions"]:
        click.echo("已确认决策 · " + d["text"])
    if t["context_refs"]:
        reference_ids = [key.split(":")[-1][:10] for key in t["context_refs"]]
        click.echo("对话引用的提交 · " + ", ".join(reference_ids))
    if t.get("seconds"):
        click.echo(f"已归属 {t['seconds']} 秒")
    for item in t.get("work_items", []):
        click.echo("关联飞书 · " + item["id"])
    click.echo("依据 · " + ", ".join(t["refs"][-3:]))


def _output(func: Callable[..., dict[str, Any]]) -> Callable[..., None]:
    @click.option("--json", "as_json", is_flag=True, help="Return machine-readable JSON.")
    @wraps(func)
    def invoke(as_json: bool, **kwargs: Any) -> None:
        root = _memory_root()
        try:
            result = func(root, **kwargs)
        except (sqlite3.Error, RuntimeError, ValueError, OSError, OverflowError) as exc:
            raise click.ClickException(str(exc)) from exc
        if as_json or result.get("view") in ("validation", "daily", "changes", "trends"):
            click.echo(json.dumps(result, ensure_ascii=False))
        elif (
            "timeline" in result
            or "pairs" in result
            or ("topics" in result and "tasks" not in result)
        ):
            topic_cli.render(result)
        elif "item_detail" in result or ("items" in result and "sources" in result):
            lark_cli.render(result)
        elif "events" in result:
            _card(result)
            click.echo("\n#### 证据时间线")
            for event in result["events"]:
                stamp = datetime.fromtimestamp(event["ts"]).isoformat()
                detail = event.get("text") or event.get("title", "")
                if event["kind"] == "junit":
                    detail = f"{event['scope']} · {event['result']} · {event['tests']} 个用例"
                click.echo(f"{stamp} · {event['kind']} · {detail}  [{event['id']}]")
                if event.get("summary"):
                    click.echo("  助手摘要 · " + event["summary"])
                if event.get("next_step"):
                    click.echo("  下一步线索 · " + event["next_step"])
        elif "tasks" in result:
            click.echo(f"## {result['project']} · {result['total']} 个任务候选")
            if result.get("preview"):
                click.echo(f"{result['start']} 至 {result['end']} · 周报预览")
                counts = result["commit_counts"]
                click.echo(
                    f"Git 提交 · 本人 {counts['self']} · 其他 {counts['other']}"
                    f" · 未知 {counts['unknown']}"
                )
                click.echo(
                    f"整机有效 {result['active_seconds']} 秒"
                    f" · 未归属 {result['unassigned_seconds']} 秒"
                )
                if result["missing_days"]:
                    click.echo("缺少活动数据 · " + ", ".join(result["missing_days"]))
                click.echo("优先列出有决定、验证或下一步的记录，最多 12 条。完整明细见 JSON。")
            for t in result["tasks"][:12] if result.get("preview") else result["tasks"]:
                _card(t)
            if result.get("commits"):
                click.echo(f"\n## 相关提交 · {result['commit_matches']} 条")
                for g in result["commits"]:
                    click.echo(f"{g['role']} {g['version'][:12]} {g['title']}")
        elif "days" in result:
            click.echo("日期        活动切片  快照  重放会话  账本会话  视觉  片段  日报  差异")
            for row in result["days"]:
                click.echo(
                    f"{row['day']} {row.get('slices', '-'):>7} {row['snapshots']:5}"
                    f" {row.get('replay_sessions', '-'):>7} {row['stored_sessions']:9}"
                    f" {row['visual']:6} {row['content']:5} {row['reports']:4}  "
                    + ", ".join(row["reasons"])
                )
            click.echo(str(result["summary"]))
        elif "items" in result:
            click.echo(f"{result['total']} commits / {len(result['items'])} rows")
            for item in result["items"]:
                commits = item.get("commits", [item])
                ids = " ".join(c["oid"][:10] for c in commits)
                day = date.fromtimestamp(commits[0]["committed"])
                click.echo(f"{day} {item['role']} {item['author']} {item['title']} [{ids}]")
        else:
            click.echo(json.dumps(result, ensure_ascii=False, indent=2))

        if not as_json and ("tasks" in result or "events" in result):
            lark_cli.footer(result)
            topic_cli.render(result)

    return invoke


def _window(func: Callable[..., Any]) -> Callable[..., Any]:
    @click.option("--from", "first", help="First local date (YYYY-MM-DD).")
    @click.option("--to", "last", help="Last local date, inclusive.")
    @click.option("--days", type=click.IntRange(min=1), help="Defaults to 7 complete days.")
    @wraps(func)
    def invoke(
        root: Path, first: Optional[str], last: Optional[str], days: Optional[int], **kwargs: Any
    ) -> Any:
        return func(root, *_range(first, last, days), **kwargs)

    return invoke


def _memory_root() -> Path:
    return Path(os.environ.get("AW_COACH_MEMORY_DIR", str(DEFAULT_DATA_DIR / "memory")))


def _projects(root: Path) -> dict[str, str]:
    try:
        projects = json.loads((root / "projects.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise click.UsageError("Cannot read projects.json") from exc
    if not isinstance(projects, dict):
        raise click.UsageError("Expected a project mapping in projects.json")
    return projects


def _default_project() -> str:
    projects = _projects(_memory_root())
    name = os.environ.get("AW_COACH_PROJECT")
    if not name and len(projects) == 1:
        name = next(iter(projects))
    if not name or not isinstance(projects.get(name), str):
        raise click.UsageError("Select a registered project with --project or AW_COACH_PROJECT")
    return name


@memory.command("service-project")
def service_project() -> None:
    """Resolve the registered project name for the local service installer."""
    name = _default_project()
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name):
        raise click.UsageError("Use letters, numbers, underscore, dot or hyphen for services")
    click.echo(name)


def _repo(root: Path, project: str) -> Repository:
    projects = _projects(root)
    if not isinstance(projects.get(project), str):
        raise click.UsageError("Project not registered in projects.json")
    path = Path(projects[project]).expanduser()
    if not path.is_absolute():
        raise click.UsageError("Project path must be absolute")
    return Repository.open(project, path)


@memory.command("changes")
@click.option("--project", required=True)
@click.option("--from", "first")
@click.option("--to", "last")
@_output
def changes(root: Path, project: str, first: str | None, last: str | None) -> dict[str, Any]:
    """Compare two local end-of-day projections by stable ID."""
    from . import continuity

    end = date.fromisoformat(last) if last else date.today()
    start = date.fromisoformat(first) if first else end - timedelta(days=1)
    with store.connect(root / "memory.sqlite") as db:
        return continuity.changes(db, root, project, start, end)


@memory.command("trends")
@click.option("--project", required=True)
@click.option("--days", type=click.Choice(["7", "30"]), default="7")
@click.option("--as-of")
@_output
def trends(root: Path, project: str, days: str, as_of: str | None) -> dict[str, Any]:
    """Compare equal periods of explicit reopen and verification evidence."""
    from . import continuity

    end = date.fromisoformat(as_of) if as_of else date.today()
    with store.connect(root / "memory.sqlite") as db:
        return continuity.trends(db, root, project, end, int(days))


@memory.command("daily")
@click.option("--project", required=True)
@click.option("--date", "day", required=True, help="Local date (YYYY-MM-DD).")
@_output
def daily_command(root: Path, project: str, day: str) -> dict[str, Any]:
    """Export sanitized daily evidence without refreshing or generating content."""
    from .brief import report

    with store.connect(root / "memory.sqlite") as db:
        return report(db, root, project, day, daily=True)


@memory.command("validation")
@click.option("--project", required=True)
@click.option("--as-of")
@_output
def validation_command(root: Path, project: str, as_of: str | None) -> dict[str, Any]:
    """Show version-bound checks including completed tasks and external retest state."""
    from .brief import report

    with store.connect(root / "memory.sqlite") as db:
        return report(db, root, project, as_of or date.today().isoformat(), daily=False)


@memory.command("audit")
@_output
@_window
def audit_command(root: Path, start: date, end: date) -> dict[str, Any]:
    """Compare raw activity, replay, stored sessions and reports without writes."""
    return audit(root, start, end)


@memory.command("status")
@_output
def status_command(root: Path) -> dict[str, Any]:
    """Show counts and latest import result."""
    return store.status(root / "memory.sqlite")


@memory.command("index")
@click.option("--project", required=True)
@click.option("--dry-run", is_flag=True)
@_output
@_window
def index_command(
    root: Path, start: date, end: date, project: str, dry_run: bool
) -> dict[str, Any]:
    """Index HEAD and all local branches of a registered project."""
    result = store.index(root / "memory.sqlite", _repo(root, project), start, end, dry_run)
    if not dry_run and lark.config(root, project):
        try:
            result["external"] = workitems.rebuild(root, project, start, end, git_only=True)
        except (RuntimeError, OSError, sqlite3.Error):
            result["lark_error"] = "reference_rebuild_failed"
    return result


@memory.command("evidence")
@click.option("--project", required=True)
@click.option("--grouped", is_flag=True)
@click.option("--author", type=click.Choice(["all", "self", "other", "unknown"]), default="all")
@_output
@_window
def evidence_command(
    root: Path, start: date, end: date, project: str, grouped: bool, author: str
) -> dict[str, Any]:
    """Show indexed commits. Grouping is for display only."""
    return store.evidence(root / "memory.sqlite", _repo(root, project), start, end, author, grouped)


@memory.command()
@click.option("--project", required=True)
@click.option("--dry-run", is_flag=True)
@_output
@_window
def codex(root: Path, start: date, end: date, project: str, dry_run: bool) -> dict[str, Any]:
    """Opt in to local Codex summaries for one exact project directory."""
    with store.connect(root / "memory.sqlite", write=not dry_run) as db:
        return sources.codex(db, root, project, start, end, dry_run)


@memory.command()
@click.argument("task")
@click.argument("file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--scope", required=True)
@click.option("--commit")
@click.option("--clean", is_flag=True, help="Attest that test inputs matched this commit.")
@click.option("--at", required=True, help="ISO timestamp of the test run.")
@_output
def junit(root: Path, **kwargs: Any) -> dict[str, Any]:
    """Attach a local JUnit result to a task."""
    with store.connect(root / "memory.sqlite", write=True) as db:
        return sources.junit(db, root, **kwargs)


@memory.command()
@click.argument("task")
@click.option("--as-of")
@_output
def show(root: Path, task: str, as_of: str | None) -> dict[str, Any]:
    """Inspect task history and evidence through a local date."""
    with store.connect(root / "memory.sqlite") as db:
        return views.show(db, root, task, as_of)


@memory.command()
@click.option("--project", required=True)
@click.option("--limit", type=click.IntRange(1, 200), default=3)
@click.option("--as-of")
@click.option("--refresh", is_flag=True)
@_output
def resume(
    root: Path, project: str, limit: int, as_of: str | None, refresh: bool
) -> dict[str, Any]:
    """Resume open tasks, prioritizing next steps and blockers."""
    failure = None
    if refresh:
        try:
            if lark.sync(root, project, None, None)["partial"]:
                failure = "partial"
        except (OSError, ValueError, sqlite3.Error):
            failure = "refresh_failed"
    with store.connect(root / "memory.sqlite") as db:
        db.execute("BEGIN")
        data = views.find(db, root, project, "", as_of, limit, True)
        if failure:
            data["lark_error"] = failure
        result = topics.resume(db, root, project, as_of, data)
        from .timeline import refresh_status

        result["local_sources"] = refresh_status(
            db, journal.project(db, root, project)["id"], as_of or date.today().isoformat()
        )
        from .workbench import day_view

        try:
            view = day_view(root, project, as_of or date.today().isoformat(), connection=db)
        except (OSError, ValueError, sqlite3.Error):
            result.update(recovery={}, recovery_status="unavailable")
            return result
    result["recovery_status"] = view["timeline"].get("ai", {}).get("status", "unavailable")
    recovery = dict(view["recovery"])
    if recovery:
        selected = set(recovery["resume"] + recovery["blocked"] + recovery["needs_validation"])
        recovery["groups"] = [g for g in view["timeline"]["ai"]["groups"] if g["id"] in selected]
    result["recovery"] = recovery
    return result


@memory.command()
@click.argument("query")
@click.option("--project", required=True)
@click.option("--limit", type=click.IntRange(1, 200), default=20)
@click.option("--as-of")
@_output
def search(root: Path, query: str, project: str, limit: int, as_of: str | None) -> dict[str, Any]:
    """Find tasks by keyword, decision, ID or commit."""
    with store.connect(root / "memory.sqlite") as db:
        return views.find(db, root, project, query, as_of, limit)


@memory.command()
@click.argument("task")
@click.argument("kind", type=click.Choice(["decision", "next", "done"]))
@click.argument("text")
@_output
def note(root: Path, task: str, kind: str, text: str) -> dict[str, Any]:
    """Confirm a decision, record a next step or close a task manually."""
    with store.connect(root / "memory.sqlite", write=True) as db:
        return journal.note(db, root, task, kind, text)


def _binding(unlink: bool) -> None:
    @memory.command(
        "unlink" if unlink else "link",
        help="Detach evidence." if unlink else "Move evidence to this task.",
    )
    @click.argument("evidence_id")
    @click.argument("task")
    @_output
    def binding(root: Path, evidence_id: str, task: str) -> dict[str, Any]:
        with store.connect(root / "memory.sqlite", write=True) as db:
            return journal.change(db, root, evidence_id, task, unlink)


_binding(False)
_binding(True)


@memory.command()
@click.argument("change", type=int)
@_output
def undo(root: Path, change: int) -> dict[str, Any]:
    """Undo the latest link/unlink for an evidence ID."""
    with store.connect(root / "memory.sqlite", write=True) as db:
        return journal.undo(db, root, change)


@memory.command("hours")
@click.option("--project", required=True)
@click.option("--refresh", is_flag=True, help="Refresh from the local ActivityWatch server.")
@_output
@_window
def activity(root: Path, start: date, end: date, project: str, refresh: bool) -> dict[str, Any]:
    """Show machine-wide active time and mutually exclusive task allocations."""
    if refresh:
        return hours.collect(root, project, start, end)
    with store.connect(root / "memory.sqlite") as db:
        journal.project(db, root, project)
        return hours.totals(db, start, end)


@memory.command()
@click.argument("task")
@click.option("--start", required=True)
@click.option("--stop", required=True)
@_output
def assign(root: Path, task: str, start: str, stop: str) -> dict[str, Any]:
    """Assign recorded active time in a half-open ISO interval to a task."""
    with store.connect(root / "memory.sqlite", write=True) as db:
        return hours.assign(db, root, task, start, stop)


@memory.command()
@click.argument("assignment", type=int)
@_output
def unassign(root: Path, assignment: int) -> dict[str, Any]:
    """Revoke a manual time assignment."""
    with store.connect(root / "memory.sqlite", write=True) as db:
        if not db.execute(
            "UPDATE time_edits SET revoked=1 WHERE id=? AND revoked=0", (assignment,)
        ).rowcount:
            raise ValueError("Active assignment not found")
        return dict(revoked=assignment)


@memory.command()
@click.option("--project", required=True)
@click.option("--from", "first", required=True)
@_output
def weekly(root: Path, project: str, first: str) -> dict[str, Any]:
    """Preview seven days, grouped by task. Does not publish a report."""
    with store.connect(root / "memory.sqlite") as db:
        return views.weekly(db, root, project, date.fromisoformat(first))


@memory.command()
@click.argument("evidence_id")
@click.argument("task")
@_output
def split(root: Path, evidence_id: str, task: str) -> dict[str, Any]:
    """Move one event to a new task. Undo with its change number."""
    with store.connect(root / "memory.sqlite", write=True) as db:
        return journal.split(db, root, evidence_id, task)


lark_cli.register(memory, _output, _window, _range)

topic_cli.register(memory, _output, _window)


@memory.command()
@click.option(
    "--project", default=_default_project, show_default="AW_COACH_PROJECT or sole project"
)
@click.option("--port", type=click.IntRange(1024, 65535), default=5606, show_default=True)
@click.option(
    "--open", "launch", is_flag=True, help="Open the local workbench in the default browser."
)
@click.option("--domain", is_flag=True, help="Enable the local HTTPS entry for awcoach.com")
def web(project: str, port: int, launch: bool, domain: bool) -> None:
    """Serve the private, read-only workbench on loopback."""
    import errno
    import webbrowser

    from .workbench import Workbench

    root = _memory_root()
    entry = root / f".web-{port}.url"

    if domain and port != 5606:
        raise click.UsageError("HTTPS requires port 5606")

    def open_browser() -> None:
        import socket

        from .browsers import DOMAIN

        nonlocal entry
        if domain:
            if {x[4][0] for x in socket.getaddrinfo("awcoach.com", 443)} - {"127.0.0.1", "::1"}:
                raise click.ClickException("Domain must resolve only to loopback")
            entry = entry.with_suffix(".https.url")
        origin = DOMAIN if domain else f"http://127.0.0.1:{port}"
        url = entry.read_text().strip()
        if not url.startswith(f"{origin}/?token=") or not webbrowser.open(
            url + ("#time" if domain else "")
        ):
            raise click.ClickException("Cannot open browser")

    try:
        try:
            server = Workbench(root, project, port, domain)
        except OSError as exc:
            if launch and exc.errno == errno.EADDRINUSE and entry.is_file():
                open_browser()
                return
            raise
        with server:
            click.echo(f"AW Coach · {server.origin}/ · {entry}")
            if launch:
                open_browser()
            try:
                server.serve_forever()
            finally:
                server.entry.unlink(missing_ok=True)
                if domain:
                    server.entry.with_suffix(".https.url").unlink(missing_ok=True)
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise click.ClickException(str(exc)) from exc


@memory.command("refresh")
@click.option("--project", required=True)
@click.option("--from", "first")
@click.option("--to", "last")
@_output
def refresh_command(
    root: Path, project: str, first: Optional[str], last: Optional[str]
) -> dict[str, Any]:
    """Update only local sources, including today by default."""
    from .refresh import refresh

    if last and not first:
        raise click.UsageError("--to needs --from")
    start, end = _range(first, last, None) if first else (None, None)
    return refresh(root, _repo(root, project), start, end)


@memory.command("browsers")
@click.option(
    "--project", default=_default_project, show_default="AW_COACH_PROJECT or sole project"
)
@click.option("--revoke", help="Browser number or all")
@_output
def browsers_command(root: Path, project: str, revoke: Optional[str]) -> dict[str, Any]:
    """List or revoke trusted local browsers."""
    from .browsers import manage

    return manage(root, project, revoke)


@memory.command("timeline-ai")
@click.option("--project", required=True)
@click.option(
    "--days",
    type=click.IntRange(1, 7),
    default=1,
    show_default=True,
    help="Local dates ending today.",
)
@click.option("--dry-run", is_flag=True, help="Preview allowed fields without network or writes.")
@click.option("--status", is_flag=True, help="Show local usage and most recent run.")
@_output
def timeline_ai_command(
    root: Path, project: str, days: int, dry_run: bool, status: bool
) -> dict[str, Any]:
    """Organize indexed evidence with DeepSeek. Paid unless previewing or reading status."""
    from .timeline_ai import run

    return run(root, project, days, dry_run, status)
