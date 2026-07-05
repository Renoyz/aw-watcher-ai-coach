"""Tests for templated dashboard and interactive correction server."""

import json
import sqlite3
from datetime import date, datetime, timedelta
from importlib import resources
from types import SimpleNamespace
from unittest.mock import patch
from urllib import request

from aw_coach.analyzer import AnalysisResult
from aw_coach.collector import ActivitySlice, DataCollector
from aw_coach.config import AIConfig, AnalysisConfig, CostConfig, OpenAIConfig
from aw_coach.rules.engine import RuleResult
from aw_coach.storage import Storage
from aw_coach.web.helpers import (
    build_activity_heatmap,
    build_daily_overview,
    render_activity_heatmap,
    render_evidence_panel,
)
from aw_coach.web.dashboard import dashboard_html, generate_html_dashboard
from aw_coach.web.server import InteractiveReportServer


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


def test_dashboard_templates_are_package_data():
    template_dir = resources.files("aw_coach").joinpath("web", "templates")

    assert template_dir.joinpath("dashboard.html").is_file()
    assert template_dir.joinpath("report.html").is_file()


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
    assert "AI Coach Dashboard" in html
    assert "main.py" in html
    assert "{{ target_date }}" not in html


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
    assert "本地存储" in html
    assert "不上传截图原图" in html
    assert "OCR" in html
    assert 'id="activity-heatmap"' in html
    assert 'id="evidence-panel"' in html
    assert 'id="visual-timeline"' in html
    assert "/api/screenshot-events" in html
    assert "/api/daily-insights" in html
    assert "/api/visual-timeline" in html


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

    assert "本地存储" in html
    assert "不上传截图原图" in html
    assert "no raw screenshot data" in html or "未上传原始截图" in html
    assert "/api/summary" not in html
    assert "/api/screenshot-events" not in html
    assert "/api/daily-insights" not in html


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
    analysis_slices = [_slice(start_hour=9, duration_min=60), _slice(start_hour=10, duration_min=30)]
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
    assert "截图证据" in static_html
    assert "未开启交互服务" in static_html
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
    )
    slices = [_slice()]

    with patch.object(DataCollector, "__init__", lambda self, **kw: None), \
         patch.object(DataCollector, "fetch_range", return_value=slices):
        server = InteractiveReportServer(cfg, date(2026, 5, 30), port=0)
        server.start()
        try:
            payload = json.dumps({
                "slice_id": "0",
                "corrected_type": "programming",
            }).encode("utf-8")
            req = request.Request(
                f"{server.url}api/corrections",
                data=payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with request.urlopen(req, timeout=5) as response:
                body = json.loads(response.read().decode("utf-8"))
        finally:
            server.stop()

    assert body["ok"] is True
    conn = sqlite3.connect(cfg.db_path)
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
            with request.urlopen(f"{server.url}api/screenshot-events", timeout=5) as response:
                screenshot_body = json.loads(response.read().decode("utf-8"))
            with request.urlopen(f"{server.url}api/daily-insights", timeout=5) as response:
                insights_body = json.loads(response.read().decode("utf-8"))
            with request.urlopen(f"{server.url}api/visual-timeline", timeout=5) as response:
                visual_body = json.loads(response.read().decode("utf-8"))
        finally:
            server.stop()

    assert screenshot_body["events"][0]["app"] == "Code"
    assert screenshot_body["events"][0]["content_type"] == "scrolling"
    assert "Code / main.py" in screenshot_body["events"][0]["note"]
    assert visual_body["items"][0]["summary"] == "用户正在查看测试失败信息"
    assert visual_body["items"][0]["category"] == "开发"
    assert insights_body["items"][0]["kind"] == "screenshot_context"
    assert "Visual context" in insights_body["items"][0]["title"]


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
            req = request.Request(
                f"{server.url}api/summary",
                data=b"{}",
                method="POST",
            )
            with request.urlopen(req, timeout=5) as response:
                body = json.loads(response.read().decode("utf-8"))
        finally:
            server.stop()

    assert body["ok"] is True
    assert "今日主要集中" in body["summary"]
    generate_summary.assert_called_once()
