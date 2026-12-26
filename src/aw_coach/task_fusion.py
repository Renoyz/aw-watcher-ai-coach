"""Fuse task signals with duration-based hysteresis to avoid session fragmentation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from aw_coach.task_models import WorkTask


@dataclass
class TaskFusionState:
    confirmed_task_id: Optional[str] = None
    confirmed_label: Optional[str] = None
    confirmed_project: Optional[str] = None
    confirmed_intent: str = "unknown"
    confirmed_confidence: float = 0.0
    pending_task_id: Optional[str] = None
    pending_sec: float = 0.0
    neutral_sec: float = 0.0


class TaskFusionEngine:
    """Confirm task switches only after a candidate persists long enough.

    Strong signals (confidence >= 0.9: user confirmation, issue/MR URLs)
    switch immediately.  Medium signals (branch/project moves) must
    accumulate ``confirm_seconds`` of *slice time* — two sub-second slices
    no longer confirm anything.  Weak signals never drive a switch.
    """

    STRONG_CONFIDENCE = 0.9
    MEDIUM_CONFIDENCE = 0.75
    MAX_NEUTRAL_CARRY_SECONDS = 180.0

    def __init__(self, confirm_seconds: float = 75.0) -> None:
        self.confirm_seconds = confirm_seconds
        self._state = TaskFusionState()

    @property
    def state(self) -> TaskFusionState:
        return self._state

    def restore_confirmed(
        self,
        *,
        task_id: str,
        label: str,
        project: Optional[str],
        intent: str,
        confidence: float,
    ) -> None:
        self._state.confirmed_task_id = task_id
        self._state.confirmed_label = label
        self._state.confirmed_project = project
        self._state.confirmed_intent = intent
        self._state.confirmed_confidence = confidence
        self.reset_pending()

    def reset_pending(self) -> None:
        """Drop the pending candidate (AFK gaps, long pauses)."""
        self._state.pending_task_id = None
        self._state.pending_sec = 0.0

    def clear_confirmed(self) -> None:
        self._state = TaskFusionState()

    def resolve(self, candidate: WorkTask, duration_sec: float = 0.0) -> WorkTask:
        if self._state.confirmed_task_id is None:
            if candidate.confidence >= self.MEDIUM_CONFIDENCE:
                self._confirm(candidate)
            return candidate

        if candidate.task_id == self._state.confirmed_task_id:
            self.reset_pending()
            if candidate.confidence > self._state.confirmed_confidence:
                self._confirm(candidate)
                return candidate
            if candidate.confidence < self.MEDIUM_CONFIDENCE:
                self._state.neutral_sec += max(0.0, duration_sec)
                if self._state.neutral_sec > self.MAX_NEUTRAL_CARRY_SECONDS:
                    self.clear_confirmed()
                    return candidate
            else:
                self._state.neutral_sec = 0.0
            return self._confirmed_task()

        # Same project, weaker candidate — keep the confirmed task (jitter).
        # Pending is left untouched: a title-less window is neutral evidence
        # and must not kill an in-progress upgrade; a *different* candidate
        # resets pending_sec on arrival anyway.
        if (
            candidate.project
            and candidate.project == self._state.confirmed_project
            and candidate.confidence < self._state.confirmed_confidence
        ):
            self._state.neutral_sec += max(0.0, duration_sec)
            if self._state.neutral_sec > self.MAX_NEUTRAL_CARRY_SECONDS:
                self.clear_confirmed()
                return candidate
            return self._confirmed_task()

        # Weak signals never drive a switch on their own.
        if candidate.confidence < self.MEDIUM_CONFIDENCE:
            self.reset_pending()
            self._state.neutral_sec += max(0.0, duration_sec)
            if self._state.neutral_sec > self.MAX_NEUTRAL_CARRY_SECONDS:
                self.clear_confirmed()
                return candidate
            return self._confirmed_task()

        # Strong signals (user_declared, issue/MR) switch immediately.
        if candidate.confidence >= self.STRONG_CONFIDENCE:
            self._confirm(candidate)
            self.reset_pending()
            return candidate

        # Medium signals must persist for confirm_seconds of slice time.
        duration = max(0.0, duration_sec)
        if candidate.task_id == self._state.pending_task_id:
            self._state.pending_sec += duration
        else:
            self._state.pending_task_id = candidate.task_id
            self._state.pending_sec = duration

        if self._state.pending_sec >= self.confirm_seconds:
            self._confirm(candidate)
            self.reset_pending()
            return candidate

        return self._confirmed_task()

    def _confirm(self, task: WorkTask) -> None:
        self._state.confirmed_task_id = task.task_id
        self._state.confirmed_label = task.label
        self._state.confirmed_project = task.project
        self._state.confirmed_intent = task.intent
        self._state.confirmed_confidence = task.confidence
        self._state.neutral_sec = 0.0

    def _confirmed_task(self) -> WorkTask:
        return WorkTask(
            task_id=self._state.confirmed_task_id or "unknown:unknown",
            label=self._state.confirmed_label or "unknown",
            project=self._state.confirmed_project,
            intent=self._state.confirmed_intent,
            confidence=self._state.confirmed_confidence,
        )
