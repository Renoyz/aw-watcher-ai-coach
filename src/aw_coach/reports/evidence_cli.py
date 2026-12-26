"""Explicit read, apply and recovery commands for the daily skill."""

from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path

import click

from aw_coach.config import load_config
from aw_coach.reports.analysis import upsert_analysis
from aw_coach.reports.evidence import collect
from aw_coach.reports.service import ReportService
from aw_coach.storage import ReportVersionConflict, Storage

_ERRORS = (ValueError, OSError, sqlite3.Error, RuntimeError)


@click.group()
def evidence() -> None:
    """Read local evidence without generating a report or writing caches."""


@evidence.command("daily")
@click.argument("day")
@click.option("--offline", is_flag=True, help="Only local AW and read-only SQLite (always on).")
@click.option("--json", "as_json", is_flag=True, help="Print JSON (default).")
def daily(day: str, offline: bool, as_json: bool) -> None:
    """Export one local date as sanitized JSON."""
    try:
        snapshot = collect(load_config(readonly=True), date.fromisoformat(day))
        click.echo(json.dumps(snapshot.packet, ensure_ascii=False, indent=None if as_json else 2))
    except _ERRORS as exc:
        raise click.ClickException(str(exc)) from exc


@evidence.command("quality")
@click.argument("day")
@click.option("--json", "as_json", is_flag=True)
def quality(day: str, as_json: bool) -> None:
    """Inspect coverage and gaps without exposing activity titles."""
    try:
        packet = collect(load_config(readonly=True), date.fromisoformat(day)).packet
        output = {
            k: packet.get(k)
            for k in ("date", "cutoff", "usable", "issues", "effective_seconds", "quality")
        }
        click.echo(json.dumps(output, ensure_ascii=False, indent=None if as_json else 2))
    except _ERRORS as exc:
        raise click.ClickException(str(exc)) from exc


@evidence.command("trends")
@click.option("--days", type=click.Choice(["7", "30"]), default="7")
@click.option("--as-of", default=lambda: date.today().isoformat())
@click.option("--project", default="")
@click.option("--json", "as_json", is_flag=True)
def activity_trends(days: str, as_of: str, project: str, as_json: bool) -> None:
    """Compare two equal periods of local evidence, retaining missing days."""
    from aw_coach.reports.trends import trends

    try:
        result = trends(load_config(readonly=True), date.fromisoformat(as_of), int(days), project)
        click.echo(json.dumps(result, ensure_ascii=False, indent=None if as_json else 2))
    except _ERRORS as exc:
        raise click.ClickException(str(exc)) from exc


@click.command("apply-analysis")
@click.argument("day")
@click.option(
    "--snapshot", required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path)
)
@click.option(
    "--analysis-file", required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path)
)
@click.option("--dry-run", is_flag=True, help="Validate a draft without writes.")
def apply_analysis(day: str, snapshot: Path, analysis_file: Path, dry_run: bool) -> None:
    """Commit the new report and its analysis as one checked revision."""
    try:
        config = load_config(readonly=True)
        target = date.fromisoformat(day)
        prior = json.loads(snapshot.read_text(encoding="utf-8"))
        if (
            not isinstance(prior, dict)
            or prior.get("date") != day
            or not prior.get("usable")
            or not isinstance(prior.get("cutoff"), str)
        ):
            raise ValueError("A usable snapshot of the requested day is required")
        body = analysis_file.read_text(encoding="utf-8")
        data = collect(config, target, cutoff=prior["cutoff"])
        if data.packet != prior:
            raise ReportVersionConflict(data.packet["document"])
        if prior["document"]["external_edit"]:
            raise ValueError("Markdown has independent changes. Review the export first.")
        draft = ReportService.compose_daily(
            data.previous, data.markdown, prior["fingerprint"], body
        )
        if dry_run:
            click.echo(draft, nl=False)
            return
        with Storage(config.db_path) as db:
            service = ReportService(config, db)
            doc = service.save_analysis(
                period_start=target,
                content_md=data.markdown,
                facts=data.facts,
                source_fingerprint=prior["fingerprint"],
                analysis=body,
                expected=prior["document"],
            )
            candidate = doc.get("candidate_revision")
            saved = db.get_report_revision(doc["id"], candidate or doc["current_revision"])
            if (
                not saved
                or saved["source_fingerprint"] != prior["fingerprint"]
                or saved["content_md"] != draft
                or upsert_analysis(saved["content_md"], body) != saved["content_md"]
            ):
                raise RuntimeError("Could not verify saved analysis")
            click.echo(
                json.dumps(
                    dict(
                        id=doc["id"],
                        version=doc["version"],
                        revision=saved["revision"],
                        candidate=bool(candidate),
                        export=str(service.export_path("daily", target)),
                    ),
                    ensure_ascii=False,
                )
            )
    except ReportVersionConflict as exc:
        raise click.ClickException(
            "Conflict. Read fresh evidence and regenerate the analysis."
        ) from exc
    except _ERRORS as exc:
        raise click.ClickException(str(exc)) from exc


@click.command("export-daily")
@click.argument("day")
@click.option("--expect-file", required=True, help="Current export_digest from evidence daily.")
def export_daily(day: str, expect_file: str) -> None:
    """Retry a failed export when the disk copy is a known revision or missing."""
    try:
        config = load_config(readonly=True)
        with Storage(config.db_path, readonly=True) as db:
            click.echo(
                ReportService(config, db).reexport_daily(date.fromisoformat(day), expect_file)
            )
    except _ERRORS as exc:
        raise click.ClickException(str(exc)) from exc
