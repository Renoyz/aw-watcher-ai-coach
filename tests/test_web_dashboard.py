"""Tests for templated dashboard and interactive correction server."""

import json
import os
import sqlite3
import threading
from contextlib import closing
from datetime import date, datetime, timedelta
from http.cookiejar import CookieJar
from importlib import resources
from types import SimpleNamespace
from unittest.mock import patch
from urllib import error, request
from urllib.parse import parse_qs, urlparse

import pytest

from aw_coach.analyzer import AnalysisResult
from aw_coach.collector import ActivitySlice, DataCollector
from aw_coach.config import AIConfig, AnalysisConfig, CostConfig, OpenAIConfig
from aw_coach.reports.service import ReportService
from aw_coach.rules.engine import RuleResult
from aw_coach.storage import Storage
from aw_coach.web.dashboard import (
    dashboard_html,
    generate_html_dashboard,
    generate_report_page,
)
from aw_coach.web.data import DashboardConflictError
from aw_coach.web.helpers import (
    build_activity_heatmap,
    build_daily_overview,
    render_activity_heatmap,
    render_evidence_panel,
)
from aw_coach.web.server import InteractiveReportServer
from aw_coach.webserver import ReportServer


def _analysis():
    return AnalysisResult(
        total_hours=1.0,
        effective_hours=0.8,
        deep_work_hours=0.5,
        focus_score=72,
        switch_count=3,
        activity_breakdown={"programming": 0.8, "research": 0.2},
        hourly_scores=[(9, 72)],
    )


def _slice(app="chrome", title="Some page", start_hour=9, duration_min=15):
    start = datetime(2026, 5, 30, start_hour, 0)
    return ActivitySlice(
        start=start,
        end=start + timedelta(minutes=duration_min),
        duration=duration_min * 60,
        is_afk=False,
        primary_app=app,
        primary_title=title,
        web_url="https://example.com",
    )


def _rule(activity_type="research", confidence=0.5):
    return RuleResult(activity_type, confidence, "rule_app_fuzzy")


def _authenticated_opener(server):
    opener = request.build_opener(request.HTTPCookieProcessor(CookieJar()))
    with opener.open(server.bootstrap_url, timeout=5) as response:
        assert response.status == 200
    origin = f"http://127.0.0.1:{server.port}"
    return opener, origin


def _post_report_edit(opener, origin, report_id, content_md, version):
    req = request.Request(
        f"{origin}/api/reports/{report_id}",
        data=json.dumps({"content_md": content_md, "version": version}).encode(),
        headers={"Content-Type": "application/json", "Origin": origin},
        method="POST",
    )
    return opener.open(req, timeout=5)


def test_interactive_server_uses_visual_timeline_home_and_keeps_legacy(tmp_path):
    daily_dir = tmp_path / "daily"
    daily_dir.mkdir()
    (daily_dir / "2026-05-30.md").write_text(
        "# 当日日报\n\n视觉阶段已接入 <script>alert(1)</script>",
        encoding="utf-8",
    )
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path,
        analysis=AnalysisConfig(),
        screenshot=SimpleNamespace(enabled=True),
        vision=SimpleNamespace(enabled=True, min_confidence=0.55),
    )
    with patch.object(DataCollector, "__init__", lambda self, **kw: None), \
         patch.object(DataCollector, "fetch_range", return_value=[_slice()]):
        server = InteractiveReportServer(cfg, date(2026, 5, 30), port=0)
        server.start()
        try:
            opener, _origin = _authenticated_opener(server)
            with opener.open(server.url, timeout=5) as response:
                home = response.read().decode("utf-8")
                csp = response.headers["Content-Security-Policy"]
            with opener.open(
                f"{server.url}assets/visual-timeline.css", timeout=5
            ) as response:
                css = response.read().decode("utf-8")
                css_type = response.headers["Content-Type"]
            with opener.open(
                f"{server.url}assets/visual-timeline.js", timeout=5
            ) as response:
                script = response.read().decode("utf-8")
                script_type = response.headers["Content-Type"]
            with opener.open(f"{server.url}legacy.html", timeout=5) as response:
                legacy = response.read().decode("utf-8")
            with opener.open(
                f"{server.url}reports/2026-05-30.html", timeout=5
            ) as response:
                report = response.read().decode("utf-8")
        finally:
            server.stop()

    assert "视觉工作回顾" in home
    assert 'body data-default-date="2026-05-30"' in home
    assert 'href="assets/visual-timeline.css"' in home
    assert 'src="assets/visual-timeline.js"' in home
    assert "workbench-sidebar" not in home
    assert "script-src 'self'" in csp
    assert "style-src 'self' 'unsafe-inline'" in csp
    assert css_type == "text/css; charset=utf-8"
    assert ":root" in css
    assert script_type == "text/javascript; charset=utf-8"
    assert "/api/v2/day" in script
    assert "workbench-sidebar" in legacy
    assert "/api/corrections" in legacy
    assert "当日日报" in report
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in report
    assert "<script>alert(1)</script>" not in report


