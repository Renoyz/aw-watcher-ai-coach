"""Tests for SQLite storage layer."""

import json
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from aw_coach.daily_insights import DailyInsight
from aw_coach.storage import SCHEMA_VERSION, Storage
from aw_coach.task_models import TaskEvidence, TaskSession, stable_session_uid
from aw_coach.time_utils import parse_stored_timestamp


def test_session_uid_is_canonical_across_offsets():
    utc_start = datetime(2026, 6, 23, 1, 0, tzinfo=timezone.utc)
    shanghai_start = datetime.fromisoformat("2026-06-23T09:00:00+08:00")

    assert stable_session_uid("task:1", utc_start) == stable_session_uid(
        "task:1", shanghai_start
    )


@pytest.fixture
def storage(tmp_path):
    db_path = tmp_path / "test.db"
    value = Storage(db_path)
    try:
        yield value
    finally:
        value.close()


class TestCostLog:
    def test_record_and_query_monthly(self, storage):
        storage.record_cost("gpt-4o-mini", 500, 100, 0.05, "batch_classify")
        storage.record_cost("gpt-4o-mini", 300, 80, 0.03, "generate_report")
        assert storage.get_monthly_cost() == pytest.approx(0.08)

    def test_monthly_cost_only_current_month(self, storage):
        storage.record_cost("gpt-4o-mini", 500, 100, 0.05, "batch_classify")
        # Manually insert old record
        last_month = datetime.now() - timedelta(days=35)
        storage._conn.execute(
            "INSERT INTO cost_log "
            "(timestamp, model, input_tokens, output_tokens, cost_usd, operation) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (last_month.isoformat(), "gpt-4o", 1000, 500, 1.00, "old"),
        )
        storage._conn.commit()
        assert storage.get_monthly_cost() == pytest.approx(0.05)

    def test_get_cost_breakdown(self, storage):
        storage.record_cost("gpt-4o-mini", 500, 100, 0.05, "batch_classify")
        storage.record_cost("gpt-4o-mini", 300, 80, 0.03, "batch_classify")
        storage.record_cost("gpt-4o-mini", 200, 50, 0.02, "generate_report")
        breakdown = storage.get_cost_breakdown()
        assert breakdown["batch_classify"] == pytest.approx(0.08)
        assert breakdown["generate_report"] == pytest.approx(0.02)


class TestCorrections:
    def test_add_and_get_corrections(self, storage):
        storage.add_correction(
            timestamp="2026-05-30T09:00:00",
            app="chrome",
            title="HN",
            original_type="research",
            corrected_type="entertainment",
        )
        corrections = storage.get_corrections_last_30_days()
        assert len(corrections) == 1
        assert corrections[0]["corrected_type"] == "entertainment"

    def test_same_slice_correction_is_updated_not_duplicated(self, storage):
        storage.add_correction("2026-05-30T09:00", "Code", "main.py", "unknown", "admin")
        storage.add_correction(
            "2026-05-30T09:00", "Code", "main.py", "unknown", "programming"
        )

        rows = storage._conn.execute(
            "SELECT corrected_type, slice_key FROM corrections"
        ).fetchall()

        assert len(rows) == 1
        assert rows[0]["corrected_type"] == "programming"
        assert rows[0]["slice_key"]

    def test_correction_count_by_app(self, storage):
        for minute in range(4):
            storage.add_correction(
                f"2026-05-30T09:0{minute}",
                "myapp",
                "t",
                "unknown",
                "programming",
            )
        storage.add_correction("2026-05-30T10:00", "other", "t", "unknown", "writing")
        counts = storage.get_correction_counts()
        assert counts[("myapp", "programming")] == 4
        assert counts[("other", "writing")] == 1

    def test_rule_suggestion_stats_include_source_metadata(self, storage):
        for minute in range(3):
            storage.add_correction(
                f"2026-05-30T09:0{minute}",
                "myapp",
                "t",
                "unknown",
                "programming",
            )

        stats = storage.get_rule_suggestion_stats()

        assert len(stats) == 1
        assert stats[0]["app"] == "myapp"
        assert stats[0]["corrected_type"] == "programming"
        assert stats[0]["correction_count"] == 3
        assert stats[0]["latest_corrected_at"]
        assert "unknown" in stats[0]["original_types"]

    def test_rule_suggestion_decision_is_persisted(self, storage):
        storage.set_rule_suggestion_status("MyApp", "programming", "rejected")

        decisions = storage.get_rule_suggestion_decisions()

        assert decisions[("myapp", "programming")] == "rejected"


class TestVisualStageAnnotations:
    def test_key_correction_and_undo_are_persistent(self, storage):
        annotation = storage.set_stage_key("stage-1", "2026-07-15", True, 0)
        assert annotation["is_key"] is True
        assert annotation["version"] == 1

        action = storage.apply_stage_correction(
            stage_key="stage-1",
            day="2026-07-15",
            original_type="research",
            corrected_type="programming",
            scope="event",
            expected_version=1,
            affected_stages=[
                {
                    "stage_key": "stage-1",
                    "source_refs": [
                        {
                            "kind": "window",
                            "slice_key": "slice-1",
                            "timestamp": "2026-07-15T09:00:00+08:00",
                            "app": "Code",
                            "title": "main.py",
                            "original_type": "research",
                        }
                    ],
                }
            ],
        )

        current = storage.get_stage_annotations("2026-07-15")["stage-1"]
        assert current["corrected_type"] == "programming"
        assert current["is_key"] is True
        correction = storage._conn.execute(
            "SELECT corrected_type FROM corrections WHERE slice_key = 'slice-1'"
        ).fetchone()
        assert correction["corrected_type"] == "programming"

        assert storage.undo_stage_correction(action["id"])["status"] == "undone"
        restored = storage.get_stage_annotations("2026-07-15")["stage-1"]
        assert restored["corrected_type"] is None
        assert restored["is_key"] is True
        assert storage._conn.execute(
            "SELECT 1 FROM corrections WHERE slice_key = 'slice-1'"
        ).fetchone() is None
        assert storage.undo_stage_correction(action["id"])["status"] == "unchanged"

    def test_stage_updates_reject_stale_versions(self, storage):
        storage.set_stage_key("stage-1", "2026-07-15", True, 0)

        with pytest.raises(ValueError, match="version conflict"):
            storage.set_stage_key("stage-1", "2026-07-15", False, 0)


