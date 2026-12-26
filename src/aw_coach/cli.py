"""aw-coach CLI entry point."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from datetime import date as date_type
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, cast

if sys.version_info >= (3, 11):
    import tomllib
else:
    try:
        import tomllib
    except ModuleNotFoundError:
        import tomli as tomllib  # type: ignore[no-redef]

import click

from aw_coach import __version__
from aw_coach.config import (
    CURRENT_SCREENSHOT_CONSENT_VERSION,
    DEFAULT_CONFIG_PATH,
    Config,
    load_config,
)
from aw_coach.memory.cli import memory
from aw_coach.time_utils import format_local_timestamp, parse_stored_timestamp

logger = logging.getLogger(__name__)

_SECRET_KEY_PARTS = ("api_key", "password", "secret", "token")
_TOML_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _permission_health(config: Config) -> str:
    from aw_coach.private_permissions import ensure_private_path, format_permission_health

    statuses = []
    if DEFAULT_CONFIG_PATH.exists():
        statuses.append((DEFAULT_CONFIG_PATH, ensure_private_path(DEFAULT_CONFIG_PATH)))
    data_dir = Path(config.data_dir)
    if data_dir.exists():
        statuses.append((data_dir, ensure_private_path(data_dir)))
    return format_permission_health(statuses)


def _parse_date(date_str: str) -> date_type:
    if date_str == "today":
        return date_type.today()
    elif date_str == "yesterday":
        return date_type.today() - timedelta(days=1)
    else:
        try:
            return date_type.fromisoformat(date_str)
        except ValueError as e:
            raise click.BadParameter(
                "must be 'today', 'yesterday', or an ISO date (YYYY-MM-DD)",
                param_hint="date",
            ) from e


def _read_raw_config(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}

    with open(path, "rb") as f:
        return dict(tomllib.load(f))


def _event_duration_seconds(event: Any) -> float:
    duration = getattr(event, "duration", 0) or 0
    if hasattr(duration, "total_seconds"):
        return float(duration.total_seconds())
    try:
        return float(duration)
    except (TypeError, ValueError):
        return 0.0


def _event_schema_version(event: Any) -> int:
    data = getattr(event, "data", {}) or {}
    try:
        return int(data.get("schema_version", 0))
    except (TypeError, ValueError):
        return 0


def _dedupe_hourly_analysis_events(events: List[Any]) -> List[Any]:
    """Return one hourly_analysis event per period_start, preferring fresh schema."""
    deduped: Dict[str, Any] = {}
    for event in events:
        data = getattr(event, "data", {}) or {}
        if data.get("type") != "hourly_analysis":
            continue
        timestamp = getattr(event, "timestamp", None)
        key = data.get("period_start") or (timestamp.isoformat() if timestamp else "")
        if not key:
            continue
        current = deduped.get(key)
        if current is None or (
            (_event_schema_version(event), _event_duration_seconds(event))
            > (_event_schema_version(current), _event_duration_seconds(current))
        ):
            deduped[key] = event
    return list(deduped.values())


def _known_config_key(parts: list[str]) -> bool:
    if not parts or any(not part for part in parts):
        return False

    node: Any = Config().model_dump(mode="json")
    for index, part in enumerate(parts):
        if not isinstance(node, dict) or part not in node:
            return False
        if index == len(parts) - 1:
            return True
        node = node[part]
    return False


def _parse_config_value(value: str) -> Any:
    lower = value.lower()
    if lower == "true":
        return True
    if lower == "false":
        return False

    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _set_nested_value(data: dict[str, Any], dotted_key: str, value: Any) -> None:
    parts = dotted_key.split(".")
    if not _known_config_key(parts):
        raise click.ClickException(f"Unknown config key: {dotted_key}")

    cursor = data
    for part in parts[:-1]:
        child = cursor.setdefault(part, {})
        if not isinstance(child, dict):
            raise click.ClickException(f"Config key is not a table: {part}")
        cursor = child
    cursor[parts[-1]] = value


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        if any(isinstance(item, dict) for item in value):
            raise click.ClickException("TOML table arrays must be emitted as [[table]]")
        return "[" + ", ".join(_toml_value(item) for item in value) + "]"
    if value is None:
        raise click.ClickException("TOML does not support null values")
    return json.dumps(str(value), ensure_ascii=False)


def _toml_key(value: str) -> str:
    return value if _TOML_BARE_KEY_RE.fullmatch(value) else json.dumps(value)


def _atomic_write_text(path: Path, content: str, *, mode: Optional[int] = None) -> None:
    """Atomically replace a UTF-8 text file and optionally enforce its mode."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(temp_path, mode)
        os.replace(temp_path, path)
        if mode is not None:
            os.chmod(path, mode)
    except Exception:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass
        raise


def _write_raw_config(path: Path, data: dict[str, Any]) -> None:
    lines: list[str] = []

    def qualified(prefix: str, key: str) -> str:
        escaped = _toml_key(key)
        return f"{prefix}.{escaped}" if prefix else escaped

    def emit(prefix: str, table: dict[str, Any], *, include_header: bool = True) -> None:
        scalar_items = [
            (key, value)
            for key, value in table.items()
            if not isinstance(value, dict)
            and not (isinstance(value, list) and any(isinstance(item, dict) for item in value))
        ]
        nested_items = [
            (key, value) for key, value in table.items() if isinstance(value, dict)
        ]
        array_tables = [
            (key, value)
            for key, value in table.items()
            if isinstance(value, list) and any(isinstance(item, dict) for item in value)
        ]

        if prefix and include_header:
            lines.append(f"[{prefix}]")
        for key, value in scalar_items:
            lines.append(f"{_toml_key(key)} = {_toml_value(value)}")
        if prefix or scalar_items:
            lines.append("")

        for key, value in nested_items:
            next_prefix = qualified(prefix, key)
            emit(next_prefix, value)

        for key, values in array_tables:
            next_prefix = qualified(prefix, key)
            for item in values:
                if not isinstance(item, dict):
                    raise click.ClickException(
                        f"TOML array '{next_prefix}' mixes tables and scalar values"
                    )
                lines.append(f"[[{next_prefix}]]")
                emit(next_prefix, item, include_header=False)

    emit("", data)
    _atomic_write_text(path, "\n".join(lines).rstrip() + "\n", mode=0o600)


def _is_secret_key(key: str) -> bool:
    normalized = key.lower().replace("-", "_")
    return any(part in normalized for part in _SECRET_KEY_PARTS)


def _redact_secrets(value: Any, key: str = "") -> Any:
    if key and _is_secret_key(key):
        return "***REDACTED***" if value not in (None, "") else ""
    if isinstance(value, dict):
        return {child_key: _redact_secrets(child, child_key) for child_key, child in value.items()}
    if isinstance(value, list):
        return [_redact_secrets(item) for item in value]
    return value


def _update_config_values(
    updates: Dict[str, Any], *, config_path: Optional[Path] = None
) -> Path:
    path = Path(config_path or DEFAULT_CONFIG_PATH)
    raw = _read_raw_config(path)
    for key, value in updates.items():
        _set_nested_value(raw, key, value)
    try:
        Config(**raw)
    except Exception as e:
        raise click.ClickException(f"Invalid config value: {e}") from e
    _write_raw_config(path, raw)
    return path


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _service_manager(config: Optional[Config] = None):
    from aw_coach.service_installer import ServiceManager

    config = config or load_config()
    return ServiceManager(project_root=_project_root(), data_dir=Path(config.data_dir))


def _format_service_state(status) -> str:
    if not status.installed:
        return "not-installed"
    pids = ",".join(str(pid) for pid in status.daemon_pids)
    return f"{status.state} pids={pids}" if pids else status.state


def _service_state_for_health(config: Config) -> str:
    import platform as plat

    if plat.system() in {"Windows", "Linux"}:
        from aw_coach.service_installer import ServiceError

        try:
            return _format_service_state(_service_manager(config).status())
        except ServiceError as e:
            return f"error: {e}"

    if shutil.which("systemctl"):
        try:
            proc = subprocess.run(
                ["systemctl", "--user", "is-active", "aw-coach.service"],
                check=False,
                capture_output=True,
                text=True,
                timeout=2,
            )
            return proc.stdout.strip() or proc.stderr.strip() or "unknown"
        except Exception:
            return "unknown"
    return "unknown"


def _service_autostart_health_line(config: Config) -> str:
    import platform as plat

    if plat.system() not in {"Windows", "Linux"}:
        return (
            click.style("ℹ️  autostart", fg="blue")
            + " supported on Windows and Linux"
        )

    from aw_coach.service_installer import ServiceError

    try:
        status = _service_manager(config).status()
    except ServiceError as e:
        return click.style("⚠️  autostart", fg="yellow") + f" {e}"

    if status.installed:
        return (
            click.style("✅ autostart", fg="green")
            + f" {_format_service_state(status)}"
        )
    return click.style("ℹ️  autostart", fg="blue") + " not installed"


def _daemon_log_paths(data_dir: Path) -> list[tuple[str, Path]]:
    return [
        ("stdout", data_dir / "aw-coach-daemon.log"),
        ("stderr", data_dir / "aw-coach-daemon.err.log"),
    ]


def _tail_file(path: Path, line_count: int) -> str:
    if not path.exists():
        return f"(missing: {path})"
    if line_count <= 0:
        return ""
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(lines[-line_count:]) if lines else "(empty)"


def _try_read_from_bucket(target_date: date_type, config: Config):
    """P0-2: Try to read pre-analyzed results from ai-coach bucket."""
    from aw_coach.analyzer import AnalysisResult, HourlyFocusMetric
    from aw_coach.collector import DataCollector, _utc_to_local

    try:
        collector = DataCollector()
        bucket_id = f"ai-coach_{collector.hostname}"
        start = datetime.combine(target_date, datetime.min.time())
        end = datetime.combine(target_date, datetime.max.time())
        events = collector.client.get_events(bucket_id, start=start, end=end)

        if not events:
            return None

        # Aggregate hourly events into a daily summary.  Older daemon versions
        # could write multiple partial hourly_analysis rows for the same hour
        # during shutdown; keep the longest event per period_start.
        hourly_events = _dedupe_hourly_analysis_events(events)
        if not hourly_events:
            return None
        newest_analysis_version = max(
            int(e.data.get("analysis_version", 1) or 1) for e in hourly_events
        )
        hourly_events = [
            e
            for e in hourly_events
            if int(e.data.get("analysis_version", 1) or 1)
            == newest_analysis_version
        ]

        total_effective = sum(e.data.get("effective_hours", 0) for e in hourly_events)
        total_deep = sum(e.data.get("deep_work_hours", 0) for e in hourly_events)
        total_switches = sum(e.data.get("switch_count", 0) for e in hourly_events)
        total_task_switches = sum(
            e.data.get("task_switch_count", 0) for e in hourly_events
        )
        scored = [
            e for e in hourly_events
            if e.data.get("focus_confidence", "low") != "low"
        ] or hourly_events
        scored_hours = sum(
            float(e.data.get("effective_hours", 0) or 0) for e in scored
        )
        avg_focus = int(round(sum(
            float(e.data.get("focus_score", 0) or 0)
            * float(e.data.get("effective_hours", 0) or 0)
            for e in scored
        ) / scored_hours)) if scored_hours else 0
        avg_productivity = int(round(sum(
            float(e.data.get("productivity_score", 0) or 0)
            * float(e.data.get("effective_hours", 0) or 0)
            for e in scored
        ) / scored_hours)) if scored_hours else 0

        # Merge activity breakdowns
        from collections import defaultdict
        breakdown: dict = defaultdict(float)
        task_breakdown: dict = defaultdict(float)
        task_deep_breakdown: dict = defaultdict(float)
        for e in hourly_events:
            for k, v in e.data.get("activity_breakdown", {}).items():
                breakdown[k] += v
            for k, v in e.data.get("task_breakdown", {}).items():
                task_breakdown[k] += v
            for k, v in e.data.get("task_deep_work_breakdown", {}).items():
                task_deep_breakdown[k] += v

        total_hours = sum(breakdown.values())

        # Merge death loops
        death_loops: List[Dict] = []
        for e in hourly_events:
            loops = e.data.get("death_loops", [])
            if loops:
                death_loops.extend(loops)

        hourly_scores = [
            (_utc_to_local(e.timestamp).hour, e.data.get("focus_score", 0))
            for e in hourly_events
        ]
        hourly_metrics = [
            HourlyFocusMetric(
                hour=_utc_to_local(event.timestamp).hour,
                score=int(event.data.get("focus_score", 0) or 0),
                total_hours=sum(
                    float(value or 0.0)
                    for value in (event.data.get("activity_breakdown", {}) or {}).values()
                ),
                effective_hours=float(event.data.get("effective_hours", 0.0) or 0.0),
                task_coverage=float(event.data.get("task_coverage", 0.0) or 0.0),
                confidence=str(event.data.get("focus_confidence", "low") or "low"),
                switch_source=str(
                    event.data.get("focus_switch_source", "activity") or "activity"
                ),
            )
            for event in hourly_events
        ]
        task_coverage = (
            sum(
                float(e.data.get("task_coverage", 0.0) or 0.0)
                * float(e.data.get("effective_hours", 0.0) or 0.0)
                for e in hourly_events
            )
            / total_effective
            if total_effective > 0
            else 0.0
        )

        return AnalysisResult(
            total_hours=total_hours,
            effective_hours=total_effective,
            deep_work_hours=total_deep,
            focus_score=avg_focus,
            switch_count=total_switches,
            activity_breakdown=dict(breakdown),
            hourly_scores=sorted(hourly_scores),
            productivity_score=avg_productivity,
            death_loops=death_loops,
            task_switch_count=total_task_switches,
            task_breakdown=dict(task_breakdown),
            task_deep_work_breakdown=dict(task_deep_breakdown),
            analysis_version=newest_analysis_version,
            task_coverage=task_coverage,
            focus_confidence=(
                "low"
                if any(e.data.get("focus_confidence", "low") == "low" for e in hourly_events)
                else "medium"
                if any(e.data.get("focus_confidence") == "medium" for e in hourly_events)
                else "high"
            ),
            focus_switch_source=(
                "task"
                if all(e.data.get("focus_switch_source") == "task" for e in hourly_events)
                else "activity"
            ),
            hourly_metrics=sorted(hourly_metrics, key=lambda item: item.hour),
        )
    except Exception:
        logger.debug(
            "Could not read pre-analyzed bucket; falling back to live data.",
            exc_info=True,
        )
        return None


def _classify_slices(config: Config, slices):
    """Classify slices using the configured classifier service."""
    from aw_coach.classifier import create_classifier

    def warn_fallback(e: Exception) -> None:
        click.echo(
            f"Warning: hybrid backend failed ({e}), falling back to rules.",
            err=True,
        )

    return create_classifier(config, on_hybrid_fallback=warn_fallback).batch_classify(slices)


def _compute_live_analysis(target_date: date_type, config: Config, *, rule_only: bool):
    """Compute exact day-level analysis from raw ActivityWatch slices."""
    from aw_coach.analyzer import PatternAnalyzer
    from aw_coach.collector import DataCollector

    try:
        collector = DataCollector()
    except Exception as e:
        if not rule_only:
            raise click.ClickException(
                f"{e}. Is ActivityWatch running? Try `aw-coach doctor`."
            ) from e
        return None

    start = datetime.combine(target_date, datetime.min.time())
    end = datetime.combine(target_date, datetime.max.time())
    if target_date == date_type.today():
        end = datetime.now()

    slices = collector.fetch_range(start, end)
    if not slices:
        return None

    if rule_only:
        from aw_coach.rules.engine import RuleEngine

        engine = RuleEngine.with_all_rules()
        rules = [
            engine.classify(s.primary_app, s.primary_title, s.web_url)
            for s in slices
        ]
    else:
        rules = _classify_slices(config, slices)

    if config.tasks.enabled:
        from aw_coach.task_signals import annotate_task_slices

        annotate_task_slices(slices, rules, config.tasks)

    analyzer = PatternAnalyzer(config.analysis)
    return analyzer.analyze(slices, rules)


