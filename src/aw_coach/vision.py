"""OpenAI-compatible screenshot vision analysis."""

from __future__ import annotations

import base64
import json
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from io import BytesIO
from typing import Any, Dict, List, Optional

DEFAULT_PROMPT = """你是用于工作日报的截图理解模型。请分析屏幕截图，只返回 JSON，不要输出 Markdown。
JSON 字段：
- activity: 一句话描述用户正在做的工作
- category: 工作分类，例如 开发、沟通、文档、业务分析、设计、其他
- task_label: 可用于时间线的任务名称，无法确定时为空字符串
- project_hint: 可见项目或客户线索，无法确定时为空字符串
- visible_text: 你能稳定识别出的关键文字数组
- ui_entities: 页面中的关键业务对象、文件名、订单号或数值数组
- summary: 可直接放入日报活动时间线的一段中文总结
- confidence: 0 到 1 的数字
- concerns: 识别不确定或隐私相关风险数组
"""

DEFAULT_USER_AGENT = "aw-watcher-ai-coach-vision/0.1"


@dataclass
class VisionActivityResult:
    activity: str = ""
    category: str = "其他"
    summary: str = ""
    task_label: Optional[str] = None
    project_hint: Optional[str] = None
    visible_text: List[str] = field(default_factory=list)
    ui_entities: List[str] = field(default_factory=list)
    confidence: float = 0.0
    concerns: List[str] = field(default_factory=list)
    raw_response: str = ""

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        if not self.raw_response:
            data.pop("raw_response", None)
        return data


def build_headers(api_key: str) -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "User-Agent": DEFAULT_USER_AGENT,
    }


def build_payload(
    *,
    model: str,
    data_url: str,
    prompt: str,
    max_tokens: int,
    temperature: float,
) -> Dict[str, Any]:
    return {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": data_url}},
                ],
            }
        ],
        "response_format": {"type": "json_object"},
        "temperature": temperature,
        "max_tokens": max_tokens,
    }


def parse_vision_json(raw: str) -> Dict[str, Any]:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise ValueError("vision response JSON must be an object")
    return data


def normalize_vision_result(data: Dict[str, Any]) -> VisionActivityResult:
    def string_list(value: Any) -> List[str]:
        if isinstance(value, list):
            return [str(item) for item in value if str(item).strip()]
        if isinstance(value, str) and value.strip():
            return [value.strip()]
        return []

    def optional_text(value: Any) -> Optional[str]:
        text = str(value or "").strip()
        return text or None

    try:
        confidence = float(data.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0

    return VisionActivityResult(
        activity=str(data.get("activity") or ""),
        category=str(data.get("category") or "其他"),
        summary=str(data.get("summary") or data.get("activity") or ""),
        task_label=optional_text(data.get("task_label")),
        project_hint=optional_text(data.get("project_hint")),
        visible_text=string_list(data.get("visible_text")),
        ui_entities=string_list(data.get("ui_entities")),
        confidence=max(0.0, min(confidence, 1.0)),
        concerns=string_list(data.get("concerns")),
    )


def image_to_data_url(image: Any, *, mime_type: str = "image/png") -> str:
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


def endpoint_url(base_url: str) -> str:
    return base_url.rstrip("/") + "/chat/completions"


def call_chat_completions(
    *,
    base_url: str,
    api_key: str,
    payload: Dict[str, Any],
    timeout: float,
) -> Dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        endpoint_url(base_url),
        data=body,
        headers=build_headers(api_key),
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            response_body = response.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"http_{exc.code}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError("request_failed") from exc
    parsed = json.loads(response_body)
    if not isinstance(parsed, dict):
        raise RuntimeError("API response must be a JSON object")
    return parsed


def extract_message_content(response: Dict[str, Any]) -> str:
    try:
        content = response["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"unexpected response shape: {json.dumps(response)[:1000]}") from exc
    if not isinstance(content, str):
        raise RuntimeError("message content must be a string")
    return content


def resolve_api_key(explicit: str = "") -> Optional[str]:
    """Return only the explicitly configured vision credential.

    Vision credentials are intentionally isolated from the text-model and
    process-wide OpenAI credentials so enabling screenshots cannot silently
    send them to an unrelated endpoint.
    """
    return explicit or None


class OpenAICompatibleVisionClient:
    def __init__(
        self,
        *,
        api_key: str = "",
        base_url: str = "https://api.moonshot.cn/v1",
        model: str = "kimi-k2.7-code",
        timeout_seconds: float = 30.0,
        max_tokens: int = 1600,
        temperature: float = 0.1,
        prompt: str = DEFAULT_PROMPT,
    ) -> None:
        self.api_key = resolve_api_key(api_key) or ""
        self.base_url = base_url
        self.model = model
        self.timeout_seconds = timeout_seconds
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.prompt = prompt

    def analyze_image(self, image: Any) -> VisionActivityResult:
        if not self.api_key:
            raise RuntimeError("no_api_key")
        payload = build_payload(
            model=self.model,
            data_url=image_to_data_url(image),
            prompt=self.prompt,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
        )
        response = call_chat_completions(
            base_url=self.base_url,
            api_key=self.api_key,
            payload=payload,
            timeout=self.timeout_seconds,
        )
        raw_response = extract_message_content(response)
        result = normalize_vision_result(parse_vision_json(raw_response))
        result.raw_response = raw_response
        return result


# Backwards-compatible import for the original feature branch and its verifier.
KimiVisionClient = OpenAICompatibleVisionClient