class TestStorageInit:
    def test_creates_tables(self, tmp_path):
        db_path = tmp_path / "new.db"
        storage = Storage(db_path)
        # Should not raise
        storage.record_cost("m", 0, 0, 0, "op")
        storage.add_correction("ts", "app", "t", "old", "new")
        assert not storage._table_exists("batch_queue")

    def test_idempotent_migrate(self, tmp_path):
        db_path = tmp_path / "idem.db"
        s1 = Storage(db_path)
        s1.record_cost("m", 100, 50, 0.01, "op")
        s2 = Storage(db_path)  # Re-open, re-migrate
        assert s2.get_monthly_cost() == pytest.approx(0.01)

    def test_v11_is_backed_up_migrated_and_privacy_cleaned(self, tmp_path):
        db_path = tmp_path / "legacy-v11.db"
        storage = Storage(db_path)
        now = datetime.now().isoformat(timespec="seconds")
        old = (datetime.now() - timedelta(days=60)).isoformat(timespec="seconds")
        state_payload = json.dumps(
            {
                "state": {"screen_ocr_text": "secret", "likely_mode": "debugging"},
                "screenshot": {"ocr_text": "secret screen", "diff_ratio": 0.5},
            }
        )
        storage._conn.executescript("""
            DROP TABLE screenshot_events;
            CREATE TABLE screenshot_events (
                id INTEGER PRIMARY KEY,
                timestamp TEXT NOT NULL,
                ocr_text TEXT,
                vision_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE batch_queue (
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
            DROP INDEX idx_corrections_slice_key;
        """)
        storage._conn.executemany(
            "INSERT INTO corrections "
            "(timestamp, app, title, original_type, corrected_type, slice_key) "
            "VALUES (?, ?, ?, ?, ?, NULL)",
            [
                ("2026-06-01T09:00", "Code", "main.py", "unknown", "admin"),
                (
                    "2026-06-01T09:00",
                    "Code",
                    "main.py",
                    "unknown",
                    "programming",
                ),
            ],
        )
        storage._conn.executemany(
            "INSERT INTO batch_queue "
            "(slice_start, slice_end, app, title, rule_confidence, processed, created_at) "
            "VALUES ('a', 'b', 'Code', 'main.py', 0.1, ?, ?)",
            [(1, now), (0, old), (0, now)],
        )
        storage._conn.executemany(
            "INSERT INTO state_snapshots (timestamp, state_json) VALUES (?, ?)",
            [(old, state_payload), (now, state_payload)],
        )
        storage._conn.execute(
            "INSERT INTO scheduler_state (key, value) VALUES ('semantic_state', ?)",
            (state_payload,),
        )
        storage._conn.execute(
            "INSERT INTO screenshot_events "
            "(timestamp, ocr_text, vision_json) VALUES (?, 'secret', '{\"text\":\"secret\"}')",
            (now,),
        )
        storage._conn.execute("PRAGMA user_version = 11")
        storage._conn.commit()
        storage.close()

        migrated = Storage(db_path)

        assert migrated._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        backups = list(tmp_path.glob("legacy-v11.db.bak-v11-*"))
        assert len(backups) == 1
        if os.name != "nt":  # Windows chmod does not apply Unix permission bits
            assert backups[0].stat().st_mode & 0o777 == 0o600
        with closing(sqlite3.connect(backups[0])) as backup:
            assert backup.execute("PRAGMA user_version").fetchone()[0] == 11
            assert backup.execute("SELECT COUNT(*) FROM batch_queue").fetchone()[0] == 3

        corrections = migrated._conn.execute(
            "SELECT corrected_type, slice_key FROM corrections"
        ).fetchall()
        assert len(corrections) == 1
        assert corrections[0]["corrected_type"] == "programming"
        assert corrections[0]["slice_key"]
        assert not migrated._table_exists("batch_queue")
        snapshots = migrated.get_state_snapshots()
        assert len(snapshots) == 1
        assert "secret" not in snapshots[0]["state_json"]
        assert "screen_ocr_text" not in snapshots[0]["state_json"]
        semantic_state = migrated.get_scheduler_state("semantic_state")
        assert semantic_state is not None and "secret" not in semantic_state
        screenshot = migrated._conn.execute(
            "SELECT ocr_text, vision_json FROM screenshot_events"
        ).fetchone()
        assert screenshot["ocr_text"] is None
        assert screenshot["vision_json"] == "{}"
        if os.name != "nt":  # Windows chmod does not apply Unix permission bits
            assert db_path.stat().st_mode & 0o777 == 0o600

    def test_rejects_unknown_newer_schema_without_backup(self, tmp_path):
        db_path = tmp_path / "future.db"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")

        with pytest.raises(RuntimeError, match="newer than supported"):
            Storage(db_path)

        assert list(tmp_path.glob("future.db.bak-*")) == []

    def test_existing_version_zero_database_is_backed_up(self, tmp_path):
        db_path = tmp_path / "version-zero.db"
        with closing(sqlite3.connect(db_path)) as conn:
            conn.execute("CREATE TABLE user_marker (value TEXT)")
            conn.execute("INSERT INTO user_marker VALUES ('keep-me')")
            conn.commit()

        storage = Storage(db_path)

        assert storage._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        backups = list(tmp_path.glob("version-zero.db.bak-v0-*"))
        assert len(backups) == 1
        with closing(sqlite3.connect(backups[0])) as backup:
            assert backup.execute("SELECT value FROM user_marker").fetchone()[0] == "keep-me"

    def test_v12_migration_rolls_back_as_one_transaction(self, tmp_path):
        db_path = tmp_path / "atomic.db"
        storage = Storage(db_path)
        storage._conn.execute("PRAGMA user_version = 11")
        storage._conn.commit()
        storage.close()

        class FailingStorage(Storage):
            def _migrate_privacy_and_identity(self):
                self._conn.execute(
                    "ALTER TABLE task_sessions ADD COLUMN must_rollback TEXT"
                )
                raise RuntimeError("injected migration failure")

        with pytest.raises(RuntimeError, match="injected migration failure"):
            FailingStorage(db_path)

        with closing(sqlite3.connect(db_path)) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 11
            columns = [row[1] for row in conn.execute("PRAGMA table_info(task_sessions)")]
            assert "must_rollback" not in columns

    def test_startup_maintenance_reapplies_retention_daily(self, tmp_path):
        db_path = tmp_path / "maintenance.db"
        storage = Storage(db_path)
        old = (datetime.now() - timedelta(days=120)).isoformat(timespec="seconds")
        storage._conn.execute(
            "INSERT INTO delivery_log (timestamp, kind, channel, status) "
            "VALUES (?, 'summary', 'notify', 'sent')",
            (old,),
        )
        storage._conn.execute(
            "INSERT INTO state_snapshots (timestamp, state_json) VALUES (?, '{}')",
            (old,),
        )
        storage.set_scheduler_state("storage_maintenance_date", "2000-01-01")
        storage.close()

        maintained = Storage(db_path)

        assert maintained.get_recent_delivery_logs() == []
        assert maintained.get_state_snapshots() == []

    def test_v13_repairs_tasks_expires_inbox_and_drops_batch_queue(self, tmp_path):
        db_path = tmp_path / "legacy-v12.db"
        storage = Storage(db_path)
        session = TaskSession(
            task_id="task:legacy",
            label="Legacy task",
            project=None,
            intent="unknown",
            started_at=datetime.now() - timedelta(hours=1),
            ended_at=datetime.now(),
            accumulated_sec=1200,
            blockers=["fragmented", "distracted"],
            outcome="blocked",
        )
        storage.upsert_task_session(session)
        inbox_id = storage.add_inbox_item("task_confirm", 0.5)
        old = (datetime.now() - timedelta(days=10)).astimezone().isoformat()
        storage._conn.execute(
            "UPDATE inbox SET timestamp = ?, expires_at = NULL WHERE id = ?",
            (old, inbox_id),
        )
        storage._conn.executescript("""
            CREATE TABLE batch_queue (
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
            INSERT INTO batch_queue
                (slice_start, slice_end, app, title, rule_confidence)
                VALUES ('a', 'b', 'Code', 'main.py', 0.1);
            PRAGMA user_version = 12;
        """)
        storage._conn.commit()
        storage.close()

        migrated = Storage(db_path)

        row = migrated._conn.execute(
            "SELECT blockers_json, outcome FROM task_sessions "
            "WHERE task_id = 'task:legacy'"
        ).fetchone()
        assert json.loads(row["blockers_json"]) == []
        assert row["outcome"] == "progressed"
        assert migrated.get_inbox_item(inbox_id)["status"] == "expired"
        assert not migrated._table_exists("batch_queue")
        assert len(list(tmp_path.glob("legacy-v12.db.bak-v12-*"))) == 1