def test_interactive_server_report_editor_api_saves_revisions_and_conflicts(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path / "reports",
        analysis=AnalysisConfig(),
        screenshot=SimpleNamespace(enabled=True),
        vision=SimpleNamespace(enabled=False, min_confidence=0.55),
    )
    with Storage(cfg.db_path) as storage:
        document = ReportService(cfg, storage).save_generated(
            kind="daily",
            period_start=date(2026, 5, 30),
            content_md="# Generated report",
            facts=[{"fact_id": "F001", "statement": "有效工作 1.0 小时"}],
            source_fingerprint="source-one",
        )

    with patch.object(DataCollector, "__init__", lambda self, **kw: None), patch.object(
        DataCollector, "fetch_range", return_value=[_slice()]
    ):
        server = InteractiveReportServer(cfg, date(2026, 5, 30), port=0)
        server.start()
        try:
            opener, origin = _authenticated_opener(server)
            with opener.open(f"{origin}/report-editor.html", timeout=5) as response:
                assert b"report-editor.js" in response.read()
            with opener.open(
                f"{origin}/api/reports?kind=daily&start=2026-05-30", timeout=5
            ) as response:
                loaded = json.loads(response.read())["document"]
            update = request.Request(
                f"{origin}/api/reports/{document['id']}",
                data=json.dumps(
                    {"content_md": "# My edited report", "version": loaded["version"]}
                ).encode(),
                headers={"Content-Type": "application/json", "Origin": origin},
                method="POST",
            )
            with opener.open(update, timeout=5) as response:
                edited = json.loads(response.read())["document"]
            assert edited["current_origin"] == "user"
            with opener.open(
                f"{origin}/api/reports/{document['id']}/revisions", timeout=5
            ) as response:
                revisions = json.loads(response.read())["items"]
            assert len(revisions) == 2
            with opener.open(
                f"{origin}/api/reports/{document['id']}/download", timeout=5
            ) as response:
                assert response.read() == b"# My edited report"
                assert "attachment" in response.headers["Content-Disposition"]

            stale = request.Request(
                f"{origin}/api/reports/{document['id']}",
                data=json.dumps(
                    {"content_md": "# Stale overwrite", "version": loaded["version"]}
                ).encode(),
                headers={"Content-Type": "application/json", "Origin": origin},
                method="POST",
            )
            with pytest.raises(error.HTTPError) as conflict:
                opener.open(stale, timeout=5)
            with closing(conflict.value) as response:
                assert response.code == 409
                current = json.loads(response.read())["document"]
            assert current["content_md"] == "# My edited report"
        finally:
            server.stop()


def test_interactive_server_report_editor_force_save_resolves_conflict(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path / "reports",
        analysis=AnalysisConfig(),
        screenshot=SimpleNamespace(enabled=True),
        vision=SimpleNamespace(enabled=False, min_confidence=0.55),
    )
    with Storage(cfg.db_path) as storage:
        document = ReportService(cfg, storage).save_generated(
            kind="daily",
            period_start=date(2026, 5, 30),
            content_md="# Generated report",
            facts=[],
            source_fingerprint="source-one",
        )

    with patch.object(DataCollector, "__init__", lambda self, **kw: None), patch.object(
        DataCollector, "fetch_range", return_value=[_slice()]
    ):
        server = InteractiveReportServer(cfg, date(2026, 5, 30), port=0)
        server.start()
        try:
            opener, origin = _authenticated_opener(server)
            with opener.open(
                f"{origin}/api/reports?kind=daily&start=2026-05-30", timeout=5
            ) as response:
                loaded = json.loads(response.read())["document"]
            base_version = loaded["version"]

            # Another session saves first and moves the document version on.
            with _post_report_edit(
                opener, origin, document["id"], "# Other session edit", base_version
            ) as response:
                other = json.loads(response.read())["document"]
            assert other["version"] == base_version + 1

            # This session still holds the stale version: the save conflicts and
            # the 409 carries the latest document for the conflict banner.
            with pytest.raises(error.HTTPError) as conflict:
                _post_report_edit(
                    opener, origin, document["id"], "# My local edit", base_version
                )
            with closing(conflict.value) as response:
                assert response.code == 409
                latest = json.loads(response.read())["document"]
            assert latest["version"] == base_version + 1
            assert latest["current_revision"] == other["current_revision"]
            assert latest["current_origin"] == "user"
            assert latest["updated_at"]
            assert latest["content_md"] == "# Other session edit"

            # Force save: resubmit the local content against the latest version.
            with _post_report_edit(
                opener, origin, document["id"], "# My local edit", latest["version"]
            ) as response:
                forced = json.loads(response.read())["document"]
            assert forced["version"] == base_version + 2
            assert forced["content_md"] == "# My local edit"
            assert forced["current_origin"] == "user"
            with opener.open(
                f"{origin}/api/reports/{document['id']}/revisions", timeout=5
            ) as response:
                revisions = json.loads(response.read())["items"]
            assert [item["content_md"] for item in revisions] == [
                "# My local edit",
                "# Other session edit",
                "# Generated report",
            ]
        finally:
            server.stop()


