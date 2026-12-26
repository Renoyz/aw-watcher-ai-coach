"""CLI for current-session analysis. No model or remote service is called."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any, BinaryIO, Callable

import click

from . import journal, semantic, store, topics
from .semantic import Data


def register(memory: click.Group, output: Callable[..., Any], window: Callable[..., Any]) -> None:
    project = click.option("--project", required=True)

    def exporter(cmd: str) -> None:
        @memory.command(
            cmd, help="Read scoped evidence or rank pairs. Use --json for session analysis."
        )
        @project
        @click.option(
            "--expand", is_flag=True, help="Re-read matching local turns and Git descriptions."
        )
        @click.option("--focus", help="Evidence ID. Include only its pairs or its neighborhood.")
        @click.option("--only", multiple=True, help="Evidence ID, repeat to restrict input.")
        @click.option(
            "--complete",
            metavar="ANCHOR",
            help="Include all existing relations and widen the window.",
        )
        @click.option("--changed-only", is_flag=True, help="Only new or changed evidence.")
        @click.option("--offset", type=click.IntRange(min=0), default=0)
        @click.option("--limit", type=click.IntRange(1, 500), default=None)
        @output
        @window
        def export(
            root: Path,
            start: date,
            end: date,
            project: str,
            expand: bool,
            focus: str | None,
            only: tuple[str, ...],
            complete: str | None,
            changed_only: bool,
            offset: int,
            limit: int | None,
        ) -> Data:
            with store.connect(root / "memory.sqlite") as db:
                snap = semantic.snapshot(db, root, project, end)
                if complete:
                    if cmd != "understand" or focus or changed_only:
                        raise click.UsageError("Use --complete with understand without filters")
                    prior = topics.previous(db, snap["info"]["id"], complete, end)
                    selected = set(only) | {complete} | set(prior.get("deps", {}))
                    if selected - snap["nodes"].keys() or snap["nodes"][complete]["type"] != "task":
                        raise click.UsageError("Missing anchor or prior evidence")
                    only = tuple(sorted(selected))
                    start = min(
                        start, *(date.fromisoformat(snap["nodes"][k]["at"][:10]) for k in selected)
                    )
                cached = topics.cached(db, snap["info"]["id"], end) if changed_only else set()
                decisions = topics.actions(db, snap["info"]["id"])
                veto = topics.rejections(db, snap["info"]["id"])
            if limit is None:
                limit = max(len(only), 25) if cmd == "understand" else 25
            header = dict(
                project=project,
                start=start.isoformat(),
                end=end.isoformat(),
                version=semantic.VERSION,
                expanded=expand,
            )
            nodes = semantic.window(snap, start, end, False, only)
            if focus is not None and focus not in nodes:
                raise click.UsageError("Unknown focus ID")
            changed = {k for k, v in nodes.items() if v["ref"] not in cached}
            if cmd == "understand":
                if focus is not None:
                    near = {focus}
                    for pair in semantic.match(snap, nodes):
                        group = {pair["anchor"], pair["target"]}
                        if focus in group:
                            near.update(group)
                    changed.intersection_update(near)
                nodes = {k: v for k, v in nodes.items() if k in changed}
                ids = sorted(nodes, key=lambda k: (nodes[k]["at"], k), reverse=True)[
                    offset : offset + limit
                ]
                rows = semantic.window(snap, start, end, expand, ids) if ids else {}
                return dict(
                    header=header,
                    total=len(nodes),
                    next_offset=offset + limit if offset + limit < len(nodes) else None,
                    nodes=[rows[k] for k in ids],
                    terms=snap["aliases"],
                )
            if expand:
                nodes = semantic.window(snap, start, end, True, only)
            pairs = [
                p
                for p in semantic.match(snap, nodes)
                if (focus is None or focus in (p["anchor"], p["target"]))
                and changed.intersection((p["anchor"], p["target"]))
            ]
            for pair in pairs:
                key = topics.pair_key(pair["anchor"], pair["target"])
                pair["human"] = decisions.get(key)
                pair["rejected"] = key in veto
            return dict(
                header=header,
                total=len(pairs),
                next_offset=offset + limit if offset + limit < len(pairs) else None,
                pairs=pairs[offset : offset + limit],
            )

    exporter("match")
    exporter("understand")

    @memory.command("import-analysis")
    @project
    @click.argument("file", type=click.File("rb"))
    @click.option("--dry-run", is_flag=True, help="Preview the exact replacement without writes.")
    @click.option("--expect", help="Token from the preview of this packet.")
    @click.option("--rebuild-stale", is_flag=True, help="Revalidate visible revised evidence.")
    @click.option("--allow-remove", is_flag=True, help="Allow the previewed removals only.")
    @output
    def ingest(
        root: Path,
        project: str,
        file: BinaryIO,
        dry_run: bool,
        expect: str | None,
        allow_remove: bool,
        rebuild_stale: bool,
    ) -> Data:
        """Validate a complete JSON packet from FILE or stdin (-)."""
        return topics.ingest(
            root,
            project,
            file.read(2000001),
            dry_run=dry_run,
            expect=expect,
            allow_remove=allow_remove,
            rebuild_stale=rebuild_stale,
        )

    def read(root: Path, name: str, day: str | None, detail: bool = False) -> Data:
        journal.cutoff(day)
        with store.connect(root / "memory.sqlite") as db:
            return topics.projections(
                db, root, name, date.fromisoformat(day) if day else date.today(), detail
            )

    def listing(cmd: str) -> None:
        @memory.command(cmd, help="Show current research topics or unfinished topics.")
        @project
        @click.option("--as-of")
        @output
        def show(root: Path, project: str, as_of: str | None) -> Data:
            data = read(root, project, as_of)
            rows = [t for t in data["topics"] if cmd == "topics" or t["state"] != "done"]
            return dict(topics=rows, total=len(rows), unavailable=data["unavailable"])

    listing("topics")
    listing("pending")

    @memory.command()
    @project
    @click.argument("topic_id")
    @click.option("--as-of")
    @output
    def trace(root: Path, project: str, topic_id: str, as_of: str | None) -> Data:
        """Show timeline by topic ID or unambiguous member ID."""
        rows = [
            t
            for t in read(root, project, as_of, True)["topics"]
            if topic_id == t["id"] or topic_id in t["members"]
        ]
        if len(rows) != 1:
            raise ValueError("Unknown, stale or ambiguous topic")
        return dict(rows[0])

    @memory.command()
    @project
    @click.option("--as-of")
    @click.option("--metrics", is_flag=True)
    @click.option("--pair", nargs=2)
    @click.option("--label", type=click.Choice(topics.LABELS))
    @click.option("--undo", type=int)
    @click.option("--rollback", type=int)
    @output
    def review(
        root: Path,
        project: str,
        as_of: str | None,
        metrics: bool,
        pair: tuple[str, str] | None,
        label: str | None,
        undo: int | None,
        rollback: int | None,
    ) -> Data:
        """List decisions, label a pair, undo feedback, or revoke an analysis batch."""
        if metrics:
            if as_of or label or pair or undo is not None or rollback is not None:
                raise click.UsageError("Use --metrics alone")
            with store.connect(root / "memory.sqlite") as db:
                return topics.metrics(db, root, project)
        if label or pair or undo is not None or rollback is not None:
            if (
                as_of
                or bool(pair) != bool(label)
                or sum([bool(pair), undo is not None, rollback is not None]) != 1
            ):
                raise click.UsageError("Choose --pair with --label, --undo, or --rollback")
            return topics.feedback(root, project, pair, label, undo, rollback)
        data = read(root, project, as_of)
        return dict(pairs=data["pairs"], total=len(data["pairs"]), unavailable=data["unavailable"])


def short(key: str) -> str:
    if key.startswith("git:"):
        return "候选提交 " + key.rsplit(":", 1)[-1][:12]
    return key


def render(data: Data) -> None:
    if data.get("topic_error") or data.get("unavailable"):
        click.echo("部分专题已隐藏，请核对来源权限或重新分析")
    if "topics" in data:
        click.echo(f"\n## 研发专题 · {len(data['topics'])}")
    for t in data.get("topics", [data] if "timeline" in data else []):
        state = {"blocked": "验证受阻", "done": "本地已完成", "open": "进行中"}[t["state"]]
        click.echo(f"{t['title']} [{t['id']}] · {t['kind']} · {t['module']} · {state}")
        click.echo(f"  {t['goal']} · 批次 {t['batch']} · 截至 {t['as_of']}")
        click.echo("  专题证据 · " + ", ".join(map(short, t["members"])))
        if t["needs_refresh"]:
            click.echo("  证据有更新，AI 概括待刷新")
        if t["ai_progress"]:
            click.echo("  AI 概括 · " + t["ai_progress"])
        if t["gaps"]:
            click.echo("  核对项 · " + "、".join(t["gaps"]))
        if t["ai_next"]:
            click.echo("  AI 建议 · " + t["ai_next"])
        for n in t["notices"]:
            click.echo(
                f"  通知 · {n['item']} · {n['status'] or '未知'} · 复测 {n['retest'] or '未知'}"
            )
    for e in data.get("timeline", []):
        click.echo(f"{e['at']} · {e['kind']} · {e['excerpt']} [{short(e['id'])}]")
    for x in data.get("tasks", []) if "timeline" in data else []:
        click.echo(f"{x['id']} · 正式版本 {x['version'] or '未知'} · {x['gap']}")
        click.echo(
            "  验证范围 · " + ", ".join(f"{k}={v}" for k, v in data["checks"][x["id"]].items())
        )
        for k, v in x["verification"].items():
            click.echo(f"  {k} · {v['result']} [{v['source']}]")
    for p in data.get("pairs", []):
        click.echo(
            f"{p['anchor']} → {short(p['target'])} · {p.get('relation', '候选')} · "
            f"{p.get('reason') or ', '.join(p['reasons'])}"
        )
        if p.get("human"):
            click.echo("  人工标注 · " + p["human"])
        if p.get("conflict"):
            click.echo("  冲突 · " + p["conflict"])
