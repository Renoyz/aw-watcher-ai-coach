"""Daily analysis revisions and read-only CLI, with no live ActivityWatch."""

import json
from datetime import date, datetime, timedelta

import pytest
from click.testing import CliRunner

from aw_coach.cli import main
from aw_coach.collector import ActivitySlice, DataCollector
from aw_coach.config import Config
from aw_coach.reports.service import ReportService
from aw_coach.storage import ReportVersionConflict, Storage

DAY = date(2026, 1, 5)


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr("aw_coach.config.DEFAULT_DATA_DIR", tmp_path)
    monkeypatch.setattr("aw_coach.config.DEFAULT_CONFIG_PATH", tmp_path / "missing.toml")
    return Config()


@pytest.fixture
def service(cfg):
    with Storage(cfg.db_path) as storage:
        yield ReportService(cfg, storage)


def save(s, hours, body=None, base=None):
    data = dict(
        period_start=DAY,
        content_md=f"# 日报\n\n## 核心指标\n{hours}h\n",
        facts=[dict(hours=hours)],
        source_fingerprint=str(hours),
    )
    if body is None:
        return s.save_generated(kind="daily", **data)
    return s.save_analysis(
        **data, analysis=body, expected=base if base is not None else s.state(DAY)
    )


def test_generated_updates_and_stale_marker(service):
    first = save(service, 2, "上午 2h")
    assert first["current_origin"] == "analysis"
    assert save(service, 2, "上午 2h")["version"] == first["version"]
    assert "上午 2h" in save(service, 2)["content_md"]
    stale = save(service, 5)
    assert "上午 2h" not in stale["content_md"] and "已过期" in stale["content_md"]
    updated = save(service, 5, "下午 5h")
    assert updated["content_md"].count("5h") == 2
    assert not updated["update_available"]
    assert updated["facts"] == [dict(hours=5)]
    assert service.export_path("daily", DAY).read_text() == updated["content_md"]


def test_human_candidate_restore_and_concurrent_updates(service):
    doc = save(service, 2, "上午 2h")
    base = service.state(DAY)
    edited = service.save_edit(doc["id"], "保留人工原文  \n", expected_version=doc["version"])
    with pytest.raises(ReportVersionConflict):
        save(service, 4, "中途", base)
    old = service.state(DAY)
    pending = save(service, 5, "下午 5h")
    assert pending["content_md"] == edited["content_md"] and pending["version"] == edited["version"]
    assert pending["candidate_revision"] == save(service, 5, "下午 5h")["candidate_revision"]
    with pytest.raises(ReportVersionConflict):
        save(service, 4, "中途", old)
    assert service.export_path("daily", DAY).read_text() == edited["content_md"]
    accepted = service.restore(
        doc["id"], pending["candidate_revision"], expected_version=edited["version"]
    )
    assert accepted["content_md"].count("5h") == 2 and accepted["facts"] == [dict(hours=5)]
    assert (
        service.restore(doc["id"], edited["current_revision"])["content_md"] == edited["content_md"]
    )


def test_preserves_markdown_outside_block():
    from aw_coach.reports.analysis import END_MARKER, START_MARKER, upsert_analysis

    text = "开头  \r\n\r\n" + START_MARKER + "\nold\n" + END_MARKER + "\r\n\r\n结尾  \n\n"
    result = upsert_analysis(text, "new")
    assert result.split(START_MARKER)[0] == text.split(START_MARKER)[0]
    assert result.split(END_MARKER)[1] == text.split(END_MARKER)[1]
    fence = "```md\n## 核心指标\n```\n"
    assert upsert_analysis(fence + "## 核心指标\n", "B").startswith(fence)
    for malformed in (
        END_MARKER + "\n" + START_MARKER,
        text + text,
        START_MARKER,
        "abc" + text + END_MARKER,
    ):
        with pytest.raises(ValueError):
            upsert_analysis(malformed, "B")
    for body in (" ", "## 每日工作内容分析", START_MARKER):
        with pytest.raises(ValueError):
            upsert_analysis(text, body)


def test_disk_conflict_and_retry_export(service, monkeypatch):
    doc = save(service, 2)
    path = service.export_path("daily", DAY)
    path.write_text("local only")
    with pytest.raises(ValueError, match="Markdown"):
        save(service, 3)
    assert path.read_text() == "local only" and service.get_by_id(doc["id"]) == doc
    path.write_text(doc["content_md"])
    with monkeypatch.context() as m:

        def fail(*args, **kwargs):
            raise OSError("full")

        m.setattr("aw_coach.reports.service._atomic_write", fail)
        with pytest.raises(ValueError, match="committed"):
            save(service, 4)
    assert service.get_by_id(doc["id"])["source_fingerprint"] == "4"
    service.reexport_daily(DAY, service.state(DAY)["export_digest"])
    assert "4h" in path.read_text()