class TestInboxLifecycle:
    def test_accept_is_idempotent_and_conflicting_response_is_rejected(self, storage):
        item_id = storage.add_inbox_item("task_confirm", 0.5)

        assert storage.resolve_inbox_item(item_id, "accepted") == "updated"
        assert storage.resolve_inbox_item(item_id, "accepted") == "unchanged"
        assert storage.resolve_inbox_item(item_id, "dismissed") == "conflict"
        assert storage.get_inbox_item(item_id)["status"] == "accepted"

    def test_expiry_depends_on_signal_type(self, storage):
        task_id = storage.add_inbox_item("task_confirm", 0.5)
        summary_id = storage.add_inbox_item("summary", 0.5)
        task = storage.get_inbox_item(task_id)
        summary = storage.get_inbox_item(summary_id)

        task_days = (
            parse_stored_timestamp(task["expires_at"])
            - parse_stored_timestamp(task["timestamp"])
        ).days
        summary_days = (
            parse_stored_timestamp(summary["expires_at"])
            - parse_stored_timestamp(summary["timestamp"])
        ).days

        assert task_days == 7
        assert summary_days == 30

    def test_expired_items_are_hidden_from_default_query(self, storage):
        item_id = storage.add_inbox_item("stuck", 0.8)
        future = datetime.now().astimezone() + timedelta(days=15)

        assert storage.expire_inbox_items(future) == 1
        assert storage.get_inbox_items() == []
        assert storage.get_inbox_item(item_id)["status"] == "expired"

    def test_semantic_duplicate_updates_open_item_instead_of_adding(self, storage):
        first = storage.add_inbox_item(
            "task_confirm",
            0.4,
            evidence="first",
            dedupe_key="event:1",
            semantic_key="task_confirm:task-1",
        )
        second = storage.add_inbox_item(
            "task_confirm",
            0.7,
            evidence="latest",
            dedupe_key="event:2",
            semantic_key="task_confirm:task-1",
        )

        assert second == first
        item = storage.get_inbox_item(first)
        assert item["occurrence_count"] == 2
        assert item["severity"] == pytest.approx(0.7)
        assert item["evidence"] == "latest"
        assert item["last_seen_at"]
        assert len(storage.get_inbox_items()) == 1

    def test_exact_delivery_retry_does_not_increment_occurrences(self, storage):
        first = storage.add_inbox_item(
            "stuck",
            0.6,
            dedupe_key="event:1",
            semantic_key="stuck:task-1",
        )
        second = storage.add_inbox_item(
            "stuck",
            0.6,
            dedupe_key="event:1",
            semantic_key="stuck:task-1",
        )

        assert second == first
        assert storage.get_inbox_item(first)["occurrence_count"] == 1

    def test_resolved_semantic_item_can_reopen_as_new_item(self, storage):
        first = storage.add_inbox_item(
            "stuck", 0.6, semantic_key="stuck:task-1"
        )
        storage.resolve_inbox_item(first, "accepted")

        second = storage.add_inbox_item(
            "stuck", 0.8, semantic_key="stuck:task-1"
        )

        assert second != first
        assert storage.get_inbox_item(second)["status"] == "open"

    def test_archive_all_open_items_preserves_audit_rows(self, storage):
        storage.add_inbox_item("stuck", 0.6)
        storage.add_inbox_item("task_confirm", 0.4)

        assert storage.archive_open_inbox_items() == 2
        assert storage.get_inbox_items() == []
        archived = storage.get_inbox_items(statuses=["expired"], limit=10)
        assert len(archived) == 2

    def test_bulk_response_reports_each_outcome(self, storage):
        first = storage.add_inbox_item("stuck", 0.6)
        second = storage.add_inbox_item("search_loop", 0.5)
        storage.resolve_inbox_item(second, "dismissed")

        result = storage.resolve_inbox_items(
            [first, second, 99999], "accepted"
        )

        assert result == {
            "updated": 1,
            "unchanged": 0,
            "conflict": 1,
            "not_found": 1,
        }