def _get_analysis(target_date: date_type, config: Config):
    """Get analysis result, preferring exact day-level raw computation."""

    # 1. Try pre-computed results from ai-coach bucket
    result = _try_read_from_bucket(target_date, config)
    if result is not None:
        # Hourly bucket aggregation is fast but can undercount deep blocks that
        # cross an hour boundary.  Recompute from raw slices with rule-only
        # classification, and keep the bucket as an offline fallback.
        live_result = _compute_live_analysis(target_date, config, rule_only=True)
        return live_result or result

    # 2. Fallback: compute from raw data using the configured classifier.
    return _compute_live_analysis(target_date, config, rule_only=False)


def _get_weekly_analyses(
    week_start: date_type,
    config: Config,
) -> List[Any]:
    """Compute a seven-day report from one raw ActivityWatch range request."""
    from dataclasses import replace

    from aw_coach.analyzer import PatternAnalyzer
    from aw_coach.collector import DataCollector
    from aw_coach.rules.engine import RuleEngine

    range_end = week_start + timedelta(days=7)
    start_dt = datetime.combine(week_start, datetime.min.time())
    end_dt = datetime.combine(range_end, datetime.min.time())
    try:
        with DataCollector() as collector:
            slices = collector.fetch_range(start_dt, end_dt)
    except Exception:
        logger.debug(
            "Weekly raw range fetch failed; using pre-analyzed bucket fallback",
            exc_info=True,
        )
        fallback = []
        for offset in range(7):
            day = week_start + timedelta(days=offset)
            result = _try_read_from_bucket(day, config)
            if result is not None and result.total_hours > 0:
                result.report_date = day
                fallback.append(result)
        return fallback

    by_day: Dict[date_type, List[Any]] = {}
    for item in slices:
        cursor = item.start
        while cursor < item.end:
            next_midnight = datetime.combine(
                cursor.date() + timedelta(days=1),
                datetime.min.time(),
                tzinfo=cursor.tzinfo,
            )
            segment_end = min(item.end, next_midnight)
            day = cursor.date()
            if week_start <= day < range_end and segment_end > cursor:
                by_day.setdefault(day, []).append(
                    replace(
                        item,
                        start=cursor,
                        end=segment_end,
                        duration=(segment_end - cursor).total_seconds(),
                    )
                )
            cursor = segment_end

    engine = RuleEngine.with_all_rules()
    analyzer = PatternAnalyzer(config.analysis)
    results = []
    for offset in range(7):
        day = week_start + timedelta(days=offset)
        day_slices = by_day.get(day, [])
        if not day_slices:
            continue
        rules = [
            engine.classify(item.primary_app, item.primary_title, item.web_url)
            for item in day_slices
        ]
        if config.tasks.enabled:
            from aw_coach.task_signals import annotate_task_slices

            annotate_task_slices(day_slices, rules, config.tasks)
        result = analyzer.analyze(day_slices, rules)
        if result.total_hours <= 0:
            continue
        result.report_date = day
        results.append(result)
    return results


def _project_breakdown_from_sessions(
    storage, target: date_type, effective_hours: float
) -> Optional[Dict[str, float]]:
    from aw_coach.day_snapshot import _project_breakdown
    from aw_coach.task_models import TaskSession

    rows = storage.get_task_sessions_for_day(target.isoformat())
    if not rows:
        return None
    sessions = []
    for row in rows:
        try:
            sessions.append(TaskSession.from_dict(row))
        except (TypeError, ValueError):
            continue
    return _project_breakdown(sessions, effective_hours) if sessions else None


def _get_or_generate_daily_insights(
    storage,
    target: date_type,
    analysis=None,
    *,
    rebuild: bool = False,
):
    from aw_coach.daily_insights import SOURCE_VERSION, generate_daily_insights

    day = target.isoformat()
    if rebuild:
        storage.delete_daily_insights(day)
    rows = [] if rebuild else storage.get_daily_insights(day)
    if rows and any(int(row.get("source_version") or 0) != SOURCE_VERSION for row in rows):
        storage.delete_daily_insights(day)
        rows = []
    if rows:
        return rows
    insights = generate_daily_insights(target, storage, analysis)
    if insights:
        storage.save_daily_insights(day, insights)
    return storage.get_daily_insights(day)


def _task_time(value: Optional[str]) -> str:
    if not value:
        return "--:--"
    try:
        return parse_stored_timestamp(value).astimezone().strftime("%H:%M")
    except (TypeError, ValueError):
        return str(value)[:5]


def _format_task_hours(seconds: float) -> str:
    return f"{seconds / 3600:.1f}h"


def _collect_task_replay(target: date_type, config: Config):
    from aw_coach.collector import DataCollector
    from aw_coach.day_snapshot import build_task_sessions_from_slices
    from aw_coach.rules.engine import RuleEngine
    from aw_coach.task_signals import annotate_task_slices

    start = datetime.combine(target, datetime.min.time())
    end = datetime.combine(target, datetime.max.time())
    if target == date_type.today():
        end = datetime.now()

    collector = DataCollector()
    slices = collector.fetch_range(start, end)
    engine = RuleEngine.with_all_rules()
    rules = [
        engine.classify(s.primary_app, s.primary_title, s.web_url)
        for s in slices
    ]
    if config.tasks.enabled:
        annotate_task_slices(slices, rules, config.tasks)
    analysis_config = getattr(config, "analysis", None)
    gap_tolerance = int(
        getattr(analysis_config, "heartbeat_gap_tolerance_seconds", 10)
    )
    sessions = build_task_sessions_from_slices(
        slices,
        rules,
        heartbeat_gap_tolerance_seconds=gap_tolerance,
    )
    return slices, rules, sessions


def _build_task_sessions_from_slices(slices, rules):
    from aw_coach.analyzer import DISTRACTION_TYPES
    from aw_coach.task_models import TaskEvidence, TaskSession
    from aw_coach.task_tracker import MERGE_GAP_SEC, ORPHAN_SEC

    sessions: List[TaskSession] = []
    current: Optional[TaskSession] = None

    def finish_current() -> None:
        nonlocal current
        if current is None:
            return
        if current.accumulated_sec >= ORPHAN_SEC or current.blockers:
            current.outcome = "blocked" if current.blockers else "progressed"
            sessions.append(current)
        current = None

    for s, r in sorted(zip(slices, rules), key=lambda item: item[0].start):
        if s.is_afk or getattr(r, "skip_analysis", False):
            finish_current()
            continue
        if r.activity_type in DISTRACTION_TYPES:
            finish_current()
            continue

        task_id = getattr(s, "task_id", None)
        label = getattr(s, "task_label", None)
        if not task_id or str(task_id).startswith("unknown:"):
            finish_current()
            continue

        gap = 0.0
        if current is not None and current.ended_at is not None:
            gap = (s.start - current.ended_at).total_seconds()
        if current is None or current.task_id != task_id or gap >= MERGE_GAP_SEC:
            finish_current()
            current = TaskSession(
                task_id=task_id,
                label=label or task_id,
                project=getattr(s, "semantic_project", None) or getattr(s, "git_repo", None),
                intent=r.activity_type,
                started_at=s.start,
                ended_at=s.end,
                accumulated_sec=0.0,
                confidence=float(getattr(s, "task_confidence", 0.0) or r.confidence),
                source=_slice_task_source(s, r),
            )

        current.ended_at = s.end
        current.accumulated_sec += float(getattr(s, "duration", 0.0) or 0.0)
        current.confidence = max(
            current.confidence,
            float(getattr(s, "task_confidence", 0.0) or r.confidence),
        )
        if r.activity_type not in current.modes:
            current.modes.append(r.activity_type)
        _merge_task_evidence(
            current,
            [
                TaskEvidence("rule", r.activity_type, r.confidence),
                *(
                    [TaskEvidence("git", s.git_branch, current.confidence)]
                    if getattr(s, "git_branch", None)
                    else []
                ),
                *(
                    [TaskEvidence("url", s.web_url, current.confidence)]
                    if getattr(s, "web_url", None)
                    else []
                ),
            ],
        )
        current.source.update(_slice_task_source(s, r))

    finish_current()
    return sessions


def _slice_task_source(s, r) -> Dict[str, Any]:
    return {
        "app": s.primary_app,
        "title": s.primary_title,
        "url": s.web_url,
        "git_repo": getattr(s, "git_repo", None),
        "git_branch": getattr(s, "git_branch", None),
        "semantic_project": getattr(s, "semantic_project", None),
        "rule_activity": r.activity_type,
        "rule_confidence": r.confidence,
    }


def _merge_task_evidence(session, evidence) -> None:
    seen = {(item.source, item.value) for item in session.evidence}
    for item in evidence:
        if not item.value:
            continue
        key = (item.source, item.value)
        if key in seen:
            continue
        session.evidence.append(item)
        seen.add(key)


@click.group(invoke_without_command=True)
@click.version_option(version=__version__, prog_name="aw-coach")
@click.option("-v", "--verbose", is_flag=True, help="Verbose output (DEBUG level)")
@click.option("-q", "--quiet", is_flag=True, help="Quiet output (WARNING level only)")
@click.pass_context
def main(ctx: click.Context, verbose: bool, quiet: bool) -> None:
    """ActivityWatch AI Coach - work pattern analysis tool."""
    ctx.ensure_object(dict)
    ctx.obj["verbose"] = verbose
    ctx.obj["quiet"] = quiet

    # P1-7: Configure logging based on flags
    level = logging.DEBUG if verbose else (logging.WARNING if quiet else logging.INFO)
    logging.basicConfig(level=level, format="[%(levelname)s] %(name)s: %(message)s")
    logging.getLogger("aw_coach").setLevel(level)
    if not verbose:
        for noisy_logger in ("httpx", "httpcore", "persistqueue"):
            logging.getLogger(noisy_logger).setLevel(logging.WARNING)

    if ctx.invoked_subcommand is None:
        click.echo(f"aw-coach {__version__}")
        click.echo()
        click.echo("Usage: aw-coach <command> [options]")
        click.echo()
        click.echo("Commands:")
        click.echo("  status      Show current work status")
        click.echo("  memory      Audit history and query local Git evidence")
        click.echo("  report      View daily report")
        click.echo("  doctor      Diagnose system health")
        click.echo("  config      Show or update configuration")
        click.echo("  privacy     Review or revoke screenshot sampling consent")
        click.echo("  purge       Delete local generated data")
        click.echo("  calibrate   Classify unknown apps interactively")
        click.echo("  rule-test   Test rule engine matching")
        click.echo("  cost         View AI API cost usage")
        click.echo("  notify-test  Send a test notification")
        click.echo("  serve       Start interactive local dashboard")
        click.echo("  service     Manage Windows/Linux autostart service")
        click.echo()
        click.echo("Run `aw-coach --help` for all commands.")


main.add_command(memory)


@main.group(name="config")
def config_group() -> None:
    """Show or update configuration."""


@config_group.command("path")
def config_path() -> None:
    """Print the active config file path."""
    click.echo(str(DEFAULT_CONFIG_PATH))


@config_group.command("show")
def config_show() -> None:
    """Print effective configuration as JSON."""
    config = load_config()
    safe_config = _redact_secrets(config.model_dump(mode="json"))
    click.echo(json.dumps(safe_config, ensure_ascii=False, indent=2))


@config_group.command("set")
@click.argument("key")
@click.argument("value")
def config_set(key: str, value: str) -> None:
    """Set a config value using a dotted key."""
    parsed_value = _parse_config_value(value)
    path = _update_config_values({key: parsed_value})
    if _is_secret_key(key.split(".")[-1]):
        click.echo(f"Updated {path}: {key} = ***REDACTED***")
    else:
        click.echo(f"Updated {path}: {key} = {_toml_value(parsed_value)}")


@main.group()
def privacy() -> None:
    """Review and control local screenshot sampling consent."""


@privacy.command("status")
def privacy_status() -> None:
    """Show the effective screenshot and remote-vision privacy state."""
    config = load_config()
    screenshot = config.screenshot
    if screenshot.consent_version == CURRENT_SCREENSHOT_CONSENT_VERSION:
        consent = "accepted" if screenshot.enabled else "declined"
    else:
        consent = "review required"
    sampling_state = "on" if screenshot.enabled and screenshot.consent_granted else "off"
    click.echo(f"Local screenshot sampling: {sampling_state}")
    click.echo(
        f"Consent: {consent} (version {screenshot.consent_version}/"
        f"{CURRENT_SCREENSHOT_CONSENT_VERSION})"
    )
    click.echo("Raw screenshot files: never persisted")
    click.echo("Local OCR: opportunistic (only when Tesseract is available)")
    remote_state = "on (explicit opt-in)" if config.vision.enabled else "off"
    click.echo(f"Remote visual analysis: {remote_state}")


@privacy.command("review")
@click.option(
    "--accept/--decline",
    default=None,
    help="Accept or decline without an interactive prompt.",
)
def privacy_review(accept: Optional[bool]) -> None:
    """Review the current local screenshot sampling disclosure."""
    click.echo("Local screenshot sampling privacy review")
    click.echo("- A frame may be sampled at most every 10 minutes by default.")
    click.echo("- Full-resolution screenshots are discarded and never written to disk.")
    click.echo("- Short OCR fragments may be stored locally as report evidence.")
    click.echo("- Remote visual analysis remains off unless separately enabled.")
    if accept is None:
        accept = click.confirm("Enable local screenshot sampling?", default=False)
    updates: Dict[str, Any] = {
        "screenshot.enabled": bool(accept),
        "screenshot.consent_version": CURRENT_SCREENSHOT_CONSENT_VERSION,
    }
    path = _update_config_values(updates)
    if accept:
        click.echo(f"Consent recorded; local sampling is enabled. Config: {path}")
    else:
        click.echo(f"Preference recorded; local sampling remains disabled. Config: {path}")


@privacy.command("revoke")
def privacy_revoke() -> None:
    """Revoke consent and stop future screenshot sampling."""
    path = _update_config_values(
        {
            "screenshot.enabled": False,
            "screenshot.consent_version": 0,
        }
    )
    click.echo(f"Consent revoked; future screenshot sampling is disabled. Config: {path}")


@privacy.command("scrub-urls")
@click.option("--apply", "apply_changes", is_flag=True)
def privacy_scrub_urls(apply_changes: bool) -> None:
    """Remove credentials, queries, and fragments from derived URL evidence."""
    from aw_coach.privacy_urls import scrub_derived_urls
    from aw_coach.storage import Storage

    config = load_config()
    try:
        with Storage(config.db_path, readonly=not apply_changes) as storage:
            backup = storage.create_backup("privacy-url-scrub") if apply_changes else None
            result = scrub_derived_urls(storage._conn, apply=apply_changes)
            if apply_changes:
                storage._assert_database_integrity(storage._conn, "scrubbed database")
    except FileNotFoundError as error:
        raise click.ClickException(str(error)) from error
    click.echo(
        f"{'Applied' if apply_changes else 'Dry run'}: scanned={result.scanned_rows}, "
        f"changed_rows={result.changed_rows}, changed_urls={result.changed_urls}"
    )
    for field, count in sorted(result.by_field.items()):
        click.echo(f"  {field}: {count}")
    if backup:
        click.echo(f"SQLite backup: {backup}")
    elif result.changed_urls:
        click.echo("Run again with --apply to write these changes.")