def test_interactive_server_report_editor_candidate_does_not_conflict(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path / "reports",
        analysis=AnalysisConfig(),
        screenshot=SimpleNamespace(enabled=True),
        vision=SimpleNamespace(enabled=False, min_confidence=0.55),
    )
    with Storage(cfg.db_path) as storage:
        document = ReportService(cfg, storage).save_generated(
            kind="daily",
            period_start=date(2026, 5, 30),
            content_md="# Generated report",
            facts=[],
            source_fingerprint="source-one",
        )

    with patch.object(DataCollector, "__init__", lambda self, **kw: None), patch.object(
        DataCollector, "fetch_range", return_value=[_slice()]
    ):
        server = InteractiveReportServer(cfg, date(2026, 5, 30), port=0)
        server.start()
        try:
            opener, origin = _authenticated_opener(server)
            with opener.open(
                f"{origin}/api/reports?kind=daily&start=2026-05-30", timeout=5
            ) as response:
                loaded = json.loads(response.read())["document"]
            # A first edit makes the current document user-owned (protected),
            # the user then keeps editing from this version.
            with _post_report_edit(
                opener, origin, document["id"], "# First user edit", loaded["version"]
            ) as response:
                editing_base = json.loads(response.read())["document"]

            # Background regeneration lands as a candidate without bumping the
            # document version while the edit session is still open.
            with Storage(cfg.db_path) as storage:
                candidate = ReportService(cfg, storage).save_generated(
                    kind="daily",
                    period_start=date(2026, 5, 30),
                    content_md="# Regenerated candidate",
                    facts=[],
                    source_fingerprint="source-two",
                )
            assert candidate["version"] == editing_base["version"]
            assert candidate["update_available"] is True
            assert candidate["content_md"] == "# First user edit"
            with opener.open(
                f"{origin}/api/reports/{document['id']}", timeout=5
            ) as response:
                current = json.loads(response.read())["document"]
            assert current["version"] == editing_base["version"]
            assert current["update_available"] is True

            # Saving with the pre-candidate version succeeds: no false 409.
            with _post_report_edit(
                opener, origin, document["id"],
                "# Second user edit", editing_base["version"],
            ) as response:
                saved = json.loads(response.read())["document"]
            assert saved["version"] == editing_base["version"] + 1
            assert saved["content_md"] == "# Second user edit"
            assert saved["current_origin"] == "user"
        finally:
            server.stop()

def test_interactive_server_rotates_discovery_file(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path,
        data_dir=tmp_path,
        analysis=AnalysisConfig(),
        screenshot=SimpleNamespace(enabled=False),
        vision=SimpleNamespace(enabled=False, min_confidence=0.55),
    )
    discovery = tmp_path / ".serve-url"
    with patch.object(DataCollector, "__init__", lambda self, **kw: None), \
         patch.object(DataCollector, "fetch_range", return_value=[_slice()]):
        server = InteractiveReportServer(cfg, date(2026, 5, 30), port=0)
        server.start()
        try:
            first_url = server.bootstrap_url
            assert discovery.read_text(encoding="utf-8").strip() == first_url

            # Consuming the token rotates it and refreshes the discovery file.
            opener = request.build_opener(request.HTTPCookieProcessor(CookieJar()))
            with opener.open(first_url, timeout=5) as response:
                assert response.status == 200
            rotated_url = server.bootstrap_url
            assert rotated_url != first_url
            assert discovery.read_text(encoding="utf-8").strip() == rotated_url

            # The spent URL no longer authenticates.
            with pytest.raises(error.HTTPError) as denied:
                request.build_opener(
                    request.HTTPCookieProcessor(CookieJar())
                ).open(first_url, timeout=5)
            with closing(denied.value) as response:
                assert response.code == 401

            # The rotated URL works for a new browser session.
            new_opener = request.build_opener(request.HTTPCookieProcessor(CookieJar()))
            with new_opener.open(rotated_url, timeout=5) as response:
                assert response.status == 200
        finally:
            server.stop()
        assert not discovery.exists()


def test_dashboard_templates_are_package_data():
    template_dir = resources.files("aw_coach").joinpath("web", "templates")

    assert template_dir.joinpath("dashboard.html").is_file()
    assert template_dir.joinpath("dashboard_v2.html").is_file()
    assert template_dir.joinpath("report.html").is_file()
    static_dir = resources.files("aw_coach").joinpath("web", "static")
    assert static_dir.joinpath("visual-timeline.css").is_file()
    assert static_dir.joinpath("visual-timeline.js").is_file()
    script = static_dir.joinpath("visual-timeline.js").read_text(encoding="utf-8")
    assert ".innerHTML" not in script
    assert 'if (total < 60) return "<1m"' in script
    assert "function stageDurationLabel(stage)" in script
    assert "stage.confidence >= .8 && !stage.needs_review" in script
    assert "Kimi 视觉分析" in script
    assert "查看 Kimi 原始返回" in script
    assert "历史记录仅保留结构化摘要" in script
    assert "vision-health-summary" in script
    assert "visual_attempts" in script
    assert "vision-health" in script
    assert "payload.content_version" in script
    assert "payload.generated_at !== state.day.generated_at" not in script
    stylesheet = static_dir.joinpath("visual-timeline.css").read_text(encoding="utf-8")
    assert ".visual-analysis" in stylesheet
    assert ".raw-response pre" in stylesheet
    assert ".vision-health" in stylesheet


def test_report_page_collapses_audit_and_escapes_user_content(tmp_path):
    config = SimpleNamespace(reports_dir=tmp_path)
    markdown = (
        "# Daily\n\n<script>alert(1)</script>\n\n"
        "## 审计详情\n\n### 事实依据\n\nsecret"
    )

    path = generate_report_page(config, date(2026, 7, 20), markdown)
    html = path.read_text(encoding="utf-8")

    assert "<summary>审计详情</summary>" in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "<script>alert(1)</script>" not in html
    assert "### 事实依据" in html