class TestMessageFeed:
    def test_message_is_idempotent_and_can_be_marked_read(self, storage):
        first = storage.add_message(
            "summary",
            "AI Coach 摘要",
            "正文",
            detail_url="http://127.0.0.1/report",
            dedupe_key="summary:2026-07-15T14",
        )
        second = storage.add_message(
            "summary",
            "AI Coach 摘要",
            "重复正文",
            dedupe_key="summary:2026-07-15T14",
        )

        assert second == first
        assert storage.get_message_health()["counts"]["unread"] == 1
        assert storage.mark_messages_read([first]) == 1
        assert storage.mark_messages_read([first]) == 0
        item = storage.get_messages(statuses=["read"], limit=1)[0]
        assert item["body"] == "正文"
        assert item["read_at"]

    def test_mark_all_messages_read(self, storage):
        storage.add_message("summary", "one", "body one")
        storage.add_message("daily_report", "two", "body two")

        assert storage.mark_messages_read(all_messages=True) == 2
        assert storage.get_message_health()["counts"] == {"unread": 0, "read": 2}

    def test_message_retention_deletes_expired_body(self, storage):
        item_id = storage.add_message("summary", "old", "sensitive body")
        old = (datetime.now().astimezone() - timedelta(days=31)).isoformat()
        storage._conn.execute(
            "UPDATE message_feed SET timestamp = ?, expires_at = ? WHERE id = ?",
            (old, old, item_id),
        )
        storage._conn.commit()

        assert storage.expire_messages() == 1
        assert storage.get_messages(statuses=["unread", "read"]) == []


def test_v14_adds_message_feed_and_inbox_semantic_columns(tmp_path):
    db_path = tmp_path / "legacy-v13.db"
    storage = Storage(db_path)
    item_id = storage.add_inbox_item("stuck", 0.6)
    storage._conn.execute("DROP INDEX idx_inbox_open_semantic_key")
    storage._conn.execute("PRAGMA user_version = 13")
    storage._conn.execute("DROP TABLE IF EXISTS message_feed")
    for column in ("semantic_key", "occurrence_count", "last_seen_at"):
        storage._conn.execute(f"ALTER TABLE inbox DROP COLUMN {column}")
    storage._conn.commit()
    storage.close()

    migrated = Storage(db_path)

    assert migrated._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    assert migrated._table_exists("message_feed")
    item = migrated.get_inbox_item(item_id)
    assert item["occurrence_count"] == 1
    assert item["last_seen_at"] == item["timestamp"]
    assert len(list(tmp_path.glob("legacy-v13.db.bak-v13-*"))) == 1


def test_v16_adds_visual_request_diagnostics(tmp_path):
    db_path = tmp_path / "legacy-v15.db"
    storage = Storage(db_path)
    storage._conn.execute("PRAGMA user_version = 15")
    for column in (
        "vision_error_code",
        "vision_http_status",
        "vision_latency_ms",
        "vision_request_id",
    ):
        storage._conn.execute(f"ALTER TABLE screenshot_events DROP COLUMN {column}")
    storage._conn.commit()
    storage.close()

    with Storage(db_path) as migrated:
        assert migrated._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        columns = migrated._table_columns("screenshot_events")

    assert {
        "vision_error_code",
        "vision_http_status",
        "vision_latency_ms",
        "vision_request_id",
    } <= columns
    assert len(list(tmp_path.glob("legacy-v15.db.bak-v15-*"))) == 1


def test_v19_adds_work_content_source_fingerprint(tmp_path):
    db_path = tmp_path / "legacy-v18.db"
    storage = Storage(db_path)
    storage._conn.execute(
        "ALTER TABLE work_content_items DROP COLUMN source_fingerprint"
    )
    storage._conn.execute("PRAGMA user_version = 18")
    storage._conn.commit()
    storage.close()

    with Storage(db_path) as migrated:
        assert migrated._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        columns = migrated._table_columns("work_content_items")

    assert "source_fingerprint" in columns
    assert len(list(tmp_path.glob("legacy-v18.db.bak-v18-*"))) == 1


def test_v20_adds_report_documents_and_preserves_data(tmp_path):
    db_path = tmp_path / "legacy-v19.db"
    storage = Storage(db_path)
    item_id = storage.add_inbox_item("stuck", 0.6)
    storage._conn.execute("DROP TABLE IF EXISTS report_revisions")
    storage._conn.execute("DROP TABLE IF EXISTS report_documents")
    storage._conn.execute("PRAGMA user_version = 19")
    storage._conn.commit()
    storage.close()

    with Storage(db_path) as migrated:
        assert migrated._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert migrated._table_exists("report_documents")
        assert migrated._table_exists("report_revisions")
        item = migrated.get_inbox_item(item_id)
        assert item is not None
        assert item["signal_type"] == "stuck"
        migrated.save_generated_report(
            report_key="daily:2026-07-20",
            kind="daily",
            period_start="2026-07-20",
            period_end="2026-07-20",
            content_md="post-migration",
            facts=[],
            source_fingerprint="fp",
        )

    # Re-opening the migrated database must be a no-op.
    with Storage(db_path) as reopened:
        assert reopened._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        document = reopened.get_report_document(report_key="daily:2026-07-20")
        assert document is not None
        assert document["content_md"] == "post-migration"

    assert len(list(tmp_path.glob("legacy-v19.db.bak-v19-*"))) == 1


