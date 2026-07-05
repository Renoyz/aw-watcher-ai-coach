from __future__ import annotations

import importlib.util
from pathlib import Path


SCRIPT_PATH = Path(__file__).resolve().parents[1] / "scripts" / "verify_kimi_vision.py"


def load_script():
    spec = importlib.util.spec_from_file_location("verify_kimi_vision", SCRIPT_PATH)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_build_headers_uses_bearer_key_without_spoofed_cli_user_agent():
    script = load_script()

    headers = script.build_headers("secret-key")

    assert headers["Authorization"] == "Bearer secret-key"
    assert headers["Content-Type"] == "application/json"
    assert "KimiCLI" not in headers["User-Agent"]


def test_build_payload_sends_image_url_and_requests_json():
    script = load_script()

    payload = script.build_payload(
        model="kimi-test-vision",
        data_url="data:image/png;base64,abc123",
        prompt="describe",
        max_tokens=300,
        temperature=1.0,
    )

    assert payload["model"] == "kimi-test-vision"
    assert payload["temperature"] == 1.0
    assert payload["max_tokens"] == 300
    assert payload["response_format"] == {"type": "json_object"}
    content = payload["messages"][0]["content"]
    assert content[0]["type"] == "text"
    assert content[1] == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,abc123"},
    }


def test_parse_vision_json_accepts_plain_json_and_fenced_json():
    script = load_script()

    plain = script.parse_vision_json('{"activity":"reading","confidence":0.8}')
    fenced = script.parse_vision_json(
        '```json\n{"activity":"coding","confidence":0.9}\n```'
    )

    assert plain["activity"] == "reading"
    assert fenced["activity"] == "coding"


def test_summarize_response_metadata_extracts_finish_reason():
    script = load_script()

    summary = script.summarize_response_metadata(
        {
            "id": "chatcmpl-test",
            "choices": [{"finish_reason": "length"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 34},
        }
    )

    assert summary == {
        "id": "chatcmpl-test",
        "finish_reason": "length",
        "usage": {"prompt_tokens": 12, "completion_tokens": 34},
    }
