"""Hybrid backend - rules first, LLM for uncertain, cost-gated."""

from __future__ import annotations

import logging
import math
from numbers import Real
from typing import List, Optional, Union

from aw_coach.ai.base import LLM_ACTIVITY_TYPES, AIBackend, ClassificationResult
from aw_coach.ai.cost import CostController, budgeted
from aw_coach.collector import ActivitySlice
from aw_coach.rules.engine import RuleEngine, RuleResult
from aw_coach.storage import Storage

logger = logging.getLogger(__name__)

Classification = Union[RuleResult, ClassificationResult]


class HybridBackend:
    MAX_BATCH_SIZE = 8

    def __init__(
        self,
        rule_engine: RuleEngine,
        llm_backend: AIBackend,
        cost_controller: CostController,
        threshold: float = 0.85,
        low_confidence_threshold: float = 0.5,
        storage: Optional[Storage] = None,
    ):
        self.rules = rule_engine
        self.llm = llm_backend
        self.cost = cost_controller
        self.threshold = threshold
        # Kept for constructor compatibility. Very-low-confidence results are now
        # eligible for LLM refinement instead of being discarded before the cost gate.
        self.low_confidence_threshold = low_confidence_threshold
        self.storage = storage

    def batch_classify(self, slices: List[ActivitySlice]) -> List[Classification]:
        """Use rules as durable defaults and selectively improve them with the LLM."""
        results: List[Classification] = []
        uncertain_indices: List[int] = []
        uncertain_slices: List[ActivitySlice] = []

        for i, s in enumerate(slices):
            rule_result = self.rules.classify(s.primary_app, s.primary_title, s.web_url)
            # Keep the complete object as the durable default. In particular, do not
            # lose rule_name or skip_screenshot when the budget or API is unavailable.
            results.append(rule_result)
            skip_llm = (
                s.is_afk
                or rule_result.skip_analysis
                or rule_result.skip_screenshot
                or rule_result.activity_type == "sensitive"
            )
            if rule_result.confidence < self.threshold and not skip_llm:
                uncertain_indices.append(i)
                uncertain_slices.append(s)

        for offset in range(0, len(uncertain_slices), self.MAX_BATCH_SIZE):
            chunk = uncertain_slices[offset : offset + self.MAX_BATCH_SIZE]
            indices = uncertain_indices[offset : offset + self.MAX_BATCH_SIZE]
            self._classify_chunk(chunk, indices, results)

        return results

    def _classify_chunk(
        self,
        slices: List[ActivitySlice],
        indices: List[int],
        results: List[Classification],
    ) -> None:
        try:
            estimated_cost = self.llm.estimate_cost("batch_classify", len(slices))
        except Exception as e:
            logger.warning("Unable to estimate LLM cost; keeping rule results: %s", e)
            return
        if (
            isinstance(estimated_cost, bool)
            or not isinstance(estimated_cost, Real)
            or not math.isfinite(float(estimated_cost))
            or estimated_cost < 0
        ):
            logger.warning("Invalid or unknown LLM cost; keeping rule results")
            return
        try:
            budget_allows_call = self.cost.can_use_llm(float(estimated_cost))
        except Exception as e:
            logger.warning("Unable to check LLM budget; keeping rule results: %s", e)
            return
        if not budget_allows_call:
            return

        self._reset_usage()
        try:
            with budgeted(self.cost, self.llm, "batch_classify", float(estimated_cost)):
                completed = False
                try:
                    llm_results = self.llm.batch_classify(slices)
                    completed = True
                    if not isinstance(llm_results, list) or len(llm_results) != len(slices):
                        logger.warning("LLM returned the wrong number or type of classifications")
                        return
                    for index, llm_result in zip(indices, llm_results):
                        if self._valid_llm_result(llm_result):
                            results[index] = llm_result
                        else:
                            logger.warning("Invalid LLM classification; keeping rule result")
                except Exception as e:
                    logger.warning("LLM batch_classify failed; keeping rule results: %s", e)
                finally:
                    self._track_call(len(slices), allow_estimate=completed)

        except Exception as exc:
            logger.warning("Cannot reserve budget for classification: %s", exc)
            return

    def _reset_usage(self) -> None:
        if hasattr(self.llm, "last_usage"):
            try:
                self.llm.last_usage = None
            except (AttributeError, TypeError):
                pass

    def _track_call(self, count: int, allow_estimate: bool) -> None:
        usage = getattr(self.llm, "last_usage", None)
        if isinstance(usage, dict):
            input_tokens = usage.get("prompt_tokens", 0)
            output_tokens = usage.get("completion_tokens", 0)
        else:
            input_tokens = 0
            output_tokens = 0

        if not isinstance(input_tokens, int) or input_tokens < 0:
            input_tokens = 0
        if not isinstance(output_tokens, int) or output_tokens < 0:
            output_tokens = 0
        if input_tokens <= 0 and output_tokens <= 0:
            if not allow_estimate:
                return
            input_tokens = 200 + count * 50
            output_tokens = count * 30
        try:
            self.cost.track_call(
                getattr(self.llm, "model", "unknown"),
                input_tokens,
                output_tokens,
                "batch_classify",
            )
        except Exception:
            logger.warning("Failed to track LLM classification cost", exc_info=True)

    @staticmethod
    def _valid_llm_result(result: object) -> bool:
        if not isinstance(result, ClassificationResult):
            return False
        if result.method == "llm_invalid":
            return False
        if result.activity_type not in LLM_ACTIVITY_TYPES:
            return False
        confidence = result.confidence
        if isinstance(confidence, bool) or not isinstance(confidence, Real):
            return False
        return math.isfinite(float(confidence)) and 0.0 <= float(confidence) <= 1.0