@main.command()
@click.option("-y", "--yes", is_flag=True, help="Skip confirmation")
def purge(yes: bool) -> None:
    """Delete local generated data while preserving configuration."""
    config = load_config()
    targets = [
        ("database", Path(config.db_path)),
        ("reports", Path(config.reports_dir)),
        ("screenshots", Path(config.data_dir) / "screenshots"),
    ]
    existing = [(label, path) for label, path in targets if path.exists()]

    if not existing:
        click.echo("No local data found to purge.")
        return

    click.echo("This will delete local generated data:")
    for label, path in existing:
        click.echo(f"  {label}: {path}")

    if not yes and not click.confirm("Continue?", default=False):
        click.echo("Purge cancelled.")
        return

    for _, path in existing:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()

    click.echo(f"✅ Purged {len(existing)} item(s). Config preserved: {DEFAULT_CONFIG_PATH}")


@main.command()
def status() -> None:
    """Show real-time work status."""
    from aw_coach.report import ReportGenerator

    config = load_config()
    analysis = _get_analysis(date_type.today(), config)

    if analysis is None:
        click.echo("暂无今日数据。尝试拉取历史记录...")
        analysis = _first_run_historical(config)
        if analysis is None:
            click.echo("ActivityWatch 暂无足够数据。运行数小时后再试。")
            click.echo("提示: `aw-coach doctor` 确认环境正常。")
            return
        click.echo("(以下为过去 7 天汇总)\n")

    reporter = ReportGenerator(config)
    click.echo(reporter.generate_status(analysis))


def _first_run_historical(config: Config):
    """Pull 7 days of history for first-run experience."""
    from aw_coach.analyzer import PatternAnalyzer
    from aw_coach.collector import DataCollector
    try:
        collector = DataCollector()
    except Exception:
        return None

    week_ago = datetime.now() - timedelta(days=7)
    slices = collector.fetch_range(week_ago, datetime.now())
    if not slices or len(slices) < 10:
        return None

    rules = _classify_slices(config, slices)
    if config.tasks.enabled:
        from aw_coach.task_signals import annotate_task_slices

        annotate_task_slices(slices, rules, config.tasks)
    analyzer = PatternAnalyzer(config.analysis)
    return analyzer.analyze(slices, rules)


# ---------------------------------------------------------------------------
# Semantic state command (Phase 1)
# ---------------------------------------------------------------------------


def _compute_active_block_minutes(slices, rule_engine):
    """Roughly compute how many minutes the current activity block has lasted."""
    if not slices:
        return 0
    sorted_slices = sorted(slices, key=lambda s: s.end)
    latest = sorted_slices[-1]
    latest_type = rule_engine.classify(
        latest.primary_app, latest.primary_title, latest.web_url
    ).activity_type

    total_sec = 0
    for s in reversed(sorted_slices):
        s_type = rule_engine.classify(
            s.primary_app, s.primary_title, s.web_url
        ).activity_type
        if s_type == latest_type:
            total_sec += getattr(s, "duration", 60)
        else:
            break
    return total_sec // 60


def _count_switches_in_slices(slices, rule_engine):
    """Count activity-type switches in the given slices."""
    if len(slices) < 2:
        return 0
    sorted_slices = sorted(slices, key=lambda s: s.end)
    types = [
        rule_engine.classify(s.primary_app, s.primary_title, s.web_url).activity_type
        for s in sorted_slices
    ]
    return sum(1 for i in range(len(types) - 1) if types[i] != types[i + 1])


def _render_semantic_state(state_obj, chain_result, context_stack=None, screenshot=None) -> None:
    """Render SemanticWorkState + ChainAnalysisResult to terminal."""
    mode_emoji = {
        "coding": "💻",
        "debugging": "🐛",
        "testing": "🧪",
        "researching": "📖",
        "collaborating": "🤝",
        "writing": "✍️",
        "meeting": "🗣️",
        "chatting": "💬",
        "browsing": "🌐",
        "terminal": "⌨️",
        "deploying": "🚀",
        "idle": "💤",
        "unknown": "❓",
    }
    risk_emoji = {
        "focused": "🟢",
        "normal": "⚪",
        "fragmented": "🟡",
        "stuck": "🔴",
        "distracted": "🔴",
        "unknown": "⚪",
    }
    pattern_emoji = {
        "deep_coding": "🎯",
        "debug_cycle": "🐛",
        "research_loop": "📚",
        "context_switching": "🔄",
        "meeting_block": "🗣️",
        "idle": "💤",
        "insufficient_data": "❓",
    }

    mode = state_obj.likely_mode
    risk = state_obj.risk_level
    pattern = chain_result.pattern if chain_result else "insufficient_data"

    # Context Stack info
    cs_primary_mode = None
    cs_primary_project = None
    cs_depth = 0
    if context_stack:
        cs_primary_mode = context_stack.get("primary_mode")
        cs_primary_project = context_stack.get("primary_project")
        cs_depth = context_stack.get("depth", 0)
    show_cs = bool(cs_primary_mode and cs_depth > 0)

    click.echo("┌──────────────────────────────────────────┐")
    click.echo("│  🧠 AI Coach — 实时语义状态              │")
    click.echo("├──────────────────────────────────────────┤")
    click.echo(f"│  应用:      {state_obj.current_app:<30} │")
    title = (
        state_obj.current_title[:28] + "…"
        if len(state_obj.current_title) > 29
        else state_obj.current_title
    )
    click.echo(f"│  标题:      {title:<30} │")
    if state_obj.task_label:
        click.echo(f"│  当前任务:  {state_obj.task_label:<30} │")
    if state_obj.task_id:
        tid = (
            state_obj.task_id[:28] + "…"
            if len(state_obj.task_id) > 29
            else state_obj.task_id
        )
        click.echo(f"│  任务ID:    {tid:<30} │")
    if state_obj.semantic_project:
        click.echo(f"│  项目:      {state_obj.semantic_project:<30} │")
    if state_obj.semantic_filename:
        lang = f" ({state_obj.semantic_language})" if state_obj.semantic_language else ""
        click.echo(f"│  文件:      {state_obj.semantic_filename}{lang:<28} │")
    if state_obj.semantic_site:
        click.echo(f"│  网站:      {state_obj.semantic_site:<30} │")
    if state_obj.git_repo:
        dirty = "*" if state_obj.git_is_dirty else ""
        click.echo(f"│  Git:       {state_obj.git_repo}@{state_obj.git_branch}{dirty:<28} │")
    if show_cs:
        click.echo("├──────────────────────────────────────────┤")
        cs_mode_str = cs_primary_mode or "-"
        cs_proj_str = cs_primary_project or "-"
        click.echo(f"│  主上下文:  {cs_mode_str:<28} │")
        click.echo(f"│  主项目:    {cs_proj_str:<28} │")

    click.echo("├──────────────────────────────────────────┤")
    click.echo(f"│  工作模式:  {mode_emoji.get(mode, '❓')} {mode:<28} │")
    click.echo(f"│  风险等级:  {risk_emoji.get(risk, '⚪')} {risk:<28} │")
    click.echo(f"│  活动模式:  {pattern_emoji.get(pattern, '❓')} {pattern:<28} │")
    block_text = (
        f"{state_obj.active_block_minutes} 分钟"
        if state_obj.active_block_minutes >= 1
        else "不足 1 分钟"
    )
    click.echo(f"│  专注块:    {block_text:<30} │")
    if state_obj.switches_last_5min:
        click.echo(f"│  5分钟切换: {state_obj.switches_last_5min} 次{'':<29} │")
    if screenshot:
        click.echo("├──────────────────────────────────────────┤")
        diff_pct = int(screenshot.get("diff_ratio", 0) * 100)
        ctype = screenshot.get("content_type", "unknown")
        ctype_label = {
            "static": "静态内容",
            "scrolling": "滚动/打字",
            "video": "视频/动画",
            "major_change": "大幅变化",
        }.get(ctype, ctype)
        click.echo(f"│  屏幕变化:  {diff_pct}% ({ctype_label})")
        ocr = screenshot.get("ocr_text")
        if ocr:
            ocr_preview = ocr[:35] + "…" if len(ocr) > 35 else ocr
            click.echo(f"│  OCR文本:   {ocr_preview}")
    click.echo("└──────────────────────────────────────────┘")

    if chain_result and chain_result.insight:
        click.echo(f"💡 {chain_result.insight}")

    if risk == "fragmented":
        click.echo("💡 提示: 最近切换频繁，尝试番茄工作法聚焦 25 分钟。")
    elif risk == "stuck":
        click.echo("💡 提示: 你似乎卡住了，站起来活动一下或换个思路？")
    elif risk == "distracted":
        click.echo("💡 提示: 当前活动偏休闲，注意时间分配。")


@main.command()
def state() -> None:
    """Show semantic-enriched real-time work state."""
    from aw_coach.chain_analyzer import ChainAnalysisResult, ChainAnalyzer
    from aw_coach.collector import DataCollector
    from aw_coach.enriched_state import EnrichedStateAssembler, SemanticWorkState
    from aw_coach.rules.engine import RuleEngine
    from aw_coach.storage import Storage

    config = load_config()

    # 1. Try to read persisted state from scheduler
    try:
        with Storage(config.db_path) as storage:
            raw = storage.get_scheduler_state("semantic_state")
        if raw:
            import json

            data = json.loads(raw)
            activity_status = data.get("activity_status", {})
            if activity_status and not activity_status.get("active", False):
                reason_labels = {
                    "afk": "AFK",
                    "stale": "活动数据已停止更新",
                    "no_data": "暂无活动数据",
                }
                reason = str(activity_status.get("reason") or "idle")
                click.echo("💤 当前状态：空闲")
                click.echo(f"原因：{reason_labels.get(reason, reason)}")
                if activity_status.get("last_event_at"):
                    click.echo(f"最后活动：{activity_status['last_event_at']}")
                click.echo("\n(数据来自 scheduler 缓存)")
                return
            state_dict = data.get("state", {})
            chain_dict = data.get("chain", {})
            cs_dict = data.get("context_stack", {})
            screenshot_dict = data.get("screenshot")
            # Parse updated_at back to datetime if present
            if "updated_at" in state_dict and isinstance(state_dict["updated_at"], str):
                state_dict["updated_at"] = datetime.fromisoformat(state_dict["updated_at"])
            state_obj = SemanticWorkState(**state_dict)
            chain_result = ChainAnalysisResult(
                pattern=chain_dict.get("pattern", "insufficient_data"),
                depth_score=chain_dict.get("depth_score", 0.0),
                fragmentation_score=chain_dict.get("fragmentation_score", 0.0),
                insight=chain_dict.get("insight"),
                confidence=1.0,
            )
            _render_semantic_state(state_obj, chain_result, cs_dict, screenshot_dict)
            click.echo("\n(数据来自 scheduler 缓存)")
            return
    except Exception:
        pass

    # 2. Fallback: compute live from aw data
    try:
        collector = DataCollector()
    except Exception as e:
        raise click.ClickException(
            f"{e}. Is ActivityWatch running? Try `aw-coach doctor`."
        ) from e

    start = datetime.now() - timedelta(minutes=30)
    slices = [
        s for s in collector.fetch_range(start, datetime.now())
        if not s.is_afk and getattr(s, "duration", 0) >= 3
    ]

    if not slices:
        click.echo("暂无活动数据。ActivityWatch 是否正在运行？")
        return

    # Align timezone with slice timestamps for consistent comparison
    _tz = getattr(slices[0].end, "tzinfo", None)
    now = datetime.now(_tz) if _tz else datetime.now()

    engine = RuleEngine.with_all_rules()
    latest = max(slices, key=lambda s: s.end)
    rule = engine.classify(latest.primary_app, latest.primary_title, latest.web_url)

    block_minutes = _compute_active_block_minutes(slices, engine)

    recent_start = now - timedelta(minutes=5)
    recent_slices = [s for s in slices if s.end >= recent_start]
    switches_5m = _count_switches_in_slices(recent_slices, engine)

    assembler = EnrichedStateAssembler()
    state_obj = assembler.assemble(
        app=latest.primary_app,
        title=latest.primary_title,
        url=getattr(latest, "web_url", None),
        active_block_minutes=block_minutes,
        rule_activity=rule.activity_type,
        switches_last_5min=switches_5m,
    )

    # Build a tiny chain for analysis (last up to 10 slices)
    chain_records = []
    for s in sorted(slices, key=lambda s: s.end)[-10:]:
        s_rule = engine.classify(s.primary_app, s.primary_title, s.web_url)
        chain_records.append(
            assembler.assemble(
                app=s.primary_app,
                title=s.primary_title,
                url=getattr(s, "web_url", None),
                active_block_minutes=getattr(s, "duration", 60) // 60,
                rule_activity=s_rule.activity_type,
            )
        )

    chain_analyzer = ChainAnalyzer()
    chain_result = chain_analyzer.analyze(chain_records)

    _render_semantic_state(state_obj, chain_result)


