"""Feishu CLI commands, isolated from the daemon and the daily report."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, Callable

import click

from . import lark, project_pages, store, workitems
from .lark import Data


def card(x: Data) -> None:
    rank = x["priority"] or "-"
    role = {
        "confirmed": "已人工确认",
        "created_mine": "创建时负责",
        "participated": "参与",
        "unconfirmed": "待确认",
    }[x["role"]]
    count = f" · 创建时 {x['owner_count']} 人" if x["owner_count"] else ""
    source = "项目状态" if x.get("status_source") == "project" else "通知状态"
    click.echo(f"{rank} · {x['title'] or x['type']} [{x['id']}]")
    click.echo(
        f"  {x['created'] or x['updated']} · {role}{count} · {source} {x['status'] or '未知'}"
    )
    if x["tasks"]:
        click.echo("  关联任务 · " + ", ".join(x["tasks"]))


def footer(out: Data) -> None:
    for key, label in [
        ("work_items", "飞书工作项"),
        ("pending_bugs", "待确认的新 Bug"),
        ("waiting", "等待验证"),
    ]:
        if key not in out:
            continue
        click.echo(
            f"\n## {label} · {out.get('pending_count') if key == 'pending_bugs' else len(out[key])}"
        )
        for x in out[key]:
            card(x)
        if key == "pending_bugs" and out["pending_count"] > 5:
            click.echo(f"另有 {out['pending_count'] - 5} 条，请查看 lark bugs")
    if out.get("lark_error"):
        click.echo("飞书缓存不完整 · " + out["lark_error"])
    for src in out.get("lark_sources", []):
        status = src["error"] or ("正常" if src["synced_through"] else "尚未同步")
        click.echo(f"{src['source']} · 同步至 {src['synced_through'] or '-'} · {status}")


def render(out: Data) -> None:
    if "item_detail" in out:
        x = out["item_detail"]
        card(x)
        for ev in x["events"]:
            click.echo(
                f"{ev['at']} · {ev['source']} · {ev['kind']} "
                f"{ev.get('node', '')} {ev.get('status', '')} [{ev['evidence']}]"
            )
        for key, label in [
            ("fix_version", "修复版本"),
            ("submitted", "提测时间"),
            ("retest", "复测结果"),
            ("closed", "是否关闭"),
            ("verification", "关联任务测试"),
        ]:
            val = x[key]
            click.echo(f"{label} · {val if val is not None and val != [] else '未知'}")
    elif "items" in out:
        if not out["sources"]:
            click.echo("尚无飞书缓存，请检查 lark doctor 并运行 lark sync")
            return
        click.echo(f"飞书通知记录 · {out['total']} 项")
        for x in out["items"]:
            card(x)
        for pair in out.get("suggestions", []):
            click.echo(f"待核对 · {pair['item']} → {pair['task']} {pair['title']}")
            click.echo("  " + ", ".join(pair["reasons"]))
        for clue in out.get("message_clues", []):
            click.echo(f"消息线索 · {clue['at']} · {clue['source']} · {', '.join(clue['tasks'])}")
        for doc in out.get("doc_links", []):
            click.echo(
                f"共同文档 · {doc.get('title') or doc['document']} · {', '.join(doc['tasks'])}"
            )
        footer({"lark_sources": out["sources"]})


def register(
    memory: click.Group,
    output: Callable[..., Any],
    window: Callable[..., Any],
    span: Callable[..., Any],
) -> None:
    @memory.group("lark")
    def group() -> None:
        """Read project notifications and manage local associations."""

    @group.command()
    @click.option("--project", required=True)
    @output
    def doctor(root: Path, project: str) -> Data:
        cfg = lark.config(root, project)
        if not cfg:
            return dict(configured=False)
        try:
            user = lark.identity(cfg)
        except lark.Failure as exc:
            return dict(configured=True, identity=str(exc))
        scopes = user.get("scope", "").split()
        return dict(
            configured=True,
            identity="user",
            groups=len(cfg["groups"]),
            meegle="disabled",
            im_search="search:message" in scopes,
            im_history="im:message:readonly" in scopes,
            wiki=any(s.startswith("wiki:") for s in scopes),
            document_search="search:docs:read" in scopes,
        )

    @group.command("project-sync")
    @click.option("--project", required=True)
    @click.option(
        "--issue", "issues", multiple=True, help="Visible issue number. Repeat to narrow scope."
    )
    @click.option("--login", is_flag=True, help="Open interactive login for one issue.")
    @click.option("--dry-run", is_flag=True, help="Read pages without saving snapshots.")
    @output
    def project_sync(
        root: Path, project: str, issues: tuple[str, ...], login: bool, dry_run: bool
    ) -> Data:
        """Read visible issue pages in an isolated Chrome profile (headless by default)."""
        return project_pages.sync(root, project, issues, login, dry_run)

    @group.command()
    @click.option("--project", required=True)
    @click.option("--dry-run", is_flag=True)
    @click.option("--from", "first")
    @click.option("--to", "last")
    @click.option("--days", type=click.IntRange(min=1))
    @output
    def sync(
        root: Path,
        project: str,
        dry_run: bool,
        first: str | None,
        last: str | None,
        days: int | None,
    ) -> Data:
        if not (first or last or days):
            return lark.sync(root, project, None, None, dry_run)
        a, b = span(first, last, days)
        return lark.sync(root, project, a, b, dry_run)

    @group.command()
    @click.option("--project", required=True)
    @click.option(
        "--with-wiki", is_flag=True, help="Resolve metadata of directly referenced Wiki nodes."
    )
    @output
    @window
    def rebuild(root: Path, start: date, end: date, project: str, with_wiki: bool) -> Data:
        """Index references for existing Git and Codex evidence."""
        return workitems.rebuild(root, project, start, end, with_wiki)

    def register_list(command: str) -> None:
        @group.command(command)
        @click.option("--project", required=True)
        @click.option("--from", "first")
        @click.option("--to", "last")
        @click.option("--days", type=click.IntRange(min=1))
        @click.option("--as-of")
        @click.option("--today", is_flag=True, help="Only explicit creation notices today.")
        @click.option("--type", "kind", type=click.Choice(["issue", "gnxq", "version"]))
        @click.option("--created", is_flag=True, help="Filter by creation instead of activity.")
        @output
        def listing(
            root: Path,
            project: str,
            first: str | None,
            last: str | None,
            days: int | None,
            as_of: str | None,
            today: bool,
            kind: str | None,
            created: bool,
        ) -> Data:
            if today:
                if first or last or days or as_of:
                    raise click.UsageError("Choose one time filter")
                first = date.today().isoformat()
            a, b = span(first, last, days) if first or last or days else (None, None)
            return workitems.listing(
                root,
                project,
                "issue" if command == "bugs" else kind,
                a,
                b,
                as_of,
                created or today,
                command == "review",
            )

    for name in ("bugs", "items", "review"):
        register_list(name)

    @group.command()
    @click.argument("item")
    @click.option("--as-of")
    @output
    def show(root: Path, item: str, as_of: str | None) -> Data:
        with store.connect(root / "memory.sqlite") as db:
            return dict(item_detail=workitems.show(db, root, item, as_of)[1])

    def register_edit(action: str) -> None:
        @group.command(action)
        @click.argument("item")
        @click.argument("task", required=action != "confirm")
        @output
        def change(root: Path, item: str, task: str | None) -> Data:
            if action == "confirm" and task:
                raise click.UsageError("Confirm accepts only an item")
            return workitems.edit(root, action, item, task or "")

    for name in ("confirm", "reject", "link"):
        register_edit(name)

    @group.command()
    @click.argument("change", type=int)
    @output
    def undo(root: Path, change: int) -> Data:
        return workitems.edit(root, "undo", change=change)
