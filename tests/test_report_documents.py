from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from aw_coach.analyzer import AnalysisResult
from aw_coach.config import AIConfig, CostConfig, OpenAIConfig
from aw_coach.reports.documents import (
    ReportFact,
    _validate_polish_response,
    build_daily_facts,
    build_weekly_facts,
    compose_fact_backed_report,
    polish_facts,
)
from aw_coach.reports.presentation import split_report_audit
from aw_coach.reports.service import ReportService
from aw_coach.storage import SCHEMA_VERSION, ReportVersionConflict, Storage


def _analysis() -> AnalysisResult:
    return AnalysisResult(
        total_hours=4.0,
        effective_hours=3.5,
        deep_work_hours=2.0,
        focus_score=78,
        switch_count=12,
        activity_breakdown={"programming": 2.5, "research": 1.0},
        hourly_scores=[],
        task_switch_count=4,
        task_breakdown={"report editor": 2.0},
        task_coverage=0.9,
        focus_confidence="high",
        focus_switch_source="task",
    )


def test_daily_fact_skeleton_is_stable_and_report_links_fact_ids():
    facts = build_daily_facts(
        _analysis(),
        work_content_items=[
            {
                "task_id": "task:report",
                "summary": "Implemented report revision protection",
                "confidence": 0.9,
                "evidence": [{"source": "git"}],
            }
        ],
    )

    assert [fact.fact_id for fact in facts] == [
        f"F{index:03d}" for index in range(1, len(facts) + 1)
    ]
    rendered = compose_fact_backed_report("# Daily", facts)
    assert "Implemented report revision protection [F" in rendered
    assert "## 事实依据" in rendered
    assert "analysis:effective_hours" in rendered


def test_weekly_facts_use_all_days_and_omit_untrusted_focus():
    older = _analysis()
    older.analysis_version = 1
    older.effective_hours = 8
    older.focus_confidence = "high"
    newest = _analysis()
    newest.analysis_version = 2
    newest.effective_hours = 8
    newest.focus_confidence = "low"
    newest.task_coverage = 0.05

    facts = build_weekly_facts([older, newest])

    statements = [fact.statement for fact in facts]
    assert "本周有效工作 16.0 小时" in statements
    assert not any("平均专注得分" in statement for statement in statements)
    assert not any("任务切换" in statement for statement in statements)


def test_weekly_facts_include_project_and_cached_work_outcome():
    analysis = _analysis()
    facts = build_weekly_facts(
        [analysis],
        project_breakdown={"aw-coach": 3.0},
        work_content_items=[
            {
                "date": "2026-07-20",
                "task_id": "repo:aw-coach",
                "project": "aw-coach",
                "title": "修复周报",
                "summary": "完成周报可信聚合",
                "outcome": "progressed",
                "next_step": "运行完整测试",
                "duration_sec": 3600,
                "confidence": 0.9,
            }
        ],
        work_content_days=1,
    )

    assert any(fact.category == "project" and "aw-coach" in fact.statement for fact in facts)
    assert any(
        fact.category == "work_content" and "完成周报可信聚合" in fact.statement
        for fact in facts
    )


def test_compact_daily_report_keeps_facts_inside_audit_section():
    facts = build_daily_facts(_analysis())
    rendered = compose_fact_backed_report(
        "# Daily\n\n## 今日结论\n\n已推进。\n\n## 审计详情\n\n### 原始记录\n\nNone",
        facts,
    )

    main, audit = split_report_audit(rendered)
    assert "事实依据" not in main
    assert "### 事实依据" in audit
    assert "## 工作摘要" not in rendered


def test_ai_polish_rejects_unknown_facts_and_invented_numbers():
    facts = [
        ReportFact("F001", "metric", "有效工作时长 3.5 小时", 0.9, ["analysis"]),
        ReportFact("F002", "metric", "专注得分 78/100", 0.9, ["analysis"]),
    ]
    response = (
        '{"summary":['
        '{"fact_id":"F001","text":"有效工作达到 3.5 小时"},'
        '{"fact_id":"F002","text":"专注得分提升到 99/100"},'
        '{"fact_id":"F999","text":"完成了隐藏任务"}'
        "]}"
    )

    assert _validate_polish_response(response, facts) == [
        "- 有效工作达到 3.5 小时 [F001]"
    ]