@main.command()
@click.option("--ai", "ai_polish", is_flag=True, help="Polish supplied facts with AI")
@click.option("--full", is_flag=True, help="Deprecated alias for --ai")
@click.option("--dry-run", is_flag=True, help="Show LLM prompt without calling API")
@click.argument("date", default="today")
def report(ai_polish: bool, full: bool, dry_run: bool, date: str) -> None:
    """View daily report."""
    from aw_coach.report import ReportGenerator

    config = load_config()
    target = _parse_date(date)

    analysis = _get_analysis(target, config)

    if analysis is None:
        click.echo(f"{target.isoformat()} 暂无数据。")
        return

    if full:
        click.echo("[WARNING] --full is deprecated; use --ai.", err=True)
    use_ai = (ai_polish or full) and not dry_run and config.ai.backend != "rule_only"

    # Task/project breakdown. The task ledger is authoritative when present;
    # live analysis remains the fallback for days before ledger data exists.
    project_breakdown = None
    inbox_items = None
    daily_insights = None
    visual_events = None
    work_content_items = None
    try:
        from aw_coach.storage import Storage

        with Storage(config.db_path) as storage:
            from aw_coach.day_snapshot import _load_day_inbox

            inbox_items = _load_day_inbox(storage, target)[:10]
            stored_visual_events = storage.get_screenshot_events(
                target.isoformat(),
                limit=1000,
            )
            visual_enabled = bool(
                getattr(getattr(config, "screenshot", None), "enabled", False)
                and getattr(
                    getattr(config, "screenshot", None),
                    "consent_granted",
                    True,
                )
            )
            if stored_visual_events or visual_enabled:
                visual_events = stored_visual_events
            project_breakdown = _project_breakdown_from_sessions(
                storage, target, analysis.effective_hours
            )
            try:
                daily_insights = _get_or_generate_daily_insights(
                    storage, target, analysis
                )
            except Exception:
                logger.debug("Daily insights failed", exc_info=True)
            try:
                from aw_coach.work_content_pipeline import get_or_generate_work_content

                work_content_items = get_or_generate_work_content(
                    storage,
                    target,
                    config=config if use_ai else None,
                    analysis=analysis,
                )
            except Exception:
                logger.debug("Work content generation failed", exc_info=True)
    except Exception:
        logger.debug("Stored report context failed", exc_info=True)

    if project_breakdown is None:
        try:
            from collections import defaultdict

            from aw_coach.collector import DataCollector
            from aw_coach.context_parser import TitleParser

            collector = DataCollector()
            start = datetime.combine(target, datetime.min.time())
            end = datetime.combine(target, datetime.max.time())
            if target == date_type.today():
                end = datetime.now()
            slices = collector.fetch_range(start, end)
            parser = TitleParser()
            proj_dur: Dict[str, float] = defaultdict(float)
            for s in slices:
                if s.is_afk:
                    continue
                ctx = parser.parse(s.primary_app, s.primary_title, s.web_url)
                if ctx.project:
                    proj_dur[ctx.project] += s.duration / 3600
            if proj_dur:
                known = sum(proj_dur.values())
                effective = max(0.0, analysis.effective_hours)
                if known > effective and known > 0:
                    scale = effective / known
                    proj_dur = defaultdict(
                        float,
                        {key: value * scale for key, value in proj_dur.items()},
                    )
                    known = effective
                proj_dur["未归属项目"] += max(0.0, effective - known)
                project_breakdown = dict(proj_dur)
        except Exception:
            logger.debug("Live project breakdown failed", exc_info=True)

    reporter = ReportGenerator(config)
    from aw_coach.reports.documents import (
        build_daily_facts,
        build_daily_report,
    )

    facts = build_daily_facts(
        analysis,
        project_breakdown=project_breakdown,
        work_content_items=work_content_items,
        daily_insights=daily_insights,
    )

    if dry_run:
        click.echo("=== DRY RUN: constrained report facts ===")
        click.echo(
            json.dumps([fact.to_dict() for fact in facts], ensure_ascii=False, indent=2)
        )
        click.echo("=== END FACTS ===")
        return

    from aw_coach.reports.service import ReportService
    from aw_coach.storage import Storage

    with Storage(config.db_path) as storage:
        report_text, facts = build_daily_report(
            reporter,
            target,
            analysis,
            project_breakdown=project_breakdown,
            inbox_items=inbox_items,
            daily_insights=daily_insights,
            visual_events=visual_events,
            work_content_items=work_content_items,
            use_ai=use_ai,
            config=config,
            storage=storage,
        )
        fact_payload = [fact.to_dict() for fact in facts]
        fingerprint = hashlib.sha256(
            json.dumps(fact_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        service = ReportService(config, storage)
        service.get("daily", target)
        document = service.save_generated(
            kind="daily",
            period_start=target,
            content_md=report_text,
            facts=fact_payload,
            source_fingerprint=fingerprint,
        )
    if use_ai:
        click.echo("[INFO] AI polish was constrained to the listed fact IDs.", err=True)
    if document.get("update_available"):
        click.echo(
            "[INFO] A generated update is available; your edited report was preserved.",
            err=True,
        )
    click.echo(str(document.get("content_md") or report_text))


def _build_report_prompt(analysis) -> str:
    """Build LLM prompt for --full --dry-run."""
    return f"""你是一位专业的工作效率教练。请根据以下用户今日数据，生成 3-5 条具体、可执行的建议。

今日概况：
- 总工作时长: {analysis.total_hours:.1f}h
- 有效工作时长: {analysis.effective_hours:.1f}h
- 任务切换次数: {analysis.switch_count}
- 专注得分: {analysis.focus_score}/100
- 各类型时间分布: {analysis.activity_breakdown}

要求：
1. 建议要具体，避免空泛
2. 优先指出可立即改进的点
3. 若表现优秀，给予正面鼓励
4. 返回 JSON 数组，每条包含：type, message, priority(1-3)"""


@main.command("insights")
@click.option("--rebuild", is_flag=True, help="Regenerate insights for the day")
@click.option("--json", "as_json", is_flag=True, help="Print structured JSON")
@click.argument("date", default="today")
def insights_command(rebuild: bool, as_json: bool, date: str) -> None:
    """Show daily background insights."""
    from aw_coach.daily_insights import insights_to_jsonable, render_daily_insights
    from aw_coach.storage import Storage

    config = load_config()
    target = _parse_date(date)
    analysis = _get_analysis(target, config)
    with Storage(config.db_path) as storage:
        insights = _get_or_generate_daily_insights(
            storage,
            target,
            analysis,
            rebuild=rebuild,
        )
    if as_json:
        click.echo(json.dumps(insights_to_jsonable(insights), ensure_ascii=False, indent=2))
        return
    rendered = render_daily_insights(insights)
    if not rendered:
        click.echo(f"{target.isoformat()} 暂无明确盲区。")
        return
    click.echo(rendered)


@main.command()
@click.option("--start", "start_date", help="First day (YYYY-MM-DD); defaults to 7-day window")
@click.option("--ai", "ai_polish", is_flag=True, help="Polish supplied facts with AI")
@click.option("--full", is_flag=True, help="Deprecated alias for --ai")
def weekly(start_date: Optional[str], ai_polish: bool, full: bool) -> None:
    """View weekly report (last 7 days)."""
    from aw_coach.report import ReportGenerator

    config = load_config()
    if full:
        click.echo("[WARNING] --full is deprecated; use --ai.", err=True)
    today = date_type.today()
    if start_date:
        try:
            week_start = date_type.fromisoformat(start_date)
        except ValueError as error:
            raise click.BadParameter(
                "must be an ISO date (YYYY-MM-DD)", param_hint="--start"
            ) from error
    else:
        week_start = today - timedelta(days=6)

    daily_results = _get_weekly_analyses(week_start, config)

    if not daily_results:
        click.echo("过去 7 天暂无足够数据生成周报。")
        return

    from aw_coach.reports.documents import (
        build_weekly_facts,
        compose_fact_backed_report,
    )
    from aw_coach.reports.service import ReportService
    from aw_coach.storage import Storage

    use_ai = (ai_polish or full) and config.ai.backend != "rule_only"
    with Storage(config.db_path) as storage:
        project_breakdown: Dict[str, float] = {}
        work_content_items: List[Dict[str, Any]] = []
        work_content_days = 0
        for analysis in daily_results:
            day = analysis.report_date
            if day is None:
                continue
            projects = _project_breakdown_from_sessions(
                storage,
                day,
                analysis.effective_hours,
            )
            for project, hours in (projects or {}).items():
                project_breakdown[project] = (
                    project_breakdown.get(project, 0.0) + hours
                )
            cached_work = storage.get_work_content_items_for_day(day.isoformat())
            if cached_work:
                work_content_days += 1
                work_content_items.extend(cached_work)

        reporter = ReportGenerator(config)
        base_report = reporter.generate_weekly(
            week_start,
            daily_results,
            use_ai=False,
            project_breakdown=project_breakdown,
            work_content_items=work_content_items,
            work_content_days=work_content_days,
        )
        facts = build_weekly_facts(
            daily_results,
            project_breakdown=project_breakdown,
            work_content_items=work_content_items,
            work_content_days=work_content_days,
        )
        fact_payload = [fact.to_dict() for fact in facts]
        fingerprint = hashlib.sha256(
            json.dumps(
                fact_payload,
                ensure_ascii=False,
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()
        report_text = compose_fact_backed_report(
            base_report,
            facts,
            use_ai=use_ai,
            config=config,
            storage=storage,
        )
        service = ReportService(config, storage)
        service.get("weekly", week_start)
        document = service.save_generated(
            kind="weekly",
            period_start=week_start,
            content_md=report_text,
            facts=fact_payload,
            source_fingerprint=fingerprint,
        )
    if document.get("update_available"):
        click.echo(
            "[INFO] A generated update is available; your edited report was preserved.",
            err=True,
        )
    click.echo(str(document.get("content_md") or report_text))


@main.command()
@click.option(
    "--calibrate",
    "run_calibrate",
    is_flag=True,
    help="Run interactive app calibration after health checks",
)
def doctor(run_calibrate: bool) -> None:
    """Diagnose system health."""
    import platform as plat

    from aw_coach.rules.engine import RuleEngine

    config = load_config()
    permission_health = _permission_health(config)
    permission_color = "green" if permission_health == "ok" else "yellow"
    click.echo(
        click.style("permissions", fg=permission_color) + f"  {permission_health}"
    )

    # 1. Check aw-server
    try:
        from aw_coach.collector import DataCollector
        collector = DataCollector()
        click.echo(
            click.style("✅ aw-server", fg="green")
            + f"  reachable (host: {collector.hostname})"
        )
    except Exception as e:
        click.echo(click.style("🔴 aw-server", fg="red") + f"  {e}")
        return

    # 2. Check ai-coach bucket
    try:
        bucket_id = f"ai-coach_{collector.hostname}"
        buckets = collector.client.get_buckets()
        if bucket_id in buckets:
            click.echo(click.style("✅ ai-coach bucket", fg="green") + f"  {bucket_id}")
        else:
            click.echo(
                click.style("ℹ️  ai-coach bucket", fg="blue")
                + "  not yet created (will auto-create on first scheduler run)"
            )
    except Exception:
        pass

    # 3. Check rule engine
    try:
        engine = RuleEngine.with_builtin_rules()
        rule_count = len(engine.rules)
        click.echo(
            click.style("✅ rule engine", fg="green") + f"  {rule_count} rules loaded"
        )
    except Exception as e:
        click.echo(click.style("🔴 rule engine", fg="red") + f"  {e}")

    # 4. Platform/screenshot check
    system = plat.system()
    if system == "Linux":
        from aw_coach.screenshot import prepare_screenshot_environment

        environment_config = config.screenshot.environment
        environment_status = prepare_screenshot_environment(
            source=environment_config.source,
            display=environment_config.display,
            xauthority=environment_config.xauthority,
            refresh_seconds=environment_config.refresh_seconds,
            apply=False,
        )
        if environment_status.ready:
            click.echo(
                click.style("✅ screenshot environment", fg="green")
                + f"  X11 ready (source: {environment_status.source})"
            )
        elif environment_status.error_code == "wayland_backend_unsupported":
            click.echo(
                click.style("⚠️  screenshot environment", fg="yellow")
                + "  Wayland detected; current capture backend needs X11"
            )
        else:
            click.echo(
                click.style("🔴 screenshot environment", fg="red")
                + f"  {environment_status.error_code or 'capture environment unavailable'}"
            )
    elif system == "Darwin":
        click.echo(
            click.style("ℹ️  platform", fg="blue")
            + "    macOS (check Screen Recording permission)"
        )
    else:
        click.echo(click.style("✅ platform", fg="green") + f"    {system}")

    click.echo(_service_autostart_health_line(config))

    # 5. AI backend + cost
    click.echo(click.style("ℹ️  ai backend", fg="blue") + f"  {config.ai.backend}")
    click.echo(
        click.style("ℹ️  cost", fg="blue")
        + f"       budget: ${config.cost.monthly_budget_usd:.2f}/month"
    )

    # 6. Correction feedback loop
    try:
        from aw_coach.correction import build_pending_rule_suggestions
        from aw_coach.storage import Storage

        with Storage(config.db_path) as storage:
            correction_count = sum(storage.get_correction_counts().values())
            pending_count = len(build_pending_rule_suggestions(storage, engine))
        click.echo(
            click.style("ℹ️  corrections", fg="blue")
            + f" {correction_count} stored, {pending_count} pending rule suggestions"
        )
    except Exception as e:
        click.echo(click.style("⚠️  corrections", fg="yellow") + f" {e}")

    if run_calibrate:
        click.echo()
        _run_calibrate(config)


@main.command("rule-test")
@click.option("--app", required=True, help="Application name to test")
@click.option("--title", default="", help="Window title")
@click.option("--url", default=None, help="Browser URL")
def rule_test(app: str, title: str, url: Optional[str]) -> None:
    """Test rule engine matching for given inputs."""
    from aw_coach.rules.engine import RuleEngine

    engine = RuleEngine.with_builtin_rules()
    result = engine.classify(app, title, url)

    click.echo(f"  app:          {app}")
    click.echo(f"  title:        {title or '(empty)'}")
    click.echo(f"  url:          {url or '(none)'}")
    click.echo("  ─────────────────────────────")
    click.echo(f"  activity:     {result.activity_type}")
    click.echo(f"  confidence:   {result.confidence:.2f}")
    click.echo(f"  method:       {result.method}")
    click.echo(f"  rule:         {result.rule_name or '(none)'}")


@main.command("rule-suggest")
@click.option(
    "--from-corrections",
    is_flag=True,
    help="Generate suggestions from correction history (default)",
)
@click.option("--min-count", default=3, show_default=True, help="Minimum corrections needed")
def rule_suggest(from_corrections: bool, min_count: int) -> None:
    """Generate rule suggestions from correction history."""
    from aw_coach.rules.engine import RuleEngine
    from aw_coach.storage import Storage

    config = load_config()
    engine = RuleEngine.with_builtin_rules()
    with Storage(config.db_path) as storage:
        _run_rule_suggest(storage, engine, config, min_count)


def _run_rule_suggest(storage, engine, config: Config, min_count: int) -> None:
    from aw_coach.correction import (
        append_user_rule,
        build_pending_rule_suggestions,
        resolve_type,
    )

    suggestions = build_pending_rule_suggestions(storage, engine, min_count=min_count)
    if not suggestions:
        counts = storage.get_correction_counts()
        if not counts:
            click.echo("No corrections stored yet. Use `aw-coach correct --review` first.")
            return
        click.echo("No pending rule suggestions.")
        click.echo(f"Current corrections: {sum(counts.values())} total.")
        return

    rules_dir = config.data_dir / "rules"
    user_rules_path = rules_dir / "user.yml"

    click.echo(f"Pending rule suggestions ({len(suggestions)}):\n")
    added = 0
    rejected = 0

    for i, suggestion in enumerate(suggestions, 1):
        original_suggestion = suggestion
        _print_rule_suggestion(i, suggestion)
        action = click.prompt(
            "Action [a]ccept / [e]dit / [r]eject / [s]kip / [q]uit",
            default="s",
        ).strip().lower()

        if action in {"q", "quit"}:
            break
        if action in {"s", "skip", ""}:
            continue
        if action in {"r", "reject", "n", "no"}:
            storage.set_rule_suggestion_status(
                suggestion.app,
                suggestion.corrected_type,
                "rejected",
            )
            rejected += 1
            click.echo("  Rejected.")
            continue
        if action in {"e", "edit"}:
            suggestion = _edit_rule_suggestion(suggestion, resolve_type)
            if suggestion is None:
                click.echo("  Edit cancelled.")
                continue

        if action in {"a", "accept", "y", "yes", "e", "edit"}:
            append_user_rule(user_rules_path, suggestion)
            storage.set_rule_suggestion_status(
                original_suggestion.app,
                original_suggestion.corrected_type,
                "accepted",
                rule_name=suggestion.rule_name,
            )
            added += 1
            click.echo(f"  Accepted: {suggestion.rule_name}")
            continue

        click.echo(f"  Unknown action: {action}")

    click.echo()
    click.echo(f"✅ Added {added} rule(s), rejected {rejected} suggestion(s).")
    if added:
        click.echo(f"Rules saved to {user_rules_path}")
        click.echo("Rules take effect on next analysis cycle.")


def _print_rule_suggestion(index: int, suggestion) -> None:
    original = ", ".join(suggestion.original_types) if suggestion.original_types else "unknown"
    click.echo(f"[{index}] app=\"{suggestion.app}\" -> {suggestion.corrected_type}")
    click.echo(
        f"    source: {suggestion.correction_count} corrections, "
        f"latest {suggestion.latest_corrected_at}"
    )
    click.echo(f"    confidence: {suggestion.confidence:.2f}")
    click.echo(f"    original types: {original}")


def _edit_rule_suggestion(suggestion, resolve_type):
    from aw_coach.correction import RuleSuggestion

    app = click.prompt("    app", default=suggestion.app).strip()
    raw_type = click.prompt("    type", default=suggestion.corrected_type).strip()
    corrected_type = resolve_type(raw_type)
    if corrected_type is None:
        click.echo(f"    Invalid type: {raw_type}")
        return None
    confidence = click.prompt(
        "    confidence",
        default=round(suggestion.confidence, 2),
        type=float,
    )
    confidence = max(0.0, min(1.0, confidence))
    return RuleSuggestion(
        app=app,
        corrected_type=corrected_type,
        correction_count=suggestion.correction_count,
        latest_corrected_at=suggestion.latest_corrected_at,
        confidence=confidence,
        original_types=suggestion.original_types,
    )


@main.command("notify-test")
def notify_test() -> None:
    """Send a test notification to verify the system works."""
    from aw_coach.notify import send_notification
    from aw_coach.report import generate_html_dashboard

    config = load_config()
    method = config.report.notification_method

    # Generate a demo dashboard for the click-to-open test
    target = date_type.today()
    analysis = _get_analysis(target, config)

    detail_url = None
    if analysis is not None:
        html_path = generate_html_dashboard(config, target, analysis)
        # Start a temporary webserver for Snap Firefox compatibility
        from aw_coach.webserver import ReportServer
        server = ReportServer(
            html_path.parent, db_path=config.db_path, config=config
        )
        server.start()
        detail_url = server.dashboard_url
        click.echo(f"📊 Dashboard generated: {html_path}")

    sent = send_notification(
        "AI Coach 测试通知",
        "如果您看到这条通知，说明推送系统工作正常。\n点击可查看今日仪表盘。",
        detail_url=detail_url,
    )
    if method != "cli_only" and not sent:
        raise click.ClickException("系统通知发送失败，请检查桌面通知服务。")
    click.echo(f"✅ Test notification sent via '{method}'.")
    if detail_url:
        click.echo("   👆 点击通知上的「查看详情」按钮可打开仪表盘。")
    if method == "cli_only":
        click.echo("   Note: notification_method = 'cli_only', only logs are shown.")
        click.echo("   Edit config to 'both' or 'desktop' for real notifications.")


@main.command()
def health() -> None:
    """Show daemon, scheduling, delivery, and cost health."""
    from aw_coach.storage import SCHEMA_VERSION, Storage

    config = load_config()

    missing_env_vars = getattr(config, "missing_env_vars", [])
    if missing_env_vars:
        click.echo(
            "config_warning: missing environment variable(s): "
            + ", ".join(missing_env_vars)
        )

    service_state = _service_state_for_health(config)
    permission_health = _permission_health(config)

    with Storage(config.db_path) as storage:
        last_hourly = storage.get_scheduler_state("last_hourly", "unknown")
        last_summary = storage.get_scheduler_state("last_summary", "unknown")
        daily_done = storage.get_scheduler_state(
            f"daily_report_done:{date_type.today().isoformat()}", "0"
        )
        recent_delivery = storage.get_recent_delivery_logs(limit=1)
        recent_issue = storage.get_recent_delivery_issue()
        total_cost = storage.get_monthly_cost()
        summary_diagnostic = storage.get_scheduler_state(
            "diagnostic:summary_prepare"
        )
        hourly_diagnostic = storage.get_scheduler_state(
            "diagnostic:hourly_classification"
        )
        work_content_diagnostic = storage.get_scheduler_state(
            "diagnostic:work_content"
        )
        scheduler_error = storage.get_scheduler_state("diagnostic:last_error")
        daemon_runtime = storage.get_scheduler_state("runtime:daemon")
        vision_budget_diagnostic = storage.get_scheduler_state(
            "diagnostic:vision_budget"
        )
        vision_circuit_state = storage.get_scheduler_state(
            "remote_circuit:vision"
        )
        database_schema = int(
            storage._conn.execute("PRAGMA user_version").fetchone()[0]
        )
        semantic_state = storage.get_scheduler_state("semantic_state")
        inbox_health = storage.get_inbox_health()
        message_health = storage.get_message_health()
        insight_count = len(storage.get_daily_insights(date_type.today().isoformat()))
        visual_today = storage.get_screenshot_events(
            date_type.today().isoformat(), limit=1000
        )
        visual_latest = storage.get_latest_screenshot_event()

    def _diagnostic(raw: Optional[str]) -> dict:
        try:
            value = json.loads(raw or "{}")
            return value if isinstance(value, dict) else {}
        except (TypeError, json.JSONDecodeError):
            return {}

    summary_diag = _diagnostic(summary_diagnostic)
    hourly_diag = _diagnostic(hourly_diagnostic)
    work_content_diag = _diagnostic(work_content_diagnostic)
    error_diag = _diagnostic(scheduler_error)
    daemon_diag = _diagnostic(daemon_runtime)
    vision_budget_diag = _diagnostic(vision_budget_diagnostic)
    vision_circuit_diag = _diagnostic(vision_circuit_state)
    semantic_diag = _diagnostic(semantic_state)
    activity_status = semantic_diag.get("activity_status", {})
    next_summary = "unknown"
    if last_summary and last_summary != "unknown":
        try:
            next_dt = parse_stored_timestamp(last_summary) + timedelta(
                hours=config.report.instant_summary_interval_hours
            )
            next_summary = next_dt.astimezone().strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            next_summary = "unknown"

    click.echo(f"service:        {service_state}")
    click.echo(
        "version:        "
        f"installed={__version__} "
        f"daemon={daemon_diag.get('version', 'unknown')}"
    )
    click.echo(
        f"schema:         db={database_schema} expected={SCHEMA_VERSION} "
        f"daemon={daemon_diag.get('schema_version', 'unknown')}"
    )
    click.echo(f"permissions:    {permission_health}")
    click.echo(f"last_hourly:    {_format_health_time(last_hourly)}")
    click.echo(f"last_summary:   {_format_health_time(last_summary)}")
    click.echo(f"next_summary:   {next_summary}")
    click.echo(f"daily_report:   {'done' if daily_done == '1' else 'pending'}")
    if activity_status:
        click.echo(
            "activity:       "
            + (
                "active"
                if activity_status.get("active")
                else f"idle ({activity_status.get('reason', 'unknown')})"
            )
        )
    click.echo(f"delivery_mode:  summary={config.report.delivery.instant_summary}, "
               f"daily={config.report.delivery.daily_report}, "
               f"medium={config.report.delivery.medium_signal}")
    click.echo(f"llm_timeout:    {config.report.llm_timeout_seconds}s")
    vision = getattr(config, "vision", None)
    screenshot = getattr(config, "screenshot", None)
    vision_enabled = bool(
        getattr(vision, "enabled", False)
        and getattr(screenshot, "enabled", False)
        and getattr(screenshot, "consent_granted", True)
    )
    vision_interval = int(
        getattr(screenshot, "interval_minutes", getattr(vision, "interval_minutes", 10))
    )
    vision_timeout = int(getattr(vision, "timeout_seconds", 90))
    vision_hour_limit = int(
        getattr(screenshot, "max_per_hour", getattr(vision, "max_per_hour", 6))
    )
    vision_day_limit = int(
        getattr(screenshot, "max_per_day", getattr(vision, "max_per_day", 72))
    )
    click.echo(
        "vision:         "
        f"{'enabled' if vision_enabled else 'disabled'} "
        f"cadence={vision_interval}m timeout={vision_timeout}s "
        f"limit={vision_hour_limit}/h,{vision_day_limit}/24h"
    )
    environment_config = getattr(screenshot, "environment", None)
    if environment_config is not None:
        from aw_coach.screenshot import prepare_screenshot_environment

        environment_status = prepare_screenshot_environment(
            source=environment_config.source,
            display=environment_config.display,
            xauthority=environment_config.xauthority,
            refresh_seconds=environment_config.refresh_seconds,
            apply=False,
        )
        environment_state = (
            "ready" if environment_status.ready else environment_status.error_code
        )
        click.echo(
            "screenshot_env: "
            f"{environment_state or 'unavailable'} "
            f"source={environment_status.source} "
            f"display={'set' if environment_status.display else 'missing'} "
            f"xauthority={'set' if environment_status.xauthority else 'missing'}"
        )
    remote_visual = [
        item
        for item in visual_today
        if item.get("vision_status") in {"pending", "ok", "failed"}
    ]
    visual_ok = sum(item.get("vision_status") == "ok" for item in remote_visual)
    visual_failed = sum(
        item.get("vision_status") == "failed" for item in remote_visual
    )
    visual_pending = sum(
        item.get("vision_status") == "pending" for item in remote_visual
    )
    visual_blocked = sum(
        item.get("vision_status")
        in {"no_key", "budget_blocked", "circuit_open"}
        for item in visual_today
    )
    click.echo(
        "vision_today:   "
        f"attempts={len(remote_visual)} ok={visual_ok} "
        f"failed={visual_failed} pending={visual_pending} blocked={visual_blocked}"
    )
    if visual_latest:
        latency = visual_latest.get("vision_latency_ms")
        latency_text = (
            f"{float(latency) / 1000:.1f}s"
            if isinstance(latency, (int, float))
            else "unknown"
        )
        click.echo(
            "vision_last:    "
            f"{_format_health_time(str(visual_latest.get('timestamp') or ''))} "
            f"status={visual_latest.get('vision_status') or 'unknown'} "
            f"error={visual_latest.get('vision_error_code') or 'none'} "
            f"latency={latency_text} "
            f"request={visual_latest.get('vision_request_id') or 'none'}"
        )
        try:
            deadline = parse_stored_timestamp(
                str(visual_latest.get("timestamp") or "")
            ) + timedelta(minutes=vision_interval)
            next_visual = (
                deadline.astimezone().strftime("%Y-%m-%d %H:%M:%S")
                if deadline > datetime.now().astimezone()
                else "eligible"
            )
        except (TypeError, ValueError):
            next_visual = "unknown"
    else:
        click.echo("vision_last:    none")
        next_visual = "eligible" if vision_enabled else "disabled"
    click.echo(f"vision_next:    {next_visual}")
    click.echo(
        "vision_gate:    "
        f"reason={vision_budget_diag.get('reason', 'unknown')} "
        f"circuit={vision_circuit_diag.get('status', 'closed')} "
        f"failures={vision_circuit_diag.get('consecutive_failures', 0)} "
        f"next_probe={vision_circuit_diag.get('next_probe_at') or 'none'}"
    )
    from aw_coach.ai.cost import PRICING
    vision_model = str(getattr(vision, "model", "") or "")
    vision_priced = (
        vision_model in PRICING
        or vision_model in getattr(config.cost, "model_pricing", {})
    )
    vision_tokens = sum(
        int(item.get("vision_input_tokens") or 0)
        + int(item.get("vision_output_tokens") or 0)
        for item in remote_visual
    )
    click.echo(
        f"cost:           ${total_cost:.2f}/${config.cost.monthly_budget_usd:.2f} "
        f"vision_cost={'priced' if vision_priced else 'unpriced'}"
        + (
            " override=enabled"
            if not vision_priced and getattr(vision, "allow_unpriced", False)
            else ""
        )
        + (" combined=partial" if vision_tokens and not vision_priced else "")
    )
    click.echo(
        "summary_prepare: "
        f"{float(summary_diag.get('duration_ms', 0)) / 1000:.1f}s "
        f"cache={summary_diag.get('cache_hits', 0)}/"
        f"{summary_diag.get('cache_misses', 0)} "
        f"remote={summary_diag.get('remote_classifications', 0)}"
    )
    click.echo(
        "hourly_classify: "
        f"{float(hourly_diag.get('duration_ms', 0)) / 1000:.1f}s "
        f"remote={hourly_diag.get('remote_classifications', 0)} "
        f"status={hourly_diag.get('status', 'unknown')}"
    )
    click.echo(
        "work_content:   "
        f"mode={work_content_diag.get('mode', 'unknown')} "
        f"reason={work_content_diag.get('reason', 'unknown')}"
    )
    counts = inbox_health["counts"]
    click.echo(
        "inbox:          "
        f"open={counts['open']} accepted={counts['accepted']} "
        f"dismissed={counts['dismissed']} expired={counts['expired']}"
    )
    click.echo(
        "oldest_open:    "
        + (
            format_local_timestamp(inbox_health["oldest_open"])
            if inbox_health["oldest_open"]
            else "none"
        )
    )
    message_counts = message_health["counts"]
    click.echo(
        "messages:       "
        f"unread={message_counts['unread']} read={message_counts['read']}"
    )
    click.echo(f"daily_insights: {insight_count}")
    if error_diag:
        error_detail = str(error_diag.get("error_detail") or "")
        click.echo(
            "scheduler_error: "
            f"{error_diag.get('failed_component', 'unknown')}/"
            f"{error_diag.get('error_type', 'unknown')} "
            f"count={error_diag.get('consecutive_failures', 0)}"
            f"{f' detail={error_detail}' if error_detail else ''}"
        )
    else:
        click.echo("scheduler_error: none")

    if recent_delivery:
        item = recent_delivery[0]
        click.echo(
            "last_delivery: "
            f"{format_local_timestamp(item['timestamp'])} "
            f"{item['kind']}/{item['channel']} {item['status']} "
            f"{item.get('reason') or ''}".rstrip()
        )
    else:
        click.echo("last_delivery: none")

    if recent_issue:
        click.echo(
            "last_issue:    "
            f"{format_local_timestamp(recent_issue['timestamp'])} "
            f"{recent_issue['kind']}/{recent_issue['channel']} "
            f"{recent_issue['status']} {recent_issue.get('reason') or ''}".rstrip()
        )
    else:
        click.echo("last_issue:    none")


def _format_health_time(value: Optional[str]) -> str:
    if not value or value == "unknown":
        return "unknown"
    try:
        return format_local_timestamp(value)
    except Exception:
        return value


@main.group()
def service() -> None:
    """Manage Windows Task Scheduler or Linux systemd autostart."""


@service.command("install")
def service_install() -> None:
    """Install aw-coach as a per-user autostart service."""
    from aw_coach.service_installer import ServiceError

    config = load_config()
    manager = _service_manager(config)
    try:
        manager.install()
    except ServiceError as e:
        raise click.ClickException(str(e)) from e
    click.echo("Installed aw-coach autostart service.")


@service.command("uninstall")
def service_uninstall() -> None:
    """Remove the aw-coach per-user autostart service."""
    from aw_coach.service_installer import ServiceError

    config = load_config()
    manager = _service_manager(config)
    try:
        manager.uninstall()
    except ServiceError as e:
        raise click.ClickException(str(e)) from e
    click.echo("Uninstalled aw-coach autostart service.")


@service.command("start")
def service_start() -> None:
    """Start the aw-coach background service."""
    from aw_coach.service_installer import ServiceError

    config = load_config()
    manager = _service_manager(config)
    try:
        manager.start()
    except ServiceError as e:
        raise click.ClickException(str(e)) from e
    click.echo("Started aw-coach service.")


@service.command("stop")
def service_stop() -> None:
    """Stop the aw-coach background service."""
    from aw_coach.service_installer import ServiceError

    config = load_config()
    manager = _service_manager(config)
    try:
        manager.stop()
    except ServiceError as e:
        raise click.ClickException(str(e)) from e
    click.echo("Stopped aw-coach service.")


@service.command("status")
def service_status() -> None:
    """Show aw-coach background service status."""
    from aw_coach.service_installer import ServiceError

    config = load_config()
    manager = _service_manager(config)
    try:
        status = manager.status()
    except ServiceError as e:
        raise click.ClickException(str(e)) from e

    click.echo(f"installed: {'yes' if status.installed else 'no'}")
    click.echo(f"state:     {status.state}")
    pids = ", ".join(str(pid) for pid in status.daemon_pids)
    click.echo(f"pids:      {pids or 'none'}")
    for label, path in _daemon_log_paths(Path(config.data_dir)):
        click.echo(f"{label}_log: {path}")


@service.command("logs")
@click.option("--lines", default=80, show_default=True, help="Number of lines per log file")
def service_logs(lines: int) -> None:
    """Tail aw-coach daemon logs."""
    config = load_config()
    for label, path in _daemon_log_paths(Path(config.data_dir)):
        click.echo(f"== {label}: {path} ==")
        click.echo(_tail_file(path, lines))


@main.command()
def cost() -> None:
    """View AI API cost usage."""
    config = load_config()
    from aw_coach.storage import Storage

    with Storage(config.db_path) as storage:
        total = storage.get_monthly_cost()
        breakdown = storage.get_cost_breakdown()
    budget = config.cost.monthly_budget_usd

    click.echo(f"  AI backend:   {config.ai.backend}")
    click.echo(f"  月度预算:     ${budget:.2f}")
    click.echo(f"  本月已用:     ${total:.2f} ({total/budget*100:.1f}%)" if budget > 0 else "")
    click.echo(f"  剩余:         ${budget - total:.2f}")

    if breakdown:
        click.echo()
        click.echo("  调用明细:")
        for op, cost_val in sorted(breakdown.items(), key=lambda x: -x[1]):
            click.echo(f"    {op:<20} ${cost_val:.4f}")
    elif config.ai.backend == "rule_only":
        click.echo()
        click.echo("  rule_only 模式无 API 调用。升级到 hybrid 启用 AI 增强。")


@main.command()
@click.option(
    "--last", "correct_last", is_flag=True, help="Correct the most recent classification"
)
@click.option("--time", "time_range", default=None, help="Time range to correct (e.g. 14:00-15:00)")
@click.option(
    "--interactive",
    "interactive",
    is_flag=True,
    help="Review low-confidence items interactively",
)
@click.option(
    "--review",
    "review",
    is_flag=True,
    help="Review low-confidence slices with confirm/skip/type prompts",
)
@click.argument("activity_type", required=False)
def correct(
    correct_last: bool,
    time_range: Optional[str],
    interactive: bool,
    review: bool,
    activity_type: Optional[str],
) -> None:
    """Correct AI classification results."""
    from aw_coach.storage import Storage

    config = load_config()

    from aw_coach.correction import VALID_ACTIVITY_TYPES

    valid_types = set(VALID_ACTIVITY_TYPES)
    with Storage(config.db_path) as storage:
        _run_correction(
            config,
            storage,
            valid_types,
            correct_last=correct_last,
            time_range=time_range,
            interactive=interactive,
            review=review,
            activity_type=activity_type,
        )


def _run_correction(
    config: Config,
    storage,
    valid_types: set[str],
    *,
    correct_last: bool,
    time_range: Optional[str],
    interactive: bool,
    review: bool,
    activity_type: Optional[str],
) -> None:

    if review or interactive:
        _correct_review(config, storage, valid_types, include_all=interactive)
        return

    if not activity_type:
        click.echo("Usage: aw-coach correct --last <type>")
        click.echo("       aw-coach correct --time 14:00-15:00 <type>")
        click.echo("       aw-coach correct --review")
        click.echo("       aw-coach correct --interactive")
        click.echo()
        click.echo("Types: " + ", ".join(sorted(valid_types)))
        return

    if activity_type not in valid_types:
        raise click.BadParameter(
            f"Invalid type '{activity_type}'. Must be one of: "
            f"{', '.join(sorted(valid_types))}",
            param_hint="activity_type",
        )

    if correct_last:
        try:
            latest = _latest_classification()
        except Exception as e:
            raise click.ClickException(f"Could not read latest activity: {e}") from e
        if latest is None:
            click.echo("No recent activity found to correct.")
            return

        latest_slice, latest_rule = latest
        storage.add_correction(
            timestamp=latest_slice.start.isoformat(),
            app=latest_slice.primary_app,
            title=latest_slice.primary_title,
            original_type=latest_rule.activity_type,
            corrected_type=activity_type,
        )
        click.echo(
            f"✅ Correction stored: {latest_slice.primary_app} "
            f"({latest_rule.activity_type}) → {activity_type}"
        )
        click.echo("   (Stored for future rule generation. Past reports unchanged.)")
    elif time_range:
        try:
            start, end = _parse_time_range(time_range)
            items = _classifications_for_range(start, end)
        except Exception as e:
            raise click.ClickException(
                f"Could not read activity for {time_range}: {e}"
            ) from e

        if not items:
            click.echo(f"No activity found in {time_range}.")
            return

        for s, r in items:
            storage.add_correction(
                timestamp=max(s.start, start).isoformat(),
                app=s.primary_app,
                title=s.primary_title,
                original_type=r.activity_type,
                corrected_type=activity_type,
            )

        click.echo(f"✅ {len(items)} correction(s) stored: {time_range} → {activity_type}")
        click.echo("   (Stored for future rule generation. Past reports unchanged.)")
    else:
        click.echo("Specify --last, --time, or --interactive. See `aw-coach correct --help`.")
        return

    # Show correction stats
    counts = storage.get_correction_counts()
    total_corrections = sum(counts.values())
    click.echo(f"📊 Total corrections: {total_corrections}")
    if total_corrections >= 3:
        click.echo("💡 Run `aw-coach rule-suggest` to generate rules from corrections.")


def _latest_classification():
    """Return the most recent non-AFK slice and current rule classification."""
    from aw_coach.collector import DataCollector
    from aw_coach.rules.engine import RuleEngine

    collector = DataCollector()
    start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    slices = [s for s in collector.fetch_range(start, datetime.now()) if not s.is_afk]
    if not slices:
        return None

    latest_slice = max(slices, key=lambda s: s.end)
    engine = RuleEngine.with_all_rules()
    latest_rule = engine.classify(
        latest_slice.primary_app,
        latest_slice.primary_title,
        latest_slice.web_url,
    )
    return latest_slice, latest_rule


def _parse_time_range(time_range: str):
    """Parse a same-day HH:MM-HH:MM range, allowing ranges that cross midnight."""
    if "-" not in time_range:
        raise ValueError("expected format HH:MM-HH:MM")

    raw_start, raw_end = [part.strip() for part in time_range.split("-", 1)]
    start_time = datetime.strptime(raw_start, "%H:%M").time()
    end_time = datetime.strptime(raw_end, "%H:%M").time()

    start = datetime.combine(date_type.today(), start_time)
    end = datetime.combine(date_type.today(), end_time)
    if end <= start:
        end += timedelta(days=1)
    return start, end


def _classifications_for_range(start: datetime, end: datetime):
    """Return non-AFK slices in a time range with their current rule classification."""
    from aw_coach.collector import DataCollector
    from aw_coach.rules.engine import RuleEngine

    collector = DataCollector()
    slices = [
        s
        for s in collector.fetch_range(start, end)
        if not s.is_afk and s.end > start and s.start < end
    ]
    if not slices:
        return []

    engine = RuleEngine.with_all_rules()
    return [
        (s, engine.classify(s.primary_app, s.primary_title, s.web_url))
        for s in slices
    ]


def _correct_review(
    config: Config,
    storage,
    valid_types: set,
    include_all: bool = False,
) -> None:
    """Review classifications and store user corrections."""
    from aw_coach.collector import DataCollector
    from aw_coach.correction import resolve_type
    from aw_coach.rules.engine import RuleEngine

    engine = RuleEngine.with_builtin_rules()
    try:
        collector = DataCollector()
    except Exception as e:
        raise click.ClickException(f"Could not connect to ActivityWatch: {e}") from e

    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    slices = collector.fetch_range(today, datetime.now())
    if not slices:
        click.echo("No data today to review.")
        return

    review_items = []
    for s in slices:
        r = engine.classify(s.primary_app, s.primary_title, s.web_url)
        if include_all or r.confidence < 0.70 or r.activity_type == "unknown":
            review_items.append((s, r))

    if not review_items:
        click.echo("✅ All today's classifications are confident. Nothing to review.")
        return

    label = "items" if include_all else "low-confidence item(s)"
    click.echo(f"Found {len(review_items)} {label}:\n")
    corrected = 0

    for i, (s, r) in enumerate(review_items[:30], 1):
        start = s.start.strftime("%H:%M")
        end = s.end.strftime("%H:%M")
        click.echo(
            f"  [{i}] {start}-{end}  app={s.primary_app}  "
            f'title="{s.primary_title[:50]}"'
        )
        click.echo(
            f"       current: {r.activity_type} "
            f"({r.method}, confidence {r.confidence:.2f})"
        )
        response = click.prompt(
            "       looks correct? [Y]es / [n]o / [s]kip / TYPE",
            default="y",
        ).strip().lower()

        if response in {"y", "yes", ""}:
            continue
        if response in {"s", "skip"}:
            continue
        if response in {"n", "no"}:
            shortcuts = " ".join(f"[{t[0]}]{t[1:]}" for t in sorted(valid_types))
            response = click.prompt(f"       correct type? ({shortcuts})").strip().lower()

        chosen = resolve_type(response, valid_types)
        if chosen is None:
            click.echo(f"       invalid type '{response}', skipped.")
            continue

        storage.add_correction(
            timestamp=s.start.isoformat(),
            app=s.primary_app,
            title=s.primary_title,
            original_type=r.activity_type,
            corrected_type=chosen,
        )
        corrected += 1
        click.echo(f"       saved: {r.activity_type} → {chosen}")

    click.echo(f"\n✅ Saved {corrected} correction(s).")
    counts = storage.get_correction_counts()
    if sum(counts.values()) >= 3:
        click.echo("💡 Run `aw-coach rule-suggest` to generate rules.")


@main.command()
@click.option("--port", default=5601, show_default=True, help="Local server port")
@click.option("--open/--no-open", "open_browser", default=True, help="Open browser automatically")
@click.argument("date", default="today")
def serve(port: int, open_browser: bool, date: str) -> None:
    """Start the unified visual timeline dashboard and correction API."""
    import time
    import webbrowser

    config = load_config()
    target = _parse_date(date)

    from aw_coach.web.server import InteractiveReportServer

    try:
        server = InteractiveReportServer(config, target, port=port)
        server.start()
    except Exception as e:
        raise click.ClickException(f"Could not start dashboard server: {e}") from e

    click.echo("AI Coach 视觉工作台已启动")
    click.echo(f"统一入口: {server.bootstrap_url}")
    click.echo(f"旧版回退: {server.url}legacy.html（需使用同一浏览器会话）")
    click.echo("纠错接口仅接受已认证页面发起的同源请求。")
    click.echo("提示: 工作阶段、视觉证据、纠错、行动中心和日报均在此入口中。")
    click.echo("找回入口: aw-coach url（令牌已消费或更换浏览器时使用）")
    click.echo("停止服务: Ctrl+C")
    if open_browser:
        webbrowser.open(server.bootstrap_url)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        server.stop()
        click.echo("\nAI Coach Web stopped.")


@main.command()
def url() -> None:
    """Print the current dashboard entry URL.

    The bootstrap token is single-use; the file always holds the freshest
    one while serve is running.
    """
    config = load_config()
    discovery = Path(config.data_dir) / ".serve-url"
    try:
        entry = discovery.read_text(encoding="utf-8").strip()
    except OSError:
        entry = ""
    if not entry:
        raise click.ClickException("serve 未在运行，请先执行 aw-coach serve。")
    click.echo(entry)


@main.command()
def calibrate() -> None:
    """Scan recent activity and classify unknown apps interactively."""
    config = load_config()
    _run_calibrate(config)


def _run_calibrate(config: Config) -> None:
    """Scan recent activity and classify unknown apps interactively."""
    import yaml

    from aw_coach.collector import DataCollector
    from aw_coach.rules.engine import RuleEngine

    engine = RuleEngine.with_all_rules()

    try:
        collector = DataCollector()
    except Exception as e:
        raise click.ClickException(f"Could not connect to ActivityWatch: {e}") from e

    # Fetch last 7 days
    week_ago = datetime.now() - timedelta(days=7)
    slices = collector.fetch_range(week_ago, datetime.now())
    if not slices:
        click.echo("No data available. Run ActivityWatch for a while first.")
        return

    # Find unknown apps (deduplicate)
    unknown_apps: dict = {}  # app -> total_duration
    for s in slices:
        if s.is_afk:
            continue
        r = engine.classify(s.primary_app, s.primary_title, s.web_url)
        if r.activity_type == "unknown":
            app = s.primary_app
            unknown_apps[app] = unknown_apps.get(app, 0) + s.duration

    if not unknown_apps:
        click.echo("✅ All apps recognized! No calibration needed.")
        return

    # Sort by time spent (most used unknown apps first)
    sorted_apps = sorted(unknown_apps.items(), key=lambda x: -x[1])

    valid_types = [
        "programming",
        "writing",
        "meeting",
        "research",
        "design",
        "entertainment",
        "admin",
        "social",
    ]
    type_shortcuts = {t[0]: t for t in valid_types}

    click.echo(f"Found {len(sorted_apps)} unrecognized app(s):\n")
    new_rules = []

    for app, duration in sorted_apps[:15]:
        hours = duration / 3600
        click.echo(f"  {app} ({hours:.1f}h total)")
        shortcuts = " ".join(f"[{t[0]}]{t[1:]}" for t in valid_types)
        response = click.prompt(
            f"    classify as? ({shortcuts} / [s]kip)", default="s"
        )

        if response.lower() == "s":
            continue

        chosen = type_shortcuts.get(response.lower(), response.lower())
        if chosen in valid_types:
            from aw_coach.rules.engine import DEFAULT_WEIGHTS
            new_rules.append({
                "name": f"user_{app.lower().replace(' ', '_')}",
                "match_apps": [app],
                "default_type": chosen,
                "confidence": 0.85,
                "weight": DEFAULT_WEIGHTS.get(chosen, 0.0),
            })

    if not new_rules:
        click.echo("\nNo apps classified. Run again anytime with `aw-coach calibrate`.")
        return

    # Write rules
    rules_dir = config.data_dir / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)
    user_rules_path = rules_dir / "user.yml"

    existing_rules = []
    if user_rules_path.exists():
        data = yaml.safe_load(user_rules_path.read_text()) or {}
        existing_rules = data.get("rules", [])

    existing_rules.extend(new_rules)
    user_rules_path.write_text(
        yaml.dump({"rules": existing_rules}, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    click.echo(f"\n✅ {len(new_rules)} rule(s) saved to {user_rules_path}")
    click.echo("Rules take effect immediately on next analysis.")


@main.command()
@click.option("--from", "from_date", required=True, help="Start date (YYYY-MM-DD)")
@click.option("--to", "to_date", default=None, help="End date (default: today)")
def reclassify(from_date: str, to_date: Optional[str]) -> None:
    """Re-analyze historical data with current rules."""
    from aw_coach.analyzer import PatternAnalyzer
    from aw_coach.collector import DataCollector
    from aw_coach.report import ReportGenerator
    from aw_coach.reports.documents import build_daily_facts
    from aw_coach.reports.service import ReportService
    from aw_coach.rules.engine import RuleEngine
    from aw_coach.storage import Storage

    config = load_config()
    engine = RuleEngine.with_all_rules()
    analyzer = PatternAnalyzer(config.analysis)
    reporter = ReportGenerator(config)

    start = _parse_date(from_date)
    end = _parse_date(to_date) if to_date else date_type.today()
    if end < start:
        raise click.BadParameter("must not be earlier than --from", param_hint="--to")

    try:
        collector = DataCollector()
    except Exception as e:
        raise click.ClickException(f"Could not connect to ActivityWatch: {e}") from e

    click.echo(f"Reclassifying {from_date} → {end.isoformat()} with latest rules...")
    total_days = 0
    total_slices = 0

    try:
        report_storage: Optional[Storage] = Storage(config.db_path)
    except Exception as error:
        # Older call sites allowed reclassify to run without a database; keep
        # that fallback, but make it loud because disk exports then drift from
        # the canonical report store and human-edit protection cannot apply.
        logger.warning("Report store unavailable; falling back to file-only export")
        click.echo(
            f"[WARNING] report database unavailable ({error}); "
            "reports are written to disk only.",
            err=True,
        )
        report_storage = None

    def _save_reclassified_report(current: date_type, analysis, report_text: str) -> None:
        if report_storage is None:
            reports_dir = config.reports_dir / "daily"
            reports_dir.mkdir(parents=True, exist_ok=True)
            report_path = reports_dir / f"{current.isoformat()}.md"
            report_path.write_text(report_text, encoding="utf-8")
            return
        service = ReportService(config, report_storage)
        fact_payload = [fact.to_dict() for fact in build_daily_facts(analysis)]
        fingerprint = hashlib.sha256(
            json.dumps(fact_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        # Import any legacy Markdown report first so edited content keeps its
        # protection; the regenerated version then lands as a candidate.
        service.get("daily", current)
        document = service.save_generated(
            kind="daily",
            period_start=current,
            content_md=report_text,
            facts=fact_payload,
            source_fingerprint=fingerprint,
        )
        if document.get("update_available"):
            click.echo(
                f"  {current.isoformat()}: edited report preserved; "
                "regenerated version retained as candidate.",
                err=True,
            )

    try:
        current = start
        while current <= end:
            day_start = datetime.combine(current, datetime.min.time())
            day_end = datetime.combine(current, datetime.max.time())
            slices = collector.fetch_range(day_start, day_end)

            if slices:
                rules = [engine.classify(s.primary_app, s.primary_title, s.web_url) for s in slices]
                if config.tasks.enabled:
                    from aw_coach.task_signals import annotate_task_slices

                    annotate_task_slices(slices, rules, config.tasks)
                analysis = analyzer.analyze(slices, rules)

                # Save updated report
                report_text = reporter.generate_daily(current, analysis)
                _save_reclassified_report(current, analysis, report_text)

                total_days += 1
                total_slices += len(slices)
                click.echo(
                    f"  {current.isoformat()}: {len(slices)} slices, "
                    f"focus={analysis.focus_score}"
                )

            current += timedelta(days=1)
    finally:
        if report_storage is not None:
            report_storage.close()

    click.echo(f"\n✅ Reclassified {total_days} day(s), {total_slices} slices total.")
    click.echo("Reports updated in ~/.local/share/activitywatch/aw-watcher-ai-coach/reports/daily/")


@main.command("repair-history")
@click.option("--from", "from_date", required=True, help="Start date (YYYY-MM-DD)")
@click.option("--to", "to_date", default=None, help="End date (default: --from)")
@click.option(
    "--apply",
    "apply_changes",
    is_flag=True,
    help="Apply the repair (default is a read-only dry run)",
)
@click.option("--include-today", is_flag=True)
def repair_history(
    from_date: str,
    to_date: Optional[str],
    apply_changes: bool,
    include_today: bool,
) -> None:
    """Rebuild past task ledgers and reports from raw ActivityWatch data."""
    from aw_coach.collector import DataCollector, _local_to_utc
    from aw_coach.daily_insights import generate_daily_insights
    from aw_coach.day_snapshot import build_day_snapshot
    from aw_coach.report import ReportGenerator, generate_html_dashboard
    from aw_coach.reports.documents import build_daily_facts
    from aw_coach.reports.service import ReportService
    from aw_coach.storage import Storage

    start = _parse_date(from_date)
    end = _parse_date(to_date) if to_date else start
    if end < start:
        raise click.BadParameter("must not be earlier than --from", param_hint="--to")
    if end > date_type.today() or (end == date_type.today() and not include_today):
        raise click.BadParameter(
            "future dates cannot be repaired; pass --include-today for today",
            param_hint="--to" if to_date else "--from",
        )
    if apply_changes and end == date_type.today():
        active = subprocess.run(
            ["systemctl", "--user", "is-active", "--quiet", "aw-coach.service"],
            check=False,
        ).returncode == 0
        if active:
            raise click.ClickException(
                "Stop aw-coach.service before applying a repair that includes today."
            )

    config = load_config()
    try:
        collector = DataCollector()
    except Exception as error:
        raise click.ClickException(
            f"Could not connect to ActivityWatch: {error}"
        ) from error

    snapshots = []
    try:
        storage_context = Storage(config.db_path, readonly=not apply_changes)
    except FileNotFoundError as error:
        raise click.ClickException(str(error)) from error

    with storage_context as storage:
        current = start
        while current <= end:
            snapshot = build_day_snapshot(
                current,
                config,
                collector=collector,
                storage=storage,
            )
            snapshots.append(snapshot)
            old_task_hours = sum(
                float(row.get("total_sec") or 0.0)
                for row in storage.get_task_session_summary(current.isoformat())
            ) / 3600
            assigned_hours = sum(
                hours
                for label, hours in snapshot.task_breakdown.items()
                if label != "未归属任务"
            )
            invariant_delta = abs(
                sum(snapshot.task_breakdown.values())
                - snapshot.analysis.effective_hours
            )
            click.echo(
                f"{current.isoformat()}  old_task={old_task_hours:.2f}h  "
                f"new_effective={snapshot.analysis.effective_hours:.2f}h  "
                f"assigned={assigned_hours:.2f}h  "
                f"focus_v2={snapshot.analysis.focus_score}  "
                f"activity_switches={snapshot.analysis.switch_count}  "
                f"task_switches={snapshot.analysis.task_switch_count}  "
                f"invariant_delta={invariant_delta * 3600:.1f}s"
            )
            if invariant_delta > 1 / 3600:
                raise click.ClickException(
                    f"{current.isoformat()} task/effective invariant exceeded 1 second"
                )
            current += timedelta(days=1)

        if not apply_changes:
            click.echo(
                f"Dry run complete: {len(snapshots)} day(s); no repair data was written."
            )
            return

        usable = []
        for snap in snapshots:
            if not snap.slices or (
                not snap.task_sessions
                and storage.get_task_sessions_for_day(snap.target.isoformat())
            ):
                click.echo(f"{snap.target}: 重放数据不足，保留原任务账本与日报。")
                continue
            usable.append(snap)
        snapshots = usable
        if not snapshots:
            return
        backup = storage.create_backup(
            f"repair-history-{start.isoformat()}-{end.isoformat()}"
        )
        click.echo(f"SQLite backup: {backup}")
        reporter = ReportGenerator(config)
        report_service = ReportService(config, storage)
        for snapshot in snapshots:
            day = snapshot.target.isoformat()
            storage.replace_task_sessions_for_day(
                day, snapshot.task_sessions,
                allow_active=snapshot.target == date_type.today(),
            )
            storage.delete_daily_insights(day)
            insights = generate_daily_insights(
                snapshot.target,
                storage,
                snapshot.analysis,
            )
            for insight in insights:
                insight.source_fingerprint = snapshot.source_fingerprint
            if insights:
                storage.save_daily_insights(day, cast(List[object], insights))
            insight_rows = storage.get_daily_insights(day)

            report_text = reporter.generate_daily(
                snapshot.target,
                snapshot.analysis,
                use_ai=False,
                project_breakdown=snapshot.project_breakdown,
                inbox_items=snapshot.inbox_items[:10],
                daily_insights=insight_rows,
                visual_events=snapshot.visual_events,
            )
            # Save through the canonical report store so the database and the
            # Markdown export stay in sync; human-edited reports keep their
            # content and get the repaired version as a candidate revision.
            report_service.get("daily", snapshot.target)
            document = report_service.save_generated(
                kind="daily",
                period_start=snapshot.target,
                content_md=report_text,
                facts=[
                    fact.to_dict()
                    for fact in build_daily_facts(
                        snapshot.analysis,
                        project_breakdown=snapshot.project_breakdown,
                        daily_insights=insight_rows,
                    )
                ],
                source_fingerprint=snapshot.source_fingerprint,
            )
            report_path = report_service.export_path("daily", snapshot.target)
            if document.get("update_available"):
                click.echo(
                    f"  {day}: edited report preserved; repaired version "
                    "retained as candidate.",
                    err=True,
                )
            generate_html_dashboard(
                config,
                snapshot.target,
                snapshot.analysis,
                snapshot.slices,
                snapshot.rules,
            )
            _upsert_repair_daily_event(
                collector,
                snapshot,
                report_path,
                _local_to_utc,
            )
            _replace_repair_hourly_events(collector, snapshot, config, _local_to_utc)
            storage.set_scheduler_state(
                f"daily_report_state:{day}",
                json.dumps(
                    {
                        "status": "final",
                        "source_fingerprint": snapshot.source_fingerprint,
                        "generated_at": datetime.now().astimezone().isoformat(),
                        "delivered": True,
                        "repaired": True,
                    },
                    ensure_ascii=False,
                ),
            )
            click.echo(f"  applied {day}")

    click.echo(f"Repair complete: {len(snapshots)} day(s).")


def _replace_repair_hourly_events(collector, snapshot, config: Config, to_utc) -> None:
    """Replace stale and partial hourly coach events for a repaired day."""
    from dataclasses import replace

    from aw_core.models import Event

    from aw_coach.analyzer import ANALYSIS_SCHEMA_VERSION, PatternAnalyzer

    if not hasattr(collector, "client"):
        return

    slice_timezone = next(
        (item.start.tzinfo for item in snapshot.slices if item.start.tzinfo is not None),
        None,
    )
    day_start = datetime.combine(snapshot.target, datetime.min.time()).replace(
        tzinfo=slice_timezone
    )
    range_end = (
        datetime.now(slice_timezone)
        if snapshot.target == date_type.today()
        else day_start + timedelta(days=1)
    )
    bucket_id = f"ai-coach_{collector.hostname}"
    for item in collector.client.get_events(
        bucket_id, start=to_utc(day_start), end=to_utc(range_end)
    ):
        if (
            (getattr(item, "data", {}) or {}).get("type") == "hourly_analysis"
            and getattr(item, "id", None) is not None
        ):
            collector.client.delete_event(bucket_id, item.id)

    analyzer = PatternAnalyzer(config.analysis)
    hour_start = day_start
    while hour_start < range_end:
        hour_end = min(hour_start + timedelta(hours=1), range_end)
        slices = []
        rules = []
        for item, rule in zip(snapshot.slices, snapshot.rules):
            start = max(item.start, hour_start)
            end = min(item.end, hour_end)
            if end <= start:
                continue
            slices.append(replace(
                item, start=start, end=end,
                duration=(end - start).total_seconds(),
            ))
            rules.append(rule)
        if slices:
            analysis = analyzer.analyze(slices, rules)
            dominant = max(
                analysis.activity_breakdown,
                key=lambda key: analysis.activity_breakdown[key],
                default="unknown",
            )
            collector.client.insert_event(bucket_id, Event(
                timestamp=to_utc(hour_start),
                duration=timedelta(seconds=(hour_end - hour_start).total_seconds()),
                data={
                    "schema_version": ANALYSIS_SCHEMA_VERSION,
                    "type": "hourly_analysis",
                    "period_start": hour_start.isoformat(),
                    "period_end": hour_end.isoformat(),
                    "activity_type": dominant,
                    "classification_method": "repair_replay",
                    "focus_score": analysis.focus_score,
                    "switch_count": analysis.switch_count,
                    "task_switch_count": analysis.task_switch_count,
                    "analysis_version": analysis.analysis_version,
                    "task_coverage": round(analysis.task_coverage, 3),
                    "focus_confidence": analysis.focus_confidence,
                    "focus_switch_source": analysis.focus_switch_source,
                    "effective_hours": round(analysis.effective_hours, 3),
                    "deep_work_hours": round(analysis.deep_work_hours, 3),
                    "productivity_score": analysis.productivity_score,
                    "activity_breakdown": analysis.activity_breakdown,
                    "task_breakdown": analysis.task_breakdown,
                    "task_deep_work_breakdown": analysis.task_deep_work_breakdown,
                },
            ))
        hour_start = hour_end


def _upsert_repair_daily_event(collector, snapshot, report_path: Path, to_utc) -> None:
    from aw_core.models import Event

    day = snapshot.target
    bucket_id = f"ai-coach_{collector.hostname}"
    start = datetime.combine(day, datetime.min.time())
    end = datetime.combine(day, datetime.max.time())
    try:
        buckets = collector.client.get_buckets()
        if bucket_id not in buckets:
            collector.client.create_bucket(
                bucket_id,
                type="ai-coach-analysis",
                client="aw-watcher-ai-coach",
                hostname=collector.hostname,
            )
        for existing in collector.client.get_events(
            bucket_id, start=to_utc(start), end=to_utc(end)
        ):
            data = getattr(existing, "data", {}) or {}
            if (
                data.get("type") == "daily_report"
                and data.get("report_date") == day.isoformat()
                and getattr(existing, "id", None) is not None
            ):
                collector.client.delete_event(bucket_id, existing.id)
        analysis = snapshot.analysis
        collector.client.insert_event(
            bucket_id,
            Event(
                timestamp=to_utc(start),
                duration=timedelta(0),
                data={
                    "schema_version": analysis.analysis_version,
                    "type": "daily_report",
                    "report_date": day.isoformat(),
                    "report_path": str(report_path),
                    "report_status": "final",
                    "source_fingerprint": snapshot.source_fingerprint,
                    "total_hours": round(analysis.total_hours, 2),
                    "effective_hours": round(analysis.effective_hours, 2),
                    "deep_work_hours": round(analysis.deep_work_hours, 2),
                    "focus_score": analysis.focus_score,
                    "switch_count": analysis.switch_count,
                    "task_switch_count": analysis.task_switch_count,
                    "analysis_version": analysis.analysis_version,
                    "task_coverage": round(analysis.task_coverage, 3),
                    "focus_confidence": analysis.focus_confidence,
                    "focus_switch_source": analysis.focus_switch_source,
                },
            ),
        )
    except Exception as error:
        raise click.ClickException(
            f"Failed to replace ActivityWatch report event for {day}: {error}"
        ) from error


@main.group()
def inbox() -> None:
    """View and manage agent inbox items."""


@inbox.command("list")
@click.option("--all", "show_all", is_flag=True, help="Include resolved items")
@click.option("--limit", default=20, show_default=True)
def inbox_list(show_all: bool, limit: int) -> None:
    """List inbox messages from the background agent."""
    from aw_coach.storage import Storage

    config = load_config()
    with Storage(config.db_path) as storage:
        if show_all:
            items = storage.get_inbox_items(
                limit=limit,
                statuses=["open", "accepted", "dismissed", "expired"],
            )
        else:
            items = storage.get_inbox_items(limit=limit)

    if not items:
        click.echo("Inbox 为空。")
        return

    for item in items:
        status = item.get("status", "open")
        click.echo(
            f"[{item['id']}] {format_local_timestamp(item['timestamp'])} "
            f"| {item['signal_type']} "
            f"| sev={item['severity']:.1f} | {status}"
        )
        if item.get("evidence"):
            click.echo(f"    {item['evidence']}")
        if item.get("reason"):
            click.echo(f"    ({item['reason']})")


@inbox.command("dismiss")
@click.argument("item_id", type=int)
def inbox_dismiss(item_id: int) -> None:
    """Dismiss an inbox item by id."""
    from aw_coach.storage import Storage

    config = load_config()
    with Storage(config.db_path) as storage:
        item = storage.get_inbox_item(item_id)
        if item is None:
            raise click.ClickException(f"Inbox item {item_id} not found")
        result = storage.resolve_inbox_item(item_id, "dismissed")
        if result == "conflict":
            raise click.ClickException(
                f"Inbox item {item_id} is already {item.get('status')}"
            )
    click.echo(f"已忽略 inbox #{item_id}")


@inbox.command("accept")
@click.argument("item_id", type=int)
def inbox_accept(item_id: int) -> None:
    """Accept an inbox item by id."""
    from aw_coach.storage import Storage

    config = load_config()
    with Storage(config.db_path) as storage:
        item = storage.get_inbox_item(item_id)
        if item is None:
            raise click.ClickException(f"Inbox item {item_id} not found")
        result = storage.resolve_inbox_item(item_id, "accepted")
        if result == "conflict":
            raise click.ClickException(
                f"Inbox item {item_id} is already {item.get('status')}"
            )
    click.echo(f"已确认 inbox #{item_id}: {item.get('evidence', '')}")


@inbox.command("archive-all")
@click.option("--yes", "confirmed", is_flag=True, help="Skip confirmation")
def inbox_archive_all(confirmed: bool) -> None:
    """Archive every currently open inbox item."""
    from aw_coach.storage import Storage

    if not confirmed:
        click.confirm("归档全部开放 inbox 项？", abort=True)
    config = load_config()
    with Storage(config.db_path) as storage:
        count = storage.archive_open_inbox_items()
    click.echo(f"已归档 {count} 条开放 inbox 项。")


@main.group()
def messages() -> None:
    """View informational coach messages."""


@messages.command("list")
@click.option("--unread", "unread_only", is_flag=True, help="Show unread only")
@click.option("--limit", default=20, show_default=True)
def messages_list(unread_only: bool, limit: int) -> None:
    """List recent informational messages."""
    from aw_coach.storage import Storage

    config = load_config()
    with Storage(config.db_path) as storage:
        items = storage.get_messages(
            limit=limit,
            statuses=["unread"] if unread_only else ["unread", "read"],
        )
    if not items:
        click.echo("消息流为空。")
        return
    for item in items:
        click.echo(
            f"[{item['id']}] {format_local_timestamp(item['timestamp'])} "
            f"| {item['kind']} | {item['status']} | {item['title']}"
        )
        if item.get("body"):
            click.echo(f"    {item['body']}")


@messages.command("read")
@click.argument("message_id", type=click.IntRange(min=1))
def messages_read(message_id: int) -> None:
    """Mark one informational message as read."""
    from aw_coach.storage import Storage

    config = load_config()
    with Storage(config.db_path) as storage:
        updated = storage.mark_messages_read([message_id])
    if not updated:
        click.echo(f"消息 #{message_id} 已读或不存在。")
        return
    click.echo(f"已将消息 #{message_id} 标记为已读。")


@messages.command("read-all")
def messages_read_all() -> None:
    """Mark all informational messages as read."""
    from aw_coach.storage import Storage

    config = load_config()
    with Storage(config.db_path) as storage:
        updated = storage.mark_messages_read(all_messages=True)
    click.echo(f"已将 {updated} 条消息标记为已读。")


@main.group()
def task() -> None:
    """Task perception: list, confirm, and set daily goals."""


@task.command("list")
@click.option("--date", "target_date", default="today")
def task_list(target_date: str) -> None:
    """List task sessions for a day."""
    from aw_coach.storage import Storage

    config = load_config()
    target = _parse_date(target_date)
    with Storage(config.db_path) as storage:
        rows = storage.get_task_session_summary(target.isoformat())
        if not rows:
            rows = storage.get_task_daily_summary(target.isoformat())
    if not rows:
        click.echo(f"{target.isoformat()} 暂无任务汇总。")
        return
    click.echo(f"任务分布 — {target.isoformat()}")
    for row in rows:
        hours = row["total_sec"] / 3600
        click.echo(f"  {row['label']:<28} {hours:>5.1f}h  ({row['task_id']})")


@task.command("timeline")
@click.argument("date", default="today")
def task_timeline(date: str) -> None:
    """Show the authoritative task timeline for a day."""
    from aw_coach.storage import Storage

    config = load_config()
    target = _parse_date(date)
    with Storage(config.db_path) as storage:
        rows = storage.get_task_timeline(target.isoformat())
    if not rows:
        click.echo(f"{target.isoformat()} 暂无任务时间轴。")
        return
    click.echo(f"任务时间轴 — {target.isoformat()}")
    for row in rows:
        start = _task_time(row.get("started_at"))
        end = _task_time(row.get("ended_at"))
        hours = _format_task_hours(float(row.get("accumulated_sec") or 0.0))
        confidence = float(row.get("confidence") or 0.0)
        outcome = row.get("outcome") or "unknown"
        click.echo(
            f"  {start}-{end}  {hours:>5}  "
            f"{row.get('label') or row.get('task_id')} "
            f"[{outcome}, conf={confidence:.2f}]"
        )


@task.command("content")
@click.argument("date", default="today")
@click.option("--rebuild", is_flag=True, help="Rebuild from current screenshot events")
@click.option("--json", "as_json", is_flag=True, help="Output machine-readable JSON")
def task_content(date: str, rebuild: bool, as_json: bool) -> None:
    """Show concrete work-content blocks for a day."""
    from aw_coach.storage import Storage
    from aw_coach.work_content_pipeline import get_or_generate_work_content

    config = load_config()
    target = _parse_date(date)
    with Storage(config.db_path) as storage:
        rows = get_or_generate_work_content(
            storage, target, config=config, rebuild=rebuild
        )
    if as_json:
        click.echo(json.dumps(rows, ensure_ascii=False))
        return
    if not rows:
        click.echo(f"{target.isoformat()} 暂无主要工作内容。")
        return
    click.echo(f"主要工作内容 — {target.isoformat()}")
    for row in rows:
        start = _task_time(row.get("started_at"))
        end = _task_time(row.get("ended_at"))
        project = f" [{row['project']}]" if row.get("project") else ""
        click.echo(f"  {start}-{end}  {row.get('summary') or row.get('title')}{project}")
        if row.get("next_step"):
            click.echo(f"    下一步: {row['next_step']}")


@task.command("explain")
@click.argument("date", default="today")
def task_explain(date: str) -> None:
    """Explain task sessions with evidence and source signals."""
    from aw_coach.storage import Storage

    config = load_config()
    target = _parse_date(date)
    with Storage(config.db_path) as storage:
        rows = storage.get_task_timeline(target.isoformat())
    if not rows:
        click.echo(f"{target.isoformat()} 暂无任务证据。")
        return
    click.echo(f"任务解释 — {target.isoformat()}")
    for row in rows:
        start = _task_time(row.get("started_at"))
        end = _task_time(row.get("ended_at"))
        hours = _format_task_hours(float(row.get("accumulated_sec") or 0.0))
        click.echo(
            f"\n{start}-{end}  {hours}  "
            f"{row.get('label') or row.get('task_id')} ({row.get('task_id')})"
        )
        click.echo(
            f"  outcome={row.get('outcome')} "
            f"confidence={float(row.get('confidence') or 0.0):.2f} "
            f"uid={row.get('session_uid')}"
        )
        source = row.get("source") or {}
        if source:
            bits = [
                f"{key}={value}"
                for key, value in source.items()
                if value not in (None, "")
            ]
            if bits:
                click.echo("  source: " + "; ".join(bits[:8]))
        evidence = row.get("evidence") or []
        if evidence:
            rendered = []
            for item in evidence[:8]:
                if not isinstance(item, dict):
                    continue
                rendered.append(
                    f"{item.get('source')}={item.get('value')}"
                    f"({float(item.get('confidence') or 0.0):.2f})"
                )
            if rendered:
                click.echo("  evidence: " + "; ".join(rendered))


@task.command("rebuild")
@click.option("--apply", "apply_changes", is_flag=True, help="Write rebuilt sessions")
@click.argument("date", default="today")
def task_rebuild(apply_changes: bool, date: str) -> None:
    """Rebuild task sessions for a day from raw ActivityWatch slices."""
    from aw_coach.storage import Storage

    config = load_config()
    target = _parse_date(date)
    try:
        slices, _rules, sessions = _collect_task_replay(target, config)
    except Exception as e:
        raise click.ClickException(str(e)) from e

    click.echo(
        f"{target.isoformat()} replay: "
        f"{len(slices)} slice(s), {len(sessions)} task session(s)"
    )
    for session in sessions:
        start = session.started_at.strftime("%H:%M")
        end = session.ended_at.strftime("%H:%M") if session.ended_at else "--:--"
        click.echo(
            f"  {start}-{end}  {_format_task_hours(session.accumulated_sec):>5}  "
            f"{session.label} [{session.outcome}, conf={session.confidence:.2f}]"
        )

    if not apply_changes:
        click.echo("Dry-run only. Use --apply to replace stored sessions for this day.")
        return

    if not sessions:
        click.echo("未重建出可靠会话，保留原任务账本。")
        return
    with Storage(config.db_path) as storage:
        storage.replace_task_sessions_for_day(target.isoformat(), sessions)
    click.echo(f"已重建 {target.isoformat()} 的任务账本。")


@task.command("confirm")
@click.option("--label", default=None, help="Override task label")
def task_confirm(label: Optional[str]) -> None:
    """Confirm the current task from live semantic state."""
    from aw_coach.storage import Storage

    config = load_config()
    storage = Storage(config.db_path)
    try:
        raw = storage.get_scheduler_state("semantic_state")
        if not raw:
            raise click.ClickException("无实时语义状态。请先运行 aw-coach-daemon。")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as e:
            raise click.ClickException("实时语义状态损坏，请重启 daemon 后重试。") from e
        state = payload.get("state", {})
        active = storage.get_active_task_session()
        if active is None:
            raise click.ClickException("当前没有可确认的活动任务会话。")

        from aw_coach.task_models import TaskEvidence, task_local_date

        session = storage.task_session_from_row(active)
        task_label = (label or state.get("task_label") or session.label).strip()
        if not task_label:
            task_label = click.prompt("任务名称").strip()
        if not task_label:
            raise click.ClickException("任务名称不能为空。")
        session.label = task_label
        session.confidence = 1.0
        session.source["user_confirmed"] = True
        session.evidence = [
            item for item in session.evidence if item.source != "user_confirmation"
        ]
        session.evidence.append(TaskEvidence("user_confirmation", task_label, 1.0))
        storage.upsert_task_session(session)
        session_day = session.local_date or task_local_date(session.started_at)
        storage.rebuild_task_daily_summary(session_day)
        storage.set_scheduler_state(
            f"task_confirmed:{session.task_id}",
            json.dumps(
                {
                    "task_id": session.task_id,
                    "label": task_label,
                    "confidence": 1.0,
                    "confirmed_at": datetime.now().astimezone().isoformat(),
                },
                ensure_ascii=False,
            ),
        )
    finally:
        storage.close()
    click.echo(f"已确认当前任务: {task_label} ({session.task_id}, confidence=1.0)")


@task.command("set")
@click.argument("goal")
def task_set(goal: str) -> None:
    """Set today's primary task goal in the persistent config."""
    goal = goal.strip()
    if not goal:
        raise click.ClickException("今日目标不能为空。")
    task_hash = hashlib.sha256(goal.encode("utf-8")).hexdigest()[:12]
    path = _update_config_values(
        {
            "tasks.user_task_id": f"user:{task_hash}",
            "tasks.user_task_label": goal,
            "tasks.user_task_date": date_type.today().isoformat(),
        }
    )
    click.echo(f"已设置今日目标: {goal}")
    click.echo(f"配置已保存: {path}")


@task.command("clear")
def task_clear() -> None:
    """Clear the user-provided daily task override."""
    path = _update_config_values(
        {
            "tasks.user_task_id": "",
            "tasks.user_task_label": "",
            "tasks.user_task_date": "",
        }
    )
    click.echo(f"已清除用户任务覆盖: {path}")


@task.command("review")
@click.option("--date", "target_date", default="today")
@click.option("--sample", default=5, show_default=True)
def task_review(target_date: str, sample: int) -> None:
    """Sample task sessions for manual accuracy review."""
    from aw_coach.storage import Storage

    config = load_config()
    target = _parse_date(target_date)
    with Storage(config.db_path) as storage:
        sessions = storage.get_task_sessions_for_day(target.isoformat())
    if not sessions:
        click.echo("无可抽查的任务会话。")
        return
    import random

    picked = random.sample(sessions, min(sample, len(sessions)))
    correct = 0
    for row in picked:
        hours = row["accumulated_sec"] / 3600
        click.echo(f"\n[{row['id']}] {row['label']} — {hours:.1f}h ({row['intent']})")
        if click.confirm("归属是否正确?", default=True):
            correct += 1
    rate = correct / len(picked) * 100
    click.echo(f"\n准确率抽样: {correct}/{len(picked)} ({rate:.0f}%)")


@main.command("debug-day")
@click.argument("date", default="today")
def debug_day(date: str) -> None:
    """Print replay diagnostics for one day."""
    config = load_config()
    target = _parse_date(date)
    try:
        slices, rules, sessions = _collect_task_replay(target, config)
    except Exception as e:
        raise click.ClickException(str(e)) from e

    click.echo(f"debug-day {target.isoformat()}")
    click.echo(f"raw_slices: {len(slices)}")
    click.echo(f"rules:      {len(rules)}")
    click.echo(f"sessions:   {len(sessions)}")
    click.echo("\nSlices")
    for s, r in list(zip(slices, rules))[:40]:
        click.echo(
            f"  {s.start.strftime('%H:%M')}-{s.end.strftime('%H:%M')} "
            f"{int(s.duration):>5}s {s.primary_app} "
            f"rule={r.activity_type}/{r.confidence:.2f} "
            f"task={getattr(s, 'task_label', None) or getattr(s, 'task_id', None) or '-'}"
        )
    if len(slices) > 40:
        click.echo(f"  ... {len(slices) - 40} more slice(s)")

    click.echo("\nFinal sessions")
    for session in sessions:
        end = session.ended_at.strftime("%H:%M") if session.ended_at else "--:--"
        click.echo(
            f"  {session.started_at.strftime('%H:%M')}-{end} "
            f"{_format_task_hours(session.accumulated_sec):>5} "
            f"{session.label} ({session.task_id}) conf={session.confidence:.2f}"
        )


if __name__ == "__main__":
    main()
