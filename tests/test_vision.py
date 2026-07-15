from __future__ import annotations

from unittest.mock import patch

from aw_coach.vision import (
    OpenAICompatibleVisionClient,
    VisionActivityResult,
    build_payload,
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