def test_ai_polish_rejects_reordered_numbers():
    facts = [ReportFact("F001", "metric", "专注得分 78/100", 0.9, ["analysis"])]
    response = '{"summary":[{"fact_id":"F001","text":"专注得分 100/78"}]}'

    assert _validate_polish_response(response, facts) == []


def test_ai_polish_rejects_numbers_borrowed_across_units():
    facts = [ReportFact("F001", "task", "优化 2 个接口投入 1.5 小时", 0.9, ["task"])]
    response = '{"summary":[{"fact_id":"F001","text":"接口优化投入 2 小时"}]}'

    assert _validate_polish_response(response, facts) == []


def test_ai_polish_accepts_order_preserving_number_subset():
    facts = [
        ReportFact("F001", "metric", "有效工作时长 3.5 小时", 0.9, ["analysis"]),
        ReportFact("F002", "metric", "专注得分 78/100", 0.9, ["analysis"]),
    ]
    response = (
        '{"summary":['
        '{"fact_id":"F001","text":"今天有效工作了 3.5 小时"},'
        '{"fact_id":"F002","text":"专注得分为 78/100"}'
        "]}"
    )

    assert _validate_polish_response(response, facts) == [
        "- 今天有效工作了 3.5 小时 [F001]",
        "- 专注得分为 78/100 [F002]",
    ]


def test_ai_polish_unit_anchor_treats_equivalent_decimals_as_equal():
    facts = [ReportFact("F001", "task", "报告撰写投入 1.5 小时", 0.9, ["task"])]
    response = '{"summary":[{"fact_id":"F001","text":"报告撰写投入 1.50 小时"}]}'

    assert _validate_polish_response(response, facts) == [
        "- 报告撰写投入 1.50 小时 [F001]"
    ]


def test_ai_polish_rejects_same_number_with_different_unit():
    facts = [
        ReportFact("F001", "task", "报告撰写投入 1.5 小时", 0.9, ["task"]),
        ReportFact("F002", "metric", "连续专注 3 天", 0.9, ["analysis"]),
    ]
    response = (
        '{"summary":['
        '{"fact_id":"F001","text":"报告撰写投入 1.5 分钟"},'
        '{"fact_id":"F002","text":"连续专注 3 周"}'
        "]}"
    )

    assert _validate_polish_response(response, facts) == []


def _polish_config(api_key: str = "test-key") -> SimpleNamespace:
    return SimpleNamespace(
        ai=AIConfig(backend="openai", openai=OpenAIConfig(api_key=api_key)),
        cost=CostConfig(),
    )


def _polish_response(content: str) -> SimpleNamespace:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage={"prompt_tokens": 120, "completion_tokens": 30},
    )


def test_polish_facts_skips_without_api_key():
    facts = [ReportFact("F001", "metric", "有效工作时长 3.5 小时", 0.9, ["analysis"])]

    with patch("aw_coach.ai.openai_backend.OpenAIBackend") as backend_cls:
        assert polish_facts(facts, config=_polish_config(api_key="")) == ""

    backend_cls.assert_not_called()


def test_polish_facts_falls_back_when_llm_call_fails():
    facts = [ReportFact("F001", "metric", "有效工作时长 3.5 小时", 0.9, ["analysis"])]

    with patch("aw_coach.ai.openai_backend.OpenAIBackend") as backend_cls:
        backend_cls.return_value.chat_completion.side_effect = RuntimeError("boom")
        assert polish_facts(facts, config=_polish_config()) == ""


def test_polish_facts_skips_when_cost_controller_rejects():
    facts = [ReportFact("F001", "metric", "有效工作时长 3.5 小时", 0.9, ["analysis"])]
    controller = Mock()
    controller.can_use_llm.return_value = False

    with patch("aw_coach.ai.cost.CostController", return_value=controller), patch(
        "aw_coach.ai.openai_backend.OpenAIBackend"
    ) as backend_cls:
        assert polish_facts(facts, config=_polish_config(), storage=Mock()) == ""

    backend_cls.return_value.chat_completion.assert_not_called()


