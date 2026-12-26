"""Background scheduler for periodic analysis and reporting."""

from __future__ import annotations

import hashlib
import json
import logging
import signal
import time
from collections import Counter, OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from functools import partial
from threading import Event, Lock
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    List,
    Optional,
    Protocol,
    Tuple,
    TypedDict,
    cast,
)

from aw_coach.analyzer import ANALYSIS_SCHEMA_VERSION, PatternAnalyzer
from aw_coach.background_summary import build_period_diagnostic, generate_background_summary
from aw_coach.classifier import create_classifier
from aw_coach.collector import DataCollector, _local_to_utc, clip_range
from aw_coach.config import DEFAULT_CONFIG_PATH, Config, load_config
from aw_coach.notification_gate import NotificationGate
from aw_coach.notify import send_notification
from aw_coach.policy import ActionDecision, PolicyEngine
from aw_coach.report import ReportGenerator, generate_html_dashboard
from aw_coach.reports.analysis import daily_fingerprint
from aw_coach.state import AgentState, CoachAgentStateMachine
from aw_coach.time_utils import parse_stored_timestamp

logger = logging.getLogger(__name__)
TASK_TRACKER_STATE_KEY = "task_tracker"
NOTIFICATION_GATE_STATE_KEY = "notification_gate"

if TYPE_CHECKING:
    from PIL import Image

    from aw_coach.chain_analyzer import ChainAnalyzer
    from aw_coach.context_stack import ContextStack
    from aw_coach.enriched_state import EnrichedStateAssembler
    from aw_coach.rules.engine import RuleEngine
    from aw_coach.screenshot import ScreenshotTrigger
    from aw_coach.storage import Storage
    from aw_coach.task_fusion import TaskFusionEngine
    from aw_coach.task_signals import TaskSignalExtractor
    from aw_coach.task_tracker import TaskSessionTracker
    from aw_coach.vision_runtime import VisionCircuitBreaker


class _PendingSummaryDelivery(TypedDict):
    kind: str
    title: str
    fallback_body: str
    now: datetime
    detail_url: Optional[str]
    silent: bool
    prefer_notify: Optional[bool]
    submitted_at: datetime
    timeout_seconds: int
    on_success: Optional[Callable[[], None]]
    on_result: Optional[Callable[[str, bool], None]]
    deliver_result: bool


class _PendingHourlyAnalysis(TypedDict):
    future: Future[List[Any]]
    slices: List[Any]
    hour_start: datetime
    hour_end: datetime
    submitted_at: datetime


class _PendingReportEnrichment(TypedDict):
    report_date: date
    source_fingerprint: str
    report_fingerprint: str
    status: str
    submitted_at: datetime


class _HasTotalSeconds(Protocol):
    def total_seconds(self) -> float: ...


