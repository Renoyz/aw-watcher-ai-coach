"""Tests for AI backend layer - CostController, OpenAI, Hybrid."""

import json
import math
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from aw_coach.ai.base import AIBackend, ClassificationResult
from aw_coach.ai.cost import CostController
from aw_coach.ai.hybrid import HybridBackend
from aw_coach.ai.openai_backend import LLMResponseError, OpenAIBackend
from aw_coach.ai.suggestions import _parse_response as parse_suggestion_response
from aw_coach.collector import ActivitySlice
from aw_coach.config import CostConfig
from aw_coach.rules.engine import RuleEngine, RuleResult
from aw_coach.storage import Storage


@pytest.fixture
def storage(tmp_path):
    with Storage(tmp_path / "test.db") as scoped_storage:
        yield scoped_storage


@pytest.fixture
def cost_controller(storage):
    config = CostConfig(monthly_budget_usd=5.0, alert_thresholds=[0.5, 0.8, 1.0])
    return CostController(config, storage)


def _slice(app="chrome", title="page", url=None):
    t = datetime(2026, 5, 30, 9, 0)
    return ActivitySlice(
        start=t, end=t + timedelta(minutes=15),
        duration=900, is_afk=False,
        primary_app=app, primary_title=title, web_url=url,
    )


class TestCostController:
    def test_can_use_llm_within_budget(self, cost_controller):
        assert cost_controller.can_use_llm(0.05) is True

    def test_cannot_use_llm_over_budget(self, cost_controller, storage):
        storage.record_cost("gpt-4o-mini", 1000, 500, 4.98, "batch")
        assert cost_controller.can_use_llm(0.05) is False

    def test_track_call_records_cost(self, cost_controller, storage):
        cost_controller.track_call("gpt-4o-mini", 500, 100, "batch_classify")
        total = storage.get_monthly_cost()
        assert total > 0

    def test_unknown_model_is_not_recorded_at_guessed_price(self, cost_controller):
        with pytest.raises(ValueError, match="No pricing configured"):
            cost_controller.track_call("custom-unpriced-model", 500, 100, "batch")

    def test_custom_model_pricing_uses_per_million_units(self, storage):
        from aw_coach.config import ModelPricing

        config = CostConfig(
            monthly_budget_usd=5,
            model_pricing={
                "vision-model": ModelPricing(
                    input_per_million=2.0,
                    output_per_million=4.0,
                )
            },
        )
        controller = CostController(config, storage)
        cost = controller.track_call(
            "vision-model", 1_000_000, 500_000, "vision"
        )
        assert cost == pytest.approx(4.0)

    def test_authorize_call_blocks_unknown_price_by_default(self, cost_controller):
        decision = cost_controller.authorize_call(
            "custom-unpriced-model", 8192, 4096
        )

        assert decision.allowed is False
        assert decision.reason == "pricing_missing"
        assert decision.estimated_cost_usd is None

    def test_authorize_call_allows_explicit_unpriced_exception(self, cost_controller):
        decision = cost_controller.authorize_call(
            "custom-unpriced-model",
            8192,
            4096,
            allow_unpriced=True,
        )

        assert decision.allowed is True
        assert decision.reason == "unpriced_override"
        assert decision.estimated_cost_usd is None

    def test_authorize_call_blocks_when_estimate_exceeds_budget(self, storage):
        from aw_coach.config import ModelPricing

        controller = CostController(
            CostConfig(
                monthly_budget_usd=0.01,
                model_pricing={
                    "vision-model": ModelPricing(
                        input_per_million=10.0,
                        output_per_million=20.0,
                    )
                },
            ),
            storage,
        )

        decision = controller.authorize_call("vision-model", 8192, 4096)

        assert decision.allowed is False
        assert decision.reason == "monthly_budget"
        assert decision.estimated_cost_usd is not None

    def test_this_month_total(self, cost_controller, storage):
        storage.record_cost("gpt-4o-mini", 500, 100, 0.05, "op1")
        storage.record_cost("gpt-4o-mini", 300, 80, 0.03, "op2")
        assert cost_controller.this_month_total() == pytest.approx(0.08)


