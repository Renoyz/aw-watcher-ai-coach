"""Background LLM summaries for daemon (Hermes-style, cost-gated)."""

from __future__ import annotations

import logging
from typing import List, Optional

from aw_coach.ai.cost import budgeted
from aw_coach.analyzer import AnalysisResult
from aw_coach.config import Config
from aw_coach.task_models import TaskSession

logger = logging.getLogger(__name__)


def should_silent_summary(
    analysis: AnalysisResult,
    config: Config,
    active_signals: Optional[List[str]] = None,
) -> bool:
    """Return True when summary should be suppressed."""
    active_signals = active_signals or []
    threshold = config.report.silent_if_effective_hours_below
    if analysis.effective_hours >= threshold:
        return False
    for sig in config.report.always_notify_signals:
        if sig in active_signals:
            return False
    if analysis.death_loops:
        return False
    return True


def build_period_diagnostic(
    analysis: AnalysisResult,
    task_sessions: Optional[List[TaskSession]] = None,
) -> str:
    """Return one high-signal diagnosis for the current summary window."""
    if analysis.death_loops:
        return (
            f"本时段检测到 {len(analysis.death_loops)} 个切换循环，"
            "优先确认是不是被同一个问题反复拉回。"
        )

    breakdown = analysis.activity_breakdown or {}
    research_ai = float(breakdown.get("research", 0.0) + breakdown.get("ai_assisted", 0.0))
    build = float(breakdown.get("programming", 0.0) + breakdown.get("terminal", 0.0))
    if research_ai >= 0.4 and research_ai > build * 1.5:
        return (
            "本时段主要在积累上下文或求助 AI。"
            "如果还没有验证命令或最小改动，下一步先固定问题边界。"
        )

    task_switches = int(getattr(analysis, "task_switch_count", 0) or 0)
    switch_count = int(getattr(analysis, "switch_count", 0) or 0)
    primary_switches = (
        task_switches
        if getattr(analysis, "focus_switch_source", "activity") == "task"
        else switch_count
    )
    effective_hours = float(getattr(analysis, "effective_hours", 0.0) or 0.0)
    if effective_hours > 0:
        switch_rate = primary_switches / effective_hours
        if switch_rate >= 5:
            return (
                "本时段有效工作不低，但上下文切换偏密。"
                "下一步只保留一个主问题，先做可验证的小闭环。"
            )

    if task_sessions:
        top = max(task_sessions, key=lambda session: session.accumulated_sec)
        if top.accumulated_sec >= 30 * 60:
            return (
                f"本时段主线是 `{top.label}`，已经有连续推进。"
                "下一步记录当前结论，避免之后恢复成本变高。"
            )

    if breakdown:
        top_activity = max(breakdown, key=lambda activity: breakdown[activity])
        return f"本时段主要是 {top_activity}，没有明显异常；继续按当前主线推进。"
    return "本时段数据不足，先不做效率判断。"


