from __future__ import annotations

import json
import subprocess
from datetime import date, datetime, timedelta

import pytest
from click.testing import CliRunner

from aw_coach.cli import main
from aw_coach.reports.markdown import ReportGenerator
from aw_coach.storage import Storage
from aw_coach.task_models import TaskSession


def test_tomorrow_card_preserves_work_only():
    diagnostic = "Unknown mode persisted for 20 min"
    render = ReportGenerator()._tomorrow_start_card
    assert render([]).endswith("暂无明确遗留项")
    card = render(
        [
            {"next_step": item}
            for item in (diagnostic, "复测断电恢复", "复测断电恢复", "无法确认当前任务：xxx")
        ]
    )
    assert card == "## 明日启动卡\n\n1. 复测断电恢复"


def test_empty_replay_does_not_erase_ledger(tmp_path):
    start = datetime(2026, 12, 12, 9)
    day = start.date().isoformat()
    with Storage(tmp_path / "db") as storage:
        row = TaskSession(
            "x",
            "label",
            "x",
            "testing",
            start,
            ended_at=start + timedelta(minutes=5),
            accumulated_sec=300,
        )
        storage.replace_task_sessions_for_day(day, [row])
        assert storage.replace_task_sessions_for_day(day, []) is False
        assert len(storage.get_task_timeline(day)) == 1
        assert storage.get_task_daily_summary(day)[0]["total_sec"] == 300


def run(*args):
    result = CliRunner().invoke(main, ["memory", *args, "--json"])
    assert result.exit_code == 0, (result.output, result.exception)
    return json.loads(result.output)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "work tree"
    root.mkdir()
    monkeypatch.setenv("AW_COACH_MEMORY_DIR", str(tmp_path))
    (tmp_path / "projects.json").write_text(json.dumps({"demo": str(root)}))

    def git(*args):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    git("init", "-b", "main")
    git("config", "user.email", "self@example.test")
    git("config", "user.name", "Tester")
    git("config", "commit.gpgsign", "false")
    git("commit", "--allow-empty", "-m", "fix(test): repair")
    git("switch", "-c", "topic")
    (root / "file with space").write_text("not part of the index")
    git("add", "file with space")
    git("commit", "-m", "fix(test): repair")
    git("commit", "--allow-empty", "-m", "fix(test): repair", "--author=Team <team@example.test>")
    git("switch", "main")
    return root


def test_index_and_groups(tmp_path, repo):
    args = ("--project", "demo", "--from", date.today().isoformat())
    assert run("index", *args, "--dry-run")["scanned"] == 3
    assert not (tmp_path / "memory.sqlite").exists()
    assert run("index", *args)["inserted"] == 3
    assert run("index", *args)["inserted"] == 0
    assert run("status")["total"] == 3
    rows = run("evidence", *args, "--author", "self")["items"]
    assert len(rows) == 2
    assert any(r["paths"] == ["file with space"] for r in rows)
    groups = run("evidence", *args, "--grouped")["items"]
    assert sorted(len(g["commits"]) for g in groups) == [1, 2]
    assert "example.test" not in str(groups)


def test_missing_and_unlisted_repo_fail_closed(tmp_path, repo):
    for project in ("unlisted", "demo"):
        if project == "demo":
            repo.rename(tmp_path / "moved")
        result = CliRunner().invoke(main, ["memory", "index", "--project", project])
        assert result.exit_code != 0
        assert not (tmp_path / "memory.sqlite").exists()


def test_retry_after_git_timeout(tmp_path, repo, monkeypatch):
    from aw_coach.memory import git

    args = ("--project", "demo", "--from", date.today().isoformat())
    original = subprocess.run

    def fail(*params, **kwargs):
        if "diff-tree" in params[0]:
            raise subprocess.TimeoutExpired("git", 30)
        return original(*params, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(git.subprocess, "run", fail)
        result = CliRunner().invoke(main, ["memory", "index", *args])
        assert result.exit_code == 1 and "timed out" in result.output
    assert run("status")["total"] == 0
    assert run("index", *args)["inserted"] == 3


def test_rollback_and_recovery_after_write_failure(tmp_path, repo):
    from aw_coach.memory.store import connect

    path = tmp_path / "memory.sqlite"
    args = ("--project", "demo", "--from", date.today().isoformat())
    with connect(path, write=True) as db:
        db.execute("""CREATE TRIGGER fail BEFORE INSERT ON git_commits
                    BEGIN SELECT RAISE(ABORT,'injected'); END""")
    result = CliRunner().invoke(main, ["memory", "index", *args])
    assert result.exit_code == 1 and "injected" in result.output
    with connect(path, write=True) as db:
        for table in ("evidence", "git_commits", "cursors"):
            assert not db.execute(f"SELECT * FROM {table}").fetchall()
        db.execute("DROP TRIGGER fail")
    assert run("index", *args)["inserted"] == 3


def test_read_only_audit_and_missing_aw(tmp_path, monkeypatch):
    from aw_coach.collector import ActivitySlice, DataCollector

    root = tmp_path / "baseline"
    path = root / "aw-coach.db"
    with Storage(path) as storage:
        storage.add_inbox_item("stuck", 0.7)
    cfg = root / "aw-watcher-ai-coach.toml"
    cfg.write_text("[tasks]\nenabled = true\n")
    cfg.chmod(0o640)
    before = path.read_bytes()
    monkeypatch.setenv("AW_COACH_MEMORY_DIR", str(tmp_path))

    def fetch(_, start, end):
        if start.day == 1:
            raise TimeoutError()
        if start.day == 2:
            return []
        return [
            ActivitySlice(
                start=start,
                end=start + timedelta(minutes=5),
                duration=300,
                is_afk=False,
                primary_app="Code",
                primary_title="main.py",
            )
        ]

    monkeypatch.setattr(DataCollector, "fetch_range", fetch)
    rows = run("audit", "--from", "2020-01-01", "--to", "2020-01-03")["days"]
    assert [d["reasons"][0] for d in rows] == [
        "source_unavailable",
        "no_activity",
        "no_trusted_identity",
    ]
    assert path.read_bytes() == before
    assert cfg.stat().st_mode & 0o777 == 0o640
    assert not (tmp_path / "memory.sqlite").exists()


def test_git_metadata_scrubbing():
    from aw_coach.memory.git import _clean

    cleaned = _clean("fix: token=secret1 user@example.com https://example.com 192.0.2.42")
    assert cleaned == "fix: [redacted] [redacted] [redacted] [redacted]"


def test_real_next_step_outside_top_five_and_old_inbox():
    from aw_coach.analyzer import PatternAnalyzer
    from aw_coach.config import Config

    analysis = PatternAnalyzer(Config().analysis).analyze([], [])
    content = [
        {
            "title": f"检查用例{n}",
            "summary": "运行组件测试",
            "project": "demo",
            "confidence": 0.9,
            "duration_sec": 120 - n,
        }
        for n in range(6)
    ]
    content[-1]["next_step"] = "在测试设备上复测导入"
    doc = ReportGenerator().generate_daily(
        date.today(),
        analysis,
        work_content_items=content,
        inbox_items=[
            {
                "id": 1,
                "signal_type": "stuck",
                "evidence": "Unknown mode persisted for 20 min",
                "severity": 0.6,
            }
        ],
    )
    card = doc.split("## 明日启动卡")[1].split("## ")[0]
    assert "在测试设备上复测导入" in card
    assert "Unknown mode" not in card