@pytest.fixture
def activity(monkeypatch):
    start = datetime.combine(DAY, datetime.min.time()) + timedelta(hours=10)
    rows = [
        ActivitySlice(start, start + timedelta(seconds=3611), 3611, False, "code", "token=NEVER")
    ]
    monkeypatch.setattr(DataCollector, "fetch_range", lambda *args: rows)
    return rows


def test_read_and_apply(cfg, activity, tmp_path, monkeypatch):
    runner = CliRunner()
    args = ["evidence", "daily", DAY.isoformat(), "--offline", "--json"]
    result = runner.invoke(main, args)
    assert result.exit_code == 0, (result.output, result.exception)
    assert not cfg.db_path.exists() and not cfg.reports_dir.exists()
    data = json.loads(result.output)
    assert data["effective_seconds"] == 3611 and "NEVER" not in result.output
    source = tmp_path / "snapshot.json"
    source.write_text(result.output)
    notes = tmp_path / "body.md"
    notes.write_text("这里有分析")
    save_args = [
        "apply-analysis",
        DAY.isoformat(),
        "--snapshot",
        str(source),
        "--analysis-file",
        str(notes),
    ]
    preview = runner.invoke(main, [*save_args, "--dry-run"])
    assert preview.exit_code == 0 and not cfg.db_path.exists()
    applied = runner.invoke(main, save_args)
    assert applied.exit_code == 0, (applied.output, applied.exception)
    content = cfg.reports_dir / "daily" / f"{DAY}.md"
    assert content.read_text().count("这里有分析") == 1
    before = cfg.db_path.read_bytes()
    assert runner.invoke(main, save_args).exit_code != 0
    second = runner.invoke(main, args)
    assert second.exit_code == 0 and cfg.db_path.read_bytes() == before
    source.write_text(second.output)
    activity[0].duration = 165
    assert runner.invoke(main, save_args).exit_code != 0


def test_empty_and_legacy_are_read_only(cfg, activity):
    activity.clear()
    legacy = cfg.reports_dir / "daily" / f"{DAY}.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("手工内容")
    result = CliRunner().invoke(main, ["evidence", "daily", DAY.isoformat(), "--offline", "--json"])
    assert result.exit_code == 0 and not json.loads(result.output)["usable"]
    assert legacy.read_text() == "手工内容" and not cfg.db_path.exists()


def test_legacy_file_remains_protected_after_analysis_candidate(service):
    path = service.export_path("daily", DAY)
    path.parent.mkdir(parents=True)
    path.write_text("旧的手工记录")
    pending = save(service, 2, "上午工作")
    assert pending["update_available"] and pending["current_origin"] == "imported"
    generated = save(service, 4)
    assert generated["update_available"] and path.read_text() == "旧的手工记录"


def test_background_and_candidate_identity(service):
    first = save(service, 2, "原分析")
    service.save_edit(first["id"], "我的修改", expected_version=first["version"])
    previous = save(service, 3, "三小时")
    latest = save(service, 4, "四小时")
    with pytest.raises(ReportVersionConflict):
        service.restore(
            first["id"],
            previous["candidate_revision"],
            expected_version=previous["version"],
            expected_candidate=previous["candidate_revision"],
        )
    delayed = service.save_generated(
        kind="daily",
        period_start=DAY,
        content_md="旧后台生成",
        source_fingerprint="3",
        facts=[],
        background=True,
    )
    assert delayed["candidate_revision"] == latest["candidate_revision"]
    assert delayed["content_md"] == "我的修改"


def test_visual_and_ledger_redaction(cfg, activity):
    from aw_coach.reports.evidence import collect

    with Storage(cfg.db_path) as db:
        db.save_task_session(
            "test",
            "password=NEVER",
            "/home/NEVER",
            "programming",
            "2026-01-05T10:00:00",
            "2026-01-05T11:00:00",
            3600.0,
            [],
            [],
            "progressed",
            0.9,
        )
        db.save_screenshot_event(
            "2026-01-05T11:00:02",
            "code",
            "PRIVATE_TITLE",
            "coding",
            0.9,
            "test",
            0.5,
            None,
            0.6,
            "PRIVATE_OCR",
            None,
            vision_json={
                "confidence": 0.95,
                "summary": "回归测试",
                "raw_response": "PRIVATE_MODEL",
            },
            vision_status="ok",
        )
    data = collect(cfg, DAY)
    assert data.packet["task_source"] == "replay"
    assert data.packet["visual"][0]["summary"] == "回归测试"
    assert "NEVER" not in str(data)
    assert "PRIVATE_" not in str(data)