class TestOpenAIBackend:
    def test_parse_valid_response(self):
        backend = OpenAIBackend.__new__(OpenAIBackend)
        backend.model = "gpt-4o-mini"
        raw = json.dumps({
            "classifications": [
                {"activity_type": "programming", "confidence": 0.85},
                {"activity_type": "entertainment", "confidence": 0.90},
            ]
        })
        results = backend._parse_response(raw, 2)
        assert len(results) == 2
        assert results[0].activity_type == "programming"
        assert results[1].activity_type == "entertainment"

    def test_parse_invalid_json_is_rejected(self):
        backend = OpenAIBackend.__new__(OpenAIBackend)
        backend.model = "gpt-4o-mini"
        with pytest.raises(LLMResponseError, match="invalid JSON"):
            backend._parse_response("not json at all", 3)

    def test_parse_wrong_item_count_is_rejected(self):
        backend = OpenAIBackend.__new__(OpenAIBackend)
        backend.model = "gpt-4o-mini"
        raw = json.dumps({"classifications": [
            {"activity_type": "research", "confidence": 0.7},
        ]})
        with pytest.raises(LLMResponseError, match="expected 3"):
            backend._parse_response(raw, 3)

    @pytest.mark.parametrize(
        "payload",
        [
            [],
            {},
            {"classifications": {}},
            {"results": []},
        ],
    )
    def test_parse_requires_object_with_classifications_array(self, payload):
        backend = OpenAIBackend.__new__(OpenAIBackend)

        with pytest.raises(LLMResponseError):
            backend._parse_response(json.dumps(payload), 0)

    @pytest.mark.parametrize(
        "item",
        [
            None,
            {"activity_type": "not-a-real-type", "confidence": 0.7},
            {"activity_type": "research", "confidence": -0.1},
            {"activity_type": "research", "confidence": 1.1},
            {"activity_type": "research", "confidence": True},
            {"activity_type": "research", "confidence": "0.7"},
        ],
    )
    def test_parse_invalid_item_is_marked_for_per_item_fallback(self, item):
        backend = OpenAIBackend.__new__(OpenAIBackend)
        raw = json.dumps({
            "classifications": [
                {"activity_type": "programming", "confidence": 0.9},
                item,
            ]
        })

        results = backend._parse_response(raw, 2)

        assert results[0] == ClassificationResult("programming", 0.9, "llm_batch")
        assert results[1] == ClassificationResult("unknown", 0.0, "llm_invalid")

    def test_estimate_cost(self):
        backend = OpenAIBackend.__new__(OpenAIBackend)
        backend.model = "gpt-4o-mini"
        cost = backend.estimate_cost("batch_classify", 8)
        assert cost > 0
        assert cost < 0.1  # Should be very cheap for gpt-4o-mini

    def test_unknown_model_cost_is_infinite(self):
        backend = OpenAIBackend.__new__(OpenAIBackend)
        backend.model = "custom-unpriced-model"

        assert math.isinf(backend.estimate_cost("batch_classify", 1))

    def test_custom_model_pricing_makes_backend_cost_finite(self):
        from aw_coach.config import ModelPricing

        backend = OpenAIBackend.__new__(OpenAIBackend)
        backend.model = "custom-model"
        backend._model_pricing = {
            "custom-model": ModelPricing(
                input_per_million=2.0,
                output_per_million=4.0,
            )
        }

        assert backend.estimate_cost("batch_classify", 1) == pytest.approx(
            250 / 1_000_000 * 2.0 + 30 / 1_000_000 * 4.0
        )

    def test_client_disables_sdk_retries(self, monkeypatch):
        constructor = MagicMock()
        monkeypatch.setitem(sys.modules, "openai", SimpleNamespace(OpenAI=constructor))

        OpenAIBackend("secret", model="gpt-4o-mini", base_url="https://example.test/v1")

        constructor.assert_called_once_with(
            api_key="secret",
            timeout=OpenAIBackend.DEFAULT_TIMEOUT,
            max_retries=0,
            base_url="https://example.test/v1",
        )

    def test_transient_failure_retries_once_with_remaining_deadline(self, monkeypatch):
        class TransientError(Exception):
            status_code = 503

        create = MagicMock(side_effect=[TransientError("busy"), "ok"])
        backend = OpenAIBackend.__new__(OpenAIBackend)
        backend.model = "gpt-4o-mini"
        backend._openai = SimpleNamespace()
        backend.client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )
        monotonic = MagicMock(side_effect=[0.0, 0.0, 31.0])
        monkeypatch.setattr("aw_coach.ai.openai_backend.time.monotonic", monotonic)

        assert backend.chat_completion(messages=[]) == "ok"
        assert create.call_count == 2
        assert create.call_args_list[0].kwargs["timeout"] == 30.0
        assert create.call_args_list[1].kwargs["timeout"] == 14.0

    def test_non_transient_failure_is_not_retried(self):
        class InvalidRequest(Exception):
            status_code = 400

        create = MagicMock(side_effect=InvalidRequest("bad request"))
        backend = OpenAIBackend.__new__(OpenAIBackend)
        backend.model = "gpt-4o-mini"
        backend._openai = SimpleNamespace()
        backend.client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )

        with pytest.raises(InvalidRequest):
            backend.chat_completion(messages=[])
        create.assert_called_once()

    def test_chat_refuses_unpriced_model_before_external_call(self):
        create = MagicMock()
        backend = OpenAIBackend.__new__(OpenAIBackend)
        backend.model = "custom-unpriced-model"
        backend.client = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=create))
        )

        with pytest.raises(ValueError, match="No pricing configured"):
            backend.chat_completion(messages=[])
        create.assert_not_called()

    def test_direct_batch_larger_than_eight_is_rejected(self):
        backend = OpenAIBackend.__new__(OpenAIBackend)

        with pytest.raises(ValueError, match="at most 8"):
            backend.batch_classify([_slice()] * 9)


