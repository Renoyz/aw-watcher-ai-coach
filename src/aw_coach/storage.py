"""SQLite local state management - corrections, cost log, batch queue."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import date, datetime, time, timedelta, timezone
from os import PathLike
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from aw_coach.private_permissions import (
    PermissionStatus,
    ensure_private_data_directory,
    ensure_private_path,
)
from aw_coach.task_models import TaskSession, WorkContent, stable_session_uid, task_local_date
from aw_coach.time_utils import now_local_iso, parse_stored_timestamp

SCHEMA_VERSION = 23

INBOX_STATUSES = frozenset({"open", "accepted", "dismissed", "expired"})
MESSAGE_STATUSES = frozenset({"unread", "read"})
INBOX_EXPIRY_DAYS = {
    "task_confirm": 7,
    "summary": 30,
    "morning_brief": 30,
    "daily_report": 30,
}


class ReportVersionConflict(RuntimeError):
    """Raised when a report edit was based on a stale document version."""

    def __init__(self, current: Dict[str, Any]):
        super().__init__("report document has changed")
        self.current = current


class Storage:
    def __init__(self, db_path: Path, *, readonly: bool = False):
        if not isinstance(db_path, (str, PathLike)):
            raise TypeError(
                f"db_path must be a filesystem path, got {type(db_path).__name__}"
            )
        db_path = Path(db_path)
        self.db_path = db_path
        self._closed = False
        self._readonly = readonly
        if readonly:
            if not db_path.exists():
                raise FileNotFoundError(f"Database does not exist: {db_path}")
            uri = db_path.resolve().as_uri() + "?mode=ro"
            self._conn = sqlite3.connect(uri, uri=True)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA busy_timeout=5000")
            return

        db_path.parent.mkdir(parents=True, exist_ok=True)
        self.permission_statuses: List[Tuple[Path, PermissionStatus]] = [
            (db_path.parent, ensure_private_data_directory(db_path.parent))
        ]
        existed = db_path.exists() and db_path.stat().st_size > 0
        self._conn = sqlite3.connect(str(db_path))
        self.permission_statuses.append((db_path, ensure_private_path(db_path)))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=5000")
        try:
            self._migrate(existed=existed)
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._run_startup_maintenance()
            self._secure_database_files()
        except Exception:
            self._conn.close()
            self._closed = True
            raise

    def _migrate(self, *, existed: bool) -> None:
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError(
                f"Database schema {version} is newer than supported schema "
                f"{SCHEMA_VERSION}"
            )
        if existed and version < SCHEMA_VERSION:
            self._backup_before_migration(version)

        if version < 1:
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS cost_log (
                    id INTEGER PRIMARY KEY,
                    timestamp TEXT NOT NULL DEFAULT (datetime('now')),
                    model TEXT NOT NULL,
                    input_tokens INTEGER NOT NULL,
                    output_tokens INTEGER NOT NULL,
                    cost_usd REAL NOT NULL,
                    operation TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS batch_queue (
                    id INTEGER PRIMARY KEY,
                    slice_start TEXT NOT NULL,
                    slice_end TEXT NOT NULL,
                    app TEXT NOT NULL,
                    title TEXT NOT NULL,
                    url TEXT,
                    rule_confidence REAL NOT NULL,
                    processed INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                CREATE TABLE IF NOT EXISTS corrections (
                    id INTEGER PRIMARY KEY,
                    timestamp TEXT NOT NULL,
                    app TEXT NOT NULL,
                    title TEXT NOT NULL,
                    original_type TEXT NOT NULL,
                    corrected_type TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                PRAGMA user_version = 1;
            """)

        if version < 2:
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS scheduler_state (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                PRAGMA user_version = 2;
            """)

        if version < 3:
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS rule_suggestion_decisions (
                    id INTEGER PRIMARY KEY,
                    app TEXT NOT NULL,
                    corrected_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    rule_name TEXT,
                    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                    UNIQUE(app, corrected_type)
                );
                PRAGMA user_version = 3;
            """)

        if version < 4:
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS state_snapshots (
                    id INTEGER PRIMARY KEY,
                    timestamp TEXT NOT NULL DEFAULT (datetime('now')),
                    state_json TEXT NOT NULL,
                    change_reason TEXT NOT NULL DEFAULT 'first_run'
                );
                CREATE INDEX IF NOT EXISTS idx_state_time ON state_snapshots(timestamp);
                PRAGMA user_version = 4;
            """)

        if version < 5:
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS inbox (
                    id INTEGER PRIMARY KEY,
                    timestamp TEXT NOT NULL DEFAULT (datetime('now')),
                    signal_type TEXT NOT NULL,
                    severity REAL NOT NULL,
                    evidence TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    dismissed INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_inbox_time ON inbox(timestamp);
                PRAGMA user_version = 5;
            """)

        if version < 6:
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS task_sessions (
                    id INTEGER PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    label TEXT NOT NULL,
                    project TEXT,
                    intent TEXT NOT NULL DEFAULT 'unknown',
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    accumulated_sec REAL NOT NULL DEFAULT 0,
                    modes_json TEXT NOT NULL DEFAULT '[]',
                    blockers_json TEXT NOT NULL DEFAULT '[]',
                    outcome TEXT NOT NULL DEFAULT 'in_progress',
                    confidence REAL NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_task_sessions_started ON task_sessions(started_at);
                CREATE TABLE IF NOT EXISTS task_daily_summary (
                    date TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    label TEXT NOT NULL,
                    total_sec REAL NOT NULL DEFAULT 0,
                    PRIMARY KEY (date, task_id)
                );
                PRAGMA user_version = 6;
            """)

        if version < 7:
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS delivery_log (
                    id INTEGER PRIMARY KEY,
                    timestamp TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_delivery_log_time
                    ON delivery_log(timestamp);
                CREATE INDEX IF NOT EXISTS idx_delivery_log_kind
                    ON delivery_log(kind, status);
                PRAGMA user_version = 7;
            """)

        if version < 8:
            self._migrate_task_session_ledger()
            self._conn.execute("PRAGMA user_version = 8")

        if version < 9:
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS daily_insights (
                    id INTEGER PRIMARY KEY,
                    date TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    evidence_json TEXT NOT NULL DEFAULT '[]',
                    suggestion TEXT NOT NULL DEFAULT '',
                    severity REAL NOT NULL DEFAULT 0,
                    confidence REAL NOT NULL DEFAULT 0,
                    source_version INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL DEFAULT (datetime('now')),
                    UNIQUE(date, kind, title)
                );
                CREATE INDEX IF NOT EXISTS idx_daily_insights_date
                    ON daily_insights(date);
                PRAGMA user_version = 9;
            """)

        # Versions 10-11 existed in an installed pre-release and added
        # screenshot metadata outside this repository.  Use v12 for this
        # migration so those databases are upgraded instead of rejected.
        if version < 12:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                locked_version = self._conn.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                if locked_version > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Database schema {locked_version} is newer than supported "
                        f"schema {SCHEMA_VERSION}"
                    )
                if locked_version < 12:
                    self._migrate_privacy_and_identity()
                    self._conn.execute("PRAGMA user_version = 12")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

        if version < 13:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                locked_version = self._conn.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                if locked_version > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Database schema {locked_version} is newer than supported "
                        f"schema {SCHEMA_VERSION}"
                    )
                if locked_version < 13:
                    self._migrate_runtime_stability()
                    self._conn.execute("PRAGMA user_version = 13")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        if version < 14:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                locked_version = self._conn.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                if locked_version > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Database schema {locked_version} is newer than supported "
                        f"schema {SCHEMA_VERSION}"
                    )
                if locked_version < 14:
                    self._migrate_work_content()
                    self._conn.execute("PRAGMA user_version = 14")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        # Run unconditionally: _migrate_work_content is idempotent and also
        # repairs partial tables left by early development builds that had
        # already advanced user_version.
        self._migrate_work_content()

        if version < 15:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                locked_version = self._conn.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                if locked_version > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Database schema {locked_version} is newer than supported "
                        f"schema {SCHEMA_VERSION}"
                    )
                if locked_version < 15:
                    self._migrate_action_center()
                    self._conn.execute("PRAGMA user_version = 15")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

        if version < 16:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                locked_version = self._conn.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                if locked_version > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Database schema {locked_version} is newer than supported "
                        f"schema {SCHEMA_VERSION}"
                    )
                if locked_version < 16:
                    self._migrate_visual_timeline()
                    self._conn.execute("PRAGMA user_version = 16")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

        if version < 17:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                locked_version = self._conn.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                if locked_version > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Database schema {locked_version} is newer than supported "
                        f"schema {SCHEMA_VERSION}"
                    )
                if locked_version < 17:
                    self._migrate_visual_request_diagnostics()
                    self._conn.execute("PRAGMA user_version = 17")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

        if version < 18:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                locked_version = self._conn.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                if locked_version > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Database schema {locked_version} is newer than supported "
                        f"schema {SCHEMA_VERSION}"
                    )
                if locked_version < 18:
                    self._add_column_if_missing(
                        "daily_insights",
                        "source_fingerprint",
                        "TEXT NOT NULL DEFAULT ''",
                    )
                    self._conn.execute("PRAGMA user_version = 18")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

        if version < 19:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                locked_version = self._conn.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                if locked_version > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Database schema {locked_version} is newer than supported "
                        f"schema {SCHEMA_VERSION}"
                    )
                if locked_version < 19:
                    self._add_column_if_missing(
                        "work_content_items",
                        "source_fingerprint",
                        "TEXT NOT NULL DEFAULT ''",
                    )
                    self._conn.execute("PRAGMA user_version = 19")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        if version < 20:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                locked_version = self._conn.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                if locked_version > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Database schema {locked_version} is newer than supported "
                        f"schema {SCHEMA_VERSION}"
                    )
                if locked_version < 20:
                    self._migrate_report_documents()
                    self._conn.execute("PRAGMA user_version = 20")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        if version < 21:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                self._add_column_if_missing(
                    "screenshot_events", "vision_input_tokens", "INTEGER NOT NULL DEFAULT 0"
                )
                self._add_column_if_missing(
                    "screenshot_events", "vision_output_tokens", "INTEGER NOT NULL DEFAULT 0"
                )
                self._conn.execute("PRAGMA user_version = 21")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        if version < 22:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                locked_version = self._conn.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                if locked_version > SCHEMA_VERSION:
                    raise RuntimeError(
                        f"Database schema {locked_version} is newer than supported "
                        f"schema {SCHEMA_VERSION}"
                    )
                if locked_version < 22:
                    from aw_coach.privacy_urls import scrub_derived_urls

                    scrub_derived_urls(
                        self._conn,
                        apply=True,
                        manage_transaction=False,
                    )
                    self._conn.execute("PRAGMA user_version = 22")
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        self._conn.commit()
        if version < 23:
            with self._conn:
                self._conn.execute("BEGIN IMMEDIATE")
                locked = self._conn.execute("PRAGMA user_version").fetchone()[0]
                if locked > SCHEMA_VERSION:
                    raise RuntimeError("Database schema is newer than supported")
                if locked < 23:
                    self._conn.execute("""CREATE TABLE IF NOT EXISTS task_confirmations(
                        session_uid TEXT PRIMARY KEY, local_date TEXT NOT NULL,
                        task_id TEXT NOT NULL,
                        label TEXT NOT NULL, started_at TEXT NOT NULL, ended_at TEXT,
                        confirmed_at TEXT NOT NULL)""")
                    self._conn.execute("CREATE INDEX IF NOT EXISTS confirmation_day "
                                       "ON task_confirmations(local_date)")
                    self._conn.execute("""CREATE TABLE IF NOT EXISTS cost_reservations(
                        id TEXT PRIMARY KEY, model TEXT NOT NULL, operation TEXT NOT NULL,
                        created TEXT NOT NULL, estimate REAL NOT NULL CHECK(estimate>=0),
                        state TEXT NOT NULL, actual REAL)""")
                    self._conn.execute("CREATE INDEX IF NOT EXISTS budget_active "
                                       "ON cost_reservations(state,created)")
                    for row in self._legacy_confirmations():
                        self._store_confirmation(row)
                    self._conn.execute("PRAGMA user_version = 23")

    def _legacy_confirmations(self, day: Optional[str] = None) -> List[Dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM task_sessions" + (" WHERE local_date=?" if day else ""),
            (day,) if day else (),
        )
        confirmed = []
        for row in rows:
            if row["session_uid"] and self._safe_json_dict(row["source_json"]).get(
                "user_confirmed"
            ):
                confirmed.append(dict(row))
        return confirmed

    def _store_confirmation(self, row: Dict[str, Any]) -> None:
        self._conn.execute(
            """INSERT OR REPLACE INTO task_confirmations
                (session_uid,local_date,task_id,label,started_at,ended_at,confirmed_at)
                VALUES(?,?,?,?,?,?,?)""",
            (row["session_uid"], row["local_date"], row["task_id"], row["label"],
             row["started_at"], row["ended_at"], now_local_iso()),
        )

    def confirmations(self, day: str) -> List[Dict[str, Any]]:
        if not self._table_exists("task_confirmations"):
            return self._legacy_confirmations(day)
        return [dict(row) for row in self._conn.execute(
            "SELECT * FROM task_confirmations WHERE local_date=? ORDER BY started_at,session_uid",
            (day,),
        )]

    def confirm_active(self, uid: str, label: str) -> str:
        from aw_coach.task_models import TaskEvidence
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            active = self.get_active_task_session()
            if not active or active["session_uid"] != uid:
                raise ValueError("Active session changed. Check the current task again.")
            task = TaskSession.from_dict(active)
            task.label = label
            task.confidence = 1.0
            task.source["user_confirmed"] = True
            task.evidence = [e for e in task.evidence if e.source != "user_confirmation"]
            task.evidence.append(TaskEvidence("user_confirmation", label, 1.0))
            self._store_confirmation(task.to_dict())
            self._upsert_task_session_no_commit(task)
            self._rebuild_task_daily_summary_no_commit(
                task.local_date or task_local_date(task.started_at)
            )
            return task.task_id

    def _migrate_report_documents(self) -> None:
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS report_documents (
                id INTEGER PRIMARY KEY,
                report_key TEXT NOT NULL UNIQUE,
                kind TEXT NOT NULL,
                period_start TEXT NOT NULL,
                period_end TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'final',
                content_md TEXT NOT NULL,
                facts_json TEXT NOT NULL DEFAULT '[]',
                source_fingerprint TEXT NOT NULL DEFAULT '',
                current_revision INTEGER NOT NULL DEFAULT 1,
                version INTEGER NOT NULL DEFAULT 1,
                current_origin TEXT NOT NULL DEFAULT 'generated',
                candidate_revision INTEGER,
                update_available INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE INDEX IF NOT EXISTS idx_report_documents_period
                ON report_documents(kind, period_start DESC);
            CREATE TABLE IF NOT EXISTS report_revisions (
                id INTEGER PRIMARY KEY,
                report_id INTEGER NOT NULL,
                revision INTEGER NOT NULL,
                origin TEXT NOT NULL,
                content_md TEXT NOT NULL,
                facts_json TEXT NOT NULL DEFAULT '[]',
                source_fingerprint TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(report_id, revision),
                FOREIGN KEY(report_id) REFERENCES report_documents(id)
            );
            CREATE INDEX IF NOT EXISTS idx_report_revisions_report
                ON report_revisions(report_id, revision DESC);
        """)

    def _migrate_work_content(self) -> None:
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS work_content_items (
                id INTEGER PRIMARY KEY,
                date TEXT NOT NULL,
                task_id TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                project TEXT,
                started_at TEXT NOT NULL,
                ended_at TEXT NOT NULL,
                duration_sec REAL NOT NULL DEFAULT 0,
                intent TEXT NOT NULL DEFAULT 'unknown',
                summary TEXT NOT NULL DEFAULT '',
                outcome TEXT NOT NULL DEFAULT 'in_progress',
                next_step TEXT NOT NULL DEFAULT '',
                confidence REAL NOT NULL DEFAULT 0,
                evidence_json TEXT NOT NULL DEFAULT '[]',
                source_version INTEGER NOT NULL DEFAULT 1,
                source_event_count INTEGER NOT NULL DEFAULT 0,
                source_event_max_id INTEGER NOT NULL DEFAULT 0,
                source_fingerprint TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                UNIQUE(date, task_id, started_at)
            );
            CREATE INDEX IF NOT EXISTS idx_work_content_date
                ON work_content_items(date, started_at);
        """)
        # Early development builds could create work_content_items with a
        # partial column set while already advancing user_version to 14, which
        # makes CREATE TABLE IF NOT EXISTS a no-op. Repair in place.
        self._add_column_if_missing(
            "work_content_items", "source_event_count", "INTEGER NOT NULL DEFAULT 0"
        )
        self._add_column_if_missing(
            "work_content_items", "source_event_max_id", "INTEGER NOT NULL DEFAULT 0"
        )
        self._add_column_if_missing(
            "work_content_items", "source_fingerprint", "TEXT NOT NULL DEFAULT ''"
        )

    def _backup_before_migration(self, version: int) -> None:
        """Create a consistent SQLite backup before a destructive migration."""
        self._assert_database_integrity(self._conn, "source database")
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup_path = self.db_path.with_name(
            f"{self.db_path.name}.bak-v{version}-{stamp}"
        )
        backup = sqlite3.connect(str(backup_path))
        self.permission_statuses.append((backup_path, ensure_private_path(backup_path)))
        try:
            self._conn.backup(backup)
            # SQLite backup copies the source journal-mode header.  Convert the
            # standalone backup back to DELETE mode so it does not depend on
            # empty -wal/-shm sidecars when restored later.
            backup.execute("PRAGMA journal_mode=DELETE")
            backup.commit()
            self._assert_database_integrity(backup, "migration backup")
        except Exception:
            backup.close()
            backup_path.unlink(missing_ok=True)
            raise
        finally:
            try:
                backup.close()
            except Exception:
                pass
        self.permission_statuses.append((backup_path, ensure_private_path(backup_path)))

    def create_backup(self, label: str = "manual") -> Path:
        """Create and verify an online SQLite backup, returning its path."""
        safe_label = "".join(
            char if char.isalnum() or char in {"-", "_"} else "-"
            for char in label
        ).strip("-") or "manual"
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        backup_path = self.db_path.with_name(
            f"{self.db_path.name}.bak-{safe_label}-{stamp}"
        )
        backup = sqlite3.connect(str(backup_path))
        try:
            self._conn.backup(backup)
            backup.execute("PRAGMA journal_mode=DELETE")
            backup.commit()
            self._assert_database_integrity(backup, "manual backup")
        except Exception:
            backup.close()
            backup_path.unlink(missing_ok=True)
            raise
        finally:
            try:
                backup.close()
            except Exception:
                pass
        os.chmod(backup_path, 0o600)
        return backup_path

    @staticmethod
    def _assert_database_integrity(connection: sqlite3.Connection, label: str) -> None:
        rows = connection.execute("PRAGMA quick_check").fetchall()
        messages = [str(row[0]) for row in rows]
        if messages != ["ok"]:
            detail = "; ".join(messages[:3]) or "no result"
            raise RuntimeError(f"{label} failed SQLite quick_check: {detail}")

    def _secure_database_files(self) -> None:
        """Restrict the database and SQLite sidecars to the current user."""
        for path in (
            self.db_path,
            self.db_path.with_name(f"{self.db_path.name}-wal"),
            self.db_path.with_name(f"{self.db_path.name}-shm"),
        ):
            if path.exists():
                self.permission_statuses.append((path, ensure_private_path(path)))

    def _table_columns(self, table: str) -> set[str]:
        rows = self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {row["name"] for row in rows}

    def _table_exists(self, table: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table,),
        ).fetchone()
        return row is not None

    def _add_column_if_missing(self, table: str, name: str, definition: str) -> None:
        if name not in self._table_columns(table):
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

    def _migrate_visual_timeline(self) -> None:
        self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS stage_annotations (
                stage_key TEXT PRIMARY KEY,
                local_date TEXT NOT NULL,
                is_key INTEGER NOT NULL DEFAULT 0,
                corrected_type TEXT,
                version INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            );
            CREATE INDEX IF NOT EXISTS idx_stage_annotations_date
                ON stage_annotations(local_date);
            CREATE TABLE IF NOT EXISTS stage_correction_actions (
                id INTEGER PRIMARY KEY,
                stage_key TEXT NOT NULL,
                local_date TEXT NOT NULL,
                scope TEXT NOT NULL,
                original_type TEXT NOT NULL,
                corrected_type TEXT NOT NULL,
                affected_keys_json TEXT NOT NULL DEFAULT '[]',
                previous_json TEXT NOT NULL DEFAULT '{}',
                linked_inbox_id INTEGER,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                undone_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_stage_correction_actions_stage
                ON stage_correction_actions(stage_key, status);
        """)

    def _migrate_visual_request_diagnostics(self) -> None:
        if not self._table_exists("screenshot_events"):
            return
        for name, definition in (
            ("vision_error_code", "TEXT NOT NULL DEFAULT ''"),
            ("vision_http_status", "INTEGER"),
            ("vision_latency_ms", "INTEGER"),
            ("vision_request_id", "TEXT NOT NULL DEFAULT ''"),
        ):
            self._add_column_if_missing("screenshot_events", name, definition)

    def _migrate_task_session_ledger(self) -> None:
        self._add_column_if_missing("task_sessions", "session_uid", "TEXT")
        self._add_column_if_missing(
            "task_sessions",
            "updated_at",
            "TEXT NOT NULL DEFAULT ''",
        )
        self._add_column_if_missing(
            "task_sessions",
            "evidence_json",
            "TEXT NOT NULL DEFAULT '[]'",
        )
        self._add_column_if_missing(
            "task_sessions",
            "source_json",
            "TEXT NOT NULL DEFAULT '{}'",
        )
        self._add_column_if_missing(
            "task_sessions",
            "version",
            "INTEGER NOT NULL DEFAULT 1",
        )

        rows = self._conn.execute(
            "SELECT id, task_id, started_at, session_uid FROM task_sessions "
            "ORDER BY id"
        ).fetchall()
        seen: set[str] = set()
        for row in rows:
            try:
                started_at = datetime.fromisoformat(row["started_at"])
                uid = row["session_uid"] or stable_session_uid(
                    row["task_id"], started_at
                )
            except (TypeError, ValueError):
                uid = row["session_uid"] or f"legacy-{row['id']}"
            if uid in seen:
                uid = f"{uid}-{row['id']}"
            seen.add(uid)
            if row["session_uid"] != uid:
                self._conn.execute(
                    "UPDATE task_sessions SET session_uid = ? WHERE id = ?",
                    (uid, row["id"]),
                )
        self._conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_task_sessions_uid "
            "ON task_sessions(session_uid)"
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_task_sessions_outcome "
            "ON task_sessions(outcome, started_at)"
        )

    @staticmethod
    def _inbox_expiry_days(signal_type: str) -> int:
        return INBOX_EXPIRY_DAYS.get(signal_type, 14)

    def _migrate_runtime_stability(self) -> None:
        self._add_column_if_missing(
            "inbox", "status", "TEXT NOT NULL DEFAULT 'open'"
        )
        self._add_column_if_missing("inbox", "resolved_at", "TEXT")
        self._add_column_if_missing("inbox", "expires_at", "TEXT")

        now = datetime.now().astimezone()
        rows = self._conn.execute(
            "SELECT id, timestamp, signal_type, dismissed FROM inbox"
        ).fetchall()
        for row in rows:
            try:
                created = parse_stored_timestamp(str(row["timestamp"]))
            except (TypeError, ValueError):
                created = now
            expires = created + timedelta(
                days=self._inbox_expiry_days(str(row["signal_type"]))
            )
            if bool(row["dismissed"]):
                status = "dismissed"
                resolved_at = str(row["timestamp"])
            elif expires <= now:
                status = "expired"
                resolved_at = expires.isoformat()
            else:
                status = "open"
                resolved_at = None
            self._conn.execute(
                "UPDATE inbox SET status = ?, resolved_at = ?, expires_at = ?, "
                "dismissed = ? WHERE id = ?",
                (
                    status,
                    resolved_at,
                    expires.isoformat(),
                    0 if status == "open" else 1,
                    row["id"],
                ),
            )

        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_inbox_status_expiry "
            "ON inbox(status, expires_at)"
        )

        task_rows = self._conn.execute(
            "SELECT id, ended_at, accumulated_sec, blockers_json, outcome "
            "FROM task_sessions"
        ).fetchall()
        for row in task_rows:
            blockers = [
                item
                for item in self._safe_json_list(row["blockers_json"])
                if item not in {"fragmented", "distracted"}
            ]
            outcome = str(row["outcome"])
            if row["ended_at"] is not None and outcome == "blocked" and not blockers:
                outcome = (
                    "progressed"
                    if float(row["accumulated_sec"] or 0.0) >= 600
                    else "abandoned"
                )
            self._conn.execute(
                "UPDATE task_sessions SET blockers_json = ?, outcome = ? WHERE id = ?",
                (json.dumps(blockers, ensure_ascii=False), outcome, row["id"]),
            )
        self._rebuild_all_task_summaries_no_commit()

        self._conn.execute("DROP TABLE IF EXISTS batch_queue")

    def _migrate_action_center(self) -> None:
        self._add_column_if_missing("inbox", "semantic_key", "TEXT")
        self._add_column_if_missing(
            "inbox", "occurrence_count", "INTEGER NOT NULL DEFAULT 1"
        )
        self._add_column_if_missing(
            "inbox", "last_seen_at", "TEXT NOT NULL DEFAULT ''"
        )
        self._conn.execute(
            "UPDATE inbox SET occurrence_count = 1 "
            "WHERE occurrence_count IS NULL OR occurrence_count < 1"
        )
        self._conn.execute(
            "UPDATE inbox SET last_seen_at = timestamp WHERE last_seen_at = ''"
        )
        statements = (
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_inbox_open_semantic_key
                ON inbox(semantic_key)
                WHERE semantic_key IS NOT NULL AND status = 'open'""",
            """CREATE TABLE IF NOT EXISTS message_feed (
                id INTEGER PRIMARY KEY,
                timestamp TEXT NOT NULL,
                kind TEXT NOT NULL,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                severity REAL NOT NULL DEFAULT 0,
                detail_url TEXT,
                dedupe_key TEXT,
                status TEXT NOT NULL DEFAULT 'unread',
                read_at TEXT,
                expires_at TEXT NOT NULL
            )""",
            """CREATE INDEX IF NOT EXISTS idx_message_feed_status_time
                ON message_feed(status, timestamp)""",
            """CREATE INDEX IF NOT EXISTS idx_message_feed_expiry
                ON message_feed(expires_at)""",
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_message_feed_dedupe_key
                ON message_feed(dedupe_key) WHERE dedupe_key IS NOT NULL""",
        )
        for statement in statements:
            self._conn.execute(statement)

    def _deduplicate_task_sessions(self) -> None:
        """Collapse replayed legacy rows without double-counting their duration."""
        rows = self._conn.execute(
            "SELECT * FROM task_sessions ORDER BY id"
        ).fetchall()
        groups: Dict[Tuple[str, str], List[sqlite3.Row]] = {}
        for row in rows:
            try:
                started = datetime.fromisoformat(row["started_at"])
                canonical = self._canonical_datetime_key(started)
            except (TypeError, ValueError):
                continue
            groups.setdefault((str(row["task_id"]), canonical), []).append(row)

        for (task_id, _), replay_rows in groups.items():
            if len(replay_rows) < 2:
                continue
            winner = max(
                replay_rows,
                key=lambda row: (float(row["accumulated_sec"] or 0.0), row["id"]),
            )
            loser_ids = [row["id"] for row in replay_rows if row["id"] != winner["id"]]

            modes: List[Any] = []
            blockers: List[Any] = []
            evidence: List[Any] = []
            evidence_seen: set[str] = set()
            source: Dict[str, Any] = {}
            for row in replay_rows:
                for item in self._safe_json_list(row["modes_json"]):
                    if item not in modes:
                        modes.append(item)
                for item in self._safe_json_list(row["blockers_json"]):
                    if item not in blockers:
                        blockers.append(item)
                for item in self._safe_json_list(row["evidence_json"]):
                    marker = json.dumps(item, ensure_ascii=False, sort_keys=True)
                    if marker not in evidence_seen:
                        evidence_seen.add(marker)
                        evidence.append(item)
                source.update(self._safe_json_dict(row["source_json"]))
            source["migration_deduplicated"] = True

            ended_at = self._latest_timestamp(
                [row["ended_at"] for row in replay_rows]
            )
            last_observed_at = self._latest_timestamp(
                [row["last_observed_at"] for row in replay_rows]
            )
            outcomes = {str(row["outcome"]) for row in replay_rows}
            if blockers:
                outcome = "blocked"
            elif ended_at is None and "in_progress" in outcomes:
                outcome = "in_progress"
            elif "progressed" in outcomes:
                outcome = "progressed"
            else:
                outcome = str(winner["outcome"])

            placeholders = ",".join("?" for _ in loser_ids)
            self._conn.execute(
                f"DELETE FROM task_sessions WHERE id IN ({placeholders})",
                loser_ids,
            )
            started_at = datetime.fromisoformat(winner["started_at"])
            self._conn.execute(
                "UPDATE task_sessions SET session_uid = ?, accumulated_sec = ?, "
                "ended_at = ?, last_observed_at = ?, modes_json = ?, blockers_json = ?, "
                "evidence_json = ?, source_json = ?, outcome = ?, confidence = ?, "
                "version = ?, updated_at = datetime('now') WHERE id = ?",
                (
                    stable_session_uid(task_id, started_at),
                    max(float(row["accumulated_sec"] or 0.0) for row in replay_rows),
                    ended_at,
                    last_observed_at,
                    json.dumps(modes, ensure_ascii=False),
                    json.dumps(blockers, ensure_ascii=False),
                    json.dumps(evidence, ensure_ascii=False),
                    json.dumps(source, ensure_ascii=False),
                    outcome,
                    max(float(row["confidence"] or 0.0) for row in replay_rows),
                    max(int(row["version"] or 1) for row in replay_rows),
                    winner["id"],
                ),
            )

    @staticmethod
    def _canonical_datetime_key(value: datetime) -> str:
        if value.tzinfo is None:
            value = value.astimezone()
        return value.astimezone(timezone.utc).isoformat()

    @classmethod
    def _latest_timestamp(cls, values: List[Any]) -> Optional[str]:
        parsed = []
        for value in values:
            if not value:
                continue
            try:
                dt = datetime.fromisoformat(str(value))
                parsed.append((cls._canonical_datetime_key(dt), str(value)))
            except ValueError:
                continue
        return max(parsed)[1] if parsed else None

    def _migrate_privacy_and_identity(self) -> None:
        """Add stable identities, local-day semantics, and trim legacy payloads."""
        # A few early development builds could advance user_version after only
        # creating the feature-specific table.  Repair those partial schemas
        # before applying column/index changes.
        statements = (
            """CREATE TABLE IF NOT EXISTS batch_queue (
                id INTEGER PRIMARY KEY,
                slice_start TEXT NOT NULL,
                slice_end TEXT NOT NULL,
                app TEXT NOT NULL,
                title TEXT NOT NULL,
                url TEXT,
                rule_confidence REAL NOT NULL,
                processed INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )""",
            """CREATE TABLE IF NOT EXISTS corrections (
                id INTEGER PRIMARY KEY,
                timestamp TEXT NOT NULL,
                app TEXT NOT NULL,
                title TEXT NOT NULL,
                original_type TEXT NOT NULL,
                corrected_type TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )""",
            """CREATE TABLE IF NOT EXISTS scheduler_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (datetime('now'))
            )""",
            """CREATE TABLE IF NOT EXISTS state_snapshots (
                id INTEGER PRIMARY KEY,
                timestamp TEXT NOT NULL DEFAULT (datetime('now')),
                state_json TEXT NOT NULL,
                change_reason TEXT NOT NULL DEFAULT 'first_run'
            )""",
            """CREATE TABLE IF NOT EXISTS inbox (
                id INTEGER PRIMARY KEY,
                timestamp TEXT NOT NULL DEFAULT (datetime('now')),
                signal_type TEXT NOT NULL,
                severity REAL NOT NULL,
                evidence TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT '',
                dismissed INTEGER NOT NULL DEFAULT 0
            )""",
            """CREATE TABLE IF NOT EXISTS delivery_log (
                id INTEGER PRIMARY KEY,
                timestamp TEXT NOT NULL,
                kind TEXT NOT NULL,
                channel TEXT NOT NULL,
                status TEXT NOT NULL,
                reason TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT ''
            )""",
            """CREATE TABLE IF NOT EXISTS task_sessions (
                id INTEGER PRIMARY KEY,
                task_id TEXT NOT NULL,
                label TEXT NOT NULL,
                project TEXT,
                intent TEXT NOT NULL DEFAULT 'unknown',
                started_at TEXT NOT NULL,
                ended_at TEXT,
                accumulated_sec REAL NOT NULL DEFAULT 0,
                modes_json TEXT NOT NULL DEFAULT '[]',
                blockers_json TEXT NOT NULL DEFAULT '[]',
                outcome TEXT NOT NULL DEFAULT 'in_progress',
                confidence REAL NOT NULL DEFAULT 0
            )""",
            """CREATE TABLE IF NOT EXISTS task_daily_summary (
                date TEXT NOT NULL,
                task_id TEXT NOT NULL,
                label TEXT NOT NULL,
                total_sec REAL NOT NULL DEFAULT 0,
                PRIMARY KEY (date, task_id)
            )""",
            """CREATE TABLE IF NOT EXISTS screenshot_events (
                id INTEGER PRIMARY KEY,
                timestamp TEXT NOT NULL,
                app TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                activity_type TEXT,
                confidence REAL,
                trigger_reason TEXT,
                diff_ratio REAL,
                content_type TEXT,
                brightness REAL,
                ocr_text TEXT,
                state_snapshot_id INTEGER,
                vision_json TEXT NOT NULL DEFAULT '{}',
                vision_status TEXT NOT NULL DEFAULT '',
                vision_error_code TEXT NOT NULL DEFAULT '',
                vision_http_status INTEGER,
                vision_latency_ms INTEGER,
                vision_request_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT (datetime('now'))
            )""",
        )
        for statement in statements:
            self._conn.execute(statement)
        self._migrate_task_session_ledger()
        self._add_column_if_missing(
            "task_sessions", "local_date", "TEXT NOT NULL DEFAULT ''"
        )
        self._add_column_if_missing("task_sessions", "last_observed_at", "TEXT")
        self._add_column_if_missing("corrections", "slice_key", "TEXT")
        self._add_column_if_missing("delivery_log", "dedupe_key", "TEXT")
        self._add_column_if_missing("inbox", "dedupe_key", "TEXT")
        for name, definition in (
            ("app", "TEXT NOT NULL DEFAULT ''"),
            ("title", "TEXT NOT NULL DEFAULT ''"),
            ("activity_type", "TEXT"),
            ("confidence", "REAL"),
            ("trigger_reason", "TEXT"),
            ("diff_ratio", "REAL"),
            ("content_type", "TEXT"),
            ("brightness", "REAL"),
            ("ocr_text", "TEXT"),
            ("state_snapshot_id", "INTEGER"),
            ("created_at", "TEXT NOT NULL DEFAULT ''"),
        ):
            self._add_column_if_missing("screenshot_events", name, definition)
        self._add_column_if_missing(
            "screenshot_events", "vision_json", "TEXT NOT NULL DEFAULT '{}'"
        )
        self._add_column_if_missing(
            "screenshot_events", "vision_status", "TEXT NOT NULL DEFAULT ''"
        )
        self._migrate_visual_request_diagnostics()
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_screenshot_events_time "
            "ON screenshot_events(timestamp)"
        )
        self._deduplicate_task_sessions()

        task_rows = self._conn.execute(
            "SELECT id, started_at, ended_at, local_date, last_observed_at, updated_at "
            "FROM task_sessions"
        ).fetchall()
        for row in task_rows:
            if row["local_date"]:
                local_date = str(row["local_date"])
            else:
                try:
                    started_at = datetime.fromisoformat(row["started_at"])
                    local_date = task_local_date(started_at)
                except (TypeError, ValueError):
                    raw_start = str(row["started_at"] or "")
                    local_date = (
                        raw_start[:10]
                        if len(raw_start) >= 10 and raw_start[4:5] == "-"
                        else "1970-01-01"
                    )
            last_observed_at = row["last_observed_at"] or row["ended_at"]
            if not last_observed_at and row["updated_at"]:
                try:
                    last_observed_at = parse_stored_timestamp(
                        str(row["updated_at"])
                    ).astimezone().isoformat()
                except (TypeError, ValueError):
                    pass
            last_observed_at = last_observed_at or row["started_at"]
            self._conn.execute(
                "UPDATE task_sessions SET local_date = ?, last_observed_at = ? "
                "WHERE id = ?",
                (local_date, last_observed_at, row["id"]),
            )

        self._split_cross_midnight_task_sessions()
        self._normalize_task_session_state()
        self._rebuild_all_task_summaries_no_commit()

        # Keep the newest answer when legacy UI retries created duplicate
        # corrections for the exact same ActivityWatch slice.
        correction_rows = self._conn.execute(
            "SELECT id, timestamp, app, title, slice_key "
            "FROM corrections ORDER BY id DESC"
        ).fetchall()
        seen_keys: set[str] = set()
        for row in correction_rows:
            key = row["slice_key"] or self._correction_slice_key(
                row["timestamp"], row["app"], row["title"]
            )
            if key in seen_keys:
                self._conn.execute(
                    "DELETE FROM corrections WHERE id = ?", (row["id"],)
                )
                continue
            seen_keys.add(key)
            if not row["slice_key"]:
                self._conn.execute(
                    "UPDATE corrections SET slice_key = ? WHERE id = ?",
                    (key, row["id"]),
                )

        for statement in (
            "CREATE INDEX IF NOT EXISTS idx_task_sessions_local_date "
            "ON task_sessions(local_date, started_at)",
            "CREATE INDEX IF NOT EXISTS idx_batch_queue_pending "
            "ON batch_queue(processed, created_at)",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_corrections_slice_key "
            "ON corrections(slice_key) WHERE slice_key IS NOT NULL",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_delivery_log_dedupe_key "
            "ON delivery_log(dedupe_key) WHERE dedupe_key IS NOT NULL",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_inbox_dedupe_key "
            "ON inbox(dedupe_key) WHERE dedupe_key IS NOT NULL",
        ):
            self._conn.execute(statement)

        self._cleanup_retention_no_commit()
        self._scrub_persisted_ocr_no_commit()

    def _split_cross_midnight_task_sessions(self) -> None:
        """Approximate legacy sessions at local midnights without losing seconds."""
        rows = self._conn.execute("SELECT * FROM task_sessions ORDER BY id").fetchall()
        for row in rows:
            raw_end = row["ended_at"] or row["last_observed_at"]
            if not raw_end:
                continue
            try:
                started = datetime.fromisoformat(row["started_at"])
                observed_end = datetime.fromisoformat(raw_end)
            except (TypeError, ValueError):
                continue
            if self._seconds_between(started, observed_end) <= 0:
                continue

            boundaries: List[datetime] = []
            cursor_day = date.fromisoformat(task_local_date(started)) + timedelta(days=1)
            while True:
                boundary = self._local_midnight(cursor_day, aware=started.tzinfo is not None)
                if self._seconds_between(boundary, observed_end) <= 0:
                    break
                boundaries.append(boundary)
                cursor_day += timedelta(days=1)
            if not boundaries:
                continue

            points = [started, *boundaries, observed_end]
            durations = [
                self._seconds_between(segment_start, segment_end)
                for segment_start, segment_end in zip(points, points[1:])
            ]
            total_wall = sum(durations)
            if total_wall <= 0:
                continue
            accumulated = max(0.0, float(row["accumulated_sec"] or 0.0))
            allocations: List[float] = []
            allocated = 0.0
            for index, duration in enumerate(durations):
                if index == len(durations) - 1:
                    value = accumulated - allocated
                else:
                    value = accumulated * duration / total_wall
                    allocated += value
                allocations.append(max(0.0, value))

            source = self._safe_json_dict(row["source_json"])
            source["migration_approx"] = True
            source_json = json.dumps(source, ensure_ascii=False)
            blockers = self._safe_json_list(row["blockers_json"])
            original_active = row["ended_at"] is None and row["outcome"] == "in_progress"

            for index, (segment_start, segment_end, segment_sec) in enumerate(
                zip(points, points[1:], allocations)
            ):
                is_final = index == len(allocations) - 1
                ended_at = None if is_final and original_active else segment_end.isoformat()
                outcome = (
                    str(row["outcome"])
                    if is_final
                    else self._terminal_task_outcome(segment_sec, blockers)
                )
                local_date = task_local_date(segment_start)
                params = (
                    stable_session_uid(str(row["task_id"]), segment_start),
                    row["task_id"],
                    row["label"],
                    row["project"],
                    row["intent"],
                    segment_start.isoformat(),
                    ended_at,
                    segment_sec,
                    row["modes_json"],
                    row["blockers_json"],
                    outcome,
                    row["confidence"],
                    row["evidence_json"],
                    source_json,
                    local_date,
                    segment_end.isoformat(),
                    max(2, int(row["version"] or 1)),
                )
                if index == 0:
                    self._conn.execute(
                        "UPDATE task_sessions SET session_uid = ?, task_id = ?, "
                        "label = ?, project = ?, intent = ?, started_at = ?, ended_at = ?, "
                        "accumulated_sec = ?, modes_json = ?, blockers_json = ?, "
                        "outcome = ?, confidence = ?, evidence_json = ?, source_json = ?, "
                        "local_date = ?, last_observed_at = ?, version = ?, "
                        "updated_at = datetime('now') WHERE id = ?",
                        (*params, row["id"]),
                    )
                else:
                    self._conn.execute(
                        "INSERT INTO task_sessions "
                        "(session_uid, task_id, label, project, intent, started_at, "
                        "ended_at, accumulated_sec, modes_json, blockers_json, outcome, "
                        "confidence, evidence_json, source_json, local_date, "
                        "last_observed_at, version, updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
                        "datetime('now'))",
                        params,
                    )

    @staticmethod
    def _local_midnight(day: date, *, aware: bool) -> datetime:
        value = datetime.combine(day, time.min)
        return value.astimezone() if aware else value

    @classmethod
    def _seconds_between(cls, start: datetime, end: datetime) -> float:
        return (
            datetime.fromisoformat(cls._canonical_datetime_key(end))
            - datetime.fromisoformat(cls._canonical_datetime_key(start))
        ).total_seconds()

    @staticmethod
    def _terminal_task_outcome(
        accumulated_sec: float, blockers: List[Any]
    ) -> str:
        if blockers:
            return "blocked"
        return "progressed" if accumulated_sec >= 600 else "abandoned"

    def _normalize_task_session_state(self) -> None:
        rows = self._conn.execute("SELECT * FROM task_sessions ORDER BY id").fetchall()
        active = []
        for row in rows:
            ended_at = row["ended_at"]
            outcome = str(row["outcome"])
            if ended_at and outcome == "in_progress":
                blockers = self._safe_json_list(row["blockers_json"])
                self._conn.execute(
                    "UPDATE task_sessions SET outcome = ? WHERE id = ?",
                    (
                        self._terminal_task_outcome(
                            float(row["accumulated_sec"] or 0.0), blockers
                        ),
                        row["id"],
                    ),
                )
            elif not ended_at and outcome != "in_progress":
                self._conn.execute(
                    "UPDATE task_sessions SET ended_at = COALESCE(last_observed_at, "
                    "started_at) WHERE id = ?",
                    (row["id"],),
                )
            elif not ended_at and outcome == "in_progress":
                active.append(row)

        if len(active) > 1:
            active.sort(
                key=lambda row: self._canonical_datetime_key(
                    datetime.fromisoformat(
                        row["last_observed_at"] or row["started_at"]
                    )
                ),
                reverse=True,
            )
            for row in active[1:]:
                blockers = self._safe_json_list(row["blockers_json"])
                self._conn.execute(
                    "UPDATE task_sessions SET ended_at = COALESCE(last_observed_at, "
                    "started_at), outcome = ? WHERE id = ?",
                    (
                        self._terminal_task_outcome(
                            float(row["accumulated_sec"] or 0.0), blockers
                        ),
                        row["id"],
                    ),
                )

    def _rebuild_all_task_summaries_no_commit(self) -> None:
        days = [
            row["local_date"]
            for row in self._conn.execute(
                "SELECT DISTINCT local_date FROM task_sessions "
                "WHERE local_date != '' ORDER BY local_date"
            ).fetchall()
        ]
        self._conn.execute("DELETE FROM task_daily_summary")
        for day in days:
            rows = self.get_task_session_summary(day)
            self._conn.executemany(
                "INSERT INTO task_daily_summary (date, task_id, label, total_sec) "
                "VALUES (?, ?, ?, ?)",
                [
                    (day, row["task_id"], row["label"], row["total_sec"])
                    for row in rows
                ],
            )

    @staticmethod
    def _correction_slice_key(timestamp: str, app: str, title: str) -> str:
        raw = "\0".join((str(timestamp), str(app), str(title)))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def _cleanup_retention_no_commit(
        self,
        *,
        pending_batch_days: int = 7,
        state_snapshot_days: int = 30,
        delivery_log_days: int = 90,
    ) -> Dict[str, int]:
        processed = 0
        stale_pending = 0
        if self._table_exists("batch_queue"):
            processed = self._conn.execute(
                "DELETE FROM batch_queue WHERE processed = 1"
            ).rowcount
            stale_pending = self._conn.execute(
                "DELETE FROM batch_queue WHERE processed = 0 "
                "AND datetime(created_at) < datetime('now', ?)",
                (f"-{pending_batch_days} days",),
            ).rowcount
        stale_inbox = 0
        if "status" in self._table_columns("inbox"):
            self._expire_inbox_items_no_commit(datetime.now().astimezone())
            stale_inbox = self._conn.execute(
                "DELETE FROM inbox WHERE status != 'open' "
                "AND datetime(COALESCE(resolved_at, timestamp)) "
                "< datetime('now', '-90 days')"
            ).rowcount
        stale_snapshots = self._conn.execute(
            "DELETE FROM state_snapshots "
            "WHERE datetime(timestamp) < datetime('now', ?)",
            (f"-{state_snapshot_days} days",),
        ).rowcount
        stale_delivery_logs = self._conn.execute(
            "DELETE FROM delivery_log "
            "WHERE datetime(timestamp) < datetime('now', ?)",
            (f"-{delivery_log_days} days",),
        ).rowcount
        stale_messages = 0
        if self._table_exists("message_feed"):
            stale_messages = self._conn.execute(
                "DELETE FROM message_feed "
                "WHERE datetime(expires_at) <= datetime('now')"
            ).rowcount
        return {
            "processed_batch_items": processed,
            "stale_pending_batch_items": stale_pending,
            "stale_state_snapshots": stale_snapshots,
            "stale_delivery_logs": stale_delivery_logs,
            "stale_inbox_items": stale_inbox,
            "stale_messages": stale_messages,
        }

    def _run_startup_maintenance(self) -> None:
        """Run retention at most once per local day across all processes."""
        today = date.today().isoformat()
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT value FROM scheduler_state "
                "WHERE key = 'storage_maintenance_date'"
            ).fetchone()
            if row is None or row["value"] != today:
                self._cleanup_retention_no_commit()
                self._scrub_persisted_ocr_no_commit()
                self._conn.execute(
                    "INSERT INTO scheduler_state (key, value, updated_at) "
                    "VALUES ('storage_maintenance_date', ?, datetime('now')) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
                    "updated_at = excluded.updated_at",
                    (today,),
                )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def _scrub_persisted_ocr_no_commit(self) -> None:
        rows = self._conn.execute(
            "SELECT id, state_json FROM state_snapshots"
        ).fetchall()
        for row in rows:
            redacted = self._redact_sensitive_state_json(row["state_json"])
            if redacted != row["state_json"]:
                self._conn.execute(
                    "UPDATE state_snapshots SET state_json = ? WHERE id = ?",
                    (redacted, row["id"]),
                )

        semantic_state = self._conn.execute(
            "SELECT value FROM scheduler_state WHERE key = 'semantic_state'"
        ).fetchone()
        if semantic_state:
            redacted = self._redact_sensitive_state_json(semantic_state["value"])
            if redacted != semantic_state["value"]:
                self._conn.execute(
                    "UPDATE scheduler_state SET value = ? WHERE key = 'semantic_state'",
                    (redacted,),
                )

        # Pre-release schema v11 stored raw OCR/vision payloads separately.
        # Preserve its metadata for compatibility while removing captured text.
        if self._table_exists("screenshot_events"):
            columns = self._table_columns("screenshot_events")
            if "ocr_text" in columns:
                self._conn.execute("UPDATE screenshot_events SET ocr_text = NULL")
            if "vision_json" in columns:
                rows = self._conn.execute(
                    "SELECT id, vision_json FROM screenshot_events"
                ).fetchall()
                for row in rows:
                    redacted = json.dumps(
                        self._safe_vision_payload(
                            self._safe_json_dict(row["vision_json"])
                        ),
                        ensure_ascii=False,
                    )
                    if redacted != row["vision_json"]:
                        self._conn.execute(
                            "UPDATE screenshot_events SET vision_json = ? WHERE id = ?",
                            (redacted, row["id"]),
                        )

    @staticmethod
    def _redact_sensitive_state_json(raw: str) -> str:
        try:
            payload = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return raw
        if not isinstance(payload, dict):
            return raw

        changed = False
        state = payload.get("state")
        if isinstance(state, dict) and "screen_ocr_text" in state:
            state.pop("screen_ocr_text", None)
            changed = True
        screenshot = payload.get("screenshot")
        if isinstance(screenshot, dict) and "ocr_text" in screenshot:
            screenshot.pop("ocr_text", None)
            changed = True
        if not changed:
            return raw
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))

    # === Cost Log ===

    def pending_costs(self) -> Dict[str, float]:
        if not self._table_exists("cost_reservations"):
            return {}
        month = date.today().isoformat()[:7]
        return {
            r[0]: float(r[1])
            for r in self._conn.execute(
                "SELECT state,SUM(estimate) FROM cost_reservations "
                "WHERE substr(created,1,7)=? AND state IN ('pending','unknown') GROUP BY state",
                (month,),
            )
        }

    def reserve_cost(
        self, uid: str, model: str, operation: str, estimate: float, budget: float
    ) -> bool:
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            used = self.get_monthly_cost() + sum(self.pending_costs().values())
            if used + estimate > budget:
                return False
            self._conn.execute(
                "INSERT INTO cost_reservations VALUES(?,?,?,?,?,'pending',NULL)",
                (uid, model, operation, datetime.now().isoformat(), estimate),
            )
            return True

    def reservation_state(self, uid: str, state: str) -> None:
        if state not in ("released", "unknown"):
            raise ValueError("Invalid reservation state")
        with self._conn:
            self._conn.execute(
                "UPDATE cost_reservations SET state=? WHERE id=? AND state='pending'", (state, uid)
            )

    def settle_cost(self, uid: str, input_tokens: int, output_tokens: int, price: Any) -> float:
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT * FROM cost_reservations WHERE id=?", (uid,)
            ).fetchone()
            if not row or row["state"] == "released":
                raise ValueError("Unknown or released request")
            if row["state"] == "settled":
                return float(row["actual"])
            actual = price(row["model"], input_tokens, output_tokens)
            if actual is None or input_tokens < 0 or output_tokens < 0:
                raise ValueError("Invalid model cost or usage")
            self._conn.execute(
                "INSERT INTO cost_log(timestamp,model,input_tokens,output_tokens,"
                "cost_usd,operation)"
                " VALUES (?,?,?,?,?,?)",
                (
                    row["created"],
                    row["model"],
                    input_tokens,
                    output_tokens,
                    actual,
                    row["operation"],
                ),
            )
            self._conn.execute(
                "UPDATE cost_reservations SET state='settled',actual=? WHERE id=?", (actual, uid)
            )
            return float(actual)

    def record_cost(
        self, model: str, input_tokens: int, output_tokens: int, cost_usd: float, operation: str
    ) -> None:
        self._conn.execute(
            "INSERT INTO cost_log "
            "(timestamp, model, input_tokens, output_tokens, cost_usd, operation) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                datetime.now().isoformat(timespec="seconds"),
                model,
                input_tokens,
                output_tokens,
                cost_usd,
                operation,
            ),
        )
        self._conn.commit()

    def get_monthly_cost(self) -> float:
        now = datetime.now()
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        row = self._conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) as total "
            "FROM cost_log WHERE substr(timestamp,1,7) = substr(?,1,7)",
            (month_start.isoformat(),),
        ).fetchone()
        return float(row["total"])

    def get_cost_breakdown(self) -> Dict[str, float]:
        now = datetime.now()
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        rows = self._conn.execute(
            "SELECT operation, SUM(cost_usd) as total FROM cost_log "
            "WHERE substr(timestamp,1,7) = substr(?,1,7) GROUP BY operation",
            (month_start.isoformat(),),
        ).fetchall()
        return {row["operation"]: row["total"] for row in rows}

    def cleanup_retention(
        self,
        *,
        pending_batch_days: int = 7,
        state_snapshot_days: int = 30,
        delivery_log_days: int = 90,
    ) -> Dict[str, int]:
        """Apply bounded local-data retention and return deletion counts."""
        result = self._cleanup_retention_no_commit(
            pending_batch_days=pending_batch_days,
            state_snapshot_days=state_snapshot_days,
            delivery_log_days=delivery_log_days,
        )
        self._scrub_persisted_ocr_no_commit()
        self._conn.commit()
        return result

    # === Corrections ===

    def add_correction(
        self,
        timestamp: str,
        app: str,
        title: str,
        original_type: str,
        corrected_type: str,
        slice_key: Optional[str] = None,
    ) -> None:
        key = slice_key or self._correction_slice_key(timestamp, app, title)
        self._conn.execute(
            "INSERT OR IGNORE INTO corrections "
            "(timestamp, app, title, original_type, corrected_type, slice_key) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (timestamp, app, title, original_type, corrected_type, key),
        )
        self._conn.execute(
            "UPDATE corrections SET timestamp = ?, app = ?, title = ?, "
            "original_type = ?, corrected_type = ?, created_at = datetime('now') "
            "WHERE slice_key = ?",
            (timestamp, app, title, original_type, corrected_type, key),
        )
        self._conn.commit()

    def get_corrections_last_30_days(self) -> List[Dict]:
        cutoff = (datetime.now() - timedelta(days=30)).isoformat()
        rows = self._conn.execute(
            "SELECT * FROM corrections "
            "WHERE datetime(created_at) >= datetime(?) ORDER BY datetime(created_at) DESC",
            (cutoff,),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_correction_counts(self) -> Dict[Tuple[str, str], int]:
        rows = self._conn.execute(
            "SELECT app, corrected_type, COUNT(*) as cnt "
            "FROM corrections GROUP BY app, corrected_type"
        ).fetchall()
        return {(row["app"], row["corrected_type"]): row["cnt"] for row in rows}

    def get_rule_suggestion_stats(self, min_count: int = 3) -> List[Dict]:
        rows = self._conn.execute(
            "SELECT LOWER(app) AS app_key, app, corrected_type, COUNT(*) AS correction_count, "
            "MAX(created_at) AS latest_corrected_at, "
            "GROUP_CONCAT(DISTINCT original_type) AS original_types "
            "FROM corrections GROUP BY LOWER(app), corrected_type HAVING COUNT(*) >= ? "
            "ORDER BY correction_count DESC, latest_corrected_at DESC",
            (min_count,),
        ).fetchall()
        return [dict(row) for row in rows]

    # === Visual work-stage annotations ===

    def get_stage_annotations(self, day: str) -> Dict[str, Dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT stage_key, local_date, is_key, corrected_type, version, updated_at "
            "FROM stage_annotations WHERE local_date = ?",
            (day,),
        ).fetchall()
        return {
            str(row["stage_key"]): {
                **dict(row),
                "is_key": bool(row["is_key"]),
            }
            for row in rows
        }

    def set_stage_key(
        self,
        stage_key: str,
        day: str,
        is_key: bool,
        expected_version: int,
    ) -> Dict[str, Any]:
        current = self._conn.execute(
            "SELECT version FROM stage_annotations WHERE stage_key = ?",
            (stage_key,),
        ).fetchone()
        version = int(current["version"] if current else 0)
        if version != int(expected_version):
            raise ValueError("Stage version conflict")
        self._conn.execute(
            "INSERT INTO stage_annotations "
            "(stage_key, local_date, is_key, version, updated_at) "
            "VALUES (?, ?, ?, 1, ?) "
            "ON CONFLICT(stage_key) DO UPDATE SET "
            "local_date = excluded.local_date, is_key = excluded.is_key, "
            "version = stage_annotations.version + 1, updated_at = excluded.updated_at",
            (stage_key, day, int(is_key), now_local_iso()),
        )
        self._conn.commit()
        return self._get_stage_annotation(stage_key)

    def apply_stage_correction(
        self,
        *,
        stage_key: str,
        day: str,
        original_type: str,
        corrected_type: str,
        scope: str,
        expected_version: int,
        affected_stages: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        if scope not in {"event", "continuous", "similar"}:
            raise ValueError("Invalid correction scope")
        if not affected_stages:
            raise ValueError("No work stages selected")
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            current = self._conn.execute(
                "SELECT version FROM stage_annotations WHERE stage_key = ?",
                (stage_key,),
            ).fetchone()
            version = int(current["version"] if current else 0)
            if version != int(expected_version):
                raise ValueError("Stage version conflict")

            affected_keys = [str(item["stage_key"]) for item in affected_stages]
            annotation_rows = self._select_stage_annotations(affected_keys)
            source_refs = [
                ref
                for item in affected_stages
                for ref in item.get("source_refs", [])
                if ref.get("kind") == "window" and ref.get("slice_key")
            ]
            slice_keys = [str(ref["slice_key"]) for ref in source_refs]
            correction_rows = self._select_corrections(slice_keys)
            previous = {
                "annotations": annotation_rows,
                "corrections": correction_rows,
                "applied_slice_keys": slice_keys,
            }
            now = now_local_iso()
            for affected in affected_stages:
                key = str(affected["stage_key"])
                self._conn.execute(
                    "INSERT INTO stage_annotations "
                    "(stage_key, local_date, is_key, corrected_type, version, updated_at) "
                    "VALUES (?, ?, 0, ?, 1, ?) "
                    "ON CONFLICT(stage_key) DO UPDATE SET "
                    "local_date = excluded.local_date, "
                    "corrected_type = excluded.corrected_type, "
                    "version = stage_annotations.version + 1, "
                    "updated_at = excluded.updated_at",
                    (key, day, corrected_type, now),
                )
            for ref in source_refs:
                self._upsert_correction_no_commit(
                    timestamp=str(ref.get("timestamp") or ""),
                    app=str(ref.get("app") or ""),
                    title=str(ref.get("title") or ""),
                    original_type=str(ref.get("original_type") or original_type),
                    corrected_type=corrected_type,
                    slice_key=str(ref["slice_key"]),
                )
            cursor = self._conn.execute(
                "INSERT INTO stage_correction_actions "
                "(stage_key, local_date, scope, original_type, corrected_type, "
                "affected_keys_json, previous_json, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'active', ?)",
                (
                    stage_key,
                    day,
                    scope,
                    original_type,
                    corrected_type,
                    json.dumps(affected_keys, ensure_ascii=False),
                    json.dumps(previous, ensure_ascii=False),
                    now,
                ),
            )
            action_id = int(cursor.lastrowid or 0)
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return {
            "id": action_id,
            "stage_key": stage_key,
            "scope": scope,
            "corrected_type": corrected_type,
            "affected_keys": affected_keys,
            "status": "active",
            "annotations": {
                key: self._get_stage_annotation(key) for key in affected_keys
            },
        }

    def link_stage_correction_inbox(self, action_id: int, inbox_id: int) -> None:
        self._conn.execute(
            "UPDATE stage_correction_actions SET linked_inbox_id = ? WHERE id = ?",
            (inbox_id, action_id),
        )
        self._conn.commit()

    def undo_stage_correction(self, action_id: int) -> Dict[str, Any]:
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT * FROM stage_correction_actions WHERE id = ?",
                (action_id,),
            ).fetchone()
            if row is None:
                self._conn.commit()
                return {"status": "not_found", "id": action_id}
            if row["status"] == "undone":
                self._conn.commit()
                return {"status": "unchanged", "id": action_id}
            affected_keys = self._safe_json_list(row["affected_keys_json"])
            previous = self._safe_json_dict(row["previous_json"])
            for key in affected_keys:
                self._conn.execute(
                    "DELETE FROM stage_annotations WHERE stage_key = ?", (str(key),)
                )
            for annotation in previous.get("annotations", []):
                self._conn.execute(
                    "INSERT INTO stage_annotations "
                    "(stage_key, local_date, is_key, corrected_type, version, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        annotation["stage_key"],
                        annotation["local_date"],
                        int(annotation.get("is_key") or 0),
                        annotation.get("corrected_type"),
                        int(annotation.get("version") or 1),
                        annotation.get("updated_at") or now_local_iso(),
                    ),
                )
            current_slice_keys = [
                str(item["slice_key"])
                for item in self._select_corrections_for_action(row)
            ]
            for slice_key in current_slice_keys:
                self._conn.execute(
                    "DELETE FROM corrections WHERE slice_key = ?", (slice_key,)
                )
            for correction in previous.get("corrections", []):
                self._conn.execute(
                    "INSERT INTO corrections "
                    "(timestamp, app, title, original_type, corrected_type, "
                    "created_at, slice_key) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        correction["timestamp"],
                        correction["app"],
                        correction["title"],
                        correction["original_type"],
                        correction["corrected_type"],
                        correction.get("created_at") or now_local_iso(),
                        correction["slice_key"],
                    ),
                )
            linked_inbox_id = row["linked_inbox_id"]
            if linked_inbox_id:
                self._conn.execute(
                    "UPDATE inbox SET status = 'dismissed', dismissed = 1, "
                    "resolved_at = ? WHERE id = ? AND status = 'open'",
                    (now_local_iso(), linked_inbox_id),
                )
            self._conn.execute(
                "UPDATE stage_correction_actions SET status = 'undone', undone_at = ? "
                "WHERE id = ?",
                (now_local_iso(), action_id),
            )
            self._conn.commit()
            return {"status": "undone", "id": action_id}
        except Exception:
            self._conn.rollback()
            raise

    def _get_stage_annotation(self, stage_key: str) -> Dict[str, Any]:
        row = self._conn.execute(
            "SELECT stage_key, local_date, is_key, corrected_type, version, updated_at "
            "FROM stage_annotations WHERE stage_key = ?",
            (stage_key,),
        ).fetchone()
        if row is None:
            return {}
        result = dict(row)
        result["is_key"] = bool(result["is_key"])
        return result

    def _select_stage_annotations(self, stage_keys: List[str]) -> List[Dict[str, Any]]:
        if not stage_keys:
            return []
        placeholders = ",".join("?" for _ in stage_keys)
        rows = self._conn.execute(
            "SELECT stage_key, local_date, is_key, corrected_type, version, updated_at "
            f"FROM stage_annotations WHERE stage_key IN ({placeholders})",
            tuple(stage_keys),
        ).fetchall()
        return [dict(row) for row in rows]

    def _select_corrections(self, slice_keys: List[str]) -> List[Dict[str, Any]]:
        if not slice_keys:
            return []
        placeholders = ",".join("?" for _ in slice_keys)
        rows = self._conn.execute(
            "SELECT timestamp, app, title, original_type, corrected_type, "
            "created_at, slice_key FROM corrections "
            f"WHERE slice_key IN ({placeholders})",
            tuple(slice_keys),
        ).fetchall()
        return [dict(row) for row in rows]

    def _select_corrections_for_action(self, action: sqlite3.Row) -> List[Dict[str, Any]]:
        previous = self._safe_json_dict(action["previous_json"])
        keys = {
            str(value)
            for value in previous.get("applied_slice_keys", [])
            if value
        }
        return [{"slice_key": key} for key in keys]

    def _upsert_correction_no_commit(
        self,
        *,
        timestamp: str,
        app: str,
        title: str,
        original_type: str,
        corrected_type: str,
        slice_key: str,
    ) -> None:
        self._conn.execute(
            "INSERT INTO corrections "
            "(timestamp, app, title, original_type, corrected_type, slice_key, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(slice_key) WHERE slice_key IS NOT NULL DO UPDATE SET "
            "timestamp = excluded.timestamp, app = excluded.app, title = excluded.title, "
            "original_type = excluded.original_type, "
            "corrected_type = excluded.corrected_type, created_at = excluded.created_at",
            (
                timestamp,
                app,
                title,
                original_type,
                corrected_type,
                slice_key,
                now_local_iso(),
            ),
        )

    def get_rule_suggestion_decisions(self) -> Dict[Tuple[str, str], str]:
        rows = self._conn.execute(
            "SELECT app, corrected_type, status FROM rule_suggestion_decisions"
        ).fetchall()
        return {
            (row["app"].lower(), row["corrected_type"]): row["status"] for row in rows
        }

    def set_rule_suggestion_status(
        self,
        app: str,
        corrected_type: str,
        status: str,
        rule_name: Optional[str] = None,
    ) -> None:
        self._conn.execute(
            "INSERT INTO rule_suggestion_decisions "
            "(app, corrected_type, status, rule_name, updated_at) "
            "VALUES (?, ?, ?, ?, datetime('now')) "
            "ON CONFLICT(app, corrected_type) DO UPDATE SET "
            "status=excluded.status, rule_name=excluded.rule_name, "
            "updated_at=excluded.updated_at",
            (app.lower(), corrected_type, status, rule_name),
        )
        self._conn.commit()

    # === Scheduler State ===

    def get_scheduler_state(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self._conn.execute(
            "SELECT value FROM scheduler_state WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else default

    def set_scheduler_state(self, key: str, value: str) -> None:
        if key == "semantic_state":
            value = self._redact_sensitive_state_json(value)
        self._conn.execute(
            "INSERT INTO scheduler_state (key, value, updated_at) VALUES (?, ?, datetime('now')) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, value),
        )
        self._conn.commit()

    # === Inbox ===

    def add_inbox_item(
        self,
        signal_type: str,
        severity: float,
        evidence: str = "",
        reason: str = "",
        dedupe_key: Optional[str] = None,
        semantic_key: Optional[str] = None,
    ) -> int:
        timestamp = now_local_iso()
        expires_at = (
            parse_stored_timestamp(timestamp)
            + timedelta(days=self._inbox_expiry_days(signal_type))
        ).isoformat()
        if dedupe_key is not None:
            existing = self._conn.execute(
                "SELECT id FROM inbox WHERE dedupe_key = ?", (dedupe_key,)
            ).fetchone()
            if existing is not None:
                return int(existing["id"])

        if semantic_key is not None:
            self._conn.execute(
                "INSERT INTO inbox "
                "(timestamp, signal_type, severity, evidence, reason, dedupe_key, "
                "semantic_key, occurrence_count, last_seen_at, status, expires_at, "
                "dismissed) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, 'open', ?, 0) "
                "ON CONFLICT(semantic_key) WHERE semantic_key IS NOT NULL "
                "AND status = 'open' DO UPDATE SET "
                "severity = MAX(inbox.severity, excluded.severity), "
                "evidence = excluded.evidence, reason = excluded.reason, "
                "dedupe_key = excluded.dedupe_key, "
                "occurrence_count = inbox.occurrence_count + 1, "
                "last_seen_at = excluded.last_seen_at, "
                "expires_at = excluded.expires_at",
                (
                    timestamp,
                    signal_type,
                    severity,
                    evidence,
                    reason,
                    dedupe_key,
                    semantic_key,
                    timestamp,
                    expires_at,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT id FROM inbox WHERE semantic_key = ? AND status = 'open'",
                (semantic_key,),
            ).fetchone()
            return int(row["id"]) if row else 0

        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO inbox "
            "(timestamp, signal_type, severity, evidence, reason, dedupe_key, "
            "semantic_key, occurrence_count, last_seen_at, status, expires_at, "
            "dismissed) VALUES (?, ?, ?, ?, ?, ?, NULL, 1, ?, 'open', ?, 0)",
            (
                timestamp,
                signal_type,
                severity,
                evidence,
                reason,
                dedupe_key,
                timestamp,
                expires_at,
            ),
        )
        self._conn.commit()
        if cursor.rowcount:
            return int(cursor.lastrowid or 0)
        row = self._conn.execute(
            "SELECT id FROM inbox WHERE dedupe_key = ?", (dedupe_key,)
        ).fetchone()
        return int(row["id"]) if row else 0

    def _expire_inbox_items_no_commit(self, now: datetime) -> int:
        cursor = self._conn.execute(
            "UPDATE inbox SET status = 'expired', dismissed = 1, "
            "resolved_at = COALESCE(resolved_at, expires_at) "
            "WHERE status = 'open' AND expires_at IS NOT NULL "
            "AND datetime(expires_at) <= datetime(?)",
            (now.isoformat(),),
        )
        return cursor.rowcount

    def expire_inbox_items(self, now: Optional[datetime] = None) -> int:
        count = self._expire_inbox_items_no_commit(now or datetime.now().astimezone())
        self._conn.commit()
        return count

    def _inbox_view(self) -> str:
        if not self._readonly:
            self.expire_inbox_items()
            return "inbox"
        return """(SELECT id,timestamp,signal_type,severity,evidence,reason,dedupe_key,
            semantic_key,occurrence_count,last_seen_at,expires_at,
            CASE WHEN overdue THEN 'expired' ELSE status END AS status,
            CASE WHEN overdue THEN 1 ELSE dismissed END AS dismissed,
            CASE WHEN overdue THEN COALESCE(resolved_at,expires_at) ELSE resolved_at END
            AS resolved_at FROM (SELECT *,status='open' AND datetime(expires_at)<=datetime('now')
            AS overdue FROM inbox))"""

    def get_inbox_items(
        self,
        dismissed: Optional[bool] = None,
        limit: int = 50,
        *,
        statuses: Optional[List[str]] = None,
    ) -> List[Dict]:
        inbox = self._inbox_view()
        if statuses is None:
            statuses = (
                ["accepted", "dismissed", "expired"]
                if dismissed is True
                else ["open"]
            )
        invalid = set(statuses) - INBOX_STATUSES
        if invalid:
            raise ValueError(f"Invalid inbox status: {sorted(invalid)[0]}")
        if not statuses:
            return []
        placeholders = ",".join("?" for _ in statuses)
        rows = self._conn.execute(
            "SELECT id, timestamp, signal_type, severity, evidence, reason, dismissed, "
            "dedupe_key, semantic_key, occurrence_count, last_seen_at, status, "
            "resolved_at, expires_at "
            f"FROM {inbox} WHERE status IN ({placeholders}) ORDER BY id DESC LIMIT ?",
            (*statuses, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def resolve_inbox_item(self, item_id: int, status: str) -> str:
        if status not in {"accepted", "dismissed"}:
            raise ValueError("Inbox response must be accepted or dismissed")
        self._expire_inbox_items_no_commit(datetime.now().astimezone())
        row = self._conn.execute(
            "SELECT status FROM inbox WHERE id = ?", (item_id,)
        ).fetchone()
        if row is None:
            self._conn.commit()
            return "not_found"
        current = str(row["status"])
        if current == status:
            self._conn.commit()
            return "unchanged"
        if current != "open":
            self._conn.commit()
            return "conflict"
        self._conn.execute(
            "UPDATE inbox SET status = ?, dismissed = 1, resolved_at = ? WHERE id = ?",
            (status, now_local_iso(), item_id),
        )
        self._conn.commit()
        return "updated"

    def resolve_inbox_items(self, item_ids: List[int], status: str) -> Dict[str, int]:
        if status not in {"accepted", "dismissed"}:
            raise ValueError("Inbox response must be accepted or dismissed")
        ids = sorted({int(item_id) for item_id in item_ids if int(item_id) > 0})
        outcomes = {name: 0 for name in ("updated", "unchanged", "conflict", "not_found")}
        self._expire_inbox_items_no_commit(datetime.now().astimezone())
        now = now_local_iso()
        for item_id in ids:
            row = self._conn.execute(
                "SELECT status FROM inbox WHERE id = ?", (item_id,)
            ).fetchone()
            if row is None:
                outcomes["not_found"] += 1
                continue
            current = str(row["status"])
            if current == status:
                outcomes["unchanged"] += 1
                continue
            if current != "open":
                outcomes["conflict"] += 1
                continue
            self._conn.execute(
                "UPDATE inbox SET status = ?, dismissed = 1, resolved_at = ? "
                "WHERE id = ?",
                (status, now, item_id),
            )
            outcomes["updated"] += 1
        self._conn.commit()
        return outcomes

    def dismiss_inbox_item(self, item_id: int) -> bool:
        return self.resolve_inbox_item(item_id, "dismissed") in {
            "updated",
            "unchanged",
        }

    def archive_open_inbox_items(self) -> int:
        now = now_local_iso()
        cursor = self._conn.execute(
            "UPDATE inbox SET status = 'expired', dismissed = 1, resolved_at = ? "
            "WHERE status = 'open'",
            (now,),
        )
        self._conn.commit()
        return cursor.rowcount

    def get_inbox_item(self, item_id: int) -> Optional[Dict]:
        row = self._conn.execute(
            "SELECT id, timestamp, signal_type, severity, evidence, reason, dismissed, "
            "dedupe_key, semantic_key, occurrence_count, last_seen_at, status, "
            "resolved_at, expires_at "
            "FROM inbox WHERE id = ?",
            (item_id,),
        ).fetchone()
        return dict(row) if row else None

    def get_inbox_health(self) -> Dict[str, Any]:
        inbox = self._inbox_view()
        counts = {status: 0 for status in INBOX_STATUSES}
        rows = self._conn.execute(
            f"SELECT status, COUNT(*) AS count FROM {inbox} GROUP BY status"
        ).fetchall()
        for row in rows:
            counts[str(row["status"])] = int(row["count"])
        oldest = self._conn.execute(
            f"SELECT timestamp FROM {inbox} WHERE status = 'open' "
            "ORDER BY datetime(timestamp) LIMIT 1"
        ).fetchone()
        return {"counts": counts, "oldest_open": oldest["timestamp"] if oldest else None}

    # === Message feed ===

    def add_message(
        self,
        kind: str,
        title: str,
        body: str,
        *,
        severity: float = 0.0,
        detail_url: Optional[str] = None,
        dedupe_key: Optional[str] = None,
    ) -> int:
        timestamp = now_local_iso()
        expires_at = (
            parse_stored_timestamp(timestamp) + timedelta(days=30)
        ).isoformat()
        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO message_feed "
            "(timestamp, kind, title, body, severity, detail_url, dedupe_key, "
            "status, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'unread', ?)",
            (
                timestamp,
                kind,
                title,
                body,
                severity,
                detail_url,
                dedupe_key,
                expires_at,
            ),
        )
        self._conn.commit()
        if cursor.rowcount:
            return int(cursor.lastrowid or 0)
        row = self._conn.execute(
            "SELECT id FROM message_feed WHERE dedupe_key = ?", (dedupe_key,)
        ).fetchone()
        return int(row["id"]) if row else 0

    def expire_messages(self, now: Optional[datetime] = None) -> int:
        value = (now or datetime.now().astimezone()).isoformat()
        cursor = self._conn.execute(
            "DELETE FROM message_feed WHERE datetime(expires_at) <= datetime(?)",
            (value,),
        )
        self._conn.commit()
        return cursor.rowcount

    def get_messages(
        self,
        limit: int = 50,
        *,
        statuses: Optional[List[str]] = None,
    ) -> List[Dict]:
        self.expire_messages()
        selected = statuses or ["unread", "read"]
        invalid = set(selected) - MESSAGE_STATUSES
        if invalid:
            raise ValueError(f"Invalid message status: {sorted(invalid)[0]}")
        if not selected:
            return []
        placeholders = ",".join("?" for _ in selected)
        rows = self._conn.execute(
            "SELECT id, timestamp, kind, title, body, severity, detail_url, "
            "dedupe_key, status, read_at, expires_at FROM message_feed "
            f"WHERE status IN ({placeholders}) ORDER BY id DESC LIMIT ?",
            (*selected, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def mark_messages_read(
        self,
        ids: Optional[List[int]] = None,
        *,
        all_messages: bool = False,
    ) -> int:
        if not all_messages and not ids:
            return 0
        now = now_local_iso()
        if all_messages:
            cursor = self._conn.execute(
                "UPDATE message_feed SET status = 'read', read_at = ? "
                "WHERE status = 'unread'",
                (now,),
            )
        else:
            unique_ids = sorted({int(item_id) for item_id in ids or [] if int(item_id) > 0})
            if not unique_ids:
                return 0
            placeholders = ",".join("?" for _ in unique_ids)
            cursor = self._conn.execute(
                "UPDATE message_feed SET status = 'read', read_at = ? "
                f"WHERE status = 'unread' AND id IN ({placeholders})",
                (now, *unique_ids),
            )
        self._conn.commit()
        return cursor.rowcount

    def get_message_health(self) -> Dict[str, Any]:
        if not self._readonly:
            self.expire_messages()
        counts = {status: 0 for status in MESSAGE_STATUSES}
        rows = self._conn.execute(
            "SELECT status, COUNT(*) AS count FROM message_feed "
            "WHERE expires_at IS NULL OR datetime(expires_at)>datetime('now') GROUP BY status"
        ).fetchall()
        for row in rows:
            counts[str(row["status"])] = int(row["count"])
        return {"counts": counts}

    # === Delivery Log ===

    def record_delivery(
        self,
        kind: str,
        channel: str,
        status: str,
        reason: str = "",
        title: str = "",
        dedupe_key: Optional[str] = None,
    ) -> int:
        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO delivery_log "
            "(timestamp, kind, channel, status, reason, title, dedupe_key) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (now_local_iso(), kind, channel, status, reason, title, dedupe_key),
        )
        self._conn.commit()
        if cursor.rowcount:
            return int(cursor.lastrowid or 0)
        row = self._conn.execute(
            "SELECT id FROM delivery_log WHERE dedupe_key = ?", (dedupe_key,)
        ).fetchone()
        return int(row["id"]) if row else 0

    def get_recent_delivery_logs(self, limit: int = 10) -> List[Dict]:
        rows = self._conn.execute(
            "SELECT id, timestamp, kind, channel, status, reason, title, dedupe_key "
            "FROM delivery_log ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_recent_delivery_issue(self) -> Optional[Dict]:
        row = self._conn.execute(
            "SELECT id, timestamp, kind, channel, status, reason, title, dedupe_key "
            "FROM delivery_log WHERE status IN ('failed', 'suppressed') "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        return dict(row) if row else None

    # === Screenshot events ===

    def save_screenshot_event(
        self,
        timestamp: str,
        app: Optional[str],
        title: Optional[str],
        activity_type: Optional[str],
        confidence: Optional[float],
        trigger_reason: Optional[str],
        diff_ratio: Optional[float],
        content_type: Optional[str],
        brightness: Optional[float],
        ocr_text: Optional[str],
        state_snapshot_id: Optional[int],
        vision_json: Optional[Dict[str, Any]] = None,
        vision_status: str = "",
        vision_error_code: str = "",
        vision_http_status: Optional[int] = None,
        vision_latency_ms: Optional[int] = None,
        vision_request_id: str = "",
        vision_input_tokens: int = 0,
        vision_output_tokens: int = 0,
    ) -> int:
        cursor = self._conn.execute(
            "INSERT INTO screenshot_events "
            "(timestamp, app, title, activity_type, confidence, trigger_reason, "
            "diff_ratio, content_type, brightness, ocr_text, state_snapshot_id, "
            "vision_json, vision_status, vision_error_code, vision_http_status, "
            "vision_latency_ms, vision_request_id, vision_input_tokens, "
            "vision_output_tokens) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                timestamp,
                app or "",
                title or "",
                activity_type,
                confidence,
                trigger_reason,
                diff_ratio,
                content_type,
                brightness,
                ocr_text,
                state_snapshot_id,
                json.dumps(
                    self._safe_vision_payload(vision_json or {}),
                    ensure_ascii=False,
                ),
                vision_status or "",
                vision_error_code or "",
                vision_http_status,
                vision_latency_ms,
                vision_request_id or "",
                max(0, int(vision_input_tokens or 0)),
                max(0, int(vision_output_tokens or 0)),
            ),
        )
        self._conn.commit()
        return int(cursor.lastrowid or 0)

    def get_screenshot_events(self, day: str, limit: int = 100) -> List[Dict]:
        limit = max(1, min(int(limit), 1000))
        rows = self._conn.execute(
            "SELECT id, timestamp, app, title, activity_type, confidence, "
            "trigger_reason, diff_ratio, content_type, brightness, ocr_text, "
            "state_snapshot_id, vision_json, vision_status, vision_error_code, "
            "vision_http_status, vision_latency_ms, vision_request_id, "
            "vision_input_tokens, vision_output_tokens, created_at "
            "FROM screenshot_events WHERE substr(timestamp, 1, 10) = ? "
            "ORDER BY timestamp ASC, id ASC LIMIT ?",
            (day, limit),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["vision"] = self._safe_json_dict(item.get("vision_json"))
            result.append(item)
        return result

    def get_screenshot_source_state(
        self, day: str, *, before: Optional[datetime] = None
    ) -> Dict[str, int]:
        if before is not None:
            # Mixed legacy UTC strings and local ISO offsets cannot be compared as text.
            ids = [
                event_id
                for event_id, stamp in self._conn.execute(
                    "SELECT id,timestamp FROM screenshot_events WHERE substr(timestamp,1,10)=?",
                    (day,),
                )
                if parse_stored_timestamp(stamp) < before
            ]
            return dict(source_event_count=len(ids), source_event_max_id=max(ids, default=0))
        row = self._conn.execute(
            "SELECT COUNT(*) AS source_event_count, "
            "COALESCE(MAX(id), 0) AS source_event_max_id "
            "FROM screenshot_events WHERE substr(timestamp, 1, 10) = ?",
            (day,),
        ).fetchone()
        return {
            "source_event_count": int(row["source_event_count"] if row else 0),
            "source_event_max_id": int(row["source_event_max_id"] if row else 0),
        }

    def update_screenshot_event_vision(
        self,
        event_id: int,
        vision_json: Optional[Dict[str, Any]],
        vision_status: str,
        *,
        error_code: str = "",
        http_status: Optional[int] = None,
        latency_ms: Optional[int] = None,
        request_id: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> bool:
        cursor = self._conn.execute(
            "UPDATE screenshot_events SET vision_json = ?, vision_status = ?, "
            "vision_error_code = ?, vision_http_status = ?, vision_latency_ms = ?, "
            "vision_request_id = ?, vision_input_tokens = ?, vision_output_tokens = ? "
            "WHERE id = ?",
            (
                json.dumps(
                    self._safe_vision_payload(vision_json or {}),
                    ensure_ascii=False,
                ),
                vision_status,
                error_code or "",
                http_status,
                latency_ms,
                request_id or "",
                max(0, int(input_tokens or 0)),
                max(0, int(output_tokens or 0)),
                event_id,
            ),
        )
        self._conn.commit()
        return cursor.rowcount == 1

    def get_latest_screenshot_event(self) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            "SELECT id, timestamp, app, title, vision_json, vision_status, "
            "vision_error_code, vision_http_status, vision_latency_ms, "
            "vision_request_id, vision_input_tokens, vision_output_tokens, created_at "
            "FROM screenshot_events "
            "ORDER BY timestamp DESC, id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        item = dict(row)
        item["vision"] = self._safe_json_dict(item.get("vision_json"))
        return item

    def mark_stale_vision_pending(self, cutoff: str) -> int:
        cursor = self._conn.execute(
            "UPDATE screenshot_events SET vision_status = 'failed', "
            "vision_error_code = 'interrupted' "
            "WHERE vision_status = 'pending' "
            "AND julianday(timestamp) < julianday(?)",
            (cutoff,),
        )
        self._conn.commit()
        return cursor.rowcount

    def count_screenshot_events_since(self, timestamp: str) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS count FROM screenshot_events "
            "WHERE julianday(timestamp) >= julianday(?)",
            (timestamp,),
        ).fetchone()
        return int(row["count"] if row else 0)

    # === Work content ===

    def replace_work_content_items_for_day(
        self,
        day: str,
        items: List[WorkContent],
        *,
        source_event_count: int,
        source_event_max_id: int,
        source_fingerprint: str = "",
    ) -> None:
        try:
            self._conn.execute("BEGIN")
            self._conn.execute("DELETE FROM work_content_items WHERE date = ?", (day,))
            self._conn.executemany(
                "INSERT INTO work_content_items "
                "(date, task_id, title, project, started_at, ended_at, duration_sec, "
                "intent, summary, outcome, next_step, confidence, evidence_json, "
                "source_version, source_event_count, source_event_max_id, "
                "source_fingerprint) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        item.date,
                        item.task_id,
                        item.title,
                        item.project,
                        item.started_at,
                        item.ended_at,
                        item.duration_sec,
                        item.intent,
                        item.summary,
                        item.outcome,
                        item.next_step,
                        item.confidence,
                        json.dumps(item.evidence, ensure_ascii=False),
                        item.source_version,
                        max(0, int(source_event_count)),
                        max(0, int(source_event_max_id)),
                        str(source_fingerprint or ""),
                    )
                    for item in items
                ],
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def get_work_content_items_for_day(self, day: str) -> List[Dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT date, task_id, title, project, started_at, ended_at, duration_sec, "
            "intent, summary, outcome, next_step, confidence, evidence_json, "
            "source_version FROM work_content_items WHERE date = ? "
            "ORDER BY started_at ASC, id ASC",
            (day,),
        ).fetchall()
        output = []
        for row in rows:
            item = dict(row)
            item["evidence"] = self._safe_json_list(item.pop("evidence_json", "[]"))
            output.append(item)
        return output

    def get_work_content_source_state(self, day: str) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            "SELECT source_version, source_event_count, source_event_max_id, "
            "source_fingerprint "
            "FROM work_content_items WHERE date = ? ORDER BY id ASC LIMIT 1",
            (day,),
        ).fetchone()
        if row is None:
            return None
        return {
            "source_version": int(row["source_version"] or 0),
            "source_event_count": int(row["source_event_count"] or 0),
            "source_event_max_id": int(row["source_event_max_id"] or 0),
            "source_fingerprint": str(row["source_fingerprint"] or ""),
        }

    def delete_work_content_items_for_day(self, day: str) -> None:
        self._conn.execute("DELETE FROM work_content_items WHERE date = ?", (day,))
        self._conn.commit()

    # === Daily insights ===

    def save_daily_insights(self, day: str, insights: List[object]) -> None:
        self._conn.executemany(
            "INSERT INTO daily_insights "
            "(date, kind, title, body, evidence_json, suggestion, severity, "
            "confidence, source_version, source_fingerprint, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now')) "
            "ON CONFLICT(date, kind, title) DO UPDATE SET "
            "body=excluded.body, evidence_json=excluded.evidence_json, "
            "suggestion=excluded.suggestion, severity=excluded.severity, "
            "confidence=excluded.confidence, source_version=excluded.source_version, "
            "source_fingerprint=excluded.source_fingerprint, "
            "created_at=datetime('now')",
            [
                (
                    day,
                    self._insight_value(insight, "kind"),
                    self._insight_value(insight, "title"),
                    self._insight_value(insight, "body"),
                    json.dumps(
                        self._insight_value(insight, "evidence", []),
                        ensure_ascii=False,
                    ),
                    self._insight_value(insight, "suggestion", ""),
                    self._insight_value(insight, "severity", 0.0),
                    self._insight_value(insight, "confidence", 0.0),
                    self._insight_value(insight, "source_version", 1),
                    self._insight_value(insight, "source_fingerprint", ""),
                )
                for insight in insights
            ],
        )
        self._conn.commit()

    @staticmethod
    def _insight_value(insight: object, key: str, default=None):
        if isinstance(insight, dict):
            return insight.get(key, default)
        return getattr(insight, key, default)

    def get_daily_insights(self, day: str) -> List[Dict]:
        rows = self._conn.execute(
            "SELECT date, kind, title, body, evidence_json, suggestion, severity, "
            "confidence, source_version, source_fingerprint, created_at "
            "FROM daily_insights WHERE date = ? "
            "ORDER BY severity DESC, confidence DESC, id ASC",
            (day,),
        ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["evidence"] = self._safe_json_list(item.get("evidence_json"))
            result.append(item)
        return result

    def delete_daily_insights(self, day: str) -> None:
        self._conn.execute("DELETE FROM daily_insights WHERE date = ?", (day,))
        self._conn.commit()

    # === Task sessions ===

    def save_task_session(
        self,
        task_id: str,
        label: str,
        project: Optional[str],
        intent: str,
        started_at: str,
        ended_at: Optional[str],
        accumulated_sec: float,
        modes: List[str],
        blockers: List[str],
        outcome: str,
        confidence: float,
    ) -> int:
        session = TaskSession(
            task_id=task_id,
            label=label,
            project=project,
            intent=intent,
            started_at=datetime.fromisoformat(started_at),
            ended_at=datetime.fromisoformat(ended_at) if ended_at else None,
            accumulated_sec=accumulated_sec,
            modes=modes,
            blockers=blockers,
            outcome=outcome,
            confidence=confidence,
        )
        self.upsert_task_session(session)
        row = self._conn.execute(
            "SELECT id FROM task_sessions WHERE session_uid = ?",
            (session.session_uid,),
        ).fetchone()
        return int(row["id"]) if row else 0

    def upsert_task_session(self, session: TaskSession) -> None:
        self._upsert_task_session_no_commit(session)
        self._conn.commit()

    @staticmethod
    def _task_session_params(session: TaskSession) -> Tuple:
        return (
            session.session_uid,
            session.task_id,
            session.label,
            session.project,
            session.intent,
            session.started_at.isoformat(),
            session.ended_at.isoformat() if session.ended_at else None,
            session.accumulated_sec,
            json.dumps(session.modes, ensure_ascii=False),
            json.dumps(session.blockers, ensure_ascii=False),
            session.outcome,
            session.confidence,
            json.dumps(
                [item.__dict__ for item in session.evidence],
                ensure_ascii=False,
            ),
            json.dumps(session.source, ensure_ascii=False),
            session.local_date or task_local_date(session.started_at),
            (
                session.last_observed_at.isoformat()
                if session.last_observed_at
                else session.started_at.isoformat()
            ),
            session.version,
        )

    def finish_task_session(
        self,
        session_uid: str,
        ended_at: str,
        outcome: str,
    ) -> None:
        self._conn.execute(
            "UPDATE task_sessions SET ended_at = ?, last_observed_at = ?, "
            "outcome = ?, updated_at = datetime('now') "
            "WHERE session_uid = ?",
            (ended_at, ended_at, outcome, session_uid),
        )
        self._conn.commit()

    def upsert_task_daily_summary(
        self, day: str, task_id: str, label: str, total_sec: float
    ) -> None:
        self._conn.execute(
            "INSERT INTO task_daily_summary (date, task_id, label, total_sec) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(date, task_id) DO UPDATE SET "
            "label=excluded.label, "
            "total_sec=task_daily_summary.total_sec + excluded.total_sec",
            (day, task_id, label, total_sec),
        )
        self._conn.commit()

    def get_task_daily_summary(self, day: str) -> List[Dict]:
        rows = self._conn.execute(
            "SELECT task_id, label, total_sec FROM task_daily_summary "
            "WHERE date = ? ORDER BY total_sec DESC",
            (day,),
        ).fetchall()
        return [dict(row) for row in rows]

    def get_task_sessions_for_day(self, day: str) -> List[Dict]:
        return self.get_task_timeline(day)

    def get_active_task_session(self) -> Optional[Dict]:
        row = self._conn.execute(
            "SELECT * FROM task_sessions "
            "WHERE outcome = 'in_progress' AND ended_at IS NULL "
            "ORDER BY datetime(COALESCE(last_observed_at, started_at)) DESC, "
            "id DESC LIMIT 1"
        ).fetchone()
        return self._task_row_to_dict(row) if row else None

    def get_task_timeline(self, day: str) -> List[Dict]:
        rows = self._conn.execute(
            "SELECT * FROM task_sessions WHERE local_date = ? ORDER BY started_at",
            (day,),
        ).fetchall()
        return [self._task_row_to_dict(row) for row in rows]

    def get_task_session_summary(self, day: str) -> List[Dict]:
        rows = self._conn.execute(
            "SELECT sessions.task_id, "
            "(SELECT latest.label FROM task_sessions AS latest "
            " WHERE latest.local_date = ? AND latest.task_id = sessions.task_id "
            " ORDER BY datetime(COALESCE(latest.last_observed_at, "
            " latest.started_at)) DESC, latest.id DESC LIMIT 1) AS label, "
            "SUM(sessions.accumulated_sec) AS total_sec "
            "FROM task_sessions AS sessions WHERE sessions.local_date = ? "
            "GROUP BY sessions.task_id ORDER BY total_sec DESC",
            (day, day),
        ).fetchall()
        return [dict(row) for row in rows if row["total_sec"]]

    def rebuild_task_daily_summary(self, day: str) -> None:
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            self._rebuild_task_daily_summary_no_commit(day)
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    def replace_task_sessions_for_day(
        self, day: str, sessions: List[TaskSession], *, allow_active: bool = False
    ) -> None:
        self._validate_task_sessions(sessions)
        if any((s.local_date or task_local_date(s.started_at)) != day for s in sessions):
            raise ValueError("replacement session outside target date")
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            if not allow_active:
                active = self._conn.execute(
                    "SELECT 1 FROM task_sessions WHERE local_date = ? "
                    "AND outcome = 'in_progress' AND ended_at IS NULL LIMIT 1", (day,)
                ).fetchone()
                if active is not None:
                    raise RuntimeError(f"refusing to replace {day}: a live task session is active")
            self._conn.execute(
                "DELETE FROM task_sessions WHERE local_date = ?", (day,)
            )
            for session in sessions:
                self._upsert_task_session_no_commit(session)
            self._rebuild_task_daily_summary_no_commit(day)
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise

    @staticmethod
    def _validate_task_sessions(sessions: List[TaskSession]) -> None:
        intervals = []
        for session in sessions:
            end = session.ended_at or session.last_observed_at
            if end is None or end < session.started_at:
                raise ValueError("replacement sessions require a valid closed interval")
            elapsed = max(0.0, (end - session.started_at).total_seconds())
            if session.accumulated_sec > elapsed + 1.0:
                raise ValueError("task session accumulated time exceeds its interval")
            intervals.append((session.started_at, end))
        intervals.sort(key=lambda item: item[0])
        for previous, current in zip(intervals, intervals[1:]):
            if current[0] < previous[1]:
                raise ValueError("task replacement contains overlapping sessions")

    def _upsert_task_session_no_commit(self, session: TaskSession) -> None:
        # Replay rows never extend the original live session's confirmation window.
        if not session.source.get("replayed"):
            record = self._conn.execute(
                "SELECT label FROM task_confirmations WHERE session_uid=?",
                (session.session_uid,),
            ).fetchone()
            if record:
                from aw_coach.task_models import TaskEvidence
                session.label = record["label"]
                session.confidence = 1.0
                session.source["user_confirmed"] = True
                session.evidence = [e for e in session.evidence if e.source != "user_confirmation"]
                session.evidence.append(TaskEvidence("user_confirmation", session.label, 1.0))
                if session.ended_at:
                    self._conn.execute(
                        "UPDATE task_confirmations SET ended_at=? "
                        "WHERE session_uid=? AND ended_at IS NULL",
                        (session.ended_at.isoformat(), session.session_uid),
                    )
        self._conn.execute(
            "INSERT INTO task_sessions "
            "(session_uid, task_id, label, project, intent, started_at, ended_at, "
            "accumulated_sec, modes_json, blockers_json, outcome, confidence, "
            "evidence_json, source_json, local_date, last_observed_at, version, "
            "updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, "
            "datetime('now')) "
            "ON CONFLICT(session_uid) DO UPDATE SET "
            "task_id=excluded.task_id, label=excluded.label, project=excluded.project, "
            "intent=excluded.intent, started_at=excluded.started_at, "
            "ended_at=excluded.ended_at, accumulated_sec=excluded.accumulated_sec, "
            "modes_json=excluded.modes_json, blockers_json=excluded.blockers_json, "
            "outcome=excluded.outcome, confidence=excluded.confidence, "
            "evidence_json=excluded.evidence_json, source_json=excluded.source_json, "
            "local_date=excluded.local_date, "
            "last_observed_at=excluded.last_observed_at, "
            "version=excluded.version, updated_at=datetime('now')",
            self._task_session_params(session),
        )

    def _rebuild_task_daily_summary_no_commit(self, day: str) -> None:
        rows = self.get_task_session_summary(day)
        self._conn.execute("DELETE FROM task_daily_summary WHERE date = ?", (day,))
        self._conn.executemany(
            "INSERT INTO task_daily_summary (date, task_id, label, total_sec) "
            "VALUES (?, ?, ?, ?)",
            [
                (day, row["task_id"], row["label"], row["total_sec"])
                for row in rows
            ],
        )

    def task_session_from_row(self, row: Dict[str, Any]) -> TaskSession:
        return TaskSession.from_dict(row)

    def _task_row_to_dict(self, row: sqlite3.Row) -> Dict[str, Any]:
        data = dict(row)
        data["modes"] = self._safe_json_list(data.get("modes_json"))
        data["blockers"] = self._safe_json_list(data.get("blockers_json"))
        data["evidence"] = self._safe_json_list(data.get("evidence_json"))
        data["source"] = self._safe_json_dict(data.get("source_json"))
        return data

    @staticmethod
    def _safe_json_list(raw: Any) -> List[Any]:
        try:
            value = json.loads(raw or "[]")
        except (TypeError, json.JSONDecodeError):
            return []
        return value if isinstance(value, list) else []

    @staticmethod
    def _safe_json_dict(raw: Any) -> Dict[str, Any]:
        try:
            value = json.loads(raw or "{}")
        except (TypeError, json.JSONDecodeError):
            return {}
        return value if isinstance(value, dict) else {}

    @staticmethod
    def _safe_vision_payload(value: Dict[str, Any]) -> Dict[str, Any]:
        """Keep model output for local evidence review, but drop legacy OCR fields."""
        allowed = (
            "activity",
            "category",
            "confidence",
            "summary",
            "task_label",
            "project_hint",
            "screen_state",
            "visible_text",
            "ui_entities",
            "concerns",
            "raw_response",
        )
        return {key: value[key] for key in allowed if key in value}

    # === Editable report documents and revision history ===

    def save_checked_daily(
        self, expected: Dict[str, Any], **values: Any
    ) -> Dict[str, Any]:
        """Candidates can advance without changing the editor version."""
        with self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            current = self.get_report_document(report_key=values["report_key"]) or {}
            if any(expected[k] != current.get(k) for k in (
                "id", "version", "candidate_revision", "source_fingerprint"
            )):
                raise ReportVersionConflict(current)
            return self.save_generated_report(**values)

    def save_generated_report(
        self,
        *,
        report_key: str,
        kind: str,
        period_start: str,
        period_end: str,
        content_md: str,
        facts: List[Dict[str, Any]],
        source_fingerprint: str,
        status: str = "final",
        origin: str = "generated",
    ) -> Dict[str, Any]:
        """Save generated content without overwriting a user-owned revision.

        When the current document was edited or explicitly restored, a new
        generated result is retained as a candidate revision.  The current
        content remains unchanged until the user chooses that candidate, and
        the document version is not bumped by candidate arrival. A legacy
        import stays protected once the skill has proposed an analysis.
        Ordinary first regeneration retains the old compatibility behavior.
        """
        facts_json = json.dumps(facts, ensure_ascii=False, sort_keys=True)
        row = self._conn.execute(
            "SELECT * FROM report_documents WHERE report_key = ?",
            (report_key,),
        ).fetchone()
        if row is None:
            cursor = self._conn.execute(
                "INSERT INTO report_documents "
                "(report_key, kind, period_start, period_end, status, content_md, "
                "facts_json, source_fingerprint, current_revision, version, "
                "current_origin) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 1, ?)",
                (
                    report_key,
                    kind,
                    period_start,
                    period_end,
                    status,
                    content_md,
                    facts_json,
                    source_fingerprint,
                    origin,
                ),
            )
            if cursor.lastrowid is None:
                raise RuntimeError("SQLite did not return a report document id")
            report_id = int(cursor.lastrowid)
            self._conn.execute(
                "INSERT INTO report_revisions "
                "(report_id, revision, origin, content_md, facts_json, "
                "source_fingerprint) VALUES (?, 1, ?, ?, ?, ?)",
                (report_id, origin, content_md, facts_json, source_fingerprint),
            )
            self._conn.commit()
            return self.get_report_document(report_id=report_id) or {}

        report_id = int(row["id"])
        if (
            str(row["content_md"]) == content_md
            and str(row["source_fingerprint"]) == source_fingerprint
            and str(row["status"]) == status
        ):
            return self._report_row_to_dict(row)

        current_origin = str(row["current_origin"])
        current_version = int(row["version"])
        protects_current = current_origin in {"user", "restored"} or (
            current_origin == "imported"
            and (origin == "analysis" or row["candidate_revision"] is not None)
        )
        if protects_current and row["candidate_revision"] is not None:
            candidate = self._conn.execute(
                "SELECT content_md, source_fingerprint FROM report_revisions "
                "WHERE report_id = ? AND revision = ?",
                (report_id, int(row["candidate_revision"])),
            ).fetchone()
            if (
                candidate is not None
                and str(candidate["content_md"]) == content_md
                and str(candidate["source_fingerprint"]) == source_fingerprint
            ):
                return self._report_row_to_dict(row)

        next_revision = self._next_report_revision(report_id)
        self._conn.execute(
            "INSERT INTO report_revisions "
            "(report_id, revision, origin, content_md, facts_json, "
            "source_fingerprint) VALUES (?, ?, ?, ?, ?, ?)",
            (
                report_id,
                next_revision,
                origin,
                content_md,
                facts_json,
                source_fingerprint,
            ),
        )
        if protects_current:
            # Candidate arrival leaves the version alone so an open editor
            # session is not invalidated with a false conflict.
            update_cursor = self._conn.execute(
                "UPDATE report_documents SET status = ?, candidate_revision = ?, "
                "update_available = 1, "
                "updated_at = datetime('now') WHERE id = ? AND version = ?",
                (status, next_revision, report_id, current_version),
            )
        else:
            update_cursor = self._conn.execute(
                "UPDATE report_documents SET kind = ?, period_start = ?, "
                "period_end = ?, status = ?, content_md = ?, facts_json = ?, "
                "source_fingerprint = ?, current_revision = ?, "
                "current_origin = ?, candidate_revision = NULL, "
                "update_available = 0, version = version + 1, "
                "updated_at = datetime('now') WHERE id = ? AND version = ?",
                (
                    kind,
                    period_start,
                    period_end,
                    status,
                    content_md,
                    facts_json,
                    source_fingerprint,
                    next_revision,
                    origin,
                    report_id,
                    current_version,
                ),
            )
        if update_cursor.rowcount != 1:
            # A user edit won the race after our initial read. Roll back the
            # generated revision and retry against the now-current ownership.
            self._conn.rollback()
            return self.save_generated_report(
                report_key=report_key,
                kind=kind,
                period_start=period_start,
                period_end=period_end,
                content_md=content_md,
                facts=facts,
                source_fingerprint=source_fingerprint,
                status=status,
                origin=origin,
            )
        self._conn.commit()
        return self.get_report_document(report_id=report_id) or {}

    def import_report_if_missing(
        self,
        *,
        report_key: str,
        kind: str,
        period_start: str,
        period_end: str,
        content_md: str,
    ) -> Dict[str, Any]:
        """Import a legacy Markdown report once, preserving it as user-owned."""
        existing = self.get_report_document(report_key=report_key)
        if existing is not None:
            return existing
        fingerprint = hashlib.sha256(content_md.encode("utf-8")).hexdigest()
        return self.save_generated_report(
            report_key=report_key,
            kind=kind,
            period_start=period_start,
            period_end=period_end,
            content_md=content_md,
            facts=[],
            source_fingerprint=f"legacy:{fingerprint}",
            status="final",
            origin="imported",
        )

    def get_report_document(
        self,
        *,
        report_id: Optional[int] = None,
        report_key: Optional[str] = None,
    ) -> Optional[Dict[str, Any]]:
        if report_id is None and report_key is None:
            raise ValueError("report_id or report_key is required")
        if report_id is not None:
            row = self._conn.execute(
                "SELECT * FROM report_documents WHERE id = ?", (report_id,)
            ).fetchone()
        else:
            row = self._conn.execute(
                "SELECT * FROM report_documents WHERE report_key = ?", (report_key,)
            ).fetchone()
        return self._report_row_to_dict(row) if row is not None else None

    def list_report_documents(
        self, *, kind: Optional[str] = None, limit: int = 100
    ) -> List[Dict[str, Any]]:
        if kind:
            rows = self._conn.execute(
                "SELECT * FROM report_documents WHERE kind = ? "
                "ORDER BY period_start DESC LIMIT ?",
                (kind, max(1, limit)),
            ).fetchall()
        else:
            rows = self._conn.execute(
                "SELECT * FROM report_documents ORDER BY period_start DESC LIMIT ?",
                (max(1, limit),),
            ).fetchall()
        return [self._report_row_to_dict(row) for row in rows]

    def get_report_revisions(self, report_id: int) -> List[Dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM report_revisions WHERE report_id = ? "
            "ORDER BY revision DESC",
            (report_id,),
        ).fetchall()
        return [self._report_revision_row_to_dict(row) for row in rows]

    def get_report_revision(
        self, report_id: int, revision: int
    ) -> Optional[Dict[str, Any]]:
        row = self._conn.execute(
            "SELECT * FROM report_revisions WHERE report_id = ? AND revision = ?",
            (report_id, revision),
        ).fetchone()
        return self._report_revision_row_to_dict(row) if row is not None else None

    def save_report_edit(
        self,
        report_id: int,
        content_md: str,
        *,
        expected_version: int,
    ) -> Dict[str, Any]:
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT * FROM report_documents WHERE id = ?", (report_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"report {report_id} not found")
            if int(row["version"]) != expected_version:
                raise ReportVersionConflict(self._report_row_to_dict(row))
            next_revision = self._next_report_revision(report_id)
            self._conn.execute(
                "INSERT INTO report_revisions "
                "(report_id, revision, origin, content_md, facts_json, "
                "source_fingerprint) VALUES (?, ?, 'user', ?, ?, ?)",
                (
                    report_id,
                    next_revision,
                    content_md,
                    str(row["facts_json"]),
                    str(row["source_fingerprint"]),
                ),
            )
            self._conn.execute(
                "UPDATE report_documents SET content_md = ?, current_revision = ?, "
                "current_origin = 'user', version = version + 1, "
                "updated_at = datetime('now') WHERE id = ?",
                (content_md, next_revision, report_id),
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return self.get_report_document(report_id=report_id) or {}

    def restore_report_revision(
        self,
        report_id: int,
        revision: int,
        *,
        expected_version: Optional[int] = None,
        expected_candidate: Optional[int] = None,
    ) -> Dict[str, Any]:
        try:
            self._conn.execute("BEGIN IMMEDIATE")
            document = self._conn.execute(
                "SELECT * FROM report_documents WHERE id = ?", (report_id,)
            ).fetchone()
            if document is None:
                raise KeyError(f"report {report_id} not found")
            if (
                expected_version is not None
                and int(document["version"]) != expected_version
            ):
                raise ReportVersionConflict(self._report_row_to_dict(document))
            if expected_candidate is not None and (
                expected_candidate != revision
                or document["candidate_revision"] != expected_candidate
            ):
                raise ReportVersionConflict(self._report_row_to_dict(document))
            if revision == int(document["current_revision"]):
                # Restoring the live revision would only duplicate it.
                self._conn.commit()
                return self.get_report_document(report_id=report_id) or {}
            selected = self._conn.execute(
                "SELECT * FROM report_revisions "
                "WHERE report_id = ? AND revision = ?",
                (report_id, revision),
            ).fetchone()
            if selected is None:
                raise KeyError(f"report revision {revision} not found")
            # Accepting the pending candidate hands the document back to the
            # generator; restoring an older revision keeps it user-protected.
            origin = (
                "generated"
                if document["candidate_revision"] is not None
                and revision == int(document["candidate_revision"])
                else "restored"
            )
            next_revision = self._next_report_revision(report_id)
            self._conn.execute(
                "INSERT INTO report_revisions "
                "(report_id, revision, origin, content_md, facts_json, "
                "source_fingerprint) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    report_id,
                    next_revision,
                    origin,
                    str(selected["content_md"]),
                    str(selected["facts_json"]),
                    str(selected["source_fingerprint"]),
                ),
            )
            self._conn.execute(
                "UPDATE report_documents SET content_md = ?, facts_json = ?, "
                "source_fingerprint = ?, current_revision = ?, "
                "current_origin = ?, candidate_revision = NULL, "
                "update_available = 0, version = version + 1, "
                "updated_at = datetime('now') WHERE id = ?",
                (
                    str(selected["content_md"]),
                    str(selected["facts_json"]),
                    str(selected["source_fingerprint"]),
                    next_revision,
                    origin,
                    report_id,
                ),
            )
            self._conn.commit()
        except Exception:
            self._conn.rollback()
            raise
        return self.get_report_document(report_id=report_id) or {}

    def _next_report_revision(self, report_id: int) -> int:
        row = self._conn.execute(
            "SELECT COALESCE(MAX(revision), 0) + 1 AS next_revision "
            "FROM report_revisions WHERE report_id = ?",
            (report_id,),
        ).fetchone()
        return int(row["next_revision"])

    def _report_row_to_dict(self, row: sqlite3.Row) -> Dict[str, Any]:
        data = dict(row)
        data["facts"] = self._safe_json_list(data.pop("facts_json", "[]"))
        data["update_available"] = bool(data.get("update_available"))
        return data

    def _report_revision_row_to_dict(self, row: sqlite3.Row) -> Dict[str, Any]:
        data = dict(row)
        data["facts"] = self._safe_json_list(data.pop("facts_json", "[]"))
        return data

    # === State Snapshots (change-only) ===

    def save_state_snapshot(self, state_json: str, change_reason: str) -> None:
        state_json = self._redact_sensitive_state_json(state_json)
        self._conn.execute(
            "INSERT INTO state_snapshots (timestamp, state_json, change_reason) VALUES (?, ?, ?)",
            (datetime.now().isoformat(timespec="seconds"), state_json, change_reason),
        )
        self._conn.commit()

    def get_last_state_snapshot(self) -> Optional[Dict]:
        row = self._conn.execute(
            "SELECT state_json, change_reason, timestamp FROM state_snapshots "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return {
            "state_json": row["state_json"],
            "change_reason": row["change_reason"],
            "timestamp": row["timestamp"],
        }

    def get_state_snapshots(self, since: Optional[str] = None, limit: int = 1000) -> List[Dict]:
        if since:
            rows = self._conn.execute(
                "SELECT timestamp, state_json, change_reason FROM state_snapshots "
                "WHERE datetime(timestamp) >= datetime(?) ORDER BY timestamp DESC LIMIT ?",
                (since, limit),
            )
        else:
            rows = self._conn.execute(
                "SELECT timestamp, state_json, change_reason FROM state_snapshots "
                "ORDER BY timestamp DESC LIMIT ?",
                (limit,),
            )
        return [
            {
                "timestamp": r["timestamp"],
                "state_json": r["state_json"],
                "change_reason": r["change_reason"],
            }
            for r in rows
        ]

    def close(self) -> None:
        if self._closed:
            return
        self._conn.close()
        self._closed = True

    def __enter__(self) -> "Storage":
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def __del__(self) -> None:
        """Best-effort safety net for short-lived CLI/test callers."""
        if getattr(self, "_closed", True):
            return
        try:
            self._conn.close()
        except Exception:
            pass
        self._closed = True
