"""Detector: unknown / low-confidence mode persisting for too long."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, List, Optional

from aw_coach.detectors.base import AgentSignal, Detector

if TYPE_CHECKING:
    from aw_coach.enriched_state import SemanticWorkState


class UnknownDetector(Detector):
    """Log when the user has been in 'unknown' mode for a suspicious length."""

    THRESHOLD_MIN = 20  # minutes

    def detect(
        self,
        state: "SemanticWorkState",
        history: List["SemanticWorkState"],
    ) -> Optional[AgentSignal]:
        if state.likely_mode != "unknown":
            return None
        if state.active_block_minutes >= self.THRESHOLD_MIN:
            logging.getLogger(__name__).debug(
                "Unknown mode persisted for %d min", state.active_block_minutes
            )
        return None
