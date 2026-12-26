"""Track task sessions over time with merge rules."""

from __future__ import annotations

import json
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, List, Optional

from aw_coach.enriched_state import SemanticWorkState
from aw_coach.task_models import TaskEvidence, TaskSession, WorkTask, task_local_date

MERGE_GAP_SEC = 300
ORPHAN_SEC = 120
_BLOCKING_SIGNALS = frozenset({"stuck", "search_loop", "ai_loop"})
_BLOCKING_RISK_LEVELS = frozenset({"stuck"})


def _as_utc(value: datetime) -> datetime:
    """Normalize datetimes for arithmetic while treating naive input as local."""
    if value.tzinfo is None:
        value = value.astimezone()
    return value.astimezone(timezone.utc)


def _elapsed_seconds(later: datetime, earlier: datetime) -> float:
    return (_as_utc(later) - _as_utc(earlier)).total_seconds()


def _local_midnight(day: date, reference: datetime) -> datetime:
    if reference.tzinfo is None:
        return datetime.combine(day, time.min)
    local_reference = reference.astimezone()
    return datetime.combine(day, time.min, tzinfo=local_reference.tzinfo)


class TaskSessionTracker:
    def __init__(self) -> None:
        self._current: Optional[TaskSession] = None
        self._completed: List[TaskSession] = []
        self._last_update: Optional[datetime] = None

    @property
    def current_session(self) -> Optional[TaskSession]:
        return self._current

    @property
    def completed_sessions(self) -> List[TaskSession]:
        return list(self._completed)

    def update(
        self,
        task: WorkTask,
        state: SemanticWorkState,
        now: datetime,
        *,
        evidence: Optional[List[TaskEvidence]] = None,
        source: Optional[Dict[str, Any]] = None,
        observation_duration_sec: Optional[float] = None,
    ) -> TaskSession:
        initial_elapsed = (
            60.0
            if observation_duration_sec is None
            else max(0.0, min(float(observation_duration_sec), 300.0))
        )
        elapsed = initial_elapsed
        raw_elapsed = initial_elapsed
        if self._last_update is not None:
            raw_elapsed = _elapsed_seconds(now, self._last_update)
            elapsed = max(0.0, min(raw_elapsed, 300.0))
        self._last_update = now

        now_local_date = task_local_date(now)
        current_date = None
        if self._current is not None:
            try:
                current_date = date.fromisoformat(
                    self._current.local_date
                    or task_local_date(self._current.started_at)
                )
            except ValueError:
                current_date = date.fromisoformat(task_local_date(self._current.started_at))
        observed_date = date.fromisoformat(now_local_date)
        if self._current is not None and current_date and current_date < observed_date:
            old_date = current_date
            old_midnight = _local_midnight(old_date + timedelta(days=1), now)
            current_day_start = _local_midnight(observed_date, now)
            previous_elapsed = 0.0
            if self._last_update is not None and 0 <= raw_elapsed <= 300:
                last_observed = (
                    self._current.last_observed_at or self._current.started_at
                )
                previous_elapsed = max(
                    0.0,
                    min(elapsed, _elapsed_seconds(old_midnight, last_observed)),
                )
            self._current.accumulated_sec += previous_elapsed
            self._current.last_observed_at = old_midnight
            self._finalize_current(old_midnight)
            self._current = self._new_session(
                task,
                current_day_start,
                evidence=evidence,
                source=source,
                local_date=now_local_date,
            )
            elapsed -= previous_elapsed

        if self._current is None or self._current.task_id != task.task_id:
            if self._current is not None:
                self._finalize_current(now)
            self._current = self._new_session(
                task,
                now,
                evidence=evidence,
                source=source,
                local_date=now_local_date,
            )

        self._current.accumulated_sec += elapsed
        self._current.last_observed_at = now
        self._merge_evidence(self._current, evidence or task.evidence)
        if source:
            self._current.source.update(
                {key: value for key, value in source.items() if value is not None}
            )
        if state.likely_mode and state.likely_mode not in self._current.modes:
            self._current.modes.append(state.likely_mode)
        if (
            state.detected_signal in _BLOCKING_SIGNALS
            and state.detected_signal not in self._current.blockers
        ):
            self._current.blockers.append(state.detected_signal)
        if (
            state.risk_level in _BLOCKING_RISK_LEVELS
            and state.risk_level not in self._current.blockers
        ):
            self._current.blockers.append(state.risk_level)
        self._current.confidence = max(self._current.confidence, task.confidence)
        return self._current

    def pause(self, observed_at: Optional[datetime] = None) -> None:
        """End the active session without charging time after the last observation."""
        if self._current is not None:
            end = (
                observed_at
                or self._current.last_observed_at
                or self._last_update
                or self._current.started_at
            )
            last_observed = self._current.last_observed_at or self._current.started_at
            if _elapsed_seconds(end, last_observed) < 0:
                end = last_observed
            self._finalize_current(end)
        self._last_update = None

    @staticmethod
    def _new_session(
        task: WorkTask,
        started_at: datetime,
        *,
        evidence: Optional[List[TaskEvidence]],
        source: Optional[Dict[str, Any]],
        local_date: str,
    ) -> TaskSession:
        return TaskSession(
            task_id=task.task_id,
            label=task.label,
            project=task.project,
            intent=task.intent,
            started_at=started_at,
            confidence=task.confidence,
            evidence=list(evidence or task.evidence),
            source=dict(source or {}),
            local_date=local_date,
            last_observed_at=started_at,
        )

    def _finalize_current(self, now: datetime) -> None:
        if self._current is None:
            return
        self._current.ended_at = now
        self._current.last_observed_at = now
        if self._current.blockers:
            self._current.outcome = "blocked"
        elif self._current.accumulated_sec >= 600:
            self._current.outcome = "progressed"
        elif self._current.accumulated_sec < ORPHAN_SEC:
            self._current.outcome = "abandoned"
        else:
            self._current.outcome = "abandoned"
        self._completed.append(self._current)
        self._merge_completed()
        self._current = None

    def _merge_completed(self) -> None:
        if len(self._completed) < 2:
            return
        merged: List[TaskSession] = []
        for session in self._completed:
            if not merged:
                merged.append(session)
                continue
            prev = merged[-1]
            gap = 0.0
            if prev.ended_at and session.started_at:
                gap = _elapsed_seconds(session.started_at, prev.ended_at)
            if (
                prev.task_id == session.task_id
                and not prev.source.get("user_confirmed")
                and not session.source.get("user_confirmed")
                and prev.local_date == session.local_date
                and gap >= 0
                and gap < MERGE_GAP_SEC
            ):
                prev.accumulated_sec += session.accumulated_sec
                prev.ended_at = session.ended_at
                for mode in session.modes:
                    if mode not in prev.modes:
                        prev.modes.append(mode)
                for blocker in session.blockers:
                    if blocker not in prev.blockers:
                        prev.blockers.append(blocker)
                if session.outcome == "blocked":
                    prev.outcome = "blocked"
            else:
                merged.append(session)
        self._completed = merged

    def flush(self, now: datetime) -> None:
        if self._current is not None:
            current_date = self._current.local_date or task_local_date(
                self._current.started_at
            )
            if current_date != task_local_date(now):
                end = _local_midnight(
                    date.fromisoformat(current_date) + timedelta(days=1),
                    now,
                )
                self._finalize_current(end)
            else:
                self._finalize_current(now)
            self._last_update = now

    def drain_completed(self) -> List[TaskSession]:
        """Return completed sessions and clear them (persist-once semantics)."""
        drained = self._completed
        self._completed = []
        return drained

    def to_dict(self) -> Dict[str, Any]:
        return {
            "current": self._session_to_dict(self._current),
            "completed": [
                self._session_to_dict(session) for session in self._completed
            ],
            "last_update": self._last_update.isoformat() if self._last_update else None,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)

    @classmethod
    def from_json(cls, raw: str) -> "TaskSessionTracker":
        data = json.loads(raw)
        if not isinstance(data, dict):
            return cls()
        tracker = cls()
        tracker._current = cls._session_from_dict(data.get("current"))
        completed = data.get("completed") or []
        if isinstance(completed, list):
            tracker._completed = [
                session
                for session in (cls._session_from_dict(item) for item in completed)
                if session is not None
            ]
        tracker._last_update = cls._parse_datetime(data.get("last_update"))
        return tracker

    @classmethod
    def from_active_session(
        cls,
        session: TaskSession,
        *,
        last_update: Optional[datetime] = None,
    ) -> "TaskSessionTracker":
        tracker = cls()
        tracker._current = session
        tracker._last_update = (
            last_update
            or session.last_observed_at
            or session.ended_at
            or session.started_at
        )
        return tracker

    @staticmethod
    def _session_to_dict(session: Optional[TaskSession]) -> Optional[Dict[str, Any]]:
        if session is None:
            return None
        return session.to_dict()

    @classmethod
    def _session_from_dict(cls, data: Any) -> Optional[TaskSession]:
        if not isinstance(data, dict):
            return None
        try:
            return TaskSession.from_dict(data)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _merge_evidence(
        session: TaskSession,
        evidence: Optional[List[TaskEvidence]],
    ) -> None:
        if not evidence:
            return
        seen = {(item.source, item.value) for item in session.evidence}
        for item in evidence:
            key = (item.source, item.value)
            if key in seen:
                continue
            session.evidence.append(item)
            seen.add(key)

    @staticmethod
    def _parse_datetime(value: Any) -> Optional[datetime]:
        if not value:
            return None
        if isinstance(value, datetime):
            return value
        try:
            return datetime.fromisoformat(str(value))
        except ValueError:
            return None