class CoachScheduler:
    def __init__(self, config: Config, dashboard_url: Optional[str] = None):
        self.config = config
        self.dashboard_url = dashboard_url
        self.classifier = create_classifier(
            config,
            on_hybrid_fallback=lambda e: logger.warning(
                f"Failed to initialize hybrid backend: {e}. Falling back to rule_only."
            ),
        )
        self.analyzer = PatternAnalyzer(config.analysis)
        self.reporter = ReportGenerator(config)
        self._collector: Optional[DataCollector] = None
        self._running = False
        self._stop_event = Event()
        self._bucket_created = False
        self._storage: Optional["Storage"] = None

        # Phase 1: semantic enrichment (lazy init)
        self._enricher: Optional["EnrichedStateAssembler"] = None
        self._chain_analyzer: Optional["ChainAnalyzer"] = None
        self._semantic_state_json: Optional[str] = None

        # Context Stack (Phase 1+): track primary context across interrupts
        self._context_stack: Optional["ContextStack"] = None

        # Screenshot analysis (lightweight visual signal)
        self._screenshot_trigger: Optional["ScreenshotTrigger"] = None
        self._last_screenshot_image: Optional["Image.Image"] = None
        self._vision_client: Optional[Any] = None
        self._screenshot_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="aw-coach-vision"
        )
        self._screenshot_future: Optional[Future[Any]] = None

        # Change-only snapshot tracking
        self._last_snapshot_payload: Optional[Dict] = None
        self._snapshot_candidate: Optional[tuple] = None
        self._snapshot_candidate_count = 0

        # Classification results contain window titles and URLs, so the cache is
        # deliberately bounded and process-local instead of persisted.
        self._classification_cache: OrderedDict[tuple, Any] = OrderedDict()
        self._classification_cache_lock = Lock()
        self._classification_cache_max = 4096
        self._last_classification_diagnostics: Dict[str, Any] = {}
        self._component_error_state: Dict[str, Dict[str, Any]] = {}

        # Phase 2: policy engine for event-driven actions
        self._policy_engine: Optional["PolicyEngine"] = None
        self._notification_gate = NotificationGate.from_config(config)
        self._notification_gate_restored = False

        # Phase 3: agent state machine
        self._state_machine: Optional["CoachAgentStateMachine"] = None

        # Cached rule engine (avoid reloading YAML every minute)
        self._rule_engine: Optional["RuleEngine"] = None

        # Task perception
        self._task_signal_extractor: Optional["TaskSignalExtractor"] = None
        self._task_fusion: Optional["TaskFusionEngine"] = None
        self._task_tracker: Optional["TaskSessionTracker"] = None
        self._task_confirm_candidates: Dict[str, datetime] = {}
        self._task_confirm_count_date: Optional[date] = None
        self._task_confirm_count = 0
        self._tasks_config_mtime = self._config_file_mtime()
        self._skip_task_tracker_restore_once = False
        self._context_bucket_created = False
        self._last_context_capture: Optional[datetime] = None

        # Background LLM summary worker
        self._summary_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="aw-coach-summary"
        )
        self._summary_future: Optional[Future[Optional[str]]] = None
        self._pending_summary_delivery: Optional[_PendingSummaryDelivery] = None
        self._report_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="aw-coach-report"
        )
        self._report_future: Optional[
            Future[Tuple[str, List[Dict[str, Any]]]]
        ] = None
        self._pending_report_enrichment: Optional[
            _PendingReportEnrichment
        ] = None
        self._hourly_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="aw-coach-classify"
        )
        self._pending_hourly_analysis: Optional[_PendingHourlyAnalysis] = None
        self._last_morning_brief_date: Optional[date] = None
        self._semantic_payload: Optional[Dict] = None
        from aw_coach.cron_runner import CronRunner

        self._cron_runner = CronRunner.from_config(config.cron_jobs)
        self._cron_state_restored = False

    @property
    def storage(self) -> "Storage":
        if self._storage is None:
            from aw_coach.storage import Storage

            self._storage = Storage(self.config.db_path)
        return self._storage

    @staticmethod
    def _classification_key(slice_) -> tuple:
        return (
            str(slice_.primary_app).strip().casefold(),
            str(slice_.primary_title).strip(),
            str(slice_.web_url or "").strip(),
            bool(getattr(slice_, "is_afk", False)),
        )

    @staticmethod
    def _cacheable_classification(result: Any, slice_) -> bool:
        method = str(getattr(result, "method", ""))
        confidence = float(getattr(result, "confidence", 0.0) or 0.0)
        return (
            not method.startswith("rule")
            or confidence >= 0.85
            or bool(getattr(result, "skip_analysis", False))
            or bool(getattr(result, "skip_screenshot", False))
            or getattr(result, "activity_type", None) == "sensitive"
            or bool(getattr(slice_, "is_afk", False))
        )

    def _cache_get(self, key: tuple) -> Optional[Any]:
        if not hasattr(self, "_classification_cache_lock"):
            self._classification_cache_lock = Lock()
            self._classification_cache = OrderedDict()
            self._classification_cache_max = 4096
            self._last_classification_diagnostics = {}
        with self._classification_cache_lock:
            result = self._classification_cache.get(key)
            if result is None:
                return None
            self._classification_cache.move_to_end(key)
            return deepcopy(result)

    def _cache_put(self, key: tuple, result: Any) -> None:
        if not hasattr(self, "_classification_cache_lock"):
            self._classification_cache_lock = Lock()
            self._classification_cache = OrderedDict()
            self._classification_cache_max = 4096
            self._last_classification_diagnostics = {}
        with self._classification_cache_lock:
            self._classification_cache[key] = deepcopy(result)
            self._classification_cache.move_to_end(key)
            while len(self._classification_cache) > self._classification_cache_max:
                self._classification_cache.popitem(last=False)

    def _classify_slices(
        self,
        slices,
        *,
        allow_llm: bool = True,
        remote_limit: Optional[int] = None,
    ):
        """Classify unique fingerprints, reusing a process-local bounded cache."""
        started = time.monotonic()
        if not slices:
            return []

        engine = self._get_rule_engine()
        results: List[Optional[Any]] = [None] * len(slices)
        groups: OrderedDict[tuple, List[int]] = OrderedDict()
        cache_hits = 0
        for index, slice_ in enumerate(slices):
            key = self._classification_key(slice_)
            cached = self._cache_get(key)
            if cached is not None:
                results[index] = cached
                cache_hits += 1
            else:
                groups.setdefault(key, []).append(index)

        candidates = []
        for key, indices in groups.items():
            representative = slices[indices[0]]
            local = engine.classify(
                representative.primary_app,
                representative.primary_title,
                representative.web_url,
            )
            for index in indices:
                results[index] = deepcopy(local)
            if self._cacheable_classification(local, representative):
                self._cache_put(key, local)
            if (
                allow_llm
                and local.confidence < 0.85
                and not getattr(representative, "is_afk", False)
                and not local.skip_analysis
                and not local.skip_screenshot
                and local.activity_type != "sensitive"
            ):
                duration = sum(
                    float(getattr(slices[index], "duration", 0.0)) for index in indices
                )
                candidates.append((duration, key, indices, representative))

        candidates.sort(key=lambda item: item[0], reverse=True)
        if remote_limit is not None:
            candidates = candidates[:remote_limit]
        if candidates:
            remote_slices = [item[3] for item in candidates]
            try:
                remote_results = self.classifier.batch_classify(remote_slices)
            except Exception:
                logger.warning("Remote classification failed; keeping local rules", exc_info=True)
                remote_results = []
            if len(remote_results) == len(candidates):
                for remote, (_, key, indices, representative) in zip(
                    remote_results, candidates
                ):
                    for index in indices:
                        results[index] = deepcopy(remote)
                    if self._cacheable_classification(remote, representative):
                        self._cache_put(key, remote)
            elif remote_results:
                logger.warning(
                    "Classifier returned %s results for %s fingerprints; keeping local rules",
                    len(remote_results),
                    len(candidates),
                )

        diagnostics = {
            "timestamp": datetime.now().astimezone().isoformat(),
            "duration_ms": round((time.monotonic() - started) * 1000),
            "slice_count": len(slices),
            "cache_hits": cache_hits,
            "cache_misses": len(groups),
            "remote_classifications": len(candidates),
        }
        with self._classification_cache_lock:
            self._last_classification_diagnostics = diagnostics
        return [cast(Any, result) for result in results]

    def _record_scheduler_diagnostic(
        self, component: str, payload: Dict[str, Any]
    ) -> None:
        try:
            safe = {
                "component": component,
                "timestamp": datetime.now().astimezone().isoformat(),
                **payload,
            }
            self.storage.set_scheduler_state(
                f"diagnostic:{component}", json.dumps(safe, ensure_ascii=False)
            )
        except Exception:
            logger.debug("Failed to persist %s diagnostics", component, exc_info=True)

    def _record_component_error(self, component: str, error: Exception) -> None:
        now = datetime.now().astimezone()
        error_detail = " ".join(str(error).split())[:200]
        state = self._component_error_state.setdefault(
            component, {"count": 0, "last_warning": None}
        )
        state["count"] = int(state["count"]) + 1
        last_warning = state.get("last_warning")
        if not isinstance(last_warning, datetime) or (
            now - last_warning
        ).total_seconds() >= 600:
            logger.warning(
                "%s failed: %s%s",
                component,
                type(error).__name__,
                f": {error_detail}" if error_detail else "",
            )
            state["last_warning"] = now
        payload = {
            "failed_component": component,
            "error_type": type(error).__name__,
            "consecutive_failures": state["count"],
        }
        if error_detail:
            payload["error_detail"] = error_detail
        self._record_scheduler_diagnostic("last_error", payload)

    def _record_component_success(self, component: str) -> None:
        state = self._component_error_state.get(component)
        recovered = bool(state and int(state.get("count", 0)) > 0)
        if not recovered:
            try:
                raw = self.storage.get_scheduler_state("diagnostic:last_error", "{}")
                persisted = json.loads(raw or "{}")
                recovered = bool(
                    isinstance(persisted, dict)
                    and persisted.get("failed_component") == component
                )
            except Exception:
                logger.debug(
                    "Failed to read persisted scheduler error diagnostics",
                    exc_info=True,
                )
        if recovered:
            logger.info("%s recovered", component)
            try:
                self.storage.set_scheduler_state("diagnostic:last_error", "{}")
            except Exception:
                logger.debug("Failed to clear scheduler error diagnostics", exc_info=True)
        self._component_error_state.pop(component, None)

    # ------------------------------------------------------------------
    # Phase 1: semantic enrichment (per-minute state update)
    # ------------------------------------------------------------------

    @staticmethod
    def _activity_age_seconds(now: datetime, observed_at: datetime) -> float:
        if observed_at.tzinfo is not None and now.tzinfo is None:
            now = now.replace(tzinfo=observed_at.tzinfo)
        elif observed_at.tzinfo is None and now.tzinfo is not None:
            observed_at = observed_at.replace(tzinfo=now.tzinfo)
        return max(0.0, (now - observed_at).total_seconds())

    def _derive_current_activity(self, raw_slices, now: datetime):
        """Return the fresh contiguous foreground window and its live status."""
        if not raw_slices:
            return [], {
                "active": False,
                "reason": "no_data",
                "last_event_at": None,
                "age_seconds": None,
            }

        ordered = sorted(raw_slices, key=lambda item: (item.end, item.start))
        latest = ordered[-1]
        age = self._activity_age_seconds(now, latest.end)
        status = {
            "active": False,
            "reason": "afk" if latest.is_afk else "stale",
            "last_event_at": latest.end.isoformat(),
            "age_seconds": round(age, 1),
        }
        if latest.is_afk:
            return [], status
        if age > self.config.analysis.live_activity_freshness_seconds:
            return [], status

        tolerance = self.config.analysis.heartbeat_gap_tolerance_seconds
        current = []
        cursor_start = latest.start
        for item in reversed(ordered):
            if item.is_afk:
                break
            if (cursor_start - item.end).total_seconds() > tolerance:
                break
            if getattr(item, "duration", 0) >= 3:
                current.append(item)
            cursor_start = min(cursor_start, item.start)
        current.reverse()
        if not current:
            status["reason"] = "no_data"
            return [], status
        status["active"] = True
        status["reason"] = "active"
        return current, status

    def _pause_live_activity(self, status: Dict[str, Any], observed_at=None) -> None:
        """Pause live-only consumers while still harvesting a finished vision job."""
        self._poll_screenshot_job()
        if self.config.tasks.enabled:
            if self._task_tracker is None:
                self._task_tracker = self._restore_task_tracker()
            current = self._task_tracker.current_session
            if current is not None:
                end = observed_at or current.last_observed_at or current.started_at
                self._task_tracker.pause(end)
                self._persist_completed_sessions()
                self._persist_task_tracker()
        if self._context_stack is not None:
            self._context_stack.pause()

        payload = dict(self._semantic_payload or {})
        payload["activity_status"] = status
        self._semantic_payload = payload
        self._semantic_state_json = json.dumps(payload, ensure_ascii=False)
        self.storage.set_scheduler_state("semantic_state", self._semantic_state_json)

    def _update_semantic_state(self, now: datetime) -> None:
        """Fetch recent activity, enrich with semantics, persist to SQLite."""
        try:
            self._refresh_task_overrides()
            from aw_coach.chain_analyzer import ChainAnalyzer
            from aw_coach.enriched_state import EnrichedStateAssembler
            if self._enricher is None:
                self._enricher = EnrichedStateAssembler()
            if self._chain_analyzer is None:
                self._chain_analyzer = ChainAnalyzer()

            engine = self._get_rule_engine()

            start = now - timedelta(minutes=30)
            raw_slices = self.collector.fetch_range(start, now)
            slices, activity_status = self._derive_current_activity(raw_slices, now)
            if not slices:
                observed_at = None
                if raw_slices:
                    latest_observation = max(
                        raw_slices, key=lambda item: (item.end, item.start)
                    )
                    observed_at = (
                        latest_observation.start
                        if latest_observation.is_afk
                        else latest_observation.end
                    )
                if self._task_fusion is not None:
                    self._task_fusion.reset_pending()
                self._pause_live_activity(activity_status, observed_at)
                return

            # Align timezone: slices may be offset-aware while `now` is naive
            _tz = getattr(slices[0].end, "tzinfo", None)
            if _tz and now.tzinfo is None:
                now = now.replace(tzinfo=_tz)

            latest = max(slices, key=lambda s: s.end)
            rule = engine.classify(
                latest.primary_app, latest.primary_title, latest.web_url
            )

            # Rough block duration
            block_sec = 0
            for s in reversed(sorted(slices, key=lambda s: s.end)):
                s_rule = engine.classify(
                    s.primary_app, s.primary_title, s.web_url
                )
                if s_rule.activity_type == rule.activity_type:
                    block_sec += getattr(s, "duration", 60)
                else:
                    break

            # Switches in last 5 min
            recent_start = now - timedelta(minutes=5)
            recent = [s for s in slices if s.end >= recent_start]
            switches = 0
            if len(recent) >= 2:
                sorted_recent = sorted(recent, key=lambda s: s.end)
                recent_rules = [
                    engine.classify(r.primary_app, r.primary_title, r.web_url)
                    for r in sorted_recent
                ]
                self._annotate_task_slices(sorted_recent, recent_rules)
                keys = [self._semantic_switch_key(s) for s in sorted_recent]
                if any(keys):
                    filtered_keys = [key for key in keys if key]
                    switches = sum(
                        1
                        for i in range(len(filtered_keys) - 1)
                        if filtered_keys[i] != filtered_keys[i + 1]
                    )
                else:
                    types = [r.activity_type for r in recent_rules]
                    switches = sum(
                        1 for i in range(len(types) - 1) if types[i] != types[i + 1]
                    )

            # --- Live process enrichment + durable context capture --------
            context_snapshot = self._capture_context_snapshot(now, latest)
            live_terminal_cmd = (
                context_snapshot.terminal_command_summary
                if context_snapshot is not None
                else None
            )
            # ---------------------------------------------------------------

            # --- Preliminary state (for screenshot trigger decision) ------
            prelim_state = self._enricher.assemble(
                app=latest.primary_app,
                title=latest.primary_title,
                url=getattr(latest, "web_url", None),
                active_block_minutes=block_sec // 60,
                rule_activity=rule.activity_type,
                switches_last_5min=switches,
                terminal_command=live_terminal_cmd,
            )

            # Screenshot capture/OCR/remote vision runs on its own bounded worker.
            # A completed result may enrich this tick when it still matches the
            # foreground window; all results are persisted independently.
            screenshot_result = self._poll_screenshot_job()
            if screenshot_result is not None and (
                screenshot_result.app != latest.primary_app
                or screenshot_result.title != latest.primary_title
            ):
                screenshot_result = None
            self._maybe_schedule_screenshot(prelim_state, latest, rule, now)
            # ---------------------------------------------------------------

            # --- Build history for detectors (last 9 *prior* slices) ----
            # Exclude `latest` so detectors/chain don't see the current slice
            # twice (once unrefined, once refined).
            sorted_slices = sorted(slices, key=lambda s: s.end)
            prior_slices = sorted_slices[:-1]  # drop latest
            history_records = []
            for s in prior_slices[-9:]:
                sr = engine.classify(s.primary_app, s.primary_title, s.web_url)
                history_records.append(
                    self._enricher.assemble(
                        app=s.primary_app,
                        title=s.primary_title,
                        url=getattr(s, "web_url", None),
                        active_block_minutes=getattr(s, "duration", 60) // 60,
                        rule_activity=sr.activity_type,
                    )
                )
            # ---------------------------------------------------------------

            # --- Final state (with OCR + live terminal + context stack) ---
            state = self._enricher.assemble(
                app=latest.primary_app,
                title=latest.primary_title,
                url=getattr(latest, "web_url", None),
                active_block_minutes=block_sec // 60,
                rule_activity=rule.activity_type,
                switches_last_5min=switches,
                terminal_command=live_terminal_cmd,
                screen_ocr_text=screenshot_result.ocr_text if screenshot_result else None,
                screen_diff_ratio=screenshot_result.diff_ratio if screenshot_result else None,
                screen_content_type=screenshot_result.content_type if screenshot_result else None,
                history=history_records,
            )
            self._apply_context_snapshot_to_state(state, context_snapshot)
            state = self._apply_task_perception(
                state,
                rule,
                latest.end,
                screenshot_result=screenshot_result,
                observation_duration_sec=getattr(latest, "duration", None),
            )

            # --- Context Stack update -------------------------------------
            if self._context_stack is None:
                from aw_coach.context_stack import ContextStack
                self._context_stack = ContextStack()
            self._context_stack.update(state, latest.end)
            # Override active_block_minutes with context-stack accumulated time
            cs_minutes = self._context_stack.get_active_block_minutes()
            if cs_minutes > 0:
                refined_state = self._enricher.assemble(
                    app=latest.primary_app,
                    title=latest.primary_title,
                    url=getattr(latest, "web_url", None),
                    active_block_minutes=cs_minutes,
                    rule_activity=rule.activity_type,
                    switches_last_5min=switches,
                    terminal_command=live_terminal_cmd,
                    screen_ocr_text=screenshot_result.ocr_text if screenshot_result else None,
                    screen_diff_ratio=screenshot_result.diff_ratio if screenshot_result else None,
                    screen_content_type=(
                        screenshot_result.content_type if screenshot_result else None
                    ),
                    history=history_records,
                )
                self._apply_context_snapshot_to_state(refined_state, context_snapshot)
                self._copy_task_identity(state, refined_state)
                state = refined_state
            # ---------------------------------------------------------------

            # --- Chain analysis (build from final state) ------------------
            chain_records = list(history_records)
            # Append the final (refined) state so chain uses OCR-corrected mode
            chain_records.append(state)
            chain = self._chain_analyzer.analyze(chain_records)

            payload = {
                "activity_status": activity_status,
                "state": state.to_dict(),
                "chain": {
                    "pattern": chain.pattern,
                    "depth_score": chain.depth_score,
                    "fragmentation_score": chain.fragmentation_score,
                    "insight": chain.insight,
                },
                "context_stack": self._context_stack.to_dict(),
            }
            if screenshot_result:
                payload["screenshot"] = {
                    "diff_ratio": screenshot_result.diff_ratio,
                    "content_type": screenshot_result.content_type,
                    "brightness": screenshot_result.brightness,
                    "ocr_text": screenshot_result.ocr_text,
                    "trigger_reason": screenshot_result.trigger_reason,
                    "vision": (
                        screenshot_result.vision.to_dict()
                        if screenshot_result.vision is not None
                        else {}
                    ),
                    "vision_status": screenshot_result.vision_status,
                }
            self._semantic_state_json = json.dumps(payload, ensure_ascii=False)
            self._semantic_payload = payload
            self.storage.set_scheduler_state("semantic_state", self._semantic_state_json)

            # Change-only snapshot: persist only when state meaningfully changes
            change_reason = self._detect_change(self._last_snapshot_payload, payload)
            if change_reason and self._snapshot_change_ready(change_reason, payload):
                try:
                    self.storage.save_state_snapshot(
                        self._semantic_state_json, change_reason
                    )
                    self._last_snapshot_payload = payload
                    logger.info(
                        f"State snapshot saved: {change_reason} | "
                        f"mode={state.likely_mode}, project={state.semantic_project}, "
                        f"risk={state.risk_level}"
                    )
                except Exception:
                    logger.debug("State snapshot save failed", exc_info=True)
            elif not change_reason:
                self._snapshot_candidate = None
                self._snapshot_candidate_count = 0

            # Phase 2+3: state machine + policy-driven action from detected signals
            self._restore_notification_gate()
            self._notification_gate.reset_daily_if_needed(now)
            sm = self._get_state_machine()
            sm.auto_advance(now)
            if state.agent_signal is not None:
                policy = self._get_policy_engine()
                gate_kwargs = self._notification_gate.blackboard_kwargs(now)
                decision = policy.decide(
                    signal_type=state.agent_signal.signal_type,
                    severity=state.agent_signal.severity,
                    evidence=self._format_signal_evidence(state),
                    in_focus_block=state.detected_signal == "focused",
                    focus_block_minutes=cs_minutes,
                    **gate_kwargs,
                )
                self._apply_policy_decision(
                    decision,
                    state.agent_signal,
                    now,
                    task_id=state.task_id,
                )
            elif (
                self.config.tasks.enabled
                and state.task_confidence > 0
                and state.task_confidence < 0.4
            ):
                self._maybe_queue_task_confirm_inbox(state, now)
            self._persist_state_machine()

            interrupt = self._context_stack.get_interruption_summary()
            logger.debug(
                f"Semantic state updated: mode={state.likely_mode}, "
                f"risk={state.risk_level}, pattern={chain.pattern}, "
                f"cs_depth={self._context_stack.depth}, "
                f"cs_minutes={cs_minutes}"
                + (f", interrupt={interrupt}" if interrupt else "")
            )
            self._record_component_success("semantic_state")
        except Exception as error:
            logger.debug("Semantic state update failed", exc_info=True)
            self._record_component_error("semantic_state", error)

    def _maybe_schedule_screenshot(self, state, latest, rule, now: datetime) -> None:
        capture_config = self.config.screenshot
        if (
            not capture_config.enabled
            or not capture_config.consent_granted
            or self._screenshot_future is not None
        ):
            return

        from aw_coach.screenshot import ScreenshotTrigger

        if self._screenshot_trigger is None:
            self._screenshot_trigger = ScreenshotTrigger(
                enabled=True,
                blocklist_apps=self.config.screenshot.blocklist_apps,
            )
        self._screenshot_trigger.record_state(
            now,
            latest.primary_app,
            latest.primary_title,
        )

        try:
            hour_count = self.storage.count_screenshot_events_since(
                (now - timedelta(hours=1)).isoformat()
            )
            day_count = self.storage.count_screenshot_events_since(
                (now - timedelta(days=1)).isoformat()
            )
        except Exception:
            logger.warning("Screenshot rate-limit lookup failed; skipping capture")
            return
        if (
            hour_count >= capture_config.max_per_hour
            or day_count >= capture_config.max_per_day
        ):
            logger.debug(
                "Screenshot skipped by persisted rate limit: hour=%s day=%s",
                hour_count,
                day_count,
            )
            return

        latest_event = self.storage.get_latest_screenshot_event()
        if latest_event and latest_event.get("timestamp"):
            try:
                latest_at = parse_stored_timestamp(str(latest_event["timestamp"]))
                current = now.astimezone() if now.tzinfo is None else now
                elapsed = (current - latest_at.astimezone(current.tzinfo)).total_seconds()
                if elapsed < capture_config.interval_minutes * 60:
                    logger.debug(
                        "Screenshot skipped by persisted interval: elapsed=%.1fs",
                        elapsed,
                    )
                    return
            except (TypeError, ValueError):
                logger.warning("Invalid latest screenshot timestamp; ignoring interval")

        self._screenshot_future = self._screenshot_executor.submit(
            self._run_screenshot_job,
            state,
            latest,
            rule,
            self._last_screenshot_image,
        )

    def _run_screenshot_job(self, state, latest, rule, previous_image):
        from aw_coach.screenshot import capture_and_analyze
        from aw_coach.storage import Storage

        capture_config = self.config.screenshot
        worker_storage = Storage(self.config.db_path)
        from aw_coach.ai.cost import CostController

        controller = CostController(self.config.cost, worker_storage)
        reservation = None
        event_id: Optional[int] = None

        def persist_local_result(local_result) -> None:
            nonlocal event_id
            local_result.vision_status = initial_status
            local_result.vision_error_code = initial_error
            event_id = self._save_screenshot_event(
                worker_storage,
                local_result.captured_at,
                latest,
                rule,
                local_result,
            )

        try:
            vision_client, initial_status, initial_error = self._vision_access(worker_storage)
            if vision_client is not None:
                vc = self.config.vision
                estimated = controller.estimate_call(
                    vc.model, vc.estimated_input_tokens, vc.max_tokens
                )
                if estimated is not None:
                    reservation = controller.reserve(vc.model, estimated, "vision")
                    if not reservation:
                        vision_client, initial_status, initial_error = (
                            None,
                            "budget_blocked",
                            "monthly_budget",
                        )
            environment_config = getattr(capture_config, "environment", None)
            trigger = cast("ScreenshotTrigger", self._screenshot_trigger)
            result, diff_reference = capture_and_analyze(
                state,
                trigger,
                previous_image,
                scheduled=True,
                interval_minutes=capture_config.interval_minutes,
                max_per_hour=capture_config.max_per_hour,
                max_per_day=capture_config.max_per_day,
                min_diff_ratio=capture_config.min_diff_ratio,
                vision_analyzer=vision_client,
                on_local_result=persist_local_result,
                rule_skip_screenshot=getattr(rule, "skip_screenshot", False),
                environment_source=getattr(environment_config, "source", "auto"),
                environment_display=getattr(environment_config, "display", ""),
                environment_xauthority=getattr(
                    environment_config, "xauthority", ""
                ),
                environment_refresh_seconds=getattr(
                    environment_config, "refresh_seconds", 30
                ),
            )
            if reservation:
                if result is None:
                    controller.release(reservation)
                elif result.vision_input_tokens or result.vision_output_tokens:
                    controller.settle(reservation,result.vision_input_tokens,result.vision_output_tokens)
                else:
                    controller.uncertain(reservation)
                reservation = None
            if result is not None and event_id is not None:
                worker_storage.update_screenshot_event_vision(
                    event_id,
                    result.vision.to_dict() if result.vision is not None else {},
                    result.vision_status,
                    error_code=result.vision_error_code,
                    http_status=result.vision_http_status,
                    latency_ms=result.vision_latency_ms,
                    request_id=result.vision_request_id,
                    input_tokens=result.vision_input_tokens,
                    output_tokens=result.vision_output_tokens,
                )
                if vision_client is not None:
                    circuit = self._vision_circuit(worker_storage)
                    if result.vision_status == "ok":
                        circuit.record_success()
                    elif result.vision_status == "failed":
                        circuit.record_failure()
            return result, diff_reference
        finally:
            try:
                if reservation:
                    controller.uncertain(reservation)
            finally:
                worker_storage.close()

    def _vision_access(
        self, storage: "Storage"
    ) -> Tuple[Optional[Any], str, str]:
        vision_config = getattr(self.config, "vision", None)
        if vision_config is None or not getattr(vision_config, "enabled", False):
            return None, "disabled", ""
        if not str(getattr(vision_config, "api_key", "") or "").strip():
            return None, "no_key", "no_key"

        from aw_coach.ai.cost import CostController

        decision = CostController(self.config.cost, storage).authorize_call(
            str(getattr(vision_config, "model", "") or ""),
            int(getattr(vision_config, "estimated_input_tokens", 8192)),
            int(getattr(vision_config, "max_tokens", 4096)),
            allow_unpriced=bool(
                getattr(vision_config, "allow_unpriced", False)
            ),
        )
        try:
            storage.set_scheduler_state(
                "diagnostic:vision_budget",
                json.dumps(
                    {
                        "model": str(getattr(vision_config, "model", "") or ""),
                        "allowed": decision.allowed,
                        "reason": decision.reason,
                        "estimated_cost_usd": decision.estimated_cost_usd,
                    },
                    ensure_ascii=False,
                ),
            )
        except Exception:
            logger.debug("Vision budget diagnostic persistence failed", exc_info=True)
        if not decision.allowed:
            return None, "budget_blocked", decision.reason
        circuit_state = self._vision_circuit(storage).before_call()
        if not circuit_state.allowed:
            return None, "circuit_open", "circuit_open"
        return self._get_vision_client(), "pending", ""

    def _vision_circuit(self, storage: "Storage") -> "VisionCircuitBreaker":
        from aw_coach.vision_runtime import VisionCircuitBreaker

        vision_config = self.config.vision
        key_digest = hashlib.sha256(
            str(getattr(vision_config, "api_key", "") or "").encode("utf-8")
        ).hexdigest()[:12]
        fingerprint = "|".join(
            (
                str(getattr(vision_config, "base_url", "") or ""),
                str(getattr(vision_config, "model", "") or ""),
                key_digest,
            )
        )
        return VisionCircuitBreaker(storage, fingerprint=fingerprint)

    def _poll_screenshot_job(self):
        future = self._screenshot_future
        if future is None or not future.done():
            return None
        self._screenshot_future = None
        try:
            result, diff_reference = future.result()
        except Exception as error:
            logger.debug("Screenshot worker failed", exc_info=True)
            self._record_component_error("screenshot", error)
            return None
        if diff_reference is not None:
            self._last_screenshot_image = diff_reference
        if result is None:
            return None
        self._record_component_success("screenshot")
        if result.vision_status == "failed":
            self._record_component_error(
                "vision", RuntimeError(result.vision_error_code or "unknown")
            )
        elif result.vision_status == "ok":
            self._record_component_success("vision")
        return result

    def _persist_screenshot_event(self, now, latest, rule, screenshot_result) -> None:
        if screenshot_result is None:
            return

        try:
            self._save_screenshot_event(
                self.storage,
                now,
                latest,
                rule,
                screenshot_result,
            )
        except Exception:
            logger.debug("Screenshot event persistence failed", exc_info=True)

    @staticmethod
    def _save_screenshot_event(storage, now, latest, rule, screenshot_result) -> int:
        timestamp = getattr(screenshot_result, "captured_at", None)
        app = getattr(screenshot_result, "app", None) or getattr(
            latest, "primary_app", None
        )
        title = getattr(screenshot_result, "title", None) or getattr(
            latest, "primary_title", None
        )
        event_id = storage.save_screenshot_event(
            timestamp=(
                timestamp.isoformat() if timestamp is not None else now.isoformat()
            ),
            app=app,
            title=title,
            activity_type=getattr(rule, "activity_type", None),
            confidence=getattr(rule, "confidence", None),
            trigger_reason=getattr(screenshot_result, "trigger_reason", None),
            diff_ratio=getattr(screenshot_result, "diff_ratio", None),
            content_type=getattr(screenshot_result, "content_type", None),
            brightness=getattr(screenshot_result, "brightness", None),
            ocr_text=getattr(screenshot_result, "ocr_text", None),
            vision_json=(
                screenshot_result.vision.to_dict()
                if getattr(screenshot_result, "vision", None) is not None
                else {}
            ),
            vision_status=getattr(screenshot_result, "vision_status", ""),
            vision_error_code=getattr(
                screenshot_result, "vision_error_code", ""
            ),
            vision_http_status=getattr(
                screenshot_result, "vision_http_status", None
            ),
            vision_latency_ms=getattr(
                screenshot_result, "vision_latency_ms", None
            ),
            vision_request_id=getattr(
                screenshot_result, "vision_request_id", ""
            ),
            vision_input_tokens=getattr(screenshot_result, "vision_input_tokens", 0),
            vision_output_tokens=getattr(screenshot_result, "vision_output_tokens", 0),
            state_snapshot_id=None,
        )
        return int(event_id)

    def _get_vision_client(self):
        vision_config = getattr(self.config, "vision", None)
        if vision_config is None or not getattr(vision_config, "enabled", False):
            return None
        if self._vision_client is None:
            from aw_coach.vision import OpenAICompatibleVisionClient

            self._vision_client = OpenAICompatibleVisionClient(
                api_key=getattr(vision_config, "api_key", ""),
                base_url=getattr(vision_config, "base_url", "https://api.moonshot.cn/v1"),
                model=getattr(vision_config, "model", "kimi-k2.7-code"),
                timeout_seconds=getattr(vision_config, "timeout_seconds", 30),
                max_tokens=getattr(vision_config, "max_tokens", 4096),
                temperature=getattr(vision_config, "temperature", 0.1),
            )
        return self._vision_client

    def _get_state_machine(self) -> CoachAgentStateMachine:
        if self._state_machine is None:
            raw = self.storage.get_scheduler_state("agent_state")
            if raw:
                try:
                    self._state_machine = CoachAgentStateMachine.from_json(raw)
                except Exception:
                    logger.debug("Failed to restore state machine, starting fresh")
                    self._state_machine = CoachAgentStateMachine()
            else:
                self._state_machine = CoachAgentStateMachine()
        return self._state_machine

    def _persist_state_machine(self) -> None:
        if self._state_machine is not None:
            try:
                self.storage.set_scheduler_state(
                    "agent_state", self._state_machine.to_json()
                )
            except Exception:
                logger.debug("State machine persist failed", exc_info=True)

    def _restore_notification_gate(self) -> None:
        if getattr(self, "_notification_gate_restored", False):
            return
        try:
            raw = self.storage.get_scheduler_state(NOTIFICATION_GATE_STATE_KEY)
            if raw:
                self._notification_gate = NotificationGate.from_json(raw, self.config)
        except Exception:
            logger.debug("Notification gate restore failed", exc_info=True)
        self._notification_gate_restored = True

    def _persist_notification_gate(self) -> None:
        try:
            self.storage.set_scheduler_state(
                NOTIFICATION_GATE_STATE_KEY,
                self._notification_gate.to_json(),
            )
            self._notification_gate_restored = True
        except Exception:
            logger.debug("Notification gate persist failed", exc_info=True)

    def _get_rule_engine(self) -> "RuleEngine":
        if self._rule_engine is None:
            from aw_coach.rules.engine import RuleEngine

            self._rule_engine = RuleEngine.with_all_rules()
        return self._rule_engine

    @staticmethod
    def _config_file_mtime() -> Optional[int]:
        try:
            return DEFAULT_CONFIG_PATH.stat().st_mtime_ns
        except OSError:
            return None

    def _refresh_task_overrides(self) -> None:
        """Hot-reload task set/clear fields and screenshot consent at a cycle boundary."""
        current_mtime = self._config_file_mtime()
        if current_mtime == getattr(self, "_tasks_config_mtime", None):
            return
        try:
            fresh = load_config(DEFAULT_CONFIG_PATH)
        except Exception:
            logger.debug("Task override reload failed", exc_info=True)
            return

        current = self.config.tasks
        incoming = fresh.tasks
        old_values = (
            current.user_task_id,
            current.user_task_label,
            getattr(current, "user_task_date", ""),
        )
        new_values = (
            incoming.user_task_id,
            incoming.user_task_label,
            getattr(incoming, "user_task_date", ""),
        )
        self._tasks_config_mtime = current_mtime
        self._sync_screenshot_consent(fresh)
        if old_values == new_values:
            return

        current.user_task_id = new_values[0]
        current.user_task_label = new_values[1]
        current.user_task_date = new_values[2]
        self._task_signal_extractor = None
        self._task_fusion = None
        self._skip_task_tracker_restore_once = True
        logger.info("Task override hot-reloaded")

    def _sync_screenshot_consent(self, fresh: Config) -> None:
        """Hot-reload screenshot consent and graphical environment settings."""
        current = getattr(self.config, "screenshot", None)
        incoming = getattr(fresh, "screenshot", None)
        if current is None or incoming is None:
            return
        if current.environment != incoming.environment:
            current.environment = incoming.environment
            logger.info(
                "Screenshot environment config hot-reloaded: source=%s",
                incoming.environment.source,
            )
        if current.consent_version == incoming.consent_version:
            return
        current.consent_version = incoming.consent_version
        logger.info(
            "Screenshot consent hot-reloaded: version=%s granted=%s",
            incoming.consent_version,
            current.consent_granted,
        )

    def _get_policy_engine(self) -> PolicyEngine:
        if self._policy_engine is None:
            self._policy_engine = PolicyEngine(
                max_notifications_per_day=self.config.report.daily_notification_budget,
                cooldown_seconds=self.config.report.notification_cooldown_seconds,
            )
        return self._policy_engine

    @staticmethod
    def _semantic_switch_key(s) -> Optional[str]:
        task_id = getattr(s, "task_id", None)
        if task_id and not str(task_id).startswith("unknown:"):
            return str(task_id)
        git_repo = getattr(s, "git_repo", None)
        if git_repo:
            return f"repo:{git_repo}:{getattr(s, 'git_branch', '') or ''}"
        project = getattr(s, "semantic_project", None)
        if project:
            return f"project:{project}"
        return None

    @staticmethod
    def _apply_context_snapshot_to_state(state, snapshot) -> None:
        if snapshot is None:
            return
        if getattr(snapshot, "git_repo", None):
            state.git_repo = snapshot.git_repo
            state.git_branch = snapshot.git_branch
            if not state.semantic_project:
                state.semantic_project = snapshot.git_repo
        if getattr(snapshot, "terminal_action", None):
            state.semantic_action = snapshot.terminal_action
        if getattr(snapshot, "ssh_target", None):
            state.ssh_target = snapshot.ssh_target

    @staticmethod
    def _copy_task_identity(source, target) -> None:
        """Keep task fusion output when semantic state is reassembled."""
        target.task_id = source.task_id
        target.task_label = source.task_label
        target.task_intent = source.task_intent
        target.task_confidence = source.task_confidence

    def _apply_task_perception(
        self,
        state,
        rule,
        now: datetime,
        screenshot_result=None,
        observation_duration_sec: Optional[float] = None,
    ):
        if not self.config.tasks.enabled:
            return state
        from aw_coach.git_context import GitContext, get_git_context_for_project
        from aw_coach.task_fusion import TaskFusionEngine
        from aw_coach.task_signals import TaskSignalExtractor

        if self._task_signal_extractor is None:
            self._task_signal_extractor = TaskSignalExtractor(self.config.tasks)
        if self._task_fusion is None:
            self._task_fusion = TaskFusionEngine(
                confirm_seconds=float(
                    getattr(self.config.tasks, "switch_confirm_seconds", 75)
                )
            )
        if self._task_tracker is None:
            self._task_tracker = self._restore_task_tracker()
        current = self._task_tracker.current_session
        skip_restore = getattr(self, "_skip_task_tracker_restore_once", False)
        new_day = current is not None and current.local_date != now.astimezone().date().isoformat()
        if new_day or current is None or skip_restore:
            self._task_fusion.clear_confirmed()
        user_confirmed = (
            False
            if skip_restore or new_day
            else self._merge_persisted_task_confirmation(current)
        )
        if (
            current is not None
            and not user_confirmed
            and not new_day
            and self._task_fusion.state.confirmed_task_id is None
            and not skip_restore
        ):
            self._task_fusion.restore_confirmed(
                task_id=current.task_id,
                label=current.label,
                project=current.project,
                intent=current.intent,
                confidence=current.confidence,
            )

        git_ctx = None
        if state.git_repo:
            git_ctx = GitContext(repo_name=state.git_repo, branch=state.git_branch)
            from aw_coach.task_signals import resolve_slice_project

            _project, git_trusted = resolve_slice_project(
                state.semantic_project, state.git_repo, self.config.tasks
            )
            if not git_trusted:
                # The attached snapshot describes another terminal window.
                git_ctx = None
        elif state.semantic_project:
            try:
                git_ctx = get_git_context_for_project(
                    state.semantic_project,
                    project_roots=self.config.tasks.project_roots or None,
                )
            except Exception:
                logger.debug("Git context lookup failed", exc_info=True)

        candidate = self._task_signal_extractor.extract(
            app=state.current_app,
            title=state.current_title,
            url=state.current_url,
            likely_mode=state.likely_mode,
            activity_type=rule.activity_type,
            git_ctx=git_ctx,
            filename=state.semantic_filename,
            project=state.semantic_project,
            ssh_target=getattr(state, "ssh_target", None),
        )
        task = self._task_fusion.resolve(
            candidate,
            duration_sec=float(observation_duration_sec or 0),
        )
        evidence = self._task_session_evidence(
            candidate,
            task,
            rule,
            screenshot_result,
            min_vision_confidence=getattr(
                getattr(self.config, "vision", None),
                "min_confidence",
                0.55,
            ),
        )
        source = self._task_session_source(state, rule)
        self._task_tracker.update(
            task,
            state,
            now,
            evidence=evidence,
            source=source,
            observation_duration_sec=observation_duration_sec,
        )
        # A task switch finalizes the previous session.  Persist that terminal
        # state before the new active row, otherwise a crash leaves multiple
        # rows looking active and restart recovery selects a false session.
        self._persist_completed_sessions()
        self._persist_current_task_session()
        self._persist_task_tracker()
        self._skip_task_tracker_restore_once = False

        state.task_id = task.task_id
        state.task_label = task.label
        state.task_intent = task.intent
        state.task_confidence = task.confidence
        return state

    def _merge_persisted_task_confirmation(self, session) -> bool:
        """Merge CLI confirmation before the daemon can overwrite its active row."""
        if session is None:
            return False
        confirmation = None
        try:
            active = self.storage.get_active_task_session()
            if active:
                persisted = self.storage.task_session_from_row(active)
                if (
                    persisted.session_uid == session.session_uid
                    and persisted.source.get("user_confirmed")
                ):
                    confirmation = {
                        "task_id": persisted.task_id,
                        "label": persisted.label,
                        "confidence": persisted.confidence,
                    }
        except Exception:
            logger.debug("Active task confirmation merge failed", exc_info=True)

        if not confirmation:
            return False

        from aw_coach.task_models import TaskEvidence

        session.label = str(confirmation["label"])
        session.confidence = max(
            session.confidence,
            1.0,
        )
        session.source["user_confirmed"] = True
        session.evidence = [
            item for item in session.evidence if item.source != "user_confirmation"
        ]
        session.evidence.append(
            TaskEvidence("user_confirmation", session.label, 1.0)
        )
        fusion = getattr(self, "_task_fusion", None)
        if fusion is not None:
            fusion.restore_confirmed(
                task_id=session.task_id,
                label=session.label,
                project=session.project,
                intent=session.intent,
                confidence=session.confidence,
            )
        return True

    def _restore_task_tracker(self) -> "TaskSessionTracker":
        from aw_coach.task_tracker import TaskSessionTracker

        try:
            active = self.storage.get_active_task_session()
            if active:
                session = self.storage.task_session_from_row(active)
                return TaskSessionTracker.from_active_session(
                    session,
                    last_update=(
                        session.last_observed_at
                        or self._parse_stored_datetime(active.get("updated_at"))
                    ),
                )
        except Exception:
            logger.debug("Failed to restore active task session", exc_info=True)

        raw = self.storage.get_scheduler_state(TASK_TRACKER_STATE_KEY)
        if raw:
            try:
                return TaskSessionTracker.from_json(raw)
            except Exception:
                logger.debug("Failed to restore task tracker, starting fresh", exc_info=True)
        return TaskSessionTracker()

    @staticmethod
    def _parse_stored_datetime(value):
        """Parse SQLite's UTC-naive updated_at as an actual UTC instant."""
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _task_session_evidence(
        candidate,
        task,
        rule,
        screenshot_result=None,
        *,
        min_vision_confidence: float = 0.55,
    ):
        from aw_coach.task_models import TaskEvidence

        evidence = []
        if task.task_id == candidate.task_id:
            evidence.extend(candidate.evidence)
        else:
            evidence.append(
                TaskEvidence(
                    "fusion",
                    f"retained:{task.task_id}; candidate:{candidate.task_id}",
                    task.confidence,
                )
            )
        evidence.append(TaskEvidence("rule", rule.activity_type, rule.confidence))
        vision = getattr(screenshot_result, "vision", None)
        if (
            vision is not None
            and getattr(screenshot_result, "vision_status", "") == "ok"
            and getattr(vision, "confidence", 0.0) >= min_vision_confidence
        ):
            summary = getattr(vision, "summary", "") or getattr(vision, "activity", "")
            if summary:
                evidence.append(TaskEvidence("vision", summary, vision.confidence))
        return evidence

    @staticmethod
    def _task_session_source(state, rule) -> Dict:
        return {
            "app": state.current_app,
            "title": state.current_title,
            "url": state.current_url,
            "git_repo": state.git_repo,
            "git_branch": state.git_branch,
            "ssh_target": getattr(state, "ssh_target", None),
            "semantic_project": state.semantic_project,
            "semantic_filename": state.semantic_filename,
            "likely_mode": state.likely_mode,
            "rule_activity": rule.activity_type,
            "rule_confidence": rule.confidence,
        }

    def _persist_task_tracker(self) -> None:
        tasks_config = getattr(getattr(self, "config", None), "tasks", None)
        if (
            tasks_config is None
            or not getattr(tasks_config, "enabled", False)
            or self._task_tracker is None
        ):
            return
        try:
            self.storage.set_scheduler_state(
                TASK_TRACKER_STATE_KEY,
                self._task_tracker.to_json(),
            )
        except Exception:
            logger.debug("Task tracker persist failed", exc_info=True)

    def _persist_current_task_session(self) -> None:
        if not self.config.tasks.enabled or self._task_tracker is None:
            return
        current = self._task_tracker.current_session
        if current is None:
            return
        try:
            self._merge_persisted_task_confirmation(current)
            self.storage.upsert_task_session(current)
            self.storage.rebuild_task_daily_summary(
                current.local_date or current.started_at.date().isoformat()
            )
        except Exception:
            logger.debug("Current task session persist failed", exc_info=True)

    @staticmethod
    def _format_signal_evidence(state) -> str:
        base = ""
        if state.agent_signal is not None:
            base = state.agent_signal.evidence
        if state.task_label:
            prefix = f"[{state.task_label}] "
            if base and not base.startswith(prefix):
                return prefix + base
            if not base:
                return prefix.strip()
        return base

    def _maybe_queue_task_confirm_inbox(self, state, now: datetime) -> None:
        key = f"task_confirm:{state.task_id}"
        if self._task_confirm_count_date != now.date():
            self._task_confirm_count_date = now.date()
            try:
                raw_count = self.storage.get_scheduler_state(
                    f"task_confirm_count:{now.date().isoformat()}",
                    "0",
                )
                self._task_confirm_count = max(0, int(raw_count or 0))
            except (TypeError, ValueError):
                self._task_confirm_count = 0

        if (
            self._task_confirm_count
            >= self.config.report.delivery.task_confirm_daily_limit
        ):
            return

        first_seen = self._task_confirm_candidates.setdefault(key, now)
        required_seconds = self.config.report.delivery.task_confirm_min_minutes * 60
        if (now - first_seen).total_seconds() < required_seconds:
            return

        sent_key = f"task_confirm_sent:{now.date().isoformat()}:{state.task_id}"
        if self.storage.get_scheduler_state(sent_key) == "1":
            return

        result = self._deliver_message(
            kind="task_confirm",
            title="AI Coach · task_confirm",
            body=f"无法确认当前任务：{state.task_label or state.task_id}",
            severity=0.4,
            reason="低置信度任务识别，请运行 aw-coach task confirm",
            now=now,
            delivery=self.config.report.delivery.task_confirm,
            semantic_key=self._action_semantic_key(
                "task_confirm", state.task_id, state.task_label or state.task_id
            ),
        )
        if not (result.get("notified") or result.get("inbox")):
            return
        self._notification_gate.record_event(sent_key, now)
        self._persist_notification_gate()
        self.storage.set_scheduler_state(sent_key, "1")
        self._task_confirm_count += 1
        try:
            self.storage.set_scheduler_state(
                f"task_confirm_count:{now.date().isoformat()}",
                str(self._task_confirm_count),
            )
        except Exception:
            logger.debug("Task confirm budget persist failed", exc_info=True)

    def _apply_policy_decision(
        self,
        decision: ActionDecision,
        signal,
        now: datetime,
        *,
        task_id: Optional[str] = None,
    ) -> None:
        """Execute the action chosen by the policy engine, respecting the state machine."""
        sm = self._get_state_machine()
        signal_type = signal.signal_type

        if decision.action == "log_only":
            logger.debug(f"Policy: log_only | {decision.reason} | {signal_type}")
            if (
                sm.state in (AgentState.AWAITING_FEEDBACK, AgentState.COOLDOWN)
                and sm.last_signal_type == signal_type
            ):
                self._persist_state_machine()
                return
            sm.transition_to(AgentState.DETECTED, signal_type=signal_type, now=now)
            sm.transition_to(AgentState.DECIDING, now=now)
            sm.transition_to(
                AgentState.OBSERVING,
                signal_type=signal_type,
                action="log_only",
                now=now,
            )
            self._persist_state_machine()
            return

        if decision.action == "inbox":
            if self._agent_delivery_recent(signal_type, task_id, now):
                logger.debug("Duplicate inbox suppressed for %s", signal_type)
                return
            if not sm.may_inbox(signal_type, now=now):
                logger.debug(
                    f"State machine blocked inbox for {signal_type} "
                    f"(state={sm.state.name})"
                )
                return
            logger.info(f"Policy: inbox | {decision.reason} | {signal_type}")
            sm.transition_to(AgentState.DETECTED, signal_type=signal_type, now=now)
            sm.transition_to(AgentState.DECIDING, now=now)
            sm.transition_to(AgentState.ACTING, action="inbox", now=now)
            result = self._deliver_message(
                kind=signal_type,
                title=f"AI Coach · {signal.signal_type}",
                body=decision.evidence or signal.evidence,
                severity=signal.severity,
                reason=decision.reason,
                now=now,
                delivery=self.config.report.delivery.medium_signal,
                semantic_key=self._action_semantic_key(
                    signal_type,
                    task_id,
                    decision.evidence or signal.evidence,
                ),
            )
            if result.get("notified") or result.get("inbox"):
                self._mark_agent_delivery(signal_type, task_id, now)
                next_state = (
                    AgentState.AWAITING_FEEDBACK
                    if result.get("notified")
                    else AgentState.COOLDOWN
                )
                sm.transition_to(next_state, signal_type=signal_type, now=now)
            else:
                sm.transition_to(AgentState.OBSERVING, now=now)
            self._persist_state_machine()
            return

        if decision.action == "notify_now":
            if self._agent_delivery_recent(signal_type, task_id, now):
                logger.debug("Duplicate notification suppressed for %s", signal_type)
                return
            if not sm.may_notify(signal_type, now=now):
                logger.debug(
                    f"State machine blocked notify for {signal_type} "
                    f"(state={sm.state.name})"
                )
                return
            logger.info(f"Policy: notify_now | {decision.reason} | {signal_type}")
            try:
                sm.transition_to(AgentState.DETECTED, signal_type=signal_type, now=now)
                sm.transition_to(AgentState.DECIDING, now=now)
                sm.transition_to(AgentState.ACTING, action="notify", now=now)
                result = self._deliver_message(
                    kind=signal_type,
                    title=f"AI Coach · {signal.signal_type}",
                    body=decision.evidence or signal.evidence,
                    severity=signal.severity,
                    reason=decision.reason,
                    now=now,
                    delivery=self.config.report.delivery.high_severity_signal,
                    semantic_key=self._action_semantic_key(
                        signal_type,
                        task_id,
                        decision.evidence or signal.evidence,
                    ),
                )
                if result.get("notified"):
                    sm.record_notification(now)
                    self._mark_agent_delivery(signal_type, task_id, now)
                    sm.transition_to(
                        AgentState.AWAITING_FEEDBACK,
                        signal_type=signal_type,
                        action="await_feedback",
                        now=now,
                    )
                elif result.get("inbox"):
                    self._mark_agent_delivery(signal_type, task_id, now)
                    sm.transition_to(
                        AgentState.COOLDOWN,
                        signal_type=signal_type,
                        action="inbox_fallback",
                        now=now,
                    )
                else:
                    sm.transition_to(AgentState.OBSERVING, now=now)
            except Exception:
                logger.debug("Notify failed", exc_info=True)
                sm.transition_to(AgentState.OBSERVING, now=now)
            self._persist_state_machine()
            return

    @staticmethod
    def _agent_delivery_state_key(signal_type: str, task_id: Optional[str]) -> str:
        raw = f"{signal_type}|{task_id or '-'}"
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]
        return f"agent_delivery:{digest}"

    @staticmethod
    def _action_semantic_key(
        signal_type: str,
        task_id: Optional[str],
        evidence: str,
    ) -> str:
        subject = task_id or " ".join(evidence.lower().split())
        digest = hashlib.sha256(subject.encode("utf-8")).hexdigest()[:20]
        return f"{signal_type}:{digest}:{date.today().isoformat()}"

    @staticmethod
    def _to_local_naive(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value
        return value.astimezone().replace(tzinfo=None)

    def _agent_delivery_recent(
        self,
        signal_type: str,
        task_id: Optional[str],
        now: datetime,
    ) -> bool:
        key = self._agent_delivery_state_key(signal_type, task_id)
        try:
            raw = self.storage.get_scheduler_state(key)
            if not raw:
                return False
            sent_at = self._to_local_naive(datetime.fromisoformat(raw))
            elapsed = (self._to_local_naive(now) - sent_at).total_seconds()
            cooldown = max(
                self.config.report.notification_cooldown_seconds,
                CoachAgentStateMachine.COOLDOWN_SEC,
            )
            return 0 <= elapsed < cooldown
        except (TypeError, ValueError):
            return False

    def _mark_agent_delivery(
        self,
        signal_type: str,
        task_id: Optional[str],
        now: datetime,
    ) -> None:
        key = self._agent_delivery_state_key(signal_type, task_id)
        try:
            self.storage.set_scheduler_state(key, now.isoformat())
        except Exception:
            logger.debug("Agent delivery marker persist failed", exc_info=True)

    def _record_delivery(
        self,
        kind: str,
        channel: str,
        status: str,
        reason: str = "",
        title: str = "",
        dedupe_key: Optional[str] = None,
    ) -> None:
        try:
            self.storage.record_delivery(
                kind,
                channel,
                status,
                reason,
                title,
                dedupe_key=dedupe_key,
            )
        except Exception:
            logger.debug("Delivery log save failed", exc_info=True)

    @staticmethod
    def _message_event_key(
        kind: str,
        title: str,
        reason: str,
        now: datetime,
    ) -> str:
        minute = now.replace(second=0, microsecond=0).isoformat()
        raw = f"{kind}|{minute}|{title}|{reason}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def _delivery_for_kind(self, kind: str) -> str:
        delivery = self.config.report.delivery
        if kind == "summary":
            return delivery.instant_summary
        if kind == "daily_report":
            return delivery.daily_report
        if kind == "morning_brief":
            return delivery.morning_brief
        if kind == "task_confirm":
            return delivery.task_confirm
        return delivery.medium_signal

    def _deliver_message(
        self,
        *,
        kind: str,
        title: str,
        body: str,
        severity: float,
        reason: str,
        now: datetime,
        delivery: str,
        detail_url: Optional[str] = None,
        semantic_key: Optional[str] = None,
        fallback_to_inbox: bool = True,
    ) -> Dict[str, bool]:
        """Deliver one user-facing message and log all channel outcomes."""
        self._restore_notification_gate()
        result = {"notified": False, "inbox": False}
        event_key = self._message_event_key(kind, title, reason, now)
        delivered_state_key = f"message_delivered:{event_key}"
        try:
            if self.storage.get_scheduler_state(delivered_state_key) == "1":
                logger.debug("Duplicate message delivery suppressed: %s", kind)
                return result
        except Exception:
            logger.debug("Message delivery marker lookup failed", exc_info=True)

        def log_key(channel: str, status: str) -> str:
            return f"{event_key}:{channel}:{status}"

        if delivery == "off":
            self._record_delivery(
                kind,
                "none",
                "suppressed",
                "delivery_off",
                title,
                dedupe_key=log_key("none", "suppressed"),
            )
            try:
                self.storage.set_scheduler_state(delivered_state_key, "1")
            except Exception:
                logger.debug("Message delivery marker persist failed", exc_info=True)
            return result

        wants_notify = delivery in {"notify", "both"}
        wants_inbox = delivery in {"inbox", "both"}
        inbox_reason = reason
        require_budget = self._requires_notification_budget(kind, severity)

        if wants_notify:
            if not self._should_notify():
                inbox_reason = "通知被抑制: cli_only"
                self._record_delivery(
                    kind,
                    "notify",
                    "suppressed",
                    "cli_only",
                    title,
                    dedupe_key=log_key("notify", "suppressed"),
                )
            else:
                allowed, deny_reason = self._notification_gate.allow_notify(
                    kind,
                    now=now,
                    require_budget=require_budget,
                )
                if allowed:
                    try:
                        sent = send_notification(title, body, detail_url=detail_url)
                    except Exception:
                        logger.debug("Notification send failed", exc_info=True)
                        sent = False
                    if sent:
                        self._notification_gate.record_notify(
                            kind,
                            now,
                            consume_budget=require_budget,
                        )
                        result["notified"] = True
                        self._record_delivery(
                            kind,
                            "notify",
                            "sent",
                            reason,
                            title,
                            dedupe_key=log_key("notify", "sent"),
                        )
                    else:
                        inbox_reason = "通知发送失败，已转入 inbox"
                        self._record_delivery(
                            kind,
                            "notify",
                            "failed",
                            "send_failed",
                            title,
                            dedupe_key=log_key("notify", "failed"),
                        )
                else:
                    inbox_reason = f"通知被抑制: {deny_reason}"
                    self._record_delivery(
                        kind,
                        "notify",
                        "suppressed",
                        deny_reason,
                        title,
                        dedupe_key=log_key("notify", "suppressed"),
                    )

        if wants_inbox or (
            fallback_to_inbox and wants_notify and not result["notified"]
        ):
            try:
                self.storage.add_inbox_item(
                    signal_type=kind,
                    severity=severity,
                    evidence=body,
                    reason=inbox_reason,
                    dedupe_key=f"{event_key}:inbox",
                    semantic_key=semantic_key,
                )
                result["inbox"] = True
                self._record_delivery(
                    kind,
                    "inbox",
                    "sent",
                    inbox_reason,
                    title,
                    dedupe_key=log_key("inbox", "sent"),
                )
            except Exception:
                self._record_delivery(
                    kind,
                    "inbox",
                    "failed",
                    "save_failed",
                    title,
                    dedupe_key=log_key("inbox", "failed"),
                )
                logger.debug("Inbox save failed", exc_info=True)
        if result["inbox"] and not result["notified"]:
            self._notification_gate.record_event(kind, now)
        if result["notified"] or result["inbox"]:
            try:
                self.storage.set_scheduler_state(delivered_state_key, "1")
            except Exception:
                logger.debug("Message delivery marker persist failed", exc_info=True)
        self._persist_notification_gate()
        return result

    def _requires_notification_budget(self, kind: str, severity: float) -> bool:
        if severity >= 0.8:
            return False
        exempt = set(getattr(self.config.report, "notification_budget_exempt_kinds", []))
        return kind not in exempt

    def _deliver_summary(
        self,
        kind: str,
        title: str,
        body: str,
        *,
        now: datetime,
        detail_url: Optional[str] = None,
        prefer_notify: Optional[bool] = None,
        delivery: Optional[str] = None,
    ) -> bool:
        """Persist informational content and optionally send a notification."""
        self._save_summary_archive(kind, title, body, now)

        selected = delivery or self._delivery_for_kind(kind)
        if prefer_notify is not None:
            selected = "notify" if prefer_notify else "inbox"

        if selected == "off":
            return True

        feed_key = f"{self._message_event_key(kind, title, 'feed', now)}:feed"
        try:
            self.storage.add_message(
                kind,
                title,
                body,
                severity=0.5,
                detail_url=detail_url,
                dedupe_key=feed_key,
            )
            self._record_delivery(
                kind,
                "feed",
                "sent",
                "message_feed",
                title,
                dedupe_key=feed_key,
            )
        except Exception:
            self._record_delivery(
                kind,
                "feed",
                "failed",
                "save_failed",
                title,
                dedupe_key=f"{feed_key}:failed",
            )
            logger.debug("Message feed save failed", exc_info=True)
            return False

        # For informational kinds, the legacy `inbox` setting now means
        # feed-only.  Notification suppression must never create action items.
        if selected == "inbox":
            return True
        self._deliver_message(
            kind=kind,
            title=title,
            body=body,
            severity=0.5,
            reason="摘要存档",
            now=now,
            detail_url=detail_url,
            delivery="notify",
            fallback_to_inbox=False,
        )
        return True

    def _save_summary_archive(self, kind: str, title: str, body: str, now: datetime) -> None:
        try:
            archive_dir = self.config.reports_dir / "summaries"
            archive_dir.mkdir(parents=True, exist_ok=True)
            stamp = now.strftime("%Y-%m-%d-%H%M")
            path = archive_dir / f"{stamp}-{kind}.md"
            path.write_text(f"# {title}\n\n{body}\n", encoding="utf-8")
        except Exception:
            logger.debug("Summary archive failed", exc_info=True)

    def _detect_change(self, prev: Optional[Dict], curr: Dict) -> Optional[str]:
        """Detect whether current state is meaningfully different from previous snapshot.

        Returns a change_reason string if a snapshot should be saved, or None if unchanged.
        """
        if prev is None:
            return "first_run"
        ps = prev.get("state", {})
        cs = curr.get("state", {})
        if ps.get("detected_signal") != cs.get("detected_signal"):
            return "signal_change"
        if ps.get("risk_level") != cs.get("risk_level"):
            return "risk_change"
        if ps.get("likely_mode") != cs.get("likely_mode"):
            return "mode_change"
        if ps.get("semantic_project") != cs.get("semantic_project"):
            return "project_change"
        if ps.get("task_id") != cs.get("task_id"):
            return "task_change"
        p_cs = prev.get("context_stack", {})
        c_cs = curr.get("context_stack", {})
        if p_cs.get("depth") != c_cs.get("depth"):
            return "cs_depth_change"
        p_ss = prev.get("screenshot")
        c_ss = curr.get("screenshot")
        if c_ss and c_ss.get("ocr_text") and (
            not p_ss or p_ss.get("ocr_text") != c_ss.get("ocr_text")
        ):
            return "screenshot_trigger"
        return None

    def _snapshot_change_ready(self, reason: str, payload: Dict) -> bool:
        immediate = {"first_run", "risk_change", "signal_change", "screenshot_trigger"}
        if reason in immediate:
            self._snapshot_candidate = None
            self._snapshot_candidate_count = 0
            return True

        state = payload.get("state", {})
        stack = payload.get("context_stack", {})
        candidate = (
            reason,
            state.get("likely_mode"),
            state.get("semantic_project"),
            state.get("task_id"),
            stack.get("depth"),
        )
        if candidate == getattr(self, "_snapshot_candidate", None):
            self._snapshot_candidate_count = getattr(
                self, "_snapshot_candidate_count", 0
            ) + 1
        else:
            self._snapshot_candidate = candidate
            self._snapshot_candidate_count = 1
        if self._snapshot_candidate_count < 2:
            return False
        self._snapshot_candidate = None
        self._snapshot_candidate_count = 0
        return True

    @property
    def collector(self) -> DataCollector:
        if self._collector is None:
            self._collector = DataCollector(client_name="aw-coach")
        return self._collector

    @property
    def bucket_id(self) -> str:
        return f"ai-coach_{self.collector.hostname}"

    @property
    def context_bucket_id(self) -> str:
        return f"aw-coach-context_{self.collector.hostname}"

    def _ensure_bucket(self) -> None:
        if getattr(self, "_bucket_created", False):
            return
        try:
            self.collector.client.create_bucket(
                self.bucket_id,
                event_type="ai.coach.activity",
                queued=False,
            )
            self._bucket_created = True
            self.collector.invalidate_buckets()
        except Exception:
            self._bucket_created = False
            logger.debug("Bucket creation failed, will retry", exc_info=True)

    def _ensure_context_bucket(self) -> None:
        if self._context_bucket_created:
            return
        try:
            self.collector.client.create_bucket(
                self.context_bucket_id,
                event_type="aw.coach.context",
                queued=False,
            )
            self._context_bucket_created = True
            self.collector.invalidate_buckets()
        except Exception:
            self._context_bucket_created = False
            logger.debug("Bucket creation failed, will retry", exc_info=True)

    def _capture_context_snapshot(self, now: datetime, latest):
        cfg = getattr(self.config, "context_capture", None)
        if cfg is None or not cfg.enabled:
            return None
        if getattr(latest, "is_afk", False):
            return None

        interval = max(10, int(cfg.interval_seconds))
        if (
            self._last_context_capture is not None
            and (now - self._last_context_capture).total_seconds() < interval
        ):
            return None
        self._last_context_capture = now

        try:
            from aw_coach.process_context import capture_process_context

            snapshot = capture_process_context(
                active_app=latest.primary_app,
                active_title=getattr(latest, "primary_title", None),
                command_args_mode=cfg.command_args_mode,
                capture_cwd=cfg.capture_cwd,
                capture_git=cfg.capture_git,
            )
        except Exception:
            logger.debug("Context capture failed", exc_info=True)
            return None

        if snapshot is None:
            return None

        if not any(
            [
                snapshot.process_name,
                snapshot.process_cwd,
                snapshot.git_repo,
                snapshot.terminal_command_summary,
            ]
        ):
            return snapshot

        try:
            from aw_core.models import Event

            self._ensure_context_bucket()
            # Forward-looking interval: the snapshot describes the moment of
            # capture, so it may only enrich slices at/after ``now``.  The old
            # backdated [now-interval, now] form retroactively polluted windows
            # that were active before the terminal gained focus.
            event = Event(
                timestamp=_local_to_utc(now),
                duration=timedelta(seconds=interval),
                data={
                    "schema_version": 2,
                    "type": "context_snapshot",
                    "captured_at": now.isoformat(),
                    "source_app": latest.primary_app,
                    "source_title": getattr(latest, "primary_title", "") or "",
                    "process_name": snapshot.process_name,
                    "process_cwd": snapshot.process_cwd,
                    "git_repo": snapshot.git_repo,
                    "git_branch": snapshot.git_branch,
                    "terminal_command_summary": snapshot.terminal_command_summary,
                    "terminal_action": snapshot.terminal_action,
                    "ssh_target": getattr(snapshot, "ssh_target", None),
                },
            )
            self.collector.client.insert_event(self.context_bucket_id, event)
        except Exception:
            logger.debug("Context snapshot write failed", exc_info=True)

        return snapshot

    def _annotate_task_slices(self, slices, rules) -> None:
        if not self.config.tasks.enabled:
            return
        try:
            from aw_coach.task_signals import annotate_task_slices

            annotate_task_slices(slices, rules, self.config.tasks)
        except Exception:
            logger.debug("Historical task annotation failed", exc_info=True)

    def _restore_last_summary(self) -> datetime:
        """Restore last_summary from persistent storage."""
        raw = self.storage.get_scheduler_state("last_summary")
        if raw:
            try:
                return self._to_local_naive(datetime.fromisoformat(raw))
            except ValueError:
                pass
        return datetime.now()

    def _save_last_summary(self, dt: datetime) -> None:
        """Persist last_summary to SQLite."""
        try:
            self.storage.set_scheduler_state("last_summary", dt.isoformat())
        except Exception:
            pass

    def _restore_last_hourly(self, now: datetime) -> datetime:
        """Restore the end boundary of the last completed hourly analysis."""
        raw = self.storage.get_scheduler_state("last_hourly")
        if raw:
            try:
                restored = self._to_local_naive(datetime.fromisoformat(raw))
                return self._prev_hour_boundary(restored)
            except ValueError:
                pass
        return self._prev_hour_boundary(now)

    def _save_last_hourly(self, dt: datetime) -> None:
        """Persist the end boundary of the last completed hourly analysis."""
        try:
            self.storage.set_scheduler_state("last_hourly", dt.isoformat())
        except Exception:
            logger.debug("Failed to persist last_hourly", exc_info=True)

    def run(self) -> None:
        from aw_coach import __version__
        from aw_coach.storage import SCHEMA_VERSION

        self._stop_event.clear()
        self._running = True
        signal.signal(signal.SIGINT, self._shutdown)
        signal.signal(signal.SIGTERM, self._shutdown)

        logger.info("AI Coach scheduler started")
        logger.info(f"  backend: {self.config.ai.backend}")
        logger.info(f"  report time: {self.config.report.daily_report_time}")
        self.storage.set_scheduler_state(
            "runtime:daemon",
            json.dumps(
                {
                    "version": __version__,
                    "schema_version": SCHEMA_VERSION,
                    "started_at": datetime.now().astimezone().isoformat(),
                },
                ensure_ascii=False,
            ),
        )

        self._restore_notification_gate()
        self._restore_cron_runs()
        last_hourly = self._prev_hour_boundary(datetime.now())
        last_summary = self._restore_last_summary()
        self._last_summary_completed_at = last_summary
        self._save_last_hourly(last_hourly)
        logger.info(f"  last_hourly restored: {last_hourly.strftime('%Y-%m-%d %H:%M')}")
        logger.info(f"  last_summary restored: {last_summary.strftime('%H:%M')}")
        cutoff = datetime.now().astimezone() - timedelta(
            seconds=int(self.config.vision.timeout_seconds) + 10
        )
        interrupted = self.storage.mark_stale_vision_pending(cutoff.isoformat())
        if interrupted:
            logger.warning(
                "Marked %s stale visual request(s) as interrupted", interrupted
            )

        while self._running:
            now = datetime.now()
            completed_summary = getattr(self, "_last_summary_completed_at", None)
            if isinstance(completed_summary, datetime) and completed_summary > last_summary:
                last_summary = completed_summary

            # Phase 1: per-minute semantic state update
            try:
                self._update_semantic_state(now)
            except Exception:
                logger.debug("Semantic state update error in loop", exc_info=True)

            # Hourly analysis - aligned to clock hours
            completed_hour = self._poll_hourly_analysis(now)
            if completed_hour is not None and completed_hour > last_hourly:
                last_hourly = completed_hour
                self._save_last_hourly(last_hourly)
            next_hour = last_hourly + timedelta(hours=1)
            if now >= next_hour and self._pending_hourly_analysis is None:
                immediate = self._start_hourly_analysis(last_hourly, next_hour)
                if immediate is not None:
                    last_hourly = immediate
                    self._save_last_hourly(last_hourly)

            # Instant summary
            interval = self.config.report.instant_summary_interval_hours
            if (now - last_summary).total_seconds() >= interval * 3600:
                try:
                    self._send_instant_summary(now)
                except Exception:
                    logger.debug("Instant summary failed", exc_info=True)

            # Daily report - scheduler_state marker (CLI manual report must not block)
            report_time = self.config.report.daily_report_time
            hour, minute = int(report_time.split(":")[0]), int(report_time.split(":")[1])
            if now.hour == hour and now.minute >= minute:
                if not self._daily_report_already_done(now.date()):
                    try:
                        if self._generate_daily_report(now.date()):
                            self._mark_daily_report_done(now.date())
                    except Exception:
                        logger.debug("Daily report failed", exc_info=True)

            # Yesterday is finalized silently before today's morning brief.
            finalize_time = self.config.report.daily_report_finalize_time
            fh, fm = (int(part) for part in finalize_time.split(":"))
            if (now.hour, now.minute) >= (fh, fm):
                try:
                    self._finalize_previous_daily_report(now)
                except Exception:
                    logger.debug("Daily report finalization failed", exc_info=True)

            # Morning brief
            brief_time = self.config.report.morning_brief_time
            bh, bm = int(brief_time.split(":")[0]), int(brief_time.split(":")[1])
            if (
                now.hour == bh
                and now.minute >= bm
                and not self._morning_brief_already_done(now.date())
            ):
                try:
                    self._send_morning_brief(now)
                except Exception:
                    logger.debug("Morning brief failed", exc_info=True)

            try:
                self._poll_summary_future()
            except Exception:
                logger.debug("Summary poll failed", exc_info=True)
            try:
                self._poll_report_enrichment()
            except Exception:
                logger.debug("Report enrichment poll failed", exc_info=True)
            self._run_due_cron_jobs(now)
            self._reconcile_recent_hourly(now, batch_days=1)
            self._stop_event.wait(60)

    @staticmethod
    def _prev_hour_boundary(dt: datetime) -> datetime:
        return dt.replace(minute=0, second=0, microsecond=0)

    def _shutdown(self, signum, frame) -> None:
        logger.info("Shutting down scheduler...")
        stop_event = getattr(self, "_stop_event", None)
        if stop_event is not None:
            stop_event.set()
        try:
            now = datetime.now()
            last_boundary = self._prev_hour_boundary(now)
            if (now - last_boundary).total_seconds() > 60:
                logger.info(
                    f"Flushing partial hour: "
                    f"{last_boundary.strftime('%H:%M')}-{now.strftime('%H:%M')}"
                )
                self._hourly_analyze(
                    last_boundary,
                    now,
                    allow_llm=False,
                    event_type="partial_hour_analysis",
                )
            self._persist_task_sessions_for_day(now.date())
            self._persist_task_tracker()
            self._persist_notification_gate()
        except Exception as e:
            logger.warning(f"Flush on shutdown failed (non-fatal): {e}")
        try:
            self._summary_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        try:
            self._report_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        try:
            self._hourly_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        try:
            self._poll_screenshot_job()
            self._screenshot_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        storage = getattr(self, "_storage", None)
        if storage is not None:
            try:
                storage.close()
            except Exception:
                logger.debug("Scheduler storage close failed", exc_info=True)
            self._storage = None
        self._running = False

    @classmethod
    def _recorded_hour(cls, event: Any) -> Optional[datetime]:
        """Use explicit period metadata when available, otherwise AW event bounds."""
        data = getattr(event, "data", {}) or {}
        if not isinstance(data, dict) or data.get("type") != "hourly_analysis":
            return None
        try:
            if int(data.get("schema_version", 0)) < ANALYSIS_SCHEMA_VERSION:
                return None
            if data.get("period_start") and data.get("period_end"):
                start = datetime.fromisoformat(data["period_start"])
                stop = datetime.fromisoformat(data["period_end"])
                if stop - start != timedelta(hours=1):
                    return None
                return cls._to_local_naive(start)
            if isinstance(event.timestamp, datetime) and event.duration.total_seconds() == 3600:
                return cls._to_local_naive(event.timestamp)
        except (AttributeError, ValueError, TypeError, OverflowError):
            return None
        return None

    def _reconcile_recent_hourly(self, now: datetime, *, batch_days: int = 8) -> None:
        """Fetch the existing hour index once. Drain newest days after live work."""
        if getattr(self, "_history_retry_at", datetime.min) > now:
            return
        target = getattr(self, "_history_end", self._prev_hour_boundary(now))
        self._history_end = target
        if getattr(self, "_history_complete", False):
            return
        started = time.monotonic()
        calls = getattr(self.collector, "requests", 0)
        hits = getattr(self.collector, "bucket_hits", 0)
        indexed = 0
        state = "empty"
        try:
            if not hasattr(self, "_history_queue"):
                first = target - timedelta(hours=max(1, self.config.report.hourly_backfill_hours))
                self._ensure_bucket()
                existing = self.collector.client.get_events(
                    self.bucket_id, start=_local_to_utc(first), end=_local_to_utc(target)
                )
                indexed = 1
                filled = set()
                for event in existing:
                    hour = self._recorded_hour(event)
                    if hour is not None:
                        filled.add(hour)
                self._history_queue: Dict[date, List[datetime]] = {}
                cursor = first
                while cursor < target:
                    if cursor not in filled:
                        self._history_queue.setdefault(cursor.date(), []).append(cursor)
                    cursor += timedelta(hours=1)
            for _ in range(batch_days):
                if not self._history_queue:
                    break
                day = max(self._history_queue)
                needed = self._history_queue[day]
                rows = self.collector.fetch_range(needed[0], needed[-1] + timedelta(hours=1))
                while needed:
                    hour = needed[0]
                    end = hour + timedelta(hours=1)
                    slices = clip_range(rows, hour, end)
                    if slices:
                        rules = self._classify_slices(slices, allow_llm=False)
                        if not self._finalize_hourly_analysis(
                            slices,
                            rules,
                            hour,
                            end,
                            event_type="hourly_analysis",
                            known_missing=True,
                        ):
                            raise RuntimeError("Hourly write failed")
                        state = "success"
                    needed.pop(0)
                del self._history_queue[day]
            self._history_complete = not self._history_queue
            self._history_last_success = now.isoformat()
            self._history_attempt = 0
        except Exception:
            logger.warning("Hourly reconciliation deferred", exc_info=True)
            state = "failed"
            self._history_failures = getattr(self, "_history_failures", 0) + 1
            attempt = getattr(self, "_history_attempt", 0)
            self._history_retry_at = now + timedelta(minutes=(5, 15, 30, 60)[min(attempt, 3)])
            self._history_attempt = attempt + 1
            # An insert may have succeeded before its response was lost.
            if hasattr(self, "_history_queue"):
                del self._history_queue
        self._record_scheduler_diagnostic(
            "backfill",
            dict(
                status=state,
                duration_ms=round((time.monotonic() - started) * 1000),
                requests=indexed + getattr(self.collector, "requests", 0) - calls,
                cache_hits=getattr(self.collector, "bucket_hits", 0) - hits,
                failures=getattr(self, "_history_failures", 0),
                last_success=getattr(self, "_history_last_success", None),
                retry_at=self._history_retry_at.isoformat() if state == "failed" else None,
                remaining_days=len(getattr(self, "_history_queue", {})),
            ),
        )

    def _start_hourly_analysis(
        self, hour_start: datetime, hour_end: datetime
    ) -> Optional[datetime]:
        """Start one bounded remote classification without blocking the main loop."""
        if self._pending_hourly_analysis is not None:
            return None
        try:
            slices = self.collector.fetch_range(hour_start, hour_end)
        except Exception as error:
            logger.warning("Failed to fetch hourly data: %s", error)
            return None
        if not slices:
            return hour_end

        late = getattr(self, "_late_hourly", None)
        if late is not None and not late.done():
            rules = self._classify_slices(slices, allow_llm=False)
            ok = self._finalize_hourly_analysis(slices, rules, hour_start, hour_end,
                                                event_type="hourly_analysis")
            return hour_end if ok else None
        future = self._hourly_executor.submit(
            self._classify_slices,
            slices,
            allow_llm=True,
            remote_limit=self.config.ai.max_remote_classifications_per_hour,
        )
        self._pending_hourly_analysis = {
            "future": future,
            "slices": slices,
            "hour_start": hour_start,
            "hour_end": hour_end,
            "submitted_at": datetime.now(),
        }
        return None

    def _poll_hourly_analysis(self, now: datetime) -> Optional[datetime]:
        pending = self._pending_hourly_analysis
        if pending is None:
            return None

        future = pending["future"]
        timed_out = (now - pending["submitted_at"]).total_seconds() >= 60
        if not future.done() and not timed_out:
            return None

        if timed_out and not future.done():
            logger.warning("Hourly remote classification timed out; using local rules")
            if not future.cancel():
                self._late_hourly = future
            rules = self._classify_slices(pending["slices"], allow_llm=False)
        else:
            try:
                rules = future.result()
            except Exception:
                logger.warning(
                    "Hourly remote classification failed; using local rules",
                    exc_info=True,
                )
                rules = self._classify_slices(pending["slices"], allow_llm=False)

        self._pending_hourly_analysis = None
        succeeded = self._finalize_hourly_analysis(
            pending["slices"],
            rules,
            pending["hour_start"],
            pending["hour_end"],
            event_type="hourly_analysis",
        )
        with self._classification_cache_lock:
            diagnostics = dict(self._last_classification_diagnostics)
        diagnostics["status"] = "ok" if succeeded else "write_failed"
        self._record_scheduler_diagnostic("hourly_classification", diagnostics)
        if succeeded:
            self._record_component_success("hourly_analysis")
        return pending["hour_end"] if succeeded else None

    def _hourly_analyze(
        self,
        hour_start: datetime,
        hour_end: datetime,
        *,
        allow_llm: bool = True,
        event_type: str = "hourly_analysis",
    ) -> bool:
        try:
            slices = self.collector.fetch_range(hour_start, hour_end)
        except Exception as e:
            logger.warning(f"Failed to fetch data: {e}")
            return False

        if not slices:
            return True

        rules = self._classify_slices(
            slices,
            allow_llm=allow_llm,
            remote_limit=(
                self.config.ai.max_remote_classifications_per_hour
                if allow_llm
                else None
            ),
        )
        return self._finalize_hourly_analysis(
            slices, rules, hour_start, hour_end, event_type=event_type
        )

    def _finalize_hourly_analysis(
        self,
        slices,
        rules,
        hour_start: datetime,
        hour_end: datetime,
        *,
        event_type: str,
        known_missing: bool = False,
    ) -> bool:
        self._annotate_task_slices(slices, rules)
        analysis = self.analyzer.analyze(slices, rules)

        # Determine dominant activity type
        type_counts = Counter(r.activity_type for r in rules)
        top_type = type_counts.most_common(1)[0][0] if type_counts else "unknown"
        avg_confidence = sum(r.confidence for r in rules) / len(rules) if rules else 0.0
        methods = set(r.method for r in rules)
        method = "rule" if all(m.startswith("rule") for m in methods) else "hybrid"

        # Write to ai-coach bucket
        self._ensure_bucket()
        if not known_missing and self._event_exists(event_type, hour_start, hour_end):
            logger.info(
                f"Hourly analysis already exists: "
                f"{hour_start.strftime('%Y-%m-%d %H:%M')}-"
                f"{hour_end.strftime('%Y-%m-%d %H:%M')}"
            )
            return True

        try:
            from aw_core.models import Event

            event = Event(
                timestamp=_local_to_utc(hour_start),
                duration=timedelta(seconds=int((hour_end - hour_start).total_seconds())),
                data={
                    "schema_version": ANALYSIS_SCHEMA_VERSION,
                    "type": event_type,
                    "period_start": hour_start.isoformat(),
                    "period_end": hour_end.isoformat(),
                    "activity_type": top_type,
                    "confidence": round(avg_confidence, 3),
                    "classification_method": method,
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
                    "death_loops": analysis.death_loops,
                    "activity_breakdown": {
                        k: round(v, 3) for k, v in analysis.activity_breakdown.items()
                    },
                    "task_breakdown": {
                        k: round(v, 3) for k, v in analysis.task_breakdown.items()
                    },
                    "task_deep_work_breakdown": {
                        k: round(v, 3)
                        for k, v in analysis.task_deep_work_breakdown.items()
                    },
                },
            )
            self.collector.client.insert_event(self.bucket_id, event)
            logger.info(
                f"Hourly analysis written: "
                f"{hour_start.strftime('%Y-%m-%d %H:%M')}-"
                f"{hour_end.strftime('%Y-%m-%d %H:%M')} "
                f"effective={analysis.effective_hours:.1f}h focus={analysis.focus_score}"
            )
        except Exception as e:
            logger.warning(f"Failed to write hourly event to bucket: {e}")
            return False

        try:
            self._persist_completed_sessions()
        except Exception:
            logger.debug("Hourly task session persist failed", exc_info=True)

        return True

    def _daily_report_state_key(self, report_date: date) -> str:
        return f"daily_report_done:{report_date.isoformat()}"

    def _daily_report_generation_key(self, report_date: date) -> str:
        return f"daily_report_state:{report_date.isoformat()}"

    def _get_daily_report_generation(self, report_date: date) -> Dict[str, Any]:
        raw = self.storage.get_scheduler_state(
            self._daily_report_generation_key(report_date)
        )
        if raw:
            try:
                value = json.loads(raw)
                if isinstance(value, dict):
                    return value
            except (TypeError, ValueError, json.JSONDecodeError):
                pass
        if self.storage.get_scheduler_state(self._daily_report_state_key(report_date)) == "1":
            return {
                "status": "provisional",
                "source_fingerprint": "",
                "delivered": True,
                "legacy": True,
            }
        return {}

    def _set_daily_report_generation(
        self,
        report_date: date,
        *,
        status: str,
        source_fingerprint: str,
        delivered: bool,
        bucket_synced: Optional[bool] = None,
    ) -> None:
        if bucket_synced is None:
            current = self._get_daily_report_generation(report_date)
            bucket_synced = bool(current.get("bucket_synced", True))
        self.storage.set_scheduler_state(
            self._daily_report_generation_key(report_date),
            json.dumps(
                {
                    "status": status,
                    "source_fingerprint": source_fingerprint,
                    "generated_at": datetime.now().astimezone().isoformat(),
                    "delivered": delivered,
                    "bucket_synced": bucket_synced,
                },
                ensure_ascii=False,
            ),
        )

    def _morning_brief_state_key(self, report_date: date) -> str:
        return f"morning_brief_done:{report_date.isoformat()}"

    def _morning_brief_already_done(self, report_date: date) -> bool:
        return bool(
            self.storage.get_scheduler_state(
                self._morning_brief_state_key(report_date)
            )
            == "1"
        )

    def _mark_morning_brief_done(self, report_date: date) -> None:
        try:
            self.storage.set_scheduler_state(
                self._morning_brief_state_key(report_date), "1"
            )
            self._last_morning_brief_date = report_date
        except Exception:
            logger.debug("Failed to mark morning brief done", exc_info=True)

    def _daily_report_already_done(self, report_date: date) -> bool:
        state = self._get_daily_report_generation(report_date)
        return state.get("status") in {"provisional", "finalizing", "final"}

    def _mark_daily_report_done(self, report_date: date) -> None:
        try:
            self.storage.set_scheduler_state(
                self._daily_report_state_key(report_date), "1"
            )
            state = self._get_daily_report_generation(report_date)
            self._set_daily_report_generation(
                report_date,
                status=str(state.get("status") or "provisional"),
                source_fingerprint=str(state.get("source_fingerprint") or ""),
                delivered=True,
            )
        except Exception:
            logger.debug("Failed to mark daily report done", exc_info=True)

    def _event_exists(self, event_type: str, period_start: datetime, period_end: datetime) -> bool:
        """Check whether an analysis event for the same period already exists."""
        try:
            events = self.collector.client.get_events(
                self.bucket_id,
                start=_local_to_utc(period_start),
                end=_local_to_utc(period_end),
            )
        except Exception:
            return False

        if event_type == "hourly_analysis" and period_end-period_start==timedelta(hours=1):
            start = self._to_local_naive(period_start)
            return any(self._recorded_hour(event)==start for event in events)
        target_start = period_start.isoformat()
        target_end = period_end.isoformat()
        target_duration = int((period_end - period_start).total_seconds())
        target_timestamp = _local_to_utc(period_start)

        for event in events:
            data = getattr(event, "data", {})
            if data.get("type") != event_type:
                continue
            if (
                event_type == "hourly_analysis"
                and data.get("schema_version", 0) < ANALYSIS_SCHEMA_VERSION
            ):
                continue
            if data.get("period_start") == target_start and data.get("period_end") == target_end:
                return True

            timestamp = getattr(event, "timestamp", None)
            duration = getattr(event, "duration", None)
            duration_seconds = (
                int(cast(_HasTotalSeconds, duration).total_seconds())
                if hasattr(duration, "total_seconds")
                else None
            )
            if timestamp == target_timestamp and duration_seconds == target_duration:
                return True

        return False

    def _should_notify(self) -> bool:
        return self.config.report.notification_method != "cli_only"

    def _build_rule_summary_body(self, analysis, interval: float) -> str:
        task_sessions = self._get_task_sessions_for_summary()
        diagnostic = build_period_diagnostic(analysis, task_sessions)
        body_lines = [
            diagnostic,
            f"有效工作: {analysis.effective_hours:.1f}h | 专注度: {analysis.focus_score}/100",
        ]
        if analysis.death_loops:
            body_lines.append(f"检测到 {len(analysis.death_loops)} 个切换循环")
        suggestions = self.reporter._generate_suggestions(analysis, is_weekly=False)
        if suggestions:
            body_lines.append(suggestions[0])
        return "\n".join(body_lines)

    def _get_cost_controller(self):
        from aw_coach.ai.cost import CostController

        return CostController(self.config.cost, self.storage)

    def _get_task_sessions_for_summary(self) -> Optional[List]:
        if self._task_tracker is None:
            return None
        sessions = []
        current = self._task_tracker.current_session
        if current is not None:
            sessions.append(current)
        sessions.extend(self._task_tracker.completed_sessions)
        return sessions or None

    def _submit_background_summary(
        self,
        analysis,
        *,
        kind: str,
        title: str,
        fallback_body: str,
        now: datetime,
        detail_url: Optional[str] = None,
        active_signals: Optional[List[str]] = None,
        silent_on_failure: bool = False,
        prefer_notify_fallback: Optional[bool] = None,
        on_success: Optional[Callable[[], None]] = None,
        on_result: Optional[Callable[[str, bool], None]] = None,
        deliver_result: bool = True,
    ) -> bool:
        if not self.config.report.background_ai_summary:
            delivered = (
                self._deliver_summary(
                    kind,
                    title,
                    fallback_body,
                    now=now,
                    detail_url=detail_url,
                    prefer_notify=prefer_notify_fallback,
                )
                if deliver_result
                else True
            )
            succeeded = delivered is not False
            self._invoke_summary_result(on_result, fallback_body, False)
            if succeeded:
                self._invoke_summary_completion(on_success)
            return succeeded

        semantic = self._semantic_payload
        corrections = self.storage.get_corrections_last_30_days()
        task_sessions = self._get_task_sessions_for_summary()
        config = self.config

        def _work() -> Optional[str]:
            from aw_coach.ai.cost import CostController
            from aw_coach.storage import Storage

            # The scheduler's Storage connection belongs to the daemon thread.
            # Background workers need their own SQLite connection.
            worker_storage = Storage(config.db_path)
            try:
                cost = CostController(config.cost, worker_storage)
                return generate_background_summary(
                    analysis,
                    config,
                    cost_controller=cost,
                    semantic_state=semantic,
                    corrections=corrections,
                    task_sessions=task_sessions,
                    active_signals=active_signals,
                )
            finally:
                worker_storage.close()

        if self._summary_future is not None and self._summary_future.done():
            self._poll_summary_future()
        late = getattr(self, "_late_summary", None)
        if ((late is not None and not late.done())
                or (self._summary_future is not None and not self._summary_future.done())):
            pending = getattr(self, "_pending_summary_delivery", None)
            if pending and pending.get("kind") == kind:
                return False
            delivered = (
                self._deliver_summary(
                    kind,
                    title,
                    fallback_body,
                    now=now,
                    detail_url=detail_url,
                    prefer_notify=False,
                )
                if deliver_result
                else True
            )
            succeeded = delivered is not False
            self._invoke_summary_result(on_result, fallback_body, False)
            if succeeded:
                self._invoke_summary_completion(on_success)
            return succeeded

        self._summary_future = self._summary_executor.submit(_work)
        self._pending_summary_delivery = {
            "kind": kind,
            "title": title,
            "fallback_body": fallback_body,
            "now": now,
            "detail_url": detail_url,
            "silent": silent_on_failure,
            "prefer_notify": prefer_notify_fallback,
            "submitted_at": datetime.now(),
            "timeout_seconds": self.config.report.llm_timeout_seconds,
            "on_success": on_success,
            "on_result": on_result,
            "deliver_result": deliver_result,
        }
        return False

    @staticmethod
    def _invoke_summary_completion(callback: Optional[Callable[[], None]]) -> None:
        if callback is None:
            return
        try:
            callback()
        except Exception:
            logger.debug("Summary completion marker failed", exc_info=True)

    @staticmethod
    def _invoke_summary_result(
        callback: Optional[Callable[[str, bool], None]], body: str, used_ai: bool
    ) -> None:
        if callback is None:
            return
        try:
            callback(body, used_ai)
        except Exception:
            logger.debug("Summary result callback failed", exc_info=True)

    def _poll_summary_future(self) -> None:
        pending = getattr(self, "_pending_summary_delivery", None)
        if self._summary_future is None:
            return

        if pending is not None and not self._summary_future.done():
            submitted_at = pending.get("submitted_at")
            timeout_seconds = pending.get(
                "timeout_seconds", self.config.report.llm_timeout_seconds
            )
            if (
                isinstance(submitted_at, datetime)
                and (datetime.now() - submitted_at).total_seconds() >= timeout_seconds
            ):
                logger.warning(
                    "Background summary timed out after %ss; using fallback",
                    timeout_seconds,
                )
                if not self._summary_future.cancel():
                    self._late_summary = self._summary_future
                self._summary_future = None
                completed = bool(
                    pending.get("silent") or not pending.get("deliver_result", True)
                )
                if not pending.get("silent") and pending.get("deliver_result", True):
                    delivered = self._deliver_summary(
                        pending["kind"],
                        pending["title"],
                        pending["fallback_body"],
                        now=pending["now"],
                        detail_url=pending.get("detail_url"),
                        prefer_notify=pending.get("prefer_notify", True),
                    )
                    completed = delivered is not False
                    self._invoke_summary_result(
                        pending.get("on_result"), pending["fallback_body"], False
                    )
                if completed:
                    self._invoke_summary_completion(pending.get("on_success"))
                self._pending_summary_delivery = None
            return

        if not self._summary_future.done():
            return
        try:
            ai_text = self._summary_future.result()
        except Exception:
            logger.debug("Background summary future failed", exc_info=True)
            ai_text = None
        finally:
            self._summary_future = None

        if pending is None:
            return
        body = ai_text or pending["fallback_body"]
        if not pending.get("deliver_result", True):
            self._invoke_summary_result(
                pending.get("on_result"), body, ai_text is not None
            )
            self._invoke_summary_completion(pending.get("on_success"))
            self._pending_summary_delivery = None
            return
        if ai_text is None and pending.get("silent"):
            self._invoke_summary_result(
                pending.get("on_result"), pending["fallback_body"], False
            )
            self._invoke_summary_completion(pending.get("on_success"))
            self._pending_summary_delivery = None
            return
        delivered = self._deliver_summary(
            pending["kind"],
            pending["title"],
            body,
            now=pending["now"],
            detail_url=pending.get("detail_url"),
            prefer_notify=pending.get("prefer_notify", True),
        )
        self._invoke_summary_result(pending.get("on_result"), body, ai_text is not None)
        if delivered is not False:
            self._invoke_summary_completion(pending.get("on_success"))
        self._pending_summary_delivery = None

    def _submit_report_enrichment(
        self,
        report_date: date,
        *,
        source_fingerprint: str,
        status: str,
        analysis: Any,
        project_breakdown: Optional[Dict[str, float]],
        inbox_items: List[dict],
        daily_insights: List[dict],
        visual_events: List[dict],
        report_fingerprint: Optional[str] = None,
        task_sessions: Optional[List[Any]] = None,
    ) -> bool:
        late = getattr(self, "_late_report", None)
        if late is not None and not late.done():
            return False
        if self._report_future is not None:
            if self._report_future.done():
                self._poll_report_enrichment()
            if self._report_future is not None:
                return False

        config = self.config

        def work() -> Tuple[str, List[Dict[str, Any]]]:
            from aw_coach.reports.documents import build_daily_report
            from aw_coach.storage import Storage
            from aw_coach.work_content_pipeline import get_or_generate_work_content

            with Storage(config.db_path) as worker_storage:
                work_content_items = get_or_generate_work_content(
                    worker_storage,
                    report_date,
                    config=config,
                    analysis=analysis,
                    task_sessions=task_sessions,
                    observations=visual_events,
                    persist=False,
                )
                report_text, facts = build_daily_report(
                    ReportGenerator(config),
                    report_date,
                    analysis,
                    project_breakdown=project_breakdown,
                    inbox_items=inbox_items,
                    daily_insights=daily_insights,
                    visual_events=visual_events,
                    work_content_items=work_content_items,
                    use_ai=True,
                    config=config,
                    storage=worker_storage,
                )
                return report_text, [fact.to_dict() for fact in facts]

        self._report_future = self._report_executor.submit(work)
        self._pending_report_enrichment = {
            "report_date": report_date,
            "source_fingerprint": source_fingerprint,
            "report_fingerprint": report_fingerprint or source_fingerprint,
            "status": status,
            "submitted_at": datetime.now(),
        }
        return True

    def _poll_report_enrichment(self) -> None:
        future = getattr(self, "_report_future", None)
        pending = getattr(self, "_pending_report_enrichment", None)
        if future is None or pending is None:
            return
        if not future.done():
            elapsed = (datetime.now() - pending["submitted_at"]).total_seconds()
            if elapsed < self.config.report.llm_timeout_seconds:
                return
            logger.warning(
                "Background report enrichment timed out after %ss; "
                "keeping deterministic report",
                self.config.report.llm_timeout_seconds,
            )
            if not future.cancel():
                self._late_report = future
            self._report_future = None
            self._pending_report_enrichment = None
            return

        self._report_future = None
        self._pending_report_enrichment = None
        try:
            content_md, facts = future.result()
        except Exception:
            logger.warning(
                "Background report enrichment failed; keeping deterministic report",
                exc_info=True,
            )
            return
        current = self._get_daily_report_generation(pending["report_date"])
        if current.get("source_fingerprint") != pending["source_fingerprint"]:
            logger.info("Discarding stale background report enrichment")
            return

        from aw_coach.reports.service import ReportService

        document = ReportService(self.config, self.storage).save_generated(
            kind="daily",
            period_start=pending["report_date"],
            content_md=content_md,
            facts=facts,
            source_fingerprint=pending["report_fingerprint"],
            status=pending["status"],
            background=True,
        )
        if document.get("update_available"):
            logger.info("AI-enriched daily report retained as candidate revision")
        else:
            logger.info("Daily report enriched in background")

    def _send_instant_summary(self, now: datetime) -> bool:
        prepare_started = time.monotonic()
        pending = getattr(self, "_pending_summary_delivery", None)
        if pending and pending.get("kind") == "summary":
            return False
        interval = self.config.report.instant_summary_interval_hours
        start = now - timedelta(hours=interval)
        try:
            slices = self.collector.fetch_range(start, now)
        except Exception:
            logger.debug("Instant summary fetch failed", exc_info=True)
            return False

        if not slices:
            return False

        rules = self._classify_slices(slices, allow_llm=False)
        self._annotate_task_slices(slices, rules)
        analysis = self.analyzer.analyze(slices, rules)

        detail_url = None
        try:
            generate_html_dashboard(self.config, now.date(), analysis, slices, rules)
            detail_url = self.dashboard_url
        except Exception:
            logger.debug("Dashboard generation failed", exc_info=True)

        with self._classification_cache_lock:
            classification = dict(self._last_classification_diagnostics)
        self._record_scheduler_diagnostic(
            "summary_prepare",
            {
                "duration_ms": round((time.monotonic() - prepare_started) * 1000),
                "slice_count": len(slices),
                "cache_hits": classification.get("cache_hits", 0),
                "cache_misses": classification.get("cache_misses", 0),
                "remote_classifications": classification.get(
                    "remote_classifications", 0
                ),
                "status": "ok",
            },
        )

        from aw_coach.background_summary import should_silent_summary

        active_signals = []
        if self._semantic_payload:
            sig = self._semantic_payload.get("state", {}).get("detected_signal")
            if sig:
                active_signals.append(sig)

        silent = should_silent_summary(analysis, self.config, active_signals)
        if silent and not self.config.report.background_ai_summary:
            self._save_last_summary(now)
            self._last_summary_completed_at = now
            return True

        fallback = self._build_rule_summary_body(analysis, interval)
        title = f"AI Coach 摘要 (过去{interval}h)"

        def mark_complete() -> None:
            self._save_last_summary(now)
            self._last_summary_completed_at = now

        return self._submit_background_summary(
            analysis,
            kind="summary",
            title=title,
            fallback_body=fallback,
            now=now,
            detail_url=detail_url,
            active_signals=active_signals,
            silent_on_failure=silent,
            on_success=mark_complete,
        )

    def _send_morning_brief(self, now: datetime) -> bool:
        def mark_complete() -> None:
            self._mark_morning_brief_done(now.date())

        # Morning brief is part of the background-summary feature; opt-in only
        # so default upgrade does not introduce new notifications.
        if not self.config.report.background_ai_summary:
            mark_complete()
            return True
        pending = getattr(self, "_pending_summary_delivery", None)
        if pending and pending.get("kind") == "morning_brief":
            return False
        yesterday = now.date() - timedelta(days=1)
        start = datetime.combine(yesterday, datetime.min.time())
        try:
            slices = self.collector.fetch_range(start, now)
        except Exception:
            logger.debug("Morning brief fetch failed", exc_info=True)
            return False
        if not slices:
            return False
        rules = self._classify_slices(slices, allow_llm=False)
        self._annotate_task_slices(slices, rules)
        analysis = self.analyzer.analyze(slices, rules)
        fallback = self._build_rule_summary_body(analysis, (now - start).total_seconds() / 3600)
        return self._submit_background_summary(
            analysis,
            kind="morning_brief",
            title=f"AI Coach 早报 - {now.date().isoformat()}",
            fallback_body=fallback,
            now=now,
            detail_url=self.dashboard_url,
            on_success=mark_complete,
        )

    def _finalize_previous_daily_report(self, now: datetime) -> bool:
        report_date = now.date() - timedelta(days=1)
        state = self._get_daily_report_generation(report_date)
        if state.get("status") == "final" and state.get("bucket_synced", True):
            return True

        from aw_coach.day_snapshot import build_day_snapshot

        retry_key = f"finalize_retry:{report_date.isoformat()}"
        value = self.storage.get_scheduler_state(retry_key)
        try:
            retry = json.loads(value) if isinstance(value, str) and value else {}
            if (
                not isinstance(retry, dict)
                or not isinstance(retry.get("attempt", 0), int)
                or not isinstance(retry.get("next", ""), str)
            ):
                retry = {}
        except ValueError:
            retry = {}
        if retry.get("next", "") > now.isoformat():
            return False

        def defer(status: str) -> None:
            attempt = max(0, retry.get("attempt", 0))
            deadline = now + timedelta(minutes=(5, 15, 30, 60)[min(attempt, 3)])
            self.storage.set_scheduler_state(
                retry_key,
                json.dumps(
                    dict(
                        status=status,
                        attempt=attempt + 1,
                        next=deadline.isoformat(),
                    )
                ),
            )

        try:
            snapshot = build_day_snapshot(
                report_date,
                self.config,
                collector=self.collector,
                storage=self.storage,
            )
        except Exception:
            defer("failed")
            raise
        if not snapshot.slices:
            defer("empty")
            return False
        missing_provisional = not state
        self._set_daily_report_generation(
            report_date,
            status="finalizing",
            source_fingerprint=snapshot.source_fingerprint,
            delivered=bool(state.get("delivered")),
        )
        try:
            complete = self._generate_daily_report(
                report_date,
                deliver=missing_provisional,
                final=True,
                snapshot=snapshot,
            )
        except Exception:
            defer("failed")
            raise
        if not complete:
            defer("incomplete")
        elif retry:
            self.storage.set_scheduler_state(retry_key,"")
        return complete

    def _generate_daily_report(
        self,
        report_date: date,
        *,
        deliver: bool = True,
        final: bool = False,
        snapshot=None,
    ) -> bool:
        """Generate the daily report; True on success (marks the day done)."""
        pending = getattr(self, "_pending_summary_delivery", None)
        if pending and pending.get("kind") == "daily_report":
            return False
        try:
            if snapshot is None:
                from aw_coach.day_snapshot import build_day_snapshot

                snapshot = build_day_snapshot(
                    report_date,
                    self.config,
                    collector=self.collector,
                    storage=self.storage,
                )
        except Exception as e:
            logger.error(f"Failed to generate daily report: {e}")
            return False

        if not snapshot.slices:
            return False

        slices = snapshot.slices
        rules = snapshot.rules
        analysis = snapshot.analysis

        use_ai = (
            self.config.report.background_ai_summary
            and self.config.ai.backend != "rule_only"
            and (final or deliver)
        )
        if self.config.tasks.enabled and report_date < date.today():
            try:
                self.storage.replace_task_sessions_for_day(
                    report_date.isoformat(), snapshot.task_sessions
                )
            except Exception:
                logger.debug("Stable task replay persistence failed", exc_info=True)
        project_breakdown = (
            snapshot.project_breakdown if self.config.tasks.enabled else None
        )
        inbox_items = snapshot.inbox_items[:10]
        daily_insights = self._get_or_generate_daily_insights(
            report_date,
            analysis,
            source_fingerprint=snapshot.source_fingerprint,
            replay=snapshot.task_sessions,
        )
        visual_events = snapshot.visual_events
        work_content_items = []
        try:
            from aw_coach.work_content_pipeline import get_or_generate_work_content

            work_content_items = get_or_generate_work_content(
                self.storage,
                report_date,
                config=None,
                analysis=analysis,
                task_sessions=snapshot.task_sessions,
                observations=visual_events,
            )
        except Exception:
            logger.debug("Work content generation failed", exc_info=True)
        from aw_coach.reports.documents import build_daily_report
        from aw_coach.reports.service import ReportService

        report_text, facts = build_daily_report(
            self.reporter,
            report_date,
            analysis,
            project_breakdown=project_breakdown,
            inbox_items=inbox_items,
            daily_insights=daily_insights,
            visual_events=visual_events,
            work_content_items=work_content_items,
            use_ai=False,
            config=self.config,
            storage=self.storage,
        )
        report_service = ReportService(self.config, self.storage)
        # Import an older Markdown-only report before generating a replacement,
        # so existing user content is protected by the same revision policy.
        report_service.get("daily", report_date)
        report_fingerprint = daily_fingerprint(
            report_date, analysis, project_breakdown, snapshot.task_sessions, visual_events,
        )
        document = report_service.save_generated(
            kind="daily",
            period_start=report_date,
            content_md=report_text,
            facts=[fact.to_dict() for fact in facts],
            source_fingerprint=report_fingerprint,
            status="final" if final else "provisional",
        )
        report_text = str(document.get("content_md") or report_text)
        report_path = report_service.export_path("daily", report_date)
        if document.get("update_available"):
            logger.info("Daily report update retained as candidate: %s", report_path)
        else:
            logger.info("Daily report saved: %s", report_path)

        # Write report event to bucket
        self._ensure_bucket()
        try:
            from aw_core.models import Event
            event = Event(
                timestamp=_local_to_utc(datetime.combine(report_date, datetime.min.time())),
                duration=timedelta(seconds=0),
                data={
                    "type": "daily_report",
                    "report_date": report_date.isoformat(),
                    "report_path": str(report_path),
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
                    "source_fingerprint": snapshot.source_fingerprint,
                    "report_status": "final" if final else "provisional",
                },
            )
            bucket_synced = self._upsert_daily_report_event(report_date, event)
        except Exception as e:
            logger.warning(f"Failed to write report event: {e}")
            bucket_synced = False

        # Generate dashboard for click-to-open
        detail_url = None
        try:
            generate_html_dashboard(self.config, report_date, analysis, slices, rules)
            detail_url = self.dashboard_url
        except Exception:
            pass

        self._set_daily_report_generation(
            report_date,
            status="final" if final else "provisional",
            source_fingerprint=snapshot.source_fingerprint,
            delivered=(
                bool(self._get_daily_report_generation(report_date).get("delivered"))
                if not deliver
                else False
            ),
            bucket_synced=bucket_synced,
        )
        if use_ai:
            self._submit_report_enrichment(
                report_date,
                source_fingerprint=snapshot.source_fingerprint,
                report_fingerprint=report_fingerprint,
                task_sessions=snapshot.task_sessions,
                status="final" if final else "provisional",
                analysis=analysis,
                project_breakdown=project_breakdown,
                inbox_items=inbox_items,
                daily_insights=daily_insights,
                visual_events=visual_events,
            )

        primary_switches = (
            analysis.task_switch_count
            if analysis.focus_switch_source == "task"
            else analysis.switch_count
        )
        fallback_body = (
            f"有效工作 {analysis.effective_hours:.1f}h | "
            f"专注度 {analysis.focus_score}/100 | "
            f"任务切换 {primary_switches} 次"
        )
        title = f"AI Coach 日报 - {report_date.isoformat()}"
        if use_ai:
            return self._submit_background_summary(
                analysis,
                kind=(
                    "daily_report_finalization" if final else "daily_report"
                ),
                title=title,
                fallback_body=fallback_body,
                now=datetime.now(),
                detail_url=detail_url,
                on_success=(
                    None
                    if final
                    else partial(self._mark_daily_report_done, report_date)
                ),
                silent_on_failure=final,
                deliver_result=not final,
            )

        if not deliver:
            return True

        delivered = self._deliver_summary(
            "daily_report",
            title,
            fallback_body,
            now=datetime.now(),
            detail_url=detail_url,
            delivery=self.config.report.delivery.daily_report,
        )
        if delivered:
            self._mark_daily_report_done(report_date)
        return delivered

    def _upsert_daily_report_event(self, report_date: date, event) -> bool:
        start = datetime.combine(report_date, datetime.min.time())
        end = datetime.combine(report_date, datetime.max.time())
        try:
            existing = self.collector.client.get_events(
                self.bucket_id,
                start=_local_to_utc(start),
                end=_local_to_utc(end),
            )
            for item in existing:
                data = getattr(item, "data", {}) or {}
                if (
                    data.get("type") == "daily_report"
                    and data.get("report_date") == report_date.isoformat()
                    and getattr(item, "id", None) is not None
                ):
                    self.collector.client.delete_event(self.bucket_id, item.id)
            self.collector.client.insert_event(self.bucket_id, event)
            return True
        except Exception:
            self._record_scheduler_diagnostic(
                "daily_report_bucket",
                {
                    "report_date": report_date.isoformat(),
                    "status": "retry_needed",
                },
            )
            return False

    def _load_visual_events_for_report(
        self,
        report_date: date,
    ) -> Optional[List[Dict]]:
        try:
            events = self.storage.get_screenshot_events(
                report_date.isoformat(),
                limit=1000,
            )
        except Exception:
            logger.debug("Daily report visual events failed", exc_info=True)
            return None
        enabled = bool(
            getattr(getattr(self.config, "screenshot", None), "enabled", False)
            and getattr(
                getattr(self.config, "screenshot", None),
                "consent_granted",
                True,
            )
        )
        return events if events or enabled else None

    def _get_or_generate_daily_insights(
        self,
        report_date: date,
        analysis,
        *,
        source_fingerprint: str = "",
        replay=None,
    ) -> List[Dict]:
        try:
            from aw_coach.daily_insights import SOURCE_VERSION, generate_daily_insights

            day = report_date.isoformat()
            rows: List[Dict] = self.storage.get_daily_insights(day)
            if rows and all(
                row.get("source_version") == SOURCE_VERSION
                and row.get("source_fingerprint", "") == source_fingerprint
                for row in rows
            ):
                return rows
            if rows:
                self.storage.delete_daily_insights(day)
            insights = generate_daily_insights(
                report_date,
                self.storage,
                analysis,
                **({"replay": replay} if replay is not None else {}),
            )
            for insight in insights:
                insight.source_fingerprint = source_fingerprint
            if insights:
                self.storage.save_daily_insights(day, cast(List[object], insights))
            saved_rows: List[Dict] = self.storage.get_daily_insights(day)
            return saved_rows
        except Exception:
            logger.debug("Daily insight generation failed", exc_info=True)
            return []

    @staticmethod
    def _cron_state_key(job) -> str:
        raw = f"{job.template}|{job.schedule}|{job.delivery}"
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]
        return f"cron_last_run:{digest}"

    def _restore_cron_runs(self) -> None:
        if getattr(self, "_cron_state_restored", False):
            return
        for job in self._cron_runner.jobs:
            try:
                raw = self.storage.get_scheduler_state(self._cron_state_key(job))
                if raw:
                    job.last_run = self._to_local_naive(datetime.fromisoformat(raw))
            except (TypeError, ValueError):
                logger.debug("Invalid persisted cron timestamp for %s", job.template)
            except Exception:
                logger.debug("Cron state restore failed", exc_info=True)
        self._cron_state_restored = True

    def _mark_cron_run(self, job, now: datetime) -> None:
        self._cron_runner.mark_run(job, now)
        try:
            self.storage.set_scheduler_state(
                self._cron_state_key(job),
                now.isoformat(),
            )
        except Exception:
            logger.debug("Cron state persist failed", exc_info=True)

    def _run_due_cron_jobs(self, now: datetime) -> None:
        self._restore_cron_runs()
        for job in self._cron_runner.due_jobs(now):
            try:
                pending = getattr(self, "_pending_summary_delivery", None)
                if pending and pending.get("kind") == f"cron:{job.template}":
                    continue
                start = now - timedelta(hours=4)
                slices = self.collector.fetch_range(start, now)
                if not slices:
                    self._mark_cron_run(job, now)
                    continue
                rules = self._classify_slices(slices, allow_llm=False)
                self._annotate_task_slices(slices, rules)
                analysis = self.analyzer.analyze(slices, rules)
                fallback = self._build_rule_summary_body(analysis, 4)
                title = f"AI Coach · {job.template}"
                prefer = job.delivery == "notification"
                self._submit_background_summary(
                    analysis,
                    kind=f"cron:{job.template}",
                    title=title,
                    fallback_body=fallback,
                    now=now,
                    detail_url=self.dashboard_url,
                    prefer_notify_fallback=prefer,
                    on_success=partial(self._mark_cron_run, job, now),
                )
            except Exception:
                logger.debug("Cron job failed: %s", job.template, exc_info=True)

    def _persist_completed_sessions(self) -> None:
        """Persist completed sessions without losing them on a partial failure."""
        if not self.config.tasks.enabled or self._task_tracker is None:
            return
        completed = self._task_tracker.completed_sessions
        if not completed:
            return
        changed_days: set[str] = set()
        persist_failed = False
        for session in completed:
            try:
                self.storage.upsert_task_session(session)
                changed_days.add(
                    session.local_date or session.started_at.date().isoformat()
                )
            except Exception:
                persist_failed = True
                logger.debug("Task session persist failed", exc_info=True)
        if persist_failed:
            self._persist_task_tracker()
            return
        for day in changed_days:
            try:
                self.storage.rebuild_task_daily_summary(day)
            except Exception:
                persist_failed = True
                logger.debug("Task daily summary persist failed", exc_info=True)
        if persist_failed:
            self._persist_task_tracker()
            return
        self._task_tracker.drain_completed()
        self._persist_task_tracker()

    def _persist_task_sessions_for_day(self, report_date: date) -> None:
        if not self.config.tasks.enabled or self._task_tracker is None:
            return
        self._task_tracker.flush(datetime.now())
        self._persist_completed_sessions()


def run_scheduler(dashboard_url: Optional[str] = None) -> None:
    config = load_config()
    scheduler = CoachScheduler(config, dashboard_url=dashboard_url)
    scheduler.run()