def test_v22_scrubs_sensitive_url_fragments_from_derived_data(tmp_path):
    db_path = tmp_path / "legacy-v21.db"
    with Storage(db_path) as storage:
        storage.set_scheduler_state(
            "url-evidence",
            json.dumps(
                {
                    "external": (
                        "https://login.example.com/callback"
                        "#access_token=secret&id_token=jwt"
                    ),
                    "dashboard": "http://127.0.0.1:5600/report?token=local",
                }
            ),
        )
        storage._conn.execute("PRAGMA user_version = 21")
        storage._conn.commit()

    with Storage(db_path) as migrated:
        payload = json.loads(migrated.get_scheduler_state("url-evidence", "{}"))
        assert payload["external"] == "https://login.example.com/callback"
        assert payload["dashboard"] == "http://127.0.0.1:5600/report?token=local"
        assert migrated._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION

    assert len(list(tmp_path.glob("legacy-v21.db.bak-v21-*"))) == 1


def _save_generated_report(storage, content="generated one", fingerprint="fp-one"):
    return storage.save_generated_report(
        report_key="daily:2026-07-20",
        kind="daily",
        period_start="2026-07-20",
        period_end="2026-07-20",
        content_md=content,
        facts=[],
        source_fingerprint=fingerprint,
    )


class TestReportDocuments:
    def test_user_edit_routes_regeneration_to_candidate_without_version_bump(
        self, storage
    ):
        generated = _save_generated_report(storage)
        edited = storage.save_report_edit(
            generated["id"], "my notes", expected_version=generated["version"]
        )
        candidate = _save_generated_report(storage, "generated two", "fp-two")

        assert candidate["content_md"] == "my notes"
        assert candidate["current_origin"] == "user"
        assert candidate["update_available"] is True
        assert candidate["candidate_revision"] is not None
        assert candidate["version"] == edited["version"]

        # No false 409: the editor still saves with its pre-candidate version.
        saved = storage.save_report_edit(
            generated["id"], "my notes v2", expected_version=edited["version"]
        )
        assert saved["content_md"] == "my notes v2"

    def test_restore_current_revision_is_no_op(self, storage):
        generated = _save_generated_report(storage)

        restored = storage.restore_report_revision(
            generated["id"],
            generated["current_revision"],
            expected_version=generated["version"],
        )

        assert restored["version"] == generated["version"]
        assert restored["current_origin"] == "generated"
        assert len(storage.get_report_revisions(generated["id"])) == 1

    def test_restore_missing_revision_raises(self, storage):
        generated = _save_generated_report(storage)

        with pytest.raises(KeyError):
            storage.restore_report_revision(generated["id"], 99)

    def test_imported_regeneration_updates_current_and_keeps_history(self, storage):
        imported = storage.import_report_if_missing(
            report_key="daily:2026-07-19",
            kind="daily",
            period_start="2026-07-19",
            period_end="2026-07-19",
            content_md="legacy notes",
        )
        assert imported["current_origin"] == "imported"

        regenerated = storage.save_generated_report(
            report_key="daily:2026-07-19",
            kind="daily",
            period_start="2026-07-19",
            period_end="2026-07-19",
            content_md="fresh content",
            facts=[],
            source_fingerprint="fp-fresh",
        )
        assert regenerated["content_md"] == "fresh content"
        assert regenerated["current_origin"] == "generated"
        assert regenerated["update_available"] is False

        restored = storage.restore_report_revision(
            regenerated["id"], 1, expected_version=regenerated["version"]
        )
        assert restored["content_md"] == "legacy notes"
        assert restored["current_origin"] == "restored"

        # The restored revision is protected again: regeneration becomes a candidate.
        candidate = storage.save_generated_report(
            report_key="daily:2026-07-19",
            kind="daily",
            period_start="2026-07-19",
            period_end="2026-07-19",
            content_md="fresher content",
            facts=[],
            source_fingerprint="fp-fresher",
        )
        assert candidate["content_md"] == "legacy notes"
        assert candidate["update_available"] is True

    def test_accept_candidate_returns_origin_to_generated(self, storage):
        generated = _save_generated_report(storage)
        storage.save_report_edit(
            generated["id"], "my notes", expected_version=generated["version"]
        )
        candidate = _save_generated_report(storage, "generated two", "fp-two")

        accepted = storage.restore_report_revision(
            generated["id"],
            candidate["candidate_revision"],
            expected_version=candidate["version"],
        )
        assert accepted["content_md"] == "generated two"
        assert accepted["current_origin"] == "generated"
        assert accepted["update_available"] is False

        # After accepting machine content, regeneration updates current directly.
        updated = _save_generated_report(storage, "generated three", "fp-three")
        assert updated["content_md"] == "generated three"
        assert updated["update_available"] is False


class TestDeliveryLog:
    def test_record_and_read_recent_delivery(self, storage):
        storage.record_delivery(
            "summary",
            "notify",
            "sent",
            reason="ok",
            title="AI Coach 摘要",
        )

        rows = storage.get_recent_delivery_logs(limit=5)

        assert len(rows) == 1
        assert rows[0]["kind"] == "summary"
        assert rows[0]["channel"] == "notify"
        assert rows[0]["status"] == "sent"
        assert rows[0]["reason"] == "ok"
        assert "T" in rows[0]["timestamp"]

    def test_recent_delivery_issue_filters_failed_or_suppressed(self, storage):
        storage.record_delivery("summary", "notify", "sent")
        storage.record_delivery("daily_report", "notify", "suppressed", "quiet_hours")

        issue = storage.get_recent_delivery_issue()

        assert issue is not None
        assert issue["kind"] == "daily_report"
        assert issue["status"] == "suppressed"

    def test_delivery_dedupe_key_returns_existing_row(self, storage):
        first = storage.record_delivery(
            "summary", "notify", "sent", dedupe_key="event:1:notify"
        )
        second = storage.record_delivery(
            "summary", "notify", "sent", dedupe_key="event:1:notify"
        )

        assert second == first
        assert len(storage.get_recent_delivery_logs()) == 1


