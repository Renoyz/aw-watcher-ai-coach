from io import BytesIO
from unittest.mock import patch
from urllib.error import HTTPError

import pytest

from aw_coach.vision import (
    OpenAICompatibleVisionClient,
    VisionActivityResult,
    VisionRequestError,
    build_payload,
    call_chat_completions,
    normalize_vision_result,
    parse_vision_json,
    resolve_api_key,
)


def test_build_payload_sends_image_url_and_json_response_format():
    payload = build_payload(
        model="kimi-test",
        data_url="data:image/png;base64,abc",
        prompt="describe",
        max_tokens=200,
        temperature=0.1,
    )

    assert payload["model"] == "kimi-test"
    assert payload["response_format"] == {"type": "json_object"}
    assert payload["messages"][0]["content"][1] == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,abc"},
    }


def test_parse_vision_json_accepts_fenced_json():
    result = parse_vision_json('```json\n{"activity":"coding","confidence":0.8}\n```')

    assert result["activity"] == "coding"


def test_vision_client_records_response_usage(monkeypatch):
    monkeypatch.setattr(
        "aw_coach.vision.call_chat_completions",
        lambda **_kwargs: {
            "choices": [{"message": {"content": '{"activity":"code"}'}}],
            "usage": {"prompt_tokens": 123, "completion_tokens": 45},
        },
    )
    monkeypatch.setattr(
        "aw_coach.vision.image_to_data_url",
        lambda _image: "data:image/png;base64,x",
    )
    result = OpenAICompatibleVisionClient(api_key="key").analyze_image(object())
    assert (result.input_tokens, result.output_tokens) == (123, 45)


def test_normalize_vision_result_fills_safe_defaults():
    result = normalize_vision_result({
        "activity": "coding",
        "category": "开发",
        "summary": "正在编写代码",
        "visible_text": "pytest",
        "confidence": "0.86",
    })

    assert isinstance(result, VisionActivityResult)
    assert result.visible_text == ["pytest"]
    assert result.ui_entities == []
    assert result.confidence == 0.86
    assert result.to_dict()["summary"] == "正在编写代码"


def test_normalize_vision_result_validates_screen_state():
    assert normalize_vision_result({"screen_state": "locked"}).screen_state == "locked"
    assert normalize_vision_result({"screen_state": "unexpected"}).screen_state == "unknown"


def test_vision_key_never_falls_back_to_text_model_environment(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "text-model-secret")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-secret")

    assert resolve_api_key() is None
    assert OpenAICompatibleVisionClient().api_key == ""
    assert resolve_api_key("vision-secret") == "vision-secret"


def test_vision_client_preserves_original_message_content():
    raw = (
        '{"activity":"coding","category":"开发","summary":"编写测试",'
        '"task_label":"视觉证据","project_hint":"aw-coach",'
        '"visible_text":["pytest"],"ui_entities":["test_vision.py"],'
        '"confidence":0.91,"concerns":[]}'
    )

    class FakeImage:
        def save(self, buffer, format):
            assert format == "PNG"
            buffer.write(b"png")

    with patch(
        "aw_coach.vision.call_chat_completions",
        return_value={"choices": [{"message": {"content": raw}}]},
    ):
        result = OpenAICompatibleVisionClient(api_key="vision-key").analyze_image(
            FakeImage()
        )

    assert result.raw_response == raw
    assert result.to_dict()["raw_response"] == raw
    assert result.visible_text == ["pytest"]


def test_chat_completion_classifies_client_timeout():
    with patch(
        "aw_coach.vision.urllib.request.urlopen", side_effect=TimeoutError()
    ) as urlopen:
        with pytest.raises(VisionRequestError) as caught:
            call_chat_completions(
                base_url="https://example.test/v1",
                api_key="vision-key",
                payload={"model": "test"},
                timeout=90,
            )

    assert caught.value.code == "timeout"
    assert caught.value.http_status is None
    assert caught.value.latency_ms >= 0
    assert urlopen.call_count == 1


def test_chat_completion_preserves_http_error_diagnostics():
    response = HTTPError(
        "https://example.test/v1/chat/completions",
        499,
        "Client Closed Request",
        {"x-request-id": "request-499"},
        BytesIO(b'{"error":"cancelled"}'),
    )

    with patch("aw_coach.vision.urllib.request.urlopen", side_effect=response):
        with pytest.raises(VisionRequestError) as caught:
            call_chat_completions(
                base_url="https://example.test/v1",
                api_key="vision-key",
                payload={"model": "test"},
                timeout=90,
            )

    assert caught.value.code == "http_error"
    assert caught.value.http_status == 499
    assert caught.value.request_id == "request-499"
    assert caught.value.raw_response == '{"error":"cancelled"}'


def test_vision_client_preserves_invalid_model_json_on_error():
    raw = "not valid json"

    class FakeImage:
        def save(self, buffer, format):
            assert format == "PNG"
            buffer.write(b"png")

    with patch(
        "aw_coach.vision.call_chat_completions",
        return_value={"id": "request-123", "choices": [{"message": {"content": raw}}]},
    ):
        with pytest.raises(VisionRequestError) as caught:
            OpenAICompatibleVisionClient(api_key="vision-key").analyze_image(FakeImage())

    assert caught.value.code == "invalid_model_json"
    assert caught.value.request_id == "request-123"
    assert caught.value.raw_response == raw


def test_vision_client_classifies_truncated_model_output():
    class FakeImage:
        def save(self, buffer, format):
            assert format == "PNG"
            buffer.write(b"png")

    response = {
        "id": "request-length",
        "choices": [
            {
                "finish_reason": "length",
                "message": {"content": '{"activity":"coding"'},
            }
        ],
    }
    with patch("aw_coach.vision.call_chat_completions", return_value=response):
        with pytest.raises(VisionRequestError) as caught:
            OpenAICompatibleVisionClient(api_key="vision-key").analyze_image(
                FakeImage()
            )

    assert caught.value.code == "model_output_truncated"
    assert caught.value.request_id == "request-length"


def test_vision_client_classifies_empty_model_output():
    class FakeImage:
        def save(self, buffer, format):
            assert format == "PNG"
            buffer.write(b"png")

    response = {
        "id": "request-empty",
        "choices": [
            {
                "finish_reason": "stop",
                "message": {"content": ""},
            }
        ],
    }
    with patch("aw_coach.vision.call_chat_completions", return_value=response):
        with pytest.raises(VisionRequestError) as caught:
            OpenAICompatibleVisionClient(api_key="vision-key").analyze_image(
                FakeImage()
            )

    assert caught.value.code == "empty_model_response"
    assert caught.value.request_id == "request-empty"