def test_polish_facts_accepts_number_consistent_output(tmp_path):
    facts = [
        ReportFact("F001", "metric", "有效工作时长 3.5 小时", 0.9, ["analysis"]),
        ReportFact("F002", "metric", "专注得分 78/100", 0.9, ["analysis"]),
    ]
    response = _polish_response(
        '{"summary":['
        '{"fact_id":"F001","text":"今天有效工作了 3.5 小时"},'
        '{"fact_id":"F002","text":"专注得分为 78/100"}'
        "]}"
    )

    with Storage(tmp_path / "coach.db") as storage, patch(
        "aw_coach.ai.openai_backend.OpenAIBackend"
    ) as backend_cls:
        backend = backend_cls.return_value
        backend.model = "gpt-4o-mini"
        backend.estimate_cost.return_value = 0.001
        backend.chat_completion.return_value = response
        polished = polish_facts(facts, config=_polish_config(), storage=storage)

        assert polished.startswith("## 工作摘要（AI 润色）")
        assert "- 今天有效工作了 3.5 小时 [F001]" in polished
        assert "- 专注得分为 78/100 [F002]" in polished
        assert storage.get_monthly_cost() > 0


def test_polish_facts_tracks_cost_when_output_fails_validation(tmp_path):
    facts = [ReportFact("F001", "metric", "专注得分 78/100", 0.9, ["analysis"])]
    response = _polish_response(
        '{"summary":[{"fact_id":"F001","text":"专注得分 100/78"}]}'
    )

    with Storage(tmp_path / "coach.db") as storage, patch(
        "aw_coach.ai.openai_backend.OpenAIBackend"
    ) as backend_cls:
        backend = backend_cls.return_value
        backend.model = "gpt-4o-mini"
        backend.estimate_cost.return_value = 0.001
        backend.chat_completion.return_value = response
        assert polish_facts(facts, config=_polish_config(), storage=storage) == ""

        assert storage.get_monthly_cost() > 0


def test_report_revisions_protect_user_edits_and_accept_candidates(tmp_path):
    config = SimpleNamespace(
        db_path=tmp_path / "coach.db", reports_dir=tmp_path / "reports"
    )
    with Storage(config.db_path) as storage:
        assert storage._conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        service = ReportService(config, storage)
        generated = service.save_generated(
            kind="daily",
            period_start=date(2026, 7, 20),
            content_md="generated one",
            facts=[{"fact_id": "F001"}],
            source_fingerprint="source-one",
        )
        edited = service.save_edit(
            generated["id"], "my notes", expected_version=generated["version"]
        )
        candidate = service.save_generated(
            kind="daily",
            period_start=date(2026, 7, 20),
            content_md="generated two",
            facts=[{"fact_id": "F001"}],
            source_fingerprint="source-two",
        )

        assert candidate["content_md"] == "my notes"
        assert candidate["current_origin"] == "user"
        assert candidate["update_available"] is True
        assert (tmp_path / "reports/daily/2026-07-20.md").read_text() == "my notes"
        restored = service.restore(
            generated["id"],
            candidate["candidate_revision"],
            expected_version=candidate["version"],
        )
        assert restored["content_md"] == "generated two"
        assert restored["current_origin"] == "generated"
        assert restored["update_available"] is False
        assert len(service.revisions(generated["id"])) == 4

        with pytest.raises(ReportVersionConflict):
            service.save_edit(
                generated["id"], "stale edit", expected_version=edited["version"]
            )


def test_legacy_markdown_is_lazily_imported_and_preserved(tmp_path):
    config = SimpleNamespace(
        db_path=tmp_path / "coach.db", reports_dir=tmp_path / "reports"
    )
    legacy = tmp_path / "reports/daily/2026-07-19.md"
    legacy.parent.mkdir(parents=True)
    legacy.write_text("legacy notes", encoding="utf-8")

    with Storage(config.db_path) as storage:
        document = ReportService(config, storage).get("daily", date(2026, 7, 19))

    assert document is not None
    assert document["content_md"] == "legacy notes"
    assert document["current_origin"] == "imported"