class TestScreenshotEventsStorage:
    def test_save_and_read_screenshot_events_for_day(self, storage):
        storage.save_screenshot_event(
            timestamp="2026-07-05T09:58:00+08:00",
            app="Code",
            title="main.py",
            activity_type="programming",
            confidence=0.82,
            trigger_reason="unknown_15min",
            diff_ratio=0.42,
            content_type="scrolling",
            brightness=0.55,
            ocr_text="Traceback failed assertion",
            vision_json={
                "activity": "editing tests",
                "category": "开发",
                "summary": "用户正在编辑测试文件",
                "task_label": "视觉证据详情",
                "project_hint": "aw-coach",
                "visible_text": ["pytest"],
                "ui_entities": ["test_storage.py"],
                "confidence": 0.86,
                "concerns": [],
                "raw_response": '{"activity":"editing tests"}',
            },
            vision_status="ok",
            state_snapshot_id=None,
        )
        storage.save_screenshot_event(
            timestamp="2026-07-06T09:58:00+08:00",
            app="Chrome",
            title="docs",
            activity_type="research",
            confidence=0.7,
            trigger_reason="same_title_30min",
            diff_ratio=0.01,
            content_type="static",
            brightness=0.8,
            ocr_text=None,
            vision_status="no_key",
            state_snapshot_id=None,
        )

        rows = storage.get_screenshot_events("2026-07-05")

        assert len(rows) == 1
        assert rows[0]["app"] == "Code"
        assert rows[0]["title"] == "main.py"
        assert rows[0]["activity_type"] == "programming"
        assert rows[0]["confidence"] == pytest.approx(0.82)
        assert rows[0]["trigger_reason"] == "unknown_15min"
        assert rows[0]["diff_ratio"] == pytest.approx(0.42)
        assert rows[0]["content_type"] == "scrolling"
        assert rows[0]["brightness"] == pytest.approx(0.55)
        assert rows[0]["ocr_text"] == "Traceback failed assertion"
        assert rows[0]["vision_status"] == "ok"
        assert rows[0]["vision"]["summary"] == "用户正在编辑测试文件"
        assert rows[0]["vision"]["visible_text"] == ["pytest"]
        assert rows[0]["vision"]["ui_entities"] == ["test_storage.py"]
        assert rows[0]["vision"]["raw_response"] == (
            '{"activity":"editing tests"}'
        )
        assert "raw_image_path" not in rows[0]

    def test_update_vision_result_and_persisted_rate_count(self, storage):
        event_id = storage.save_screenshot_event(
            timestamp="2026-07-05T09:58:00+08:00",
            app="Code",
            title="main.py",
            activity_type="programming",
            confidence=0.82,
            trigger_reason="periodic_10min",
            diff_ratio=0.2,
            content_type="scrolling",
            brightness=0.55,
            ocr_text=None,
            vision_status="pending",
            state_snapshot_id=None,
        )

        assert storage.count_screenshot_events_since(
            "2026-07-05T09:00:00+08:00"
        ) == 1
        assert storage.update_screenshot_event_vision(
            event_id,
            {"summary": "implemented", "confidence": 0.9},
            "ok",
            error_code="",
            http_status=200,
            latency_ms=1234,
            request_id="request-123",
            input_tokens=321,
            output_tokens=54,
        )
        row = storage.get_screenshot_events("2026-07-05")[0]
        assert row["vision_status"] == "ok"
        assert row["vision"]["summary"] == "implemented"
        assert row["vision_http_status"] == 200
        assert row["vision_latency_ms"] == 1234
        assert row["vision_request_id"] == "request-123"
        assert row["vision_input_tokens"] == 321
        assert row["vision_output_tokens"] == 54
        assert storage.get_latest_screenshot_event()["id"] == event_id

    def test_stale_pending_vision_attempts_are_interrupted(self, storage):
        event_id = storage.save_screenshot_event(
            timestamp="2026-07-05T09:58:00+08:00",
            app="Code",
            title="main.py",
            activity_type="programming",
            confidence=0.8,
            trigger_reason="periodic_5min",
            diff_ratio=0.2,
            content_type="scrolling",
            brightness=0.5,
            ocr_text=None,
            vision_status="pending",
            state_snapshot_id=None,
        )

        assert storage.mark_stale_vision_pending(
            "2026-07-05T10:00:00+08:00"
        ) == 1
        row = storage.get_screenshot_events("2026-07-05")[0]
        assert row["id"] == event_id
        assert row["vision_status"] == "failed"
        assert row["vision_error_code"] == "interrupted"

    def test_model_response_survives_scrub_but_legacy_raw_text_does_not(self, tmp_path):
        db_path = tmp_path / "vision.db"
        with Storage(db_path) as storage:
            storage.save_screenshot_event(
                timestamp="2026-07-05T09:58:00+08:00",
                app="Code",
                title="main.py",
                activity_type="programming",
                confidence=0.82,
                trigger_reason="periodic_10min",
                diff_ratio=0.2,
                content_type="code",
                brightness=0.5,
                ocr_text="secret source text",
                vision_json={
                    "category": "开发",
                    "summary": "正在修改时间线",
                    "confidence": 0.9,
                    "visible_text": ["时间线"],
                    "raw_response": '{"summary":"正在修改时间线"}',
                    "raw_text": "secret source text",
                },
                vision_status="ok",
                state_snapshot_id=None,
            )
            storage.set_scheduler_state("storage_maintenance_date", "2000-01-01")

        with Storage(db_path) as reopened:
            row = reopened.get_screenshot_events("2026-07-05")[0]
            assert row["ocr_text"] is None
            assert row["vision"]["summary"] == "正在修改时间线"
            assert row["vision"]["visible_text"] == ["时间线"]
            assert row["vision"]["raw_response"] == (
                '{"summary":"正在修改时间线"}'
            )
            assert "raw_text" not in row["vision"]


