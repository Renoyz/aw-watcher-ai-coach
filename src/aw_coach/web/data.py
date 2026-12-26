"""Shared data service for the authenticated visual timeline dashboard."""

from __future__ import annotations

import hashlib
import json
import time
from contextlib import nullcontext
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, List, Optional

from aw_coach.ai.cost import CostController
from aw_coach.ai.summary import generate_ai_summary
from aw_coach.collector import DataCollector
from aw_coach.correction import VALID_ACTIVITY_TYPES
from aw_coach.day_snapshot import build_day_snapshot
from aw_coach.storage import Storage
from aw_coach.vision_timeline import ACTIVITY_LABELS, build_visual_timeline


class DashboardNotFoundError(ValueError):
    pass


class DashboardConflictError(ValueError):
    pass


class DashboardDataService:
    """Load one local day and expose stable, privacy-safe dashboard payloads."""

    def __init__(
        self,
        config: Any,
        *,
        collector_factory: Callable[..., DataCollector] = DataCollector,
        cache_seconds: float = 15.0,
    ) -> None:
        self.config = config
        self.collector_factory = collector_factory
        self.cache_seconds = max(0.0, float(cache_seconds))
        self._cache: Dict[str, tuple[float, Dict[str, Any]]] = {}

    def get_trends(self, value: str, days: int, project: str) -> Dict[str, Any]:
        from aw_coach.reports.trends import trends

        return trends(self.config, date.fromisoformat(self._validate_day(value)), days, project)

    def get_day(self, value: str) -> Dict[str, Any]:
        day = self._validate_day(value)
        loaded = self._load(day)
        analysis = loaded["analysis"]
        stages = loaded["stages"]
        effective_seconds = round(float(analysis.effective_hours) * 3600)
        deep_seconds = round(float(analysis.deep_work_hours) * 3600)
        primary_type = max(
            analysis.activity_breakdown,
            key=analysis.activity_breakdown.get,
            default="unknown",
        )
        distribution = []
        total_breakdown = sum(float(value) for value in analysis.activity_breakdown.values())
        for activity_type, hours in sorted(
            analysis.activity_breakdown.items(), key=lambda item: item[1], reverse=True
        ):
            distribution.append(
                {
                    "activity_type": activity_type,
                    "label": ACTIVITY_LABELS.get(activity_type, "其他"),
                    "hours": round(float(hours), 3),
                    "percent": round(float(hours) / total_breakdown * 100)
                    if total_breakdown
                    else 0,
                }
            )
        review_count = sum(bool(stage.get("needs_review")) for stage in stages)
        key_count = sum(bool(stage.get("is_key")) for stage in stages)
        status = self._vision_status(
            any(int(stage.get("sources", {}).get("visual", 0)) > 0 for stage in stages),
            loaded["screenshot_events"],
            day,
        )
        payload = {
            "date": day,
            "headline": self._headline(primary_type, len(stages), review_count),
            "quality": analysis.quality,
            "overview": {
                "effective_seconds": effective_seconds,
                "deep_work_seconds": deep_seconds,
                "focus_score": int(analysis.focus_score),
                "analysis_version": int(analysis.analysis_version),
                "task_coverage": round(float(analysis.task_coverage), 3),
                "focus_confidence": analysis.focus_confidence,
                "focus_switch_source": analysis.focus_switch_source,
                "productivity_score": int(analysis.productivity_score),
                "primary_activity_type": primary_type,
                "primary_activity_label": ACTIVITY_LABELS.get(primary_type, "其他"),
                "review_count": review_count,
            },
            "status": status,
            "visual_attempts": [
                self._public_visual_attempt(item)
                for item in loaded["screenshot_events"]
            ],
            "counts": {
                "stages": len(stages),
                "raw_events": len(loaded["raw_rows"]),
                "review": review_count,
                "key": key_count,
            },
            "time_map": [
                {
                    "id": stage["id"],
                    "start": stage["start"],
                    "end": stage["end"],
                    "activity_type": stage["activity_type"],
                }
                for stage in stages
            ],
            "stages": [self._public_stage(stage) for stage in stages],
            "activity_distribution": distribution,
            "hourly_scores": self._hourly_scores(analysis),
            "insights": loaded["insights"],
            "action_center": loaded["action_center"],
        }
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8")
        payload["content_version"] = hashlib.sha256(encoded).hexdigest()
        payload["generated_at"] = datetime.now().astimezone().isoformat(
            timespec="seconds"
        )
        return payload

    @staticmethod
    def _hourly_scores(analysis: Any) -> List[Dict[str, Any]]:
        metrics = {
            int(item.hour): item for item in getattr(analysis, "hourly_metrics", [])
        }
        output = []
        for hour, score in analysis.hourly_scores:
            item: Dict[str, Any] = {"hour": int(hour), "score": int(score)}
            metric = metrics.get(int(hour))
            if metric is not None:
                item.update(
                    effective_minutes=round(float(metric.effective_hours) * 60),
                    confidence=str(metric.confidence),
                    switch_source=str(metric.switch_source),
                )
            output.append(item)
        return output

    def get_stage(self, stage_id: str, day_value: str) -> Dict[str, Any]:
        loaded = self._load(self._validate_day(day_value))
        stage = self._find_stage(loaded, stage_id)
        windows = []
        for ref in stage.get("_source_refs", []):
            if ref.get("kind") != "window":
                continue
            windows.append(
                {
                    "time": str(ref.get("timestamp") or "")[11:16],
                    "app": str(ref.get("app") or ""),
                    "title": str(ref.get("title") or ""),
                    "duration_sec": round(float(ref.get("duration_sec") or 0.0)),
                }
            )
        return {
            "stage": self._public_stage(stage, detail=True),
            "evidence": {
                "visual": list(stage.get("visual_evidence") or []),
                "windows": windows,
                "sources": dict(stage.get("sources") or {}),
            },
            "privacy": {
                "raw_image_persisted": False,
                "message": "原始截图分析后释放；完整模型 JSON 仅保存在本机并按需展示。",
            },
        }

    def get_raw_events(
        self,
        day_value: str,
        *,
        cursor: str = "",
        limit: int = 50,
        query: str = "",
    ) -> Dict[str, Any]:
        loaded = self._load(self._validate_day(day_value))
        rows = loaded["raw_rows"]
        term = query.strip().casefold()
        if term:
            rows = [
                item
                for item in rows
                if term
                in " ".join(
                    [item["app"], item["title"], item["activity_label"]]
                ).casefold()
            ]
        try:
            offset = int(cursor or 0)
        except ValueError as exc:
            raise ValueError("Invalid cursor") from exc
        if offset < 0:
            raise ValueError("Invalid cursor")
        page_size = max(1, min(int(limit), 100))
        page = rows[offset : offset + page_size]
        next_offset = offset + len(page)
        return {
            "items": page,
            "total": len(rows),
            "next_cursor": str(next_offset) if next_offset < len(rows) else None,
        }

    def get_visual_attempt(self, event_id: int, day_value: str) -> Dict[str, Any]:
        day = self._validate_day(day_value)
        with Storage(self.config.db_path) as storage:
            events = storage.get_screenshot_events(day, limit=1000)
        event = next(
            (item for item in events if int(item.get("id") or 0) == int(event_id)),
            None,
        )
        if event is None:
            raise DashboardNotFoundError("Visual attempt not found")
        attempt = self._public_visual_attempt(event)
        vision_value = event.get("vision")
        vision: Dict[str, Any] = (
            vision_value if isinstance(vision_value, dict) else {}
        )
        attempt.update(
            {
                "app": str(event.get("app") or ""),
                "title": str(event.get("title") or ""),
                "raw_response": str(vision.get("raw_response") or ""),
            }
        )
        return {
            "attempt": attempt,
            "privacy": {
                "raw_image_persisted": False,
                "message": "原始截图未保存；失败响应仅在模型曾返回文本时可用。",
            },
        }

    def set_stage_key(
        self, stage_id: str, day_value: str, is_key: bool, version: int
    ) -> Dict[str, Any]:
        day = self._validate_day(day_value)
        loaded = self._load(day)
        self._find_stage(loaded, stage_id)
        try:
            with Storage(self.config.db_path) as storage:
                annotation = storage.set_stage_key(
                    stage_id, day, bool(is_key), self._version(version)
                )
        except ValueError as exc:
            if "version conflict" in str(exc).lower():
                raise DashboardConflictError(str(exc)) from exc
            raise
        self.invalidate(day)
        return {"ok": True, "stage_id": stage_id, "annotation": annotation}

    def correct_stage(
        self,
        stage_id: str,
        day_value: str,
        corrected_type: str,
        scope: str,
        version: int,
    ) -> Dict[str, Any]:
        if corrected_type not in VALID_ACTIVITY_TYPES:
            raise ValueError("Invalid corrected_type")
        if scope not in {"event", "continuous", "similar"}:
            raise ValueError("Invalid correction scope")
        day = self._validate_day(day_value)
        loaded = self._load(day)
        stage = self._find_stage(loaded, stage_id)
        if corrected_type == stage["activity_type"]:
            raise ValueError("The corrected type is identical to the current type")
        affected = self._affected_stages(loaded["stages"], stage, scope)
        try:
            with Storage(self.config.db_path) as storage:
                action = storage.apply_stage_correction(
                    stage_key=stage_id,
                    day=day,
                    original_type=str(stage["activity_type"]),
                    corrected_type=corrected_type,
                    scope=scope,
                    expected_version=self._version(version),
                    affected_stages=[
                        {
                            "stage_key": item["id"],
                            "source_refs": item.get("_source_refs", []),
                        }
                        for item in affected
                    ],
                )
                if scope == "similar":
                    candidates = self._similar_stage_ids(loaded["stages"], stage)
                    inbox_id = storage.add_inbox_item(
                        "visual_correction_review",
                        0.5,
                        evidence=json.dumps(
                            {
                                "source_stage_id": stage_id,
                                "candidate_stage_ids": candidates,
                                "corrected_type": corrected_type,
                            },
                            ensure_ascii=False,
                        ),
                        reason="相似活动需要人工确认",
                        semantic_key=f"visual-review:{day}:{stage_id}:{corrected_type}",
                    )
                    storage.link_stage_correction_inbox(action["id"], inbox_id)
                    action["review_inbox_id"] = inbox_id
                    action["similar_candidates"] = candidates
        except ValueError as exc:
            if "version conflict" in str(exc).lower():
                raise DashboardConflictError(str(exc)) from exc
            raise
        self.invalidate(day)
        return {"ok": True, "action": action}

    def undo_correction(self, action_id: int) -> Dict[str, Any]:
        with Storage(self.config.db_path) as storage:
            result = storage.undo_stage_correction(int(action_id))
        if result["status"] == "not_found":
            raise DashboardNotFoundError("Correction action not found")
        self._cache.clear()
        return {"ok": True, **result}

    def generate_summary(self, day_value: str) -> Dict[str, Any]:
        day = self._validate_day(day_value)
        loaded = self._load(day)
        with Storage(self.config.db_path) as storage:
            summary = generate_ai_summary(
                loaded["analysis"],
                self.config,
                corrections=storage.get_corrections_last_30_days(),
                cost_controller=CostController(self.config.cost, storage),
            )
        return {"ok": True, "date": day, "summary": summary}

    def invalidate(self, day: Optional[str] = None) -> None:
        if day is None:
            self._cache.clear()
        else:
            self._cache.pop(day, None)

    def _load(self, day: str) -> Dict[str, Any]:
        cached = self._cache.get(day)
        if cached and time.monotonic() - cached[0] <= self.cache_seconds:
            return cached[1]
        target = date.fromisoformat(day)
        start = datetime.combine(target, datetime.min.time())
        end = (
            datetime.now()
            if target == date.today()
            else start + timedelta(days=1)
        )
        with self.collector_factory(client_name="aw-coach-dashboard-v2") as collector:
            slices = collector.fetch_range(start, end)
        with (Storage(self.config.db_path, readonly=True) if self.config.db_path.exists()
              else nullcontext()) as storage:
            snap = build_day_snapshot(target, self.config, raw=slices, end=end, storage=storage)
            analysis, rules, slices = snap.analysis, snap.rules, snap.slices
            task_sessions = [s.to_dict() for s in snap.task_sessions]
            screenshot_events = snap.visual_events
            annotations = storage.get_stage_annotations(day) if storage else {}
            insights = storage.get_daily_insights(day) if storage else []
            inbox = storage.get_inbox_health() if storage else {"counts": {}}
            messages = storage.get_message_health() if storage else {"counts": {}}
        min_confidence = float(
            getattr(getattr(self.config, "vision", None), "min_confidence", 0.55)
        )
        stages = build_visual_timeline(
            task_sessions,
            screenshot_events,
            activity_slices=slices,
            rules=rules,
            annotations=annotations,
            min_confidence=min_confidence,
        )
        stage_spans = []
        for stage in stages:
            ref_starts = []
            ref_ends = []
            for ref in stage.get("_source_refs", []):
                if ref.get("kind") != "window":
                    continue
                try:
                    ref_ts = datetime.fromisoformat(str(ref.get("timestamp") or ""))
                except ValueError:
                    continue
                ref_starts.append(ref_ts)
                ref_ends.append(
                    ref_ts + timedelta(seconds=float(ref.get("duration_sec") or 0))
                )
            if ref_starts:
                stage_spans.append((min(ref_starts), max(ref_ends), stage["id"]))
        raw_rows = [
            self._raw_row(
                index,
                item,
                rules[index],
                stage_id=self._stage_id_for_slice(item, stage_spans),
            )
            for index, item in enumerate(slices)
            if not item.is_afk
        ]
        loaded = {
            "slices": slices,
            "rules": rules,
            "analysis": analysis,
            "stages": stages,
            "raw_rows": raw_rows,
            "insights": [self._public_insight(item) for item in insights],
            "action_center": {
                "inbox": inbox["counts"],
                "messages": messages["counts"],
            },
            "screenshot_events": screenshot_events,
        }
        self._cache[day] = (time.monotonic(), loaded)
        return loaded

    @staticmethod
    def _public_stage(stage: Dict[str, Any], *, detail: bool = False) -> Dict[str, Any]:
        result = {
            key: value
            for key, value in stage.items()
            if not key.startswith("_") and key != "visual_evidence"
        }
        if not detail:
            result["visual_observations"] = [
                {
                    "time": str(item.get("time") or ""),
                    "activity": str(item.get("activity") or ""),
                    "summary": str(item.get("summary") or ""),
                    "category": str(item.get("category") or "其他"),
                    "task_label": str(item.get("task_label") or ""),
                    "project_hint": str(item.get("project_hint") or ""),
                    "confidence": float(item.get("confidence") or 0.0),
                }
                for item in stage.get("visual_evidence", [])
            ]
        return result

    @staticmethod
    def _public_insight(item: Dict[str, Any]) -> Dict[str, Any]:
        return {
            key: value
            for key, value in item.items()
            if key
            in {
                "kind",
                "title",
                "body",
                "suggestion",
                "severity",
                "confidence",
            }
        }

    @staticmethod
    def _find_stage(loaded: Dict[str, Any], stage_id: str) -> Dict[str, Any]:
        stages = loaded.get("stages")
        if not isinstance(stages, list):
            raise DashboardNotFoundError("Work stage not found")
        for stage in stages:
            if isinstance(stage, dict) and stage.get("id") == stage_id:
                return stage
        raise DashboardNotFoundError("Work stage not found")

    @staticmethod
    def _affected_stages(
        stages: List[Dict[str, Any]], stage: Dict[str, Any], scope: str
    ) -> List[Dict[str, Any]]:
        if scope != "continuous":
            return [stage]
        index = stages.index(stage)
        context = str(stage.get("_context_key") or "")
        selected = [stage]
        cursor = index - 1
        while cursor >= 0:
            candidate = stages[cursor]
            if (
                candidate.get("activity_type") != stage.get("activity_type")
                or str(candidate.get("_context_key") or "") != context
            ):
                break
            selected.insert(0, candidate)
            cursor -= 1
        cursor = index + 1
        while cursor < len(stages):
            candidate = stages[cursor]
            if (
                candidate.get("activity_type") != stage.get("activity_type")
                or str(candidate.get("_context_key") or "") != context
            ):
                break
            selected.append(candidate)
            cursor += 1
        return selected

    @staticmethod
    def _similar_stage_ids(
        stages: List[Dict[str, Any]], source: Dict[str, Any]
    ) -> List[str]:
        source_apps = set(source.get("apps") or [])
        return [
            str(stage["id"])
            for stage in stages
            if stage is not source
            and source_apps.intersection(stage.get("apps") or [])
        ][:20]

    @staticmethod
    def _stage_id_for_slice(item: Any, stage_spans: List[Any]) -> Optional[str]:
        """Return the id of the stage whose time span overlaps this slice."""
        for start, end, stage_id in stage_spans:
            if not isinstance(start, datetime) or not isinstance(end, datetime):
                continue
            if item.start < end and item.end > start:
                return str(stage_id)
        return None

    @staticmethod
    def _raw_row(
        index: int, item: Any, rule: Any, *, stage_id: Optional[str] = None
    ) -> Dict[str, Any]:
        raw_id = hashlib.sha256(
            f"{item.start.isoformat()}\x1f{item.primary_app}\x1f{item.primary_title}".encode(
                "utf-8"
            )
        ).hexdigest()[:16]
        return {
            "id": raw_id,
            "index": index,
            "start": item.start.strftime("%H:%M:%S"),
            "end": item.end.strftime("%H:%M:%S"),
            "duration_sec": round(float(item.duration)),
            "app": str(item.primary_app or "unknown"),
            "title": str(item.primary_title or ""),
            "activity_type": str(rule.activity_type or "unknown"),
            "activity_label": ACTIVITY_LABELS.get(rule.activity_type, "其他"),
            "confidence": round(float(rule.confidence or 0.0), 2),
            "stage_id": stage_id,
        }

    def _vision_status(
        self,
        has_stages: bool,
        events: List[Dict[str, Any]],
        day: str,
    ) -> Dict[str, Any]:
        screenshot_config = getattr(self.config, "screenshot", None)
        screenshot_enabled = bool(
            getattr(screenshot_config, "enabled", False)
            and getattr(screenshot_config, "consent_granted", True)
        )
        vision_enabled = bool(
            getattr(getattr(self.config, "vision", None), "enabled", False)
        )
        state = (
            "disabled"
            if not screenshot_enabled
            else "ready"
            if vision_enabled and has_stages
            else "collecting"
        )
        remote_events = [
            item
            for item in events
            if str(item.get("vision_status") or "") in {"pending", "ok", "failed"}
        ]
        succeeded = [
            item for item in remote_events if item.get("vision_status") == "ok"
        ]
        failed = [
            item for item in remote_events if item.get("vision_status") == "failed"
        ]
        pending = [
            item for item in remote_events if item.get("vision_status") == "pending"
        ]
        blocked = [
            item
            for item in events
            if str(item.get("vision_status") or "")
            in {"no_key", "budget_blocked", "circuit_open"}
        ]
        vision_config = getattr(self.config, "vision", None)
        interval = int(getattr(screenshot_config, "interval_minutes", 10))
        latest = remote_events[-1] if remote_events else None
        latest_success = succeeded[-1] if succeeded else None
        last_error = failed[-1] if failed else None
        earliest_next = None
        if latest and day == date.today().isoformat():
            try:
                deadline = datetime.fromisoformat(str(latest["timestamp"])) + timedelta(
                    minutes=interval
                )
                current = datetime.now().astimezone()
                if deadline.tzinfo is None:
                    deadline = deadline.astimezone()
                if deadline > current:
                    earliest_next = deadline.isoformat(timespec="seconds")
            except (TypeError, ValueError):
                pass
        visual = {
            "interval_minutes": interval,
            "timeout_seconds": int(getattr(vision_config, "timeout_seconds", 90)),
            "attempts": len(remote_events),
            "succeeded": len(succeeded),
            "failed": len(failed),
            "pending": len(pending),
            "blocked": len(blocked),
            "latest_attempt_at": str(latest.get("timestamp")) if latest else None,
            "latest_success_at": (
                str(latest_success.get("timestamp")) if latest_success else None
            ),
            "earliest_next_attempt_at": earliest_next,
            "last_error": (
                {
                    "timestamp": str(last_error.get("timestamp") or ""),
                    "code": str(last_error.get("vision_error_code") or "unknown"),
                    "http_status": last_error.get("vision_http_status"),
                    "latency_ms": last_error.get("vision_latency_ms"),
                    "request_id": str(last_error.get("vision_request_id") or ""),
                }
                if last_error
                else None
            ),
        }
        return {
            "state": state,
            "screenshot_enabled": screenshot_enabled,
            "vision_enabled": vision_enabled,
            "raw_images_persisted": False,
            "visual": visual,
        }

    @staticmethod
    def _public_visual_attempt(item: Dict[str, Any]) -> Dict[str, Any]:
        timestamp = str(item.get("timestamp") or "")
        return {
            "id": int(item.get("id") or 0),
            "timestamp": timestamp,
            "time": timestamp[11:16] if len(timestamp) >= 16 else timestamp,
            "status": str(item.get("vision_status") or "unknown"),
            "error_code": str(item.get("vision_error_code") or ""),
            "http_status": item.get("vision_http_status"),
            "latency_ms": item.get("vision_latency_ms"),
            "request_id": str(item.get("vision_request_id") or ""),
        }

    @staticmethod
    def _headline(primary_type: str, stage_count: int, review_count: int) -> str:
        if stage_count == 0:
            return "当天暂无有效活动记录"
        label = ACTIVITY_LABELS.get(primary_type, "工作")
        suffix = f"，有 {review_count} 个阶段待确认" if review_count else ""
        return f"当天主要投入{label}，形成了 {stage_count} 个工作阶段{suffix}"

    @staticmethod
    def _validate_day(value: str) -> str:
        try:
            parsed = date.fromisoformat(str(value))
        except ValueError as exc:
            raise ValueError("date must use YYYY-MM-DD") from exc
        return parsed.isoformat()

    @staticmethod
    def _version(value: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("version must be a non-negative integer")
        return value