def test_generate_html_dashboard_uses_template(tmp_path):
    cfg = SimpleNamespace(reports_dir=tmp_path)

    path = generate_html_dashboard(
        cfg,
        date(2026, 5, 30),
        _analysis(),
        slices=[_slice("Code", "main.py")],
        rules=[_rule("programming", 0.9)],
    )

    html = path.read_text(encoding="utf-8")
    assert path.name == "index.html"
    assert "视觉工作回顾" in html
    assert "/api/v2/" not in html
    assert 'src="assets/visual-timeline.js"' in html
    assert path.with_name("legacy.html").is_file()
    assert "main.py" in path.with_name("legacy.html").read_text(encoding="utf-8")
    assert path.with_name("index-v2.html").is_file()
    assert path.with_name("assets").joinpath("visual-timeline.css").is_file()
    assert "{{ target_date }}" not in html
    assert "cdn.jsdelivr.net" not in html
    assert "new Chart" not in html


def test_generated_service_dashboard_includes_action_center_asset(tmp_path):
    cfg = SimpleNamespace(reports_dir=tmp_path, db_path=tmp_path / "coach.db")

    path = generate_html_dashboard(
        cfg,
        date(2026, 5, 30),
        _analysis(),
        slices=[_slice()],
        rules=[_rule()],
    )

    html = path.read_text(encoding="utf-8")
    legacy = path.with_name("legacy.html").read_text(encoding="utf-8")
    script = path.with_name("action-center.js")
    assert 'id="show-inbox"' in html
    assert 'id="show-messages"' in html
    assert 'id="action-center"' in legacy
    assert 'src="action-center.js"' in legacy
    assert script.is_file()
    assert "/api/inbox/bulk-respond" in script.read_text(encoding="utf-8")


def test_interactive_dashboard_contains_correction_script():
    cfg = SimpleNamespace(reports_dir=None)

    html = dashboard_html(
        cfg,
        date(2026, 5, 30),
        _analysis(),
        slices=[_slice()],
        rules=[_rule()],
        interactive=True,
    )

    assert "/api/corrections" in html
    assert "/api/summary" in html
    assert "ai-summary-button" in html
    assert "timeline-clickable" in html


def test_interactive_dashboard_has_workbench_markers_and_privacy_cues():
    cfg = SimpleNamespace(reports_dir=None)

    html = dashboard_html(
        cfg,
        date(2026, 5, 30),
        _analysis(),
        slices=[_slice()],
        rules=[_rule()],
        interactive=True,
    )

    assert 'id="workbench-sidebar"' in html
    assert 'id="workbench-hero"' in html
    assert "今日工作" in html
    assert "汇报自动化" in html
    assert "视觉识别默认关闭" in html
    assert "原始截图不在本地持久化" in html
    assert "发送到所配置的模型服务" in html
    assert 'id="activity-heatmap"' in html
    assert 'id="evidence-panel"' in html
    assert 'id="visual-timeline"' in html
    assert "/api/screenshot-events" in html
    assert "/api/daily-insights" in html
    assert "/api/visual-timeline" in html
    assert "/api/work-content" in html
    assert 'id="work-content"' in html
    assert 'id="action-center"' in html
    assert 'id="message-feed"' in html
    assert 'id="inbox-open-count"' in html
    assert 'id="message-unread-count"' in html
    assert "/api/inbox/bulk-respond" in html
    assert "/api/messages/read" in html


def test_static_dashboard_excludes_interactive_endpoints_and_has_evidence_fallback():
    cfg = SimpleNamespace(reports_dir=None)

    html = dashboard_html(
        cfg,
        date(2026, 5, 30),
        _analysis(),
        slices=[_slice()],
        rules=[_rule()],
        interactive=False,
    )

    assert "视觉识别默认关闭" in html
    assert "原始截图不在本地持久化" in html
    assert "发送到所配置的模型服务" in html
    assert "/api/summary" not in html
    assert "/api/screenshot-events" not in html
    assert "/api/daily-insights" not in html
    assert 'id="action-center"' not in html
    assert 'id="message-feed"' not in html


def test_static_dashboard_renders_persisted_visual_timeline(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path,
        screenshot=SimpleNamespace(enabled=True),
        vision=SimpleNamespace(enabled=True, min_confidence=0.55),
    )
    storage = Storage(cfg.db_path)
    storage.save_screenshot_event(
        timestamp="2026-05-30T09:58:00+08:00",
        app="Code",
        title="main.py",
        activity_type="programming",
        confidence=0.82,
        trigger_reason="periodic_10min",
        diff_ratio=0.42,
        content_type="scrolling",
        brightness=0.55,
        ocr_text=None,
        vision_json={
            "category": "开发",
            "task_label": "视觉时间线",
            "summary": "用户正在实现活动时间功能",
            "confidence": 0.86,
        },
        vision_status="ok",
        state_snapshot_id=None,
    )
    storage.close()

    html = dashboard_html(
        cfg,
        date(2026, 5, 30),
        _analysis(),
        slices=[_slice()],
        rules=[_rule()],
        interactive=False,
    )

    assert "用户正在实现活动时间功能" in html
    assert "视觉时间线" in html
    assert "confidence 0.86" in html
    assert "/api/visual-timeline" not in html


def test_static_dashboard_disables_ai_summary_button():
    cfg = SimpleNamespace(reports_dir=None)

    html = dashboard_html(
        cfg,
        date(2026, 5, 30),
        _analysis(),
        slices=[_slice()],
        rules=[_rule()],
        interactive=False,
    )

    assert 'id="ai-summary-button"' in html
    assert "disabled" in html
    assert "/api/summary" not in html