class TestTaskSessionLedger:
    def test_replacement_rejects_overlapping_sessions(self, storage):
        start = datetime(2026, 6, 23, 9, 0)
        sessions = [
            TaskSession(
                task_id=f"task:{index}",
                label=f"Task {index}",
                project=None,
                intent="implement",
                started_at=start + timedelta(minutes=index * 5),
                ended_at=start + timedelta(minutes=index * 5 + 10),
                accumulated_sec=600,
                outcome="progressed",
            )
            for index in range(2)
        ]
        with pytest.raises(ValueError, match="overlapping"):
            storage.replace_task_sessions_for_day("2026-06-23", sessions)

    def test_replacement_refuses_live_session(self, storage):
        start = datetime(2026, 6, 23, 9, 0)
        storage.upsert_task_session(TaskSession(
            task_id="live",
            label="Live",
            project=None,
            intent="implement",
            started_at=start,
        ))
        with pytest.raises(RuntimeError, match="live task session"):
            storage.replace_task_sessions_for_day("2026-06-23", [])

    def test_upsert_active_session_is_idempotent(self, storage):
        start = datetime(2026, 6, 23, 9, 0)
        session = TaskSession(
            task_id="aw-coach:main",
            label="main.py",
            project="aw-coach",
            intent="implement",
            started_at=start,
            accumulated_sec=120,
            confidence=0.7,
            evidence=[TaskEvidence("git", "feature/task-ledger", 0.8)],
            source={"app": "Code"},
        )

        storage.upsert_task_session(session)
        session.accumulated_sec = 240
        storage.upsert_task_session(session)

        timeline = storage.get_task_timeline("2026-06-23")
        assert len(timeline) == 1
        assert timeline[0]["session_uid"] == session.session_uid
        assert timeline[0]["accumulated_sec"] == 240
        assert timeline[0]["evidence"][0]["value"] == "feature/task-ledger"
        assert storage.get_active_task_session()["session_uid"] == session.session_uid

    def test_rebuild_task_daily_summary_is_idempotent(self, storage):
        start = datetime(2026, 6, 23, 9, 0)
        storage.upsert_task_session(
            TaskSession(
                task_id="aw-coach:main",
                label="main.py",
                project="aw-coach",
                intent="implement",
                started_at=start,
                ended_at=start + timedelta(minutes=10),
                accumulated_sec=600,
                outcome="progressed",
            )
        )

        storage.rebuild_task_daily_summary("2026-06-23")
        storage.rebuild_task_daily_summary("2026-06-23")

        rows = storage.get_task_daily_summary("2026-06-23")
        assert rows == [
            {"task_id": "aw-coach:main", "label": "main.py", "total_sec": 600.0}
        ]

    def test_migrates_legacy_task_sessions(self, tmp_path):
        db_path = tmp_path / "legacy.db"
        conn = sqlite3.connect(db_path)
        conn.executescript("""
            CREATE TABLE task_sessions (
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
            INSERT INTO task_sessions (
                task_id, label, project, intent, started_at, accumulated_sec, outcome
            ) VALUES (
                'legacy:task', 'legacy task', NULL, 'implement',
                '2026-06-23T09:00:00', 300, 'in_progress'
            );
            PRAGMA user_version = 7;
        """)
        conn.close()

        storage = Storage(db_path)
        row = storage.get_active_task_session()

        assert row is not None
        assert row["session_uid"]
        assert row["evidence"] == []
        assert row["source"] == {}

    def test_v11_duplicate_sessions_are_collapsed_without_double_counting(
        self, tmp_path
    ):
        db_path = tmp_path / "duplicate-sessions.db"
        storage = Storage(db_path)
        storage._conn.execute("DROP INDEX idx_task_sessions_uid")
        params = (
            "task:1",
            "Task",
            "project",
            "implement",
            "2026-06-23T09:00:00+08:00",
            "2026-06-23T09:10:00+08:00",
            "progressed",
        )
        storage._conn.executemany(
            "INSERT INTO task_sessions "
            "(session_uid, task_id, label, project, intent, started_at, ended_at, "
            "accumulated_sec, outcome, evidence_json, source_json, local_date, "
            "last_observed_at, version) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, 1)",
            [
                (
                    "replay-a",
                    *params[:6],
                    300,
                    params[6],
                    '[{"source":"git","value":"a","confidence":0.5}]',
                    '{"first":true}',
                    params[5],
                ),
                (
                    "replay-b",
                    *params[:6],
                    600,
                    params[6],
                    '[{"source":"git","value":"b","confidence":0.8}]',
                    '{"second":true}',
                    params[5],
                ),
            ],
        )
        storage._conn.execute("PRAGMA user_version = 11")
        storage._conn.commit()
        storage.close()

        migrated = Storage(db_path)
        rows = migrated.get_task_timeline("2026-06-23")

        assert len(rows) == 1
        assert rows[0]["accumulated_sec"] == 600
        assert {item["value"] for item in rows[0]["evidence"]} == {"a", "b"}
        assert rows[0]["source"]["migration_deduplicated"] is True

    def test_v11_cross_midnight_session_is_split_with_seconds_preserved(
        self, tmp_path
    ):
        db_path = tmp_path / "midnight.db"
        storage = Storage(db_path)
        storage._conn.execute(
            "INSERT INTO task_sessions "
            "(session_uid, task_id, label, project, intent, started_at, ended_at, "
            "accumulated_sec, outcome, local_date, last_observed_at, version) "
            "VALUES ('legacy-midnight', 'task:1', 'Task', 'project', 'implement', "
            "'2026-06-23T23:50:00', '2026-06-24T00:10:00', 1200, "
            "'progressed', '', '2026-06-24T00:10:00', 1)"
        )
        storage._conn.execute("PRAGMA user_version = 11")
        storage._conn.commit()
        storage.close()

        migrated = Storage(db_path)
        first = migrated.get_task_timeline("2026-06-23")
        second = migrated.get_task_timeline("2026-06-24")

        assert len(first) == len(second) == 1
        assert first[0]["ended_at"] == "2026-06-24T00:00:00"
        assert second[0]["started_at"] == "2026-06-24T00:00:00"
        assert first[0]["accumulated_sec"] + second[0]["accumulated_sec"] == 1200
        assert first[0]["source"]["migration_approx"] is True
        assert migrated.get_task_daily_summary("2026-06-23")[0]["total_sec"] == 600
        assert migrated.get_task_daily_summary("2026-06-24")[0]["total_sec"] == 600

    def test_v11_preserves_existing_local_date_and_external_slice_keys(self, tmp_path):
        db_path = tmp_path / "preserve-identities.db"
        storage = Storage(db_path)
        storage._conn.execute("DROP INDEX idx_corrections_slice_key")
        storage._conn.execute(
            "INSERT INTO task_sessions "
            "(session_uid, task_id, label, intent, started_at, accumulated_sec, "
            "outcome, local_date, last_observed_at, version) "
            "VALUES ('external-session', 'task:1', 'Task', 'implement', "
            "'2026-06-23T09:00:00', 300, 'progressed', '2026-06-22', "
            "'2026-06-23T09:05:00', 2)"
        )
        storage._conn.executemany(
            "INSERT INTO corrections "
            "(timestamp, app, title, original_type, corrected_type, slice_key) "
            "VALUES ('2026-06-23T09:00:00', 'Code', 'main.py', 'unknown', "
            "'programming', ?)",
            [("external-a",), ("external-b",)],
        )
        storage._conn.execute("PRAGMA user_version = 11")
        storage._conn.commit()
        storage.close()

        migrated = Storage(db_path)

        assert len(migrated.get_task_timeline("2026-06-22")) == 1
        keys = {
            row["slice_key"]
            for row in migrated._conn.execute("SELECT slice_key FROM corrections")
        }
        assert keys == {"external-a", "external-b"}

    def test_summary_groups_task_id_and_uses_latest_label(self, storage):
        first = TaskSession(
            task_id="task:1",
            label="Old label",
            project=None,
            intent="implement",
            started_at=datetime(2026, 6, 23, 9, 0),
            ended_at=datetime(2026, 6, 23, 9, 5),
            accumulated_sec=300,
            outcome="progressed",
        )
        second = TaskSession(
            task_id="task:1",
            label="Confirmed label",
            project=None,
            intent="implement",
            started_at=datetime(2026, 6, 23, 10, 0),
            ended_at=datetime(2026, 6, 23, 10, 10),
            accumulated_sec=600,
            outcome="progressed",
        )
        storage.upsert_task_session(first)
        storage.upsert_task_session(second)

        storage.rebuild_task_daily_summary("2026-06-23")

        assert storage.get_task_daily_summary("2026-06-23") == [
            {"task_id": "task:1", "label": "Confirmed label", "total_sec": 900.0}
        ]

    def test_summary_rebuild_rolls_back_on_insert_failure(self, storage):
        storage.upsert_task_session(
            TaskSession(
                task_id="task:1",
                label="Task",
                project=None,
                intent="implement",
                started_at=datetime(2026, 6, 23, 9, 0),
                accumulated_sec=300,
            )
        )
        storage.upsert_task_daily_summary("2026-06-23", "old", "Old", 10)
        storage._conn.execute(
            "CREATE TRIGGER fail_summary BEFORE INSERT ON task_daily_summary "
            "BEGIN SELECT RAISE(ABORT, 'injected'); END"
        )

        with pytest.raises(sqlite3.IntegrityError, match="injected"):
            storage.rebuild_task_daily_summary("2026-06-23")

        assert storage._conn.in_transaction is False
        assert storage.get_task_daily_summary("2026-06-23") == [
            {"task_id": "old", "label": "Old", "total_sec": 10.0}
        ]

    def test_contradictory_terminal_rows_are_not_active(self, storage):
        storage.save_task_session(
            "task:done",
            "Done",
            None,
            "implement",
            "2026-06-23T09:00:00",
            None,
            300,
            [],
            [],
            "progressed",
            0.8,
        )
        storage.save_task_session(
            "task:ended",
            "Ended",
            None,
            "implement",
            "2026-06-23T10:00:00",
            "2026-06-23T10:05:00",
            300,
            [],
            [],
            "in_progress",
            0.8,
        )

        assert storage.get_active_task_session() is None