def test_offline_http_is_bounded_and_no_ai(cfg, monkeypatch):
    from aw_coach.reports.evidence import LocalReader

    calls = []

    def get(self, path):
        calls.append(path)
        if path == "buckets/":
            return {"aw-watcher-window_demo": {}, "aw-watcher-afk_demo": {}}
        fields = {"app": "code", "title": "file"} if "window" in path else {"status": "not-afk"}
        return [
            dict(
                timestamp=datetime(2026, 1, 5, 23, 59).astimezone().isoformat(),
                duration=300,
                data=fields,
            )
        ]

    monkeypatch.setattr(LocalReader, "_get", get)
    monkeypatch.setattr("aw_coach.classifier.create_classifier", lambda *a, **k: pytest.fail("LLM"))
    monkeypatch.setattr(
        "aw_coach.config._enforce_private_config_mode", lambda *a: pytest.fail("chmod")
    )
    config = cfg.data_dir / "missing.toml"
    config.write_text('[ai]\nbackend = "hybrid"\n')
    result = CliRunner().invoke(main, ["evidence", "daily", DAY.isoformat(), "--json", "--offline"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert json.loads(result.output)["effective_seconds"] == pytest.approx(60, abs=0.001)
    assert len(calls) == 3 and not cfg.db_path.exists()


def test_same_evidence_survives_other_daily_writers(cfg, activity, monkeypatch):
    from aw_coach.reports.evidence import collect

    activity[0].primary_app = "firefox"
    activity[0].web_url = "https://github.com/u/demo/issues/42"
    data = collect(cfg, DAY)
    assert data.packet["timeline"]
    with Storage(cfg.db_path) as db:
        service = ReportService(cfg, db)
        service.save_analysis(
            period_start=DAY,
            content_md=data.markdown,
            facts=data.facts,
            source_fingerprint=data.packet["fingerprint"],
            analysis="保留同日分析",
            expected=data.packet["document"],
        )

    monkeypatch.setattr("aw_coach.collector._bounded_client", lambda _: object())
    result = CliRunner().invoke(main, ["report", DAY.isoformat()])
    assert result.exit_code == 0, (result.output, result.exception)
    assert "保留同日分析" in result.output and "已过期" not in result.output


def test_export_retry_will_not_clobber_unrelated_file(service):
    save(service, 2)
    path = service.export_path("daily", DAY)
    path.write_text("独立修改")
    with pytest.raises(ValueError, match="Unrecognized"):
        service.reexport_daily(DAY, service.state(DAY)["export_digest"])
    assert path.read_text() == "独立修改"


def test_an_invalid_marker_does_not_discard_the_document(service):
    d = save(service, 2)
    broken = service.save_edit(
        d["id"], "人工内容\n<!-- aw-daily-work-analysis:start -->", expected_version=d["version"]
    )
    with pytest.raises(ValueError):
        save(service, 3, "分析")
    assert service.get_by_id(d["id"]) == broken


def test_new_candidate_cannot_be_accepted_using_old_preview(service):
    from aw_coach.web.server import InteractiveReportServer

    doc = save(service, 2, "上午")
    edited = service.save_edit(doc["id"], "保留", expected_version=doc["version"])
    old = save(service, 3, "较早")
    current = save(service, 4, "较新")
    server = InteractiveReportServer.__new__(InteractiveReportServer)
    server.config = service.config
    action = f"/api/reports/{doc['id']}/restore"
    params = dict(version=edited["version"], accept_candidate=True)
    with pytest.raises(ReportVersionConflict):
        server.update_report_api(action, dict(**params, revision=old["candidate_revision"]))
    accepted = server.update_report_api(
        action, dict(**params, revision=current["candidate_revision"])
    )
    assert "较新" in accepted["document"]["content_md"]
    assert "较早" not in service.export_path("daily", DAY).read_text()


def test_preview_and_actual_analysis_preserve_same_surrounding_text(cfg, activity, tmp_path):
    from aw_coach.reports.evidence import collect

    original = collect(cfg, DAY)
    with Storage(cfg.db_path) as db:
        ReportService(cfg, db).save_generated(
            kind="daily",
            period_start=DAY,
            content_md="# 已有的同一份报告\n\n## 核心指标\n",
            facts=original.facts,
            source_fingerprint=original.packet["fingerprint"],
        )
    runner = CliRunner()
    fresh = runner.invoke(main, ["evidence", "daily", DAY.isoformat(), "--json"])
    source = tmp_path / "snapshot.json"
    source.write_text(fresh.output)
    body = tmp_path / "body.md"
    body.write_text("同日分析")
    args = [
        "apply-analysis",
        DAY.isoformat(),
        "--snapshot",
        str(source),
        "--analysis-file",
        str(body),
    ]
    preview = runner.invoke(main, [*args, "--dry-run"])
    assert preview.exit_code == 0 and "已有的同一份报告" in preview.output
    assert runner.invoke(main, args).exit_code == 0
    assert preview.output.strip() == (cfg.reports_dir / "daily" / f"{DAY}.md").read_text().strip()