def test_build_daily_overview_empty_and_populated():
    empty = build_daily_overview(
        AnalysisResult(
            total_hours=0.0,
            effective_hours=0.0,
            deep_work_hours=0.0,
            focus_score=0,
            switch_count=0,
            activity_breakdown={},
            hourly_scores=[],
            productivity_score=0,
        )
    )
    assert empty["effective_hours"] == "0.0h"
    assert empty["deep_work_hours"] == "0.0h"
    assert empty["focus_level"] == "未检测到有效工作时间"
    assert "暂无数据" in empty["summary"]

    populated = build_daily_overview(_analysis())
    assert populated["effective_hours"] == "0.8h"
    assert populated["focus_level"] == "良好"
    assert populated["top_activity"] == "programming"


def test_build_activity_heatmap_empty_and_rendered():
    heatmap = build_activity_heatmap([], [])
    assert len(heatmap["cells"]) == 24
    assert heatmap["max_value"] == 0

    rendered = render_activity_heatmap(heatmap)
    assert 'class="heatmap-grid"' in rendered
    assert "本日暂无活动切片" in rendered


def test_build_activity_heatmap_populated_cells_and_interactive_evidence_panel():
    analysis_slices = [
        _slice(start_hour=9, duration_min=60),
        _slice(start_hour=10, duration_min=30),
    ]
    rules = [_rule("programming", 0.95), _rule("meeting", 0.9)]
    heatmap = build_activity_heatmap(analysis_slices, rules)
    values = [cell["value"] for cell in heatmap["cells"]]
    assert max(values) > 0
    assert heatmap["cells"][9]["activity"] == "programming"
    assert heatmap["cells"][10]["activity"] == "meeting"
    assert heatmap["cells"][9]["intensity"] > 0.0

    html = render_activity_heatmap(heatmap)
    assert html.count('class="heatmap-cell"') >= 2


def test_render_evidence_panel_static_and_interactive_variants():
    static_html = render_evidence_panel(interactive=False)
    assert "视觉证据" in static_html
    assert "截图不在本地持久化" in static_html
    assert "screenshot-events-list" not in static_html

    interactive_html = render_evidence_panel(interactive=True)
    assert "screenshot-events-list" in interactive_html
    assert 'id="evidence-loading"' in interactive_html
    assert "AI 建议" in interactive_html