def build_background_summary_prompt(
    analysis: AnalysisResult,
    semantic_state: Optional[dict] = None,
    corrections: Optional[List[dict]] = None,
    task_sessions: Optional[List[TaskSession]] = None,
) -> str:
    breakdown_text = ", ".join(
        f"{activity}={hours:.1f}h"
        for activity, hours in sorted(
            analysis.activity_breakdown.items(), key=lambda item: -item[1]
        )
    )
    hourly_text = ", ".join(
        f"{hour:02d}:00={score}" for hour, score in analysis.hourly_scores
    )

    mode_line = ""
    insight_line = ""
    if semantic_state and not (
        semantic_state.get("activity_status")
        and not semantic_state["activity_status"].get("active", False)
    ):
        state = semantic_state.get("state", {})
        chain = semantic_state.get("chain", {})
        if state.get("likely_mode"):
            mode_line = f"- 当前工作模式: {state.get('likely_mode')}"
        if state.get("semantic_project"):
            mode_line += f" | 项目: {state.get('semantic_project')}"
        if chain.get("insight"):
            insight_line = f"- 行为链洞察: {chain.get('insight')}"

    task_lines = ""
    if task_sessions:
        parts = []
        for session in sorted(task_sessions, key=lambda s: -s.accumulated_sec)[:6]:
            hours = session.accumulated_sec / 3600
            blockers = ",".join(session.blockers) if session.blockers else "无"
            parts.append(
                f"  - {session.label}: {hours:.1f}h ({session.intent})"
                f"{'; 卡点: ' + blockers if blockers != '无' else ''}"
            )
        if parts:
            task_lines = "今日任务会话:\n" + "\n".join(parts)

    period_diagnostic = build_period_diagnostic(analysis, task_sessions)

    corrections_text = "无"
    if corrections:
        corrections_text = "\n".join(
            f"- {item['app']}: {item['original_type']} -> {item['corrected_type']}"
            for item in corrections[:8]
        )

    return f"""你是一个本地工作效率仪表盘的 AI 教练。
请根据数据生成一段中文工作总结，要求客观、具体、可执行。

今日数据：
- 总工作时长: {analysis.total_hours:.1f}h
- 有效工作时长: {analysis.effective_hours:.1f}h
- 专注得分: {analysis.focus_score}/100
- 专注分析: Focus v{analysis.analysis_version}
- 专注置信度: {analysis.focus_confidence}，任务覆盖率 {analysis.task_coverage * 100:.0f}%
- 生产力得分: {analysis.productivity_score}/100
- 任务切换次数: {analysis.switch_count}
- 活动分布: {breakdown_text or '无数据'}
- 小时级专注度: {hourly_text or '无数据'}
- 时段判断特征: {period_diagnostic}
{mode_line}
{insight_line}
{task_lines}

近期用户纠错：
{corrections_text}

注意：
1. 12:30-14:00 与 18:00-19:00 是固定休息时间，不要视为低效问题。
2. 只给一个主判断：本时段主模式、是否需要调整、下一步动作。
3. 不要因为切换多就默认建议番茄钟；必须结合证据说明。
4. 专注置信度为 low 时，不得推断疲劳、能力或心理状态。
5. 控制在 80-140 字，不要输出 JSON，不要使用 Markdown 标题。"""


def generate_background_summary(
    analysis: AnalysisResult,
    config: Config,
    cost_controller=None,
    semantic_state: Optional[dict] = None,
    corrections: Optional[List[dict]] = None,
    task_sessions: Optional[List[TaskSession]] = None,
    active_signals: Optional[List[str]] = None,
) -> Optional[str]:
    """Generate narrative summary or None (silent / failure / budget)."""
    if not config.report.background_ai_summary:
        return None
    if config.ai.backend == "rule_only":
        return None
    if not config.ai.openai.api_key:
        return None
    if should_silent_summary(analysis, config, active_signals):
        return None

    try:
        from aw_coach.ai.openai_backend import OpenAIBackend

        backend = OpenAIBackend(
            api_key=config.ai.openai.api_key,
            model=config.ai.openai.model,
            base_url=config.ai.openai.base_url,
            model_pricing=config.cost.model_pricing,
        )
        prompt = build_background_summary_prompt(
            analysis, semantic_state, corrections, task_sessions
        )

        if cost_controller is not None:
            estimated = backend.estimate_cost("summary", 1)
            if not cost_controller.can_use_llm(estimated):
                logger.warning("Background summary skipped: monthly budget exhausted")
                return None

        with budgeted(
            cost_controller, backend, "summary", estimated if cost_controller is not None else 0.0
        ):
            response = backend.chat_completion(
                messages=[{"role": "user", "content": prompt}],
                temperature=0.3,
                max_tokens=500,
            )
            raw = response.choices[0].message.content or ""
            summary = raw.strip()
            if cost_controller is not None:
                _track_cost(cost_controller, backend.model, response, prompt, summary)
            return summary or None
    except Exception as e:
        logger.warning(f"Background summary generation failed: {e}")
        return None


def _track_cost(cost_controller, model: str, response, prompt: str, raw: str) -> None:
    usage = getattr(response, "usage", None)
    if isinstance(usage, dict):
        input_tokens = int(usage.get("prompt_tokens") or 0)
        output_tokens = int(usage.get("completion_tokens") or 0)
    elif usage is not None:
        input_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
        output_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
    else:
        input_tokens = max(1, len(prompt) // 4)
        output_tokens = max(1, len(raw) // 4)
    cost_controller.track_call(model, input_tokens, output_tokens, "summary")
