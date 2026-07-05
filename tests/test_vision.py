from __future__ import annotations

from aw_coach.vision import (
    VisionActivityResult,
    build_payload,
    normalize_vision_result,
    parse_vision_json,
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