def test_interactive_server_correction_api_records_to_storage(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path,
        analysis=AnalysisConfig(),
        screenshot=SimpleNamespace(enabled=True),
        vision=SimpleNamespace(enabled=True, min_confidence=0.55),
    )
    slices = [_slice()]

    with patch.object(DataCollector, "__init__", lambda self, **kw: None), \
         patch.object(DataCollector, "fetch_range", return_value=slices):
        server = InteractiveReportServer(cfg, date(2026, 5, 30), port=0)
        server.start()
        try:
            opener, origin = _authenticated_opener(server)
            payload = json.dumps({
                "slice_id": "0",
                "corrected_type": "programming",
            }).encode("utf-8")
            req = request.Request(
                f"{server.url}api/corrections",
                data=payload,
                headers={"Content-Type": "application/json", "Origin": origin},
                method="POST",
            )
            with opener.open(req, timeout=5) as response:
                body = json.loads(response.read().decode("utf-8"))
        finally:
            server.stop()

    assert body["ok"] is True
    with closing(sqlite3.connect(cfg.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM corrections").fetchone()
    assert row["app"] == "chrome"
    assert row["original_type"] == "research"
    assert row["corrected_type"] == "programming"


def test_interactive_server_exposes_screenshot_events_and_daily_insights(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path,
        analysis=AnalysisConfig(),
        screenshot=SimpleNamespace(enabled=True),
        vision=SimpleNamespace(enabled=True, min_confidence=0.55),
    )
    storage = Storage(cfg.db_path)
    storage.save_screenshot_event(
        timestamp="2026-05-30T09:58:00+08:00",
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
            "category": "开发",
            "task_label": "实现视觉时间线",
            "summary": "用户正在查看测试失败信息",
            "confidence": 0.86,
        },
        vision_status="ok",
        state_snapshot_id=None,
    )
    storage.close()
    slices = [_slice()]

    with patch.object(DataCollector, "__init__", lambda self, **kw: None), \
         patch.object(DataCollector, "fetch_range", return_value=slices):
        server = InteractiveReportServer(cfg, date(2026, 5, 30), port=0)
        server.start()
        try:
            opener, _origin = _authenticated_opener(server)
            with opener.open(f"{server.url}api/screenshot-events", timeout=5) as response:
                screenshot_body = json.loads(response.read().decode("utf-8"))
            with opener.open(f"{server.url}api/daily-insights", timeout=5) as response:
                insights_body = json.loads(response.read().decode("utf-8"))
            with opener.open(f"{server.url}api/visual-timeline", timeout=5) as response:
                visual_body = json.loads(response.read().decode("utf-8"))
        finally:
            server.stop()

    assert screenshot_body["events"][0]["app"] == "Code"
    assert screenshot_body["events"][0]["content_type"] == "scrolling"
    assert "Code / main.py" in screenshot_body["events"][0]["note"]
    assert visual_body["items"][0]["summary"] == "用户正在查看测试失败信息"
    assert visual_body["items"][0]["category"] == "开发"
    assert visual_body["status"] == "ready"
    assert insights_body["items"][0]["kind"] == "screenshot_context"
    assert "Visual context" in insights_body["items"][0]["title"]
    storage = Storage(cfg.db_path)
    try:
        assert storage.get_daily_insights("2026-05-30") == []
    finally:
        storage.close()


def test_interactive_server_summary_api_calls_llm_once(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path,
        analysis=AnalysisConfig(),
        ai=AIConfig(
            backend="openai",
            openai=OpenAIConfig(api_key="sk-test"),
        ),
        cost=CostConfig(monthly_budget_usd=5.0),
    )
    slices = [_slice()]

    with patch.object(DataCollector, "__init__", lambda self, **kw: None), \
         patch.object(DataCollector, "fetch_range", return_value=slices), \
         patch(
             "aw_coach.web.server.generate_ai_summary",
             return_value="今日主要集中在研究任务，切换较少。下一步建议保留上午高专注时段。",
         ) as generate_summary:
        server = InteractiveReportServer(cfg, date(2026, 5, 30), port=0)
        server.start()
        try:
            opener, origin = _authenticated_opener(server)
            req = request.Request(
                f"{server.url}api/summary",
                data=b"{}",
                headers={"Content-Type": "application/json", "Origin": origin},
                method="POST",
            )
            with opener.open(req, timeout=5) as response:
                body = json.loads(response.read().decode("utf-8"))
        finally:
            server.stop()

    assert body["ok"] is True
    assert "今日主要集中" in body["summary"]
    generate_summary.assert_called_once()


def test_interactive_server_rejects_unauthenticated_and_cross_origin_requests(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path,
        analysis=AnalysisConfig(),
    )
    with patch.object(DataCollector, "__init__", lambda self, **kw: None), \
         patch.object(DataCollector, "fetch_range", return_value=[_slice()]):
        server = InteractiveReportServer(cfg, date(2026, 5, 30), port=0)
        server.start()
        try:
            with pytest.raises(error.HTTPError) as unauthorized:
                request.urlopen(f"{server.url}api/timeline", timeout=5)
            with closing(unauthorized.value) as response:
                assert response.code == 401

            opener, _origin = _authenticated_opener(server)
            req = request.Request(
                f"{server.url}api/corrections",
                data=b'{}',
                headers={
                    "Content-Type": "application/json",
                    "Origin": "https://attacker.example",
                },
                method="POST",
            )
            with pytest.raises(error.HTTPError) as forbidden:
                opener.open(req, timeout=5)
            with closing(forbidden.value) as response:
                assert response.code == 403
        finally:
            server.stop()


def test_interactive_bootstrap_token_is_single_use_but_cookie_remains_valid(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path,
        analysis=AnalysisConfig(),
    )
    with patch.object(DataCollector, "__init__", lambda self, **kw: None), \
         patch.object(DataCollector, "fetch_range", return_value=[_slice()]):
        server = InteractiveReportServer(cfg, date(2026, 5, 30), port=0)
        server.start()
        bootstrap_url = server.bootstrap_url
        try:
            cookie_jar = CookieJar()
            opener = request.build_opener(request.HTTPCookieProcessor(cookie_jar))
            with opener.open(bootstrap_url, timeout=5) as response:
                assert response.status == 200

            bootstrap_token = parse_qs(urlparse(bootstrap_url).query)["token"][0]
            session_cookie = next(iter(cookie_jar)).value
            assert session_cookie != bootstrap_token

            replay = request.build_opener(request.HTTPCookieProcessor(CookieJar()))
            with pytest.raises(error.HTTPError) as reused:
                replay.open(bootstrap_url, timeout=5)
            with closing(reused.value) as response:
                assert response.code == 401

            # A browser that completed the exchange remains authenticated, even
            # if it revisits the original URL from its history.
            with opener.open(bootstrap_url, timeout=5) as response:
                assert response.status == 200
        finally:
            server.stop()


def test_interactive_bootstrap_token_is_consumed_atomically(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path,
        analysis=AnalysisConfig(),
    )
    with patch.object(DataCollector, "__init__", lambda self, **kw: None), \
         patch.object(DataCollector, "fetch_range", return_value=[_slice()]):
        server = InteractiveReportServer(cfg, date(2026, 5, 30), port=0)
        server.start()
        bootstrap_url = server.bootstrap_url
        barrier = threading.Barrier(3)
        results = []
        result_lock = threading.Lock()

        def exchange() -> None:
            opener = request.build_opener(request.HTTPCookieProcessor(CookieJar()))
            barrier.wait()
            try:
                with opener.open(bootstrap_url, timeout=5) as response:
                    status = response.status
            except error.HTTPError as exc:
                with closing(exc):
                    status = exc.code
            with result_lock:
                results.append(status)

        threads = [threading.Thread(target=exchange) for _ in range(2)]
        for thread in threads:
            thread.start()
        barrier.wait()
        for thread in threads:
            thread.join(timeout=10)
        try:
            assert sorted(results) == [200, 401]
        finally:
            server.stop()


def test_interactive_server_inbox_response_lifecycle(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path,
        analysis=AnalysisConfig(),
    )
    with Storage(cfg.db_path) as storage:
        item_id = storage.add_inbox_item("task_confirm", 0.5)

    with patch.object(DataCollector, "__init__", lambda self, **kw: None), \
         patch.object(DataCollector, "fetch_range", return_value=[_slice()]):
        server = InteractiveReportServer(cfg, date(2026, 5, 30), port=0)
        server.start()
        try:
            opener, origin = _authenticated_opener(server)
            payload = json.dumps({"id": item_id, "action": "accept"}).encode()
            req = request.Request(
                f"{server.url}api/inbox/respond",
                data=payload,
                headers={"Content-Type": "application/json", "Origin": origin},
                method="POST",
            )
            with opener.open(req, timeout=5) as response:
                body = json.loads(response.read())
                assert body["status"] == "accepted"

            conflict_req = request.Request(
                f"{server.url}api/inbox/respond",
                data=json.dumps({"id": item_id, "action": "dismiss"}).encode(),
                headers={"Content-Type": "application/json", "Origin": origin},
                method="POST",
            )
            with pytest.raises(error.HTTPError) as conflict:
                opener.open(conflict_req, timeout=5)
            with closing(conflict.value) as response:
                assert response.code == 409
        finally:
            server.stop()

    with Storage(cfg.db_path) as storage:
        assert storage.get_inbox_item(item_id)["status"] == "accepted"


def test_interactive_server_action_center_api(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path,
        analysis=AnalysisConfig(),
    )
    with Storage(cfg.db_path) as storage:
        first = storage.add_inbox_item("task_confirm", 0.5)
        second = storage.add_inbox_item("stuck", 0.7)
        storage.add_message("summary", "AI Coach 摘要", "message body")

    with patch.object(DataCollector, "__init__", lambda self, **kw: None), \
         patch.object(DataCollector, "fetch_range", return_value=[_slice()]):
        server = InteractiveReportServer(cfg, date(2026, 5, 30), port=0)
        server.start()
        try:
            opener, origin = _authenticated_opener(server)
            with opener.open(f"{server.url}api/inbox", timeout=5) as response:
                inbox = json.loads(response.read())
            assert inbox["counts"]["open"] == 2
            assert {item["id"] for item in inbox["items"]} == {first, second}

            with opener.open(f"{server.url}api/messages", timeout=5) as response:
                messages = json.loads(response.read())
            assert messages["counts"]["unread"] == 1
            assert messages["items"][0]["body"] == "message body"

            bulk = request.Request(
                f"{server.url}api/inbox/bulk-respond",
                data=json.dumps(
                    {"ids": [first, second], "action": "accept"}
                ).encode(),
                headers={"Content-Type": "application/json", "Origin": origin},
                method="POST",
            )
            with opener.open(bulk, timeout=5) as response:
                result = json.loads(response.read())
            assert result["outcomes"]["updated"] == 2

            read_all = request.Request(
                f"{server.url}api/messages/read",
                data=json.dumps({"all": True}).encode(),
                headers={"Content-Type": "application/json", "Origin": origin},
                method="POST",
            )
            with opener.open(read_all, timeout=5) as response:
                result = json.loads(response.read())
            assert result["updated"] == 1
        finally:
            server.stop()

    with Storage(cfg.db_path) as storage:
        assert storage.get_inbox_items() == []
        assert storage.get_message_health()["counts"]["unread"] == 0


def test_interactive_server_security_headers_and_body_limit(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path,
        analysis=AnalysisConfig(),
    )
    with patch.object(DataCollector, "__init__", lambda self, **kw: None), \
         patch.object(DataCollector, "fetch_range", return_value=[_slice()]):
        server = InteractiveReportServer(cfg, date(2026, 5, 30), port=0)
        server.start()
        try:
            opener, origin = _authenticated_opener(server)
            with opener.open(server.url, timeout=5) as response:
                assert response.headers["X-Content-Type-Options"] == "nosniff"
                assert response.headers["X-Frame-Options"] == "DENY"
                assert "nonce-" in response.headers["Content-Security-Policy"]

            for _ in range(5):
                req = request.Request(
                    f"{server.url}api/corrections",
                    data=b"x" * (64 * 1024 + 1),
                    headers={"Content-Type": "application/json", "Origin": origin},
                    method="POST",
                )
                with pytest.raises(error.HTTPError) as too_large:
                    opener.open(req, timeout=5)
                with closing(too_large.value) as response:
                    assert response.code == 413
                    assert response.headers["Connection"] == "close"
        finally:
            server.stop()


def test_interactive_server_returns_work_content(tmp_path):
    cfg = SimpleNamespace(
        db_path=tmp_path / "coach.db",
        reports_dir=tmp_path,
        analysis=AnalysisConfig(),
        ai=SimpleNamespace(backend="rule_only"),
    )
    with Storage(cfg.db_path) as storage:
        storage.save_screenshot_event(
            timestamp="2026-05-30T09:00:00",
            app="Code",
            title="main.py",
            activity_type="programming",
            confidence=0.9,
            trigger_reason="interval",
            diff_ratio=0.2,
            content_type="editing",
            brightness=0.5,
            ocr_text="pytest",
            state_snapshot_id=None,
        )
    with patch.object(DataCollector, "__init__", lambda self, **kw: None), \
         patch.object(DataCollector, "fetch_range", return_value=[_slice()]):
        server = InteractiveReportServer(cfg, date(2026, 5, 30), port=0)
        server.start()
        try:
            opener, _origin = _authenticated_opener(server)
            with opener.open(f"{server.url}api/work-content", timeout=5) as response:
                payload = json.loads(response.read())
            assert payload["items"][0]["summary"] == "main.py"
        finally:
            server.stop()


def test_static_report_server_requires_bootstrap_token(tmp_path):
    (tmp_path / "index.html").write_text("<h1>private</h1>", encoding="utf-8")
    server = ReportServer(tmp_path, port=0)
    server.start()
    try:
        assert server.bootstrap_path.read_text(encoding="utf-8").strip() == (
            server.dashboard_url
        )
        if os.name != "nt":  # Windows chmod does not apply Unix permission bits
            assert server.bootstrap_path.stat().st_mode & 0o777 == 0o600
        with pytest.raises(error.HTTPError) as unauthorized:
            request.urlopen(
                f"http://127.0.0.1:{server.port}/index.html", timeout=5
            )
        with closing(unauthorized.value) as response:
            assert response.code == 401

        bootstrap_url = server.dashboard_url
        cookie_jar = CookieJar()
        opener = request.build_opener(request.HTTPCookieProcessor(cookie_jar))
        with opener.open(bootstrap_url, timeout=5) as response:
            assert response.read() == b"<h1>private</h1>"
            assert response.headers["Cache-Control"] == "no-store"

        bootstrap_token = parse_qs(urlparse(bootstrap_url).query)["token"][0]
        assert next(iter(cookie_jar)).value != bootstrap_token

        replay = request.build_opener(request.HTTPCookieProcessor(CookieJar()))
        with pytest.raises(error.HTTPError) as reused:
            replay.open(bootstrap_url, timeout=5)
        with closing(reused.value) as response:
            assert response.code == 401

        with opener.open(bootstrap_url, timeout=5) as response:
            assert response.read() == b"<h1>private</h1>"
    finally:
        server.stop()
    assert not server.bootstrap_path.exists()


def test_static_report_server_exposes_authenticated_action_center_api(tmp_path):
    (tmp_path / "index.html").write_text("<h1>private</h1>", encoding="utf-8")
    db_path = tmp_path / "coach.db"
    with Storage(db_path) as storage:
        item_id = storage.add_inbox_item("stuck", 0.7)
        storage.add_message("summary", "Summary", "body")
    server = ReportServer(tmp_path, port=0, db_path=db_path)
    server.start()
    try:
        opener = request.build_opener(request.HTTPCookieProcessor(CookieJar()))
        with opener.open(server.dashboard_url, timeout=5):
            pass
        origin = f"http://127.0.0.1:{server.port}"
        with opener.open(f"{origin}/api/inbox", timeout=5) as response:
            assert json.loads(response.read())["counts"]["open"] == 1
        with opener.open(f"{origin}/api/messages", timeout=5) as response:
            assert json.loads(response.read())["counts"]["unread"] == 1

        respond = request.Request(
            f"{origin}/api/inbox/respond",
            data=json.dumps({"id": item_id, "action": "accept"}).encode(),
            headers={"Content-Type": "application/json", "Origin": origin},
            method="POST",
        )
        with opener.open(respond, timeout=5) as response:
            assert json.loads(response.read())["status"] == "accepted"
    finally:
        server.stop()


def test_static_report_server_exposes_authenticated_dashboard_v2_api(tmp_path):
    (tmp_path / "index.html").write_text("<h1>private</h1>", encoding="utf-8")

    class FakeDashboardData:
        def get_day(self, day):
            return {"date": day, "stages": [{"id": "stage-1", "version": 0}]}

        def get_trends(self, day, days, project):
            return dict(day=day,days=days,project=project)

        def get_stage(self, stage_id, day):
            return {"stage": {"id": stage_id}, "date": day}

        def get_raw_events(self, day, **_kwargs):
            return {"date": day, "items": [], "next_cursor": None}

        def get_visual_attempt(self, event_id, day):
            return {
                "attempt": {"id": event_id, "error_code": "timeout"},
                "date": day,
            }

        def set_stage_key(self, stage_id, day, is_key, version):
            return {
                "ok": True,
                "stage_id": stage_id,
                "date": day,
                "is_key": is_key,
                "version": version + 1,
            }

        def correct_stage(self, *_args):
            raise DashboardConflictError("Stage version conflict")

        def undo_correction(self, action_id):
            return {"ok": True, "id": action_id, "status": "undone"}

        def generate_summary(self, day):
            return {"ok": True, "date": day, "summary": "done"}

    server = ReportServer(tmp_path, port=0, config=SimpleNamespace())
    server.dashboard_data = FakeDashboardData()
    server.start()
    try:
        opener = request.build_opener(request.HTTPCookieProcessor(CookieJar()))
        with opener.open(server.dashboard_url, timeout=5):
            pass
        origin = f"http://127.0.0.1:{server.port}"
        with opener.open(
            f"{origin}/api/v2/day?date=2026-07-15", timeout=5
        ) as response:
            payload = json.loads(response.read())
        assert payload["stages"][0]["id"] == "stage-1"
        url = f"{origin}/api/v2/trends?date=2026-07-15&days=30&project=demo"
        with opener.open(url, timeout=5) as response:
            assert json.load(response)==dict(day="2026-07-15",days=30,project="demo")
        with opener.open(
            f"{origin}/api/v2/visual-attempts/7?date=2026-07-15", timeout=5
        ) as response:
            attempt = json.loads(response.read())
        assert attempt["attempt"] == {"id": 7, "error_code": "timeout"}

        mark_key = request.Request(
            f"{origin}/api/v2/stages/stage-1/key",
            data=json.dumps(
                {"date": "2026-07-15", "is_key": True, "version": 0}
            ).encode(),
            headers={"Content-Type": "application/json", "Origin": origin},
            method="POST",
        )
        with opener.open(mark_key, timeout=5) as response:
            assert json.loads(response.read())["version"] == 1

        correction = request.Request(
            f"{origin}/api/v2/stages/stage-1/corrections",
            data=json.dumps(
                {
                    "date": "2026-07-15",
                    "corrected_type": "programming",
                    "scope": "event",
                    "version": 0,
                }
            ).encode(),
            headers={"Content-Type": "application/json", "Origin": origin},
            method="POST",
        )
        with pytest.raises(error.HTTPError) as stale:
            opener.open(correction, timeout=5)
        with closing(stale.value) as response:
            assert response.code == 409
    finally:
        server.stop()
