"""Unified slice classification service."""

from __future__ import annotations

import logging
import math
from numbers import Real
from pathlib import Path
from typing import Callable, Dict, List, Optional, Protocol, Set, Tuple, Union

from aw_coach.ai.base import AIBackend, ClassificationResult
from aw_coach.ai.cost import CostController, budgeted
from aw_coach.collector import ActivitySlice
from aw_coach.config import Config, CostConfig
from aw_coach.rules.engine import RuleEngine, RuleResult

logger = logging.getLogger(__name__)

Classification = Union[RuleResult, ClassificationResult]


class SliceClassifier(Protocol):
    def batch_classify(self, slices: List[ActivitySlice]) -> List[Classification]: ...


class RuleOnlyClassifier:
    """Adapter that gives RuleEngine the same interface as HybridBackend."""

    def __init__(self, rule_engine: RuleEngine):
        self.rule_engine = rule_engine

    def batch_classify(self, slices: List[ActivitySlice]) -> List[Classification]:
        return [
            self.rule_engine.classify(s.primary_app, s.primary_title, s.web_url)
            for s in slices
        ]


class LLMOnlyClassifier:
    """Cost-gated LLM classification with local privacy filtering."""

    MAX_BATCH_SIZE = 8

    def __init__(
        self,
        llm_backend: AIBackend,
        cost_controller: CostController,
        privacy_rules: Optional[RuleEngine] = None,
    ):
        self.llm = llm_backend
        self.cost = cost_controller
        self.privacy_rules = privacy_rules

    def batch_classify(self, slices: List[ActivitySlice]) -> List[Classification]:
        if not slices:
            return []

        results: Dict[int, Classification] = {}
        remote: List[Tuple[int, ActivitySlice]] = []
        for index, activity_slice in enumerate(slices):
            private_result = self._privacy_result(activity_slice)
            if private_result is not None:
                results[index] = private_result
            else:
                remote.append((index, activity_slice))

        for offset in range(0, len(remote), self.MAX_BATCH_SIZE):
            indexed_chunk = remote[offset : offset + self.MAX_BATCH_SIZE]
            chunk_results = self._classify_chunk([item[1] for item in indexed_chunk])
            for (index, _), result in zip(indexed_chunk, chunk_results):
                results[index] = result

        return [results[index] for index in range(len(slices))]

    def _privacy_result(self, activity_slice: ActivitySlice) -> Optional[Classification]:
        if activity_slice.is_afk:
            return ClassificationResult("unknown", 0.0, "llm_skipped")
        if self.privacy_rules is None:
            return None
        try:
            rule_result = self.privacy_rules.classify(
                activity_slice.primary_app,
                activity_slice.primary_title,
                activity_slice.web_url,
            )
        except Exception:
            logger.warning("Local privacy classification failed; skipping external call")
            return ClassificationResult("unknown", 0.0, "llm_skipped")
        if (
            rule_result.skip_analysis
            or rule_result.skip_screenshot
            or rule_result.activity_type == "sensitive"
        ):
            return rule_result
        return None

    def _classify_chunk(self, slices: List[ActivitySlice]) -> List[Classification]:
        fallback: List[Classification] = [
            ClassificationResult("unknown", 0.0, "llm_unavailable") for _ in slices
        ]
        try:
            estimated_cost = self.llm.estimate_cost("batch_classify", len(slices))
        except Exception as e:
            logger.warning("Unable to estimate LLM cost: %s", e)
            return fallback
        if (
            isinstance(estimated_cost, bool)
            or not isinstance(estimated_cost, Real)
            or not math.isfinite(float(estimated_cost))
            or estimated_cost < 0
        ):
            logger.warning("Invalid or unknown LLM cost; skipping external call")
            return fallback
        try:
            budget_allows_call = self.cost.can_use_llm(float(estimated_cost))
        except Exception as e:
            logger.warning("Unable to check LLM budget; skipping external call: %s", e)
            return fallback
        if not budget_allows_call:
            return fallback

        if hasattr(self.llm, "last_usage"):
            try:
                self.llm.last_usage = None
            except (AttributeError, TypeError):
                pass
        try:
            with budgeted(self.cost, self.llm, "batch_classify", float(estimated_cost)):
                completed = False
                try:
                    llm_results = self.llm.batch_classify(slices)
                    completed = True
                    if not isinstance(llm_results, list) or len(llm_results) != len(slices):
                        logger.warning("LLM returned the wrong number or type of classifications")
                        return fallback
                    return llm_results
                except Exception as e:
                    logger.warning("LLM classification failed: %s", e)
                    return fallback
                finally:
                    self._track_call(len(slices), allow_estimate=completed)

        except Exception as exc:
            logger.warning("Cannot reserve budget for classification: %s", exc)
            return fallback

    def _track_call(self, count: int, allow_estimate: bool) -> None:
        usage = getattr(self.llm, "last_usage", None)
        input_tokens = usage.get("prompt_tokens", 0) if isinstance(usage, dict) else 0
        output_tokens = usage.get("completion_tokens", 0) if isinstance(usage, dict) else 0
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


