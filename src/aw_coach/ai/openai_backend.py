"""OpenAI backend - batch classification via GPT-4o-mini."""

from __future__ import annotations

import json
import logging
import math
import time
from numbers import Real
from typing import Any, List, Mapping, Optional

from aw_coach.ai.base import LLM_ACTIVITY_TYPES, AIBackend, ClassificationResult
from aw_coach.ai.cost import estimate_operation_cost, reserve_retry
from aw_coach.collector import ActivitySlice

logger = logging.getLogger(__name__)


class LLMResponseError(ValueError):
    """Raised when an LLM response does not satisfy the classification contract."""


class OpenAIBackend(AIBackend):
    DEFAULT_TIMEOUT = 30.0
    TOTAL_DEADLINE = 45.0
    MAX_RETRIES = 1
    MAX_BATCH_SIZE = 8

    def __init__(
        self,
        api_key: str,
        model: str = "gpt-4o-mini",
        base_url: Optional[str] = None,
        model_pricing: Optional[Mapping[str, Any]] = None,
    ):
        import openai

        # Retry policy is owned by chat_completion so attempts cannot multiply.
        if base_url:
            self.client = openai.OpenAI(
                api_key=api_key,
                timeout=self.DEFAULT_TIMEOUT,
                max_retries=0,
                base_url=base_url,
            )
        else:
            self.client = openai.OpenAI(
                api_key=api_key,
                timeout=self.DEFAULT_TIMEOUT,
                max_retries=0,
            )
        self._openai = openai
        self.model = model
        self._model_pricing = dict(model_pricing or {})
        self.last_usage: Optional[dict] = None

    def chat_completion(self, **kwargs):
        """Call the API with one bounded retry for transient failures only."""
        if not math.isfinite(self.estimate_cost("chat_completion", 1)):
            raise ValueError(
                f"No pricing configured for model {self.model!r}; refusing external call"
            )
        deadline = time.monotonic() + self.TOTAL_DEADLINE
        requested_timeout = kwargs.pop("timeout", self.DEFAULT_TIMEOUT)
        try:
            requested_timeout = max(
                0.001, min(float(requested_timeout), self.DEFAULT_TIMEOUT)
            )
        except (TypeError, ValueError):
            requested_timeout = self.DEFAULT_TIMEOUT

        for attempt in range(self.MAX_RETRIES + 1):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("LLM request exceeded its total deadline")

            if attempt:
                reserve_retry()
            try:
                return self.client.chat.completions.create(
                    model=self.model,
                    timeout=min(requested_timeout, remaining),
                    **kwargs,
                )
            except Exception as e:
                if attempt >= self.MAX_RETRIES or not self._is_transient_error(e):
                    raise
                logger.debug("Transient LLM call failure; retrying once", exc_info=True)

        raise RuntimeError("unreachable")

    def _is_transient_error(self, error: Exception) -> bool:
        openai_module = getattr(self, "_openai", None)
        transient_types = []
        if openai_module is not None:
            for name in ("APIConnectionError", "APITimeoutError", "RateLimitError"):
                error_type = getattr(openai_module, name, None)
                if isinstance(error_type, type):
                    transient_types.append(error_type)
        if transient_types and isinstance(error, tuple(transient_types)):
            return True

        status_code = getattr(error, "status_code", None)
        return isinstance(status_code, int) and (status_code == 429 or status_code >= 500)

    def batch_classify(self, slices: List[ActivitySlice]) -> List[ClassificationResult]:
        if len(slices) > self.MAX_BATCH_SIZE:
            raise ValueError(
                f"batch_classify accepts at most {self.MAX_BATCH_SIZE} slices per request"
            )
        if not slices:
            return []

        self.last_usage = None
        prompt = self._build_batch_prompt(slices)
        response = self.chat_completion(
            messages=[{"role": "user", "content": prompt}],
            response_format={"type": "json_object"},
            temperature=0.1,
        )
        self.last_usage = _extract_usage(response)
        try:
            raw = response.choices[0].message.content
        except (AttributeError, IndexError, TypeError) as e:
            raise LLMResponseError("LLM response has no message content") from e
        if not isinstance(raw, str):
            raise LLMResponseError("LLM response content must be a string")
        return self._parse_response(raw, len(slices))

    def estimate_cost(self, operation: str, count: int) -> float:
        if operation == "batch_classify":
            input_tokens = 200 + count * 50
            output_tokens = count * 30
        else:
            input_tokens = 500
            output_tokens = 300
        configured = getattr(self, "_model_pricing", {}).get(self.model)
        if configured is not None:
            try:
                return (
                    input_tokens
                    / 1_000_000
                    * float(configured.input_per_million)
                    + output_tokens
                    / 1_000_000
                    * float(configured.output_per_million)
                )
            except (AttributeError, TypeError, ValueError):
                return math.inf
        return estimate_operation_cost(self.model, input_tokens, output_tokens)

    def _build_batch_prompt(self, slices: List[ActivitySlice]) -> str:
        lines = []
        for i, s in enumerate(slices, 1):
            start = s.start.strftime("%H:%M")
            end = s.end.strftime("%H:%M")
            app = self._sanitize(s.primary_app, 100)
            title = self._sanitize(s.primary_title, 200)
            url_part = f', url="{self._sanitize(s.web_url or "", 200)}"' if s.web_url else ""
            lines.append(f'{i}. [{start}-{end}] app="{app}", title="{title}"{url_part}')

        slice_list = "\n".join(lines)
        return f"""You are a work efficiency assistant. Classify each activity slice below.

Types: programming, terminal, ai_assisted, writing, meeting, communication,
research, design, entertainment, admin, social, unknown

Slices:
{slice_list}

Return JSON: {{"classifications": [{{"activity_type": "...", "confidence": 0.0-1.0}}]}}"""

    @staticmethod
    def _sanitize(text: str, max_len: int) -> str:
        cleaned = text.replace("{", "").replace("}", "").replace("\\", "")
        cleaned = "".join(c for c in cleaned if c.isprintable())
        return cleaned[:max_len]

    def _parse_response(self, raw: str, expected_count: int) -> List[ClassificationResult]:
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, TypeError) as e:
            raise LLMResponseError("LLM returned invalid JSON") from e
        if not isinstance(data, dict):
            raise LLMResponseError("LLM response must be a JSON object")

        items = data.get("classifications")
        if not isinstance(items, list):
            raise LLMResponseError("LLM response classifications must be an array")
        if len(items) != expected_count:
            raise LLMResponseError(
                f"LLM returned {len(items)} classifications; expected {expected_count}"
            )

        results = []
        for item in items:
            if not self._valid_item(item):
                results.append(ClassificationResult("unknown", 0.0, "llm_invalid"))
                continue
            results.append(
                ClassificationResult(
                    activity_type=item["activity_type"],
                    confidence=float(item["confidence"]),
                    method="llm_batch",
                )
            )

        return results

    @staticmethod
    def _valid_item(item: Any) -> bool:
        if not isinstance(item, dict):
            return False
        activity_type = item.get("activity_type")
        confidence = item.get("confidence")
        if activity_type not in LLM_ACTIVITY_TYPES:
            return False
        if isinstance(confidence, bool) or not isinstance(confidence, Real):
            return False
        return math.isfinite(float(confidence)) and 0.0 <= float(confidence) <= 1.0


def _extract_usage(response) -> Optional[dict]:
    usage = getattr(response, "usage", None)
    if usage is None:
        return None
    if isinstance(usage, dict):
        prompt_tokens = usage.get("prompt_tokens", 0)
        completion_tokens = usage.get("completion_tokens", 0)
    else:
        prompt_tokens = getattr(usage, "prompt_tokens", 0)
        completion_tokens = getattr(usage, "completion_tokens", 0)
    return {
        "prompt_tokens": int(prompt_tokens or 0),
        "completion_tokens": int(completion_tokens or 0),
    }
