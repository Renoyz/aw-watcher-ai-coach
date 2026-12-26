import sqlite3

from aw_coach.collector import sanitize_web_url
from aw_coach.privacy_urls import scrub_derived_urls


def test_sanitize_web_url_removes_userinfo_and_queries():
    value = "https://user:secret@example.com/path?token=abc#/status?tab=process"
    assert sanitize_web_url(value) == "https://example.com/path"


def test_sanitize_web_url_removes_sensitive_fragments():
    assert (
        sanitize_web_url(
            "https://login.example.com/callback#access_token=secret&id_token=jwt"
        )
        == "https://login.example.com/callback"
    )
    assert (
        sanitize_web_url("https://example.com/app#/projects/aw-coach")
        == "https://example.com/app"
    )


def test_scrub_derived_urls_preserves_local_dashboard_token():
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE state_snapshots (state_json TEXT)")
    connection.execute(
        "INSERT INTO state_snapshots VALUES (?)",
        ('{"url":"https://login.example.com/callback?token=secret"}',),
    )
    connection.execute(
        "INSERT INTO state_snapshots VALUES (?)",
        ('{"url":"http://127.0.0.1:5600/report?token=local"}',),
    )
    connection.commit()
    assert scrub_derived_urls(connection).changed_urls == 1
    applied = scrub_derived_urls(connection, apply=True)
    rows = [row[0] for row in connection.execute(
        "SELECT state_json FROM state_snapshots ORDER BY rowid"
    )]
    assert applied.changed_urls == 1
    assert rows[0] == '{"url":"https://login.example.com/callback"}'
    assert "token=local" in rows[1]
    assert scrub_derived_urls(connection).changed_urls == 0
    connection.close()