class StorageScopedClassifier:
    """Open cost storage only for the duration of a classification call.

    The scheduler keeps classifiers alive for the daemon lifetime. Keeping a
    ``Storage`` inside either the classifier or ``CostController`` would therefore
    retain an extra SQLite connection indefinitely. This adapter owns no open
    storage between calls; callers do not need a separate close protocol.
    """

    def __init__(
        self,
        *,
        mode: str,
        db_path: Path,
        cost_config: CostConfig,
        rule_engine: RuleEngine,
        llm_backend: AIBackend,
        hybrid_fallback: Optional[Callable[[Exception], RuleOnlyClassifier]] = None,
    ) -> None:
        self.mode = mode
        self.db_path = db_path
        self.cost_config = cost_config
        self.rule_engine = rule_engine
        self.llm = llm_backend
        self.hybrid_fallback = hybrid_fallback
        self._cost_alerts_sent: Set[float] = set()

    def batch_classify(self, slices: List[ActivitySlice]) -> List[Classification]:
        if not slices:
            return []

        from aw_coach.storage import Storage

        try:
            with Storage(self.db_path) as storage:
                cost = CostController(self.cost_config, storage)
                # Preserve CostController's once-per-process alert behavior while
                # replacing only its short-lived Storage dependency.
                cost._alerts_sent = self._cost_alerts_sent
                if self.mode == "openai":
                    classifier: SliceClassifier = LLMOnlyClassifier(
                        self.llm,
                        cost,
                        privacy_rules=self.rule_engine,
                    )
                else:
                    from aw_coach.ai.hybrid import HybridBackend

                    classifier = HybridBackend(
                        self.rule_engine,
                        self.llm,
                        cost,
                        storage=storage,
                    )
                return classifier.batch_classify(slices)
        except Exception as error:
            if self.mode == "hybrid" and self.hybrid_fallback is not None:
                return self.hybrid_fallback(error).batch_classify(slices)
            raise


def create_classifier(
    config: Config,
    on_hybrid_fallback: Optional[Callable[[Exception], None]] = None,
) -> SliceClassifier:
    """Create the configured classifier, falling back to rules if hybrid cannot start."""
    rule_engine = RuleEngine.with_all_rules()

    def fallback_to_rules(reason: Exception) -> RuleOnlyClassifier:
        if on_hybrid_fallback is not None:
            on_hybrid_fallback(reason)
        else:
            logger.warning(
                "Failed to initialize hybrid backend; falling back to rule_only: %s",
                reason,
            )
        return RuleOnlyClassifier(rule_engine)

    if config.ai.backend == "openai":
        if not config.ai.openai.api_key:
            raise ValueError(
                "ai.backend=openai requires ai.openai.api_key. "
                "Set it in config or use ${ENV_VAR}."
            )
        from aw_coach.ai.openai_backend import OpenAIBackend

        llm = OpenAIBackend(
            api_key=config.ai.openai.api_key,
            model=config.ai.openai.model,
            base_url=config.ai.openai.base_url,
            model_pricing=config.cost.model_pricing,
        )
        return StorageScopedClassifier(
            mode="openai",
            db_path=config.db_path,
            cost_config=config.cost,
            rule_engine=rule_engine,
            llm_backend=llm,
        )

    if config.ai.backend == "hybrid":
        if not config.ai.openai.api_key:
            return fallback_to_rules(
                ValueError(
                    "ai.backend=hybrid has no ai.openai.api_key; "
                    "using rule_only fallback"
                )
            )
        try:
            from aw_coach.ai.openai_backend import OpenAIBackend

            llm = OpenAIBackend(
                api_key=config.ai.openai.api_key,
                model=config.ai.openai.model,
                base_url=config.ai.openai.base_url,
                model_pricing=config.cost.model_pricing,
            )
            return StorageScopedClassifier(
                mode="hybrid",
                db_path=config.db_path,
                cost_config=config.cost,
                rule_engine=rule_engine,
                llm_backend=llm,
                hybrid_fallback=fallback_to_rules,
            )
        except Exception as e:
            return fallback_to_rules(e)

    return RuleOnlyClassifier(rule_engine)


def classify_slices(config: Config, slices: List[ActivitySlice]) -> List[Classification]:
    """Classify slices with the configured backend."""
    return create_classifier(config).batch_classify(slices)