class TestAISuggestions:
    def test_parse_chatty_json_array_response(self):
        raw = '建议如下：\n["减少终端和浏览器反复切换。", "将飞书沟通集中到固定窗口。"]'

        suggestions = parse_suggestion_response(raw)

        assert suggestions == [
            "减少终端和浏览器反复切换。",
            "将飞书沟通集中到固定窗口。",
        ]

    def test_parse_nested_json_array_string_response(self):
        raw = json.dumps(
            '["减少终端和浏览器反复切换。", "将飞书沟通集中到固定窗口。"]'
        )

        suggestions = parse_suggestion_response(raw)

        assert suggestions == [
            "减少终端和浏览器反复切换。",
            "将飞书沟通集中到固定窗口。",
        ]


class TestStorageScopedClassifier:
    class TrackingStorage:
        instances = []

        def __init__(self, db_path):
            self.db_path = db_path
            self.closed = False
            self.__class__.instances.append(self)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            self.close()

        def close(self):
            self.closed = True

        def get_monthly_cost(self):
            return 0.0

        def record_cost(self, model, input_tokens, output_tokens, cost, operation):
            return None

    @pytest.fixture(autouse=True)
    def reset_tracking_storage(self):
        self.TrackingStorage.instances = []

    def make_classifier(self, tmp_path):
        from aw_coach.classifier import StorageScopedClassifier

        rule_engine = MagicMock(spec=RuleEngine)
        rule_engine.classify.return_value = RuleResult("unknown", 0.0, "no_match")
        mock_llm = MagicMock(spec=AIBackend)
        mock_llm.model = "gpt-4o-mini"
        mock_llm.estimate_cost.return_value = 0.01
        mock_llm.batch_classify.return_value = [
            ClassificationResult("admin", 0.8, "llm_batch")
        ]
        classifier = StorageScopedClassifier(
            mode="openai",
            db_path=tmp_path / "coach.db",
            cost_config=CostConfig(monthly_budget_usd=5.0),
            rule_engine=rule_engine,
            llm_backend=mock_llm,
        )
        return classifier

    def test_closes_temporary_storage_after_success(self, monkeypatch, tmp_path):
        monkeypatch.setattr("aw_coach.storage.Storage", self.TrackingStorage)
        classifier = self.make_classifier(tmp_path)

        results = classifier.batch_classify([_slice("unknown-app", "window")])

        assert results == [ClassificationResult("admin", 0.8, "llm_batch")]
        assert len(self.TrackingStorage.instances) == 1
        assert self.TrackingStorage.instances[0].closed is True

    def test_closes_temporary_storage_when_classifier_raises(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setattr("aw_coach.storage.Storage", self.TrackingStorage)
        classifier = self.make_classifier(tmp_path)
        error = RuntimeError("classification failed")

        with patch(
            "aw_coach.classifier.LLMOnlyClassifier.batch_classify",
            side_effect=error,
        ), pytest.raises(RuntimeError, match="classification failed"):
            classifier.batch_classify([_slice("unknown-app", "window")])

        assert len(self.TrackingStorage.instances) == 1
        assert self.TrackingStorage.instances[0].closed is True


class TestHybridBackend:
    def test_default_hybrid_without_api_key_falls_back_to_rules(self):
        """Default hybrid config must stay local-only until an API key is configured."""
        from aw_coach.classifier import RuleOnlyClassifier, create_classifier
        from aw_coach.config import Config

        fallbacks = []
        classifier = create_classifier(Config(), on_hybrid_fallback=fallbacks.append)

        assert isinstance(classifier, RuleOnlyClassifier)
        assert len(fallbacks) == 1
        assert "api_key" in str(fallbacks[0])

    def test_openai_without_api_key_still_errors(self):
        """Pure OpenAI mode is explicit and should not silently fall back."""
        from aw_coach.classifier import create_classifier
        from aw_coach.config import AIConfig, Config

        config = Config(ai=AIConfig(backend="openai"))

        with pytest.raises(ValueError, match="requires ai.openai.api_key"):
            create_classifier(config)

    def test_openai_only_is_cost_gated(self, storage):
        from aw_coach.classifier import LLMOnlyClassifier

        storage.record_cost("gpt-4o-mini", 1000, 500, 5.0, "previous")
        mock_llm = MagicMock(spec=AIBackend)
        mock_llm.model = "gpt-4o-mini"
        mock_llm.estimate_cost.return_value = 0.01
        cost = CostController(CostConfig(monthly_budget_usd=5.0), storage)
        classifier = LLMOnlyClassifier(mock_llm, cost)

        results = classifier.batch_classify([_slice("unknown-app", "window")])

        assert results == [ClassificationResult("unknown", 0.0, "llm_unavailable")]
        mock_llm.batch_classify.assert_not_called()

    def test_openai_only_rejects_unknown_model_pricing(self, storage):
        from aw_coach.classifier import LLMOnlyClassifier

        mock_llm = MagicMock(spec=AIBackend)
        mock_llm.estimate_cost.return_value = math.inf
        cost = CostController(CostConfig(monthly_budget_usd=5.0), storage)
        classifier = LLMOnlyClassifier(mock_llm, cost)

        results = classifier.batch_classify([_slice("unknown-app", "window")])

        assert results == [ClassificationResult("unknown", 0.0, "llm_unavailable")]
        mock_llm.batch_classify.assert_not_called()

    def test_openai_only_applies_local_privacy_rules_before_llm(self, storage):
        from aw_coach.classifier import LLMOnlyClassifier

        private_result = RuleResult(
            "sensitive", 1.0, "rule_app_exact", skip_analysis=True, skip_screenshot=True
        )
        privacy_rules = MagicMock(spec=RuleEngine)
        privacy_rules.classify.return_value = private_result
        mock_llm = MagicMock(spec=AIBackend)
        cost = CostController(CostConfig(monthly_budget_usd=5.0), storage)
        classifier = LLMOnlyClassifier(mock_llm, cost, privacy_rules=privacy_rules)

        results = classifier.batch_classify([_slice("password-manager", "vault")])

        assert results[0] is private_result
        mock_llm.estimate_cost.assert_not_called()
        mock_llm.batch_classify.assert_not_called()

    def test_all_confident_skips_llm(self, storage):
        """When all slices are confidently classified by rules, LLM is not called."""
        rule_engine = RuleEngine.with_builtin_rules()
        mock_llm = MagicMock(spec=AIBackend)
        config = CostConfig(monthly_budget_usd=5.0)
        cost = CostController(config, storage)

        hybrid = HybridBackend(rule_engine, mock_llm, cost, threshold=0.85)

        slices = [_slice("Code", "main.py"), _slice("Code", "test.py")]
        results = hybrid.batch_classify(slices)

        assert len(results) == 2
        assert all(r.activity_type == "programming" for r in results)
        mock_llm.batch_classify.assert_not_called()

    def test_uncertain_triggers_llm(self, storage):
        """A non-private slice below the confidence threshold triggers the LLM."""
        rule_engine = RuleEngine.with_builtin_rules()
        mock_llm = MagicMock(spec=AIBackend)
        mock_llm.model = "gpt-4o-mini"
        mock_llm.batch_classify.return_value = [
            ClassificationResult("programming", 0.85, "llm_batch"),
        ]
        mock_llm.estimate_cost.return_value = 0.02
        config = CostConfig(monthly_budget_usd=5.0)
        cost = CostController(config, storage)

        hybrid = HybridBackend(rule_engine, mock_llm, cost, threshold=0.85)

        # "firefox" matches the browser rule with confidence=0.50 (< 0.85).
        slices = [_slice("Code", "main.py"), _slice("firefox", "docs — Mozilla Firefox")]
        results = hybrid.batch_classify(slices)

        assert len(results) == 2
        assert results[0].activity_type == "programming"  # Rule hit
        assert results[1].activity_type == "programming"  # LLM result
        mock_llm.batch_classify.assert_called_once()

    def test_rule_miss_with_zero_confidence_triggers_llm(self, storage):
        """A confidence=0 unknown is exactly where the LLM can add value."""
        rule_engine = RuleEngine.with_builtin_rules()
        mock_llm = MagicMock(spec=AIBackend)
        mock_llm.model = "gpt-4o-mini"
        mock_llm.estimate_cost.return_value = 0.01
        mock_llm.batch_classify.return_value = [
            ClassificationResult("admin", 0.75, "llm_batch")
        ]
        config = CostConfig(monthly_budget_usd=5.0)
        cost = CostController(config, storage)

        hybrid = HybridBackend(rule_engine, mock_llm, cost, threshold=0.85)

        # "random-app" won't match any rule -> confidence=0.0
        slices = [_slice("random-unknown-app", "window")]
        results = hybrid.batch_classify(slices)

        assert len(results) == 1
        assert results[0].activity_type == "admin"
        mock_llm.batch_classify.assert_called_once_with(slices)

    def test_budget_exceeded_preserves_rule_result(self, storage):
        """Budget fallback retains the full original RuleResult, not a new unknown."""
        rule_engine = RuleEngine.with_builtin_rules()
        mock_llm = MagicMock(spec=AIBackend)
        mock_llm.model = "gpt-4o-mini"
        mock_llm.estimate_cost.return_value = 0.10

        # Exhaust budget
        storage.record_cost("gpt-4o-mini", 1000, 500, 5.0, "previous")
        config = CostConfig(monthly_budget_usd=5.0)
        cost = CostController(config, storage)

        hybrid = HybridBackend(rule_engine, mock_llm, cost, threshold=0.85)

        slices = [_slice("firefox", "ordinary docs page")]
        expected = rule_engine.classify("firefox", "ordinary docs page")
        results = hybrid.batch_classify(slices)

        assert results[0] == expected
        assert isinstance(results[0], RuleResult)
        mock_llm.batch_classify.assert_not_called()

    @pytest.mark.parametrize(
        "error",
        [RuntimeError("service unavailable"), LLMResponseError("bad payload")],
        ids=["api-failure", "parse-failure"],
    )
    def test_llm_failure_preserves_rule_result(self, storage, error):
        original_rule_result = RuleResult(
            "research",
            0.5,
            "rule_app_fuzzy",
            rule_name="custom-browser",
            weight=0.8,
        )
        rule_engine = MagicMock(spec=RuleEngine)
        rule_engine.classify.return_value = original_rule_result
        mock_llm = MagicMock(spec=AIBackend)
        mock_llm.model = "gpt-4o-mini"
        mock_llm.estimate_cost.return_value = 0.01
        mock_llm.batch_classify.side_effect = error
        cost = CostController(CostConfig(monthly_budget_usd=5.0), storage)
        hybrid = HybridBackend(rule_engine, mock_llm, cost, threshold=0.85)

        result = hybrid.batch_classify([_slice("firefox", "ordinary docs page")])[0]

        assert result is original_rule_result

    def test_invalid_item_only_falls_back_for_that_slice(self, storage):
        rule_engine = RuleEngine.with_builtin_rules()
        mock_llm = MagicMock(spec=AIBackend)
        mock_llm.model = "gpt-4o-mini"
        mock_llm.estimate_cost.return_value = 0.01
        mock_llm.batch_classify.return_value = [
            ClassificationResult("programming", 0.9, "llm_batch"),
            ClassificationResult("bogus", 3.0, "llm_batch"),
        ]
        cost = CostController(CostConfig(monthly_budget_usd=5.0), storage)
        hybrid = HybridBackend(rule_engine, mock_llm, cost, threshold=0.85)

        expected_second = rule_engine.classify("firefox", "page two")
        results = hybrid.batch_classify(
            [_slice("firefox", "page one"), _slice("firefox", "page two")]
        )

        assert results[0] == ClassificationResult("programming", 0.9, "llm_batch")
        assert results[1] == expected_second
        assert isinstance(results[1], RuleResult)

    @pytest.mark.parametrize(
        "rule_result",
        [
            RuleResult("sensitive", 0.1, "custom_sensitive", skip_analysis=False),
            RuleResult("research", 0.1, "custom_private", skip_analysis=True),
            RuleResult("research", 0.1, "custom_no_capture", skip_screenshot=True),
        ],
    )
    def test_private_rule_never_reaches_llm(self, storage, rule_result):
        rule_engine = MagicMock(spec=RuleEngine)
        rule_engine.classify.return_value = rule_result
        mock_llm = MagicMock(spec=AIBackend)
        cost = CostController(CostConfig(monthly_budget_usd=5.0), storage)
        hybrid = HybridBackend(rule_engine, mock_llm, cost, threshold=0.85)

        result = hybrid.batch_classify([_slice("private-app", "private title")])[0]

        assert result is rule_result
        assert result.activity_type == rule_result.activity_type
        assert result.skip_analysis == rule_result.skip_analysis
        mock_llm.batch_classify.assert_not_called()

    def test_uncertain_slices_are_chunked_in_batches_of_at_most_eight(self, storage):
        rule_engine = RuleEngine.with_builtin_rules()
        mock_llm = MagicMock(spec=AIBackend)
        mock_llm.model = "gpt-4o-mini"
        mock_llm.estimate_cost.return_value = 0.001
        mock_llm.batch_classify.side_effect = lambda chunk: [
            ClassificationResult("admin", 0.7, "llm_batch") for _ in chunk
        ]
        cost = CostController(CostConfig(monthly_budget_usd=5.0), storage)
        hybrid = HybridBackend(rule_engine, mock_llm, cost, threshold=0.85)
        slices = [_slice(f"unknown-{i}", "window") for i in range(17)]

        results = hybrid.batch_classify(slices)

        assert [len(call.args[0]) for call in mock_llm.batch_classify.call_args_list] == [8, 8, 1]
        assert all(result.activity_type == "admin" for result in results)

    def test_hybrid_does_not_require_legacy_batch_queue(self, storage):
        rule_engine = RuleEngine.with_builtin_rules()
        mock_llm = MagicMock(spec=AIBackend)
        mock_llm.model = "gpt-4o-mini"
        mock_llm.estimate_cost.return_value = 0.01
        mock_llm.batch_classify.return_value = [
            ClassificationResult("admin", 0.7, "llm_batch")
        ]
        cost = CostController(CostConfig(monthly_budget_usd=5.0), storage)
        hybrid = HybridBackend(rule_engine, mock_llm, cost, storage=storage)

        hybrid.batch_classify([_slice("unknown-app", "window")])

        assert not storage._table_exists("batch_queue")
