"""Privacy-safe cleanup of URLs in coach-derived SQLite records."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass
from typing import Dict, Tuple
from urllib.parse import urlsplit

from aw_coach.collector import sanitize_web_url

_URL_RE = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)

# Raw ActivityWatch buckets are deliberately absent.  These are all local,
# reproducible coach-derived records. message_feed.detail_url is also absent:
# its localhost token authenticates the dashboard link and must remain intact.
DERIVED_TEXT_FIELDS: Tuple[Tuple[str, str], ...] = (
    ("batch_queue", "url"),
    ("scheduler_state", "value"),
    ("state_snapshots", "state_json"),
    ("task_sessions", "evidence_json"),
    ("task_sessions", "source_json"),
    ("daily_insights", "body"),
    ("daily_insights", "evidence_json"),
    ("inbox", "evidence"),
    ("work_content_items", "summary"),
    ("work_content_items", "evidence_json"),
    ("screenshot_events", "ocr_text"),
    ("screenshot_events", "vision_json"),
    ("report_documents", "content_md"),
    ("report_documents", "facts_json"),
    ("report_revisions", "content_md"),
    ("report_revisions", "facts_json"),
)


@dataclass(frozen=True)
class UrlScrubResult:
    scanned_rows: int
    changed_rows: int
    changed_urls: int
    by_field: Dict[str, int]


def _is_dashboard_url(url: str) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return host in {"localhost", "127.0.0.1", "::1"}


def scrub_text_urls(value: str) -> Tuple[str, int]:
    """Sanitize external URLs in arbitrary text, preserving local dashboard links."""
    count = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal count
        original = match.group(0)
        if _is_dashboard_url(original):
            return original
        # Avoid consuming common sentence/JSON punctuation into the URL.
        core = original.rstrip(".,;:)]}")
        suffix = original[len(core) :]
        sanitized = sanitize_web_url(core)
        if sanitized and sanitized != core:
            count += 1
            return sanitized + suffix
        return original

    return _URL_RE.sub(replace, value), count


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}


def scrub_derived_urls(
    connection: sqlite3.Connection,
    *,
    apply: bool = False,
    manage_transaction: bool = True,
) -> UrlScrubResult:
    """Scan or idempotently scrub external URL secrets from derived data."""
    scanned_rows = changed_rows = changed_urls = 0
    by_field: Dict[str, int] = {}
    if apply and manage_transaction:
        connection.execute("BEGIN IMMEDIATE")
    try:
        tables: Dict[str, set[str]] = {}
        for table, column in DERIVED_TEXT_FIELDS:
            columns = tables.setdefault(table, _table_columns(connection, table))
            if column not in columns:
                continue
            rows = connection.execute(
                f'SELECT rowid, "{column}" FROM "{table}" WHERE "{column}" LIKE \'%http%\''
            ).fetchall()
            for rowid, raw in rows:
                scanned_rows += 1
                if not isinstance(raw, str) or not raw:
                    continue
                cleaned, url_count = scrub_text_urls(raw)
                if not url_count or cleaned == raw:
                    continue
                changed_rows += 1
                changed_urls += url_count
                key = f"{table}.{column}"
                by_field[key] = by_field.get(key, 0) + url_count
                if apply:
                    connection.execute(
                        f'UPDATE "{table}" SET "{column}" = ? WHERE rowid = ?',
                        (cleaned, rowid),
                    )
        if apply and manage_transaction:
            connection.commit()
    except Exception:
        if apply and manage_transaction:
            connection.rollback()
        raise
    return UrlScrubResult(scanned_rows, changed_rows, changed_urls, by_field)