class TestDailyInsightsStorage:
    def test_save_and_read_daily_insights(self, storage):
        insight = DailyInsight(
            date="2026-06-23",
            kind="fragmented_main_task",
            title="主任务被切成多段",
            body="body",
            evidence=[{"segments": 4}],
            suggestion="suggestion",
            severity=0.8,
            confidence=0.7,
        )

        storage.save_daily_insights("2026-06-23", [insight])
        storage.save_daily_insights("2026-06-23", [insight])

        rows = storage.get_daily_insights("2026-06-23")
        assert len(rows) == 1
        assert rows[0]["kind"] == "fragmented_main_task"
        assert rows[0]["evidence"] == [{"segments": 4}]
        assert rows[0]["source_fingerprint"] == ""

    def test_daily_insight_source_fingerprint_round_trips(self, storage):
        insight = DailyInsight(
            "2026-06-23",
            "x",
            "title",
            "body",
            source_fingerprint="snapshot-1",
        )
        storage.save_daily_insights("2026-06-23", [insight])
        assert storage.get_daily_insights("2026-06-23")[0][
            "source_fingerprint"
        ] == "snapshot-1"

    def test_daily_insight_corrupt_evidence_falls_back_to_empty(self, storage):
        storage._conn.execute(
            "INSERT INTO daily_insights "
            "(date, kind, title, body, evidence_json) VALUES (?, ?, ?, ?, ?)",
            ("2026-06-23", "x", "bad", "body", "{bad-json"),
        )
        storage._conn.commit()

        rows = storage.get_daily_insights("2026-06-23")

        assert rows[0]["evidence"] == []

    def test_delete_daily_insights(self, storage):
        storage.save_daily_insights(
            "2026-06-23",
            [DailyInsight("2026-06-23", "x", "title", "body")],
        )

        storage.delete_daily_insights("2026-06-23")

        assert storage.get_daily_insights("2026-06-23") == []
