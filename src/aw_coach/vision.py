"""OpenAI-compatible screenshot vision analysis."""

from __future__ import annotations

import base64
import json
import socket
import time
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
- screen_state: 屏幕状态，只能是 active、locked、blank、idle 或 unknown
- visible_text: 你能稳定识别出的关键文字数组
- ui_entities: 页面中的关键业务对象、文件名、订单号或数值数组
- summary: 可直接放入日报活动时间线的一段中文总结
- confidence: 0 到 1 的数字
- concerns: 识别不确定或隐私相关风险数组

严格约束：
- activity 和 summary 各不超过 60 个字
- visible_text 和 ui_entities 各最多 8 项，每项不超过 40 个字
- concerns 最多 3 项，不要转录大段屏幕文字
- 输出必须是单个紧凑 JSON 对象，总长度不超过 1200 个字符
"""

DEFAULT_USER_AGENT = "aw-watcher-ai-coach-vision/0.1"
VALID_SCREEN_STATES = {"active", "locked", "blank", "idle", "unknown"}


@dataclass
class VisionActivityResult:
    activity: str = ""
    category: str = "其他"
    summary: str = ""
    task_label: Optional[str] = None
    project_hint: Optional[str] = None
    screen_state: str = "unknown"
    visible_text: List[str] = field(default_factory=list)
    ui_entities: List[str] = field(default_factory=list)
    confidence: float = 0.0
    concerns: List[str] = field(default_factory=list)
    raw_response: str = ""
    request_id: str = ""
    latency_ms: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        if not self.raw_response:
            data.pop("raw_response", None)
        if not self.request_id:
            data.pop("request_id", None)
        if not self.latency_ms:
            data.pop("latency_ms", None)
        if not self.input_tokens:
            data.pop("input_tokens", None)
        if not self.output_tokens:
            data.pop("output_tokens", None)
        return data


@dataclass
class ChatCompletionResponse:
    payload: Dict[str, Any]
    request_id: str = ""
    latency_ms: int = 0
    http_status: int = 200


class VisionRequestError(RuntimeError):
    """Safe, structured failure raised by the remote vision client."""

    def __init__(
        self,
        code: str,
        *,
        http_status: Optional[int] = None,
        latency_ms: int = 0,
        request_id: str = "",
        raw_response: str = "",
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status
        self.latency_ms = max(0, int(latency_ms))
        self.request_id = str(request_id or "")
        self.raw_response = str(raw_response or "")[:32768]
        self.input_tokens = max(0, int(input_tokens or 0))
        self.output_tokens = max(0, int(output_tokens or 0))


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

    screen_state = str(data.get("screen_state") or "unknown").strip().lower()
    if screen_state not in VALID_SCREEN_STATES:
        screen_state = "unknown"

    return VisionActivityResult(
        activity=str(data.get("activity") or ""),
        category=str(data.get("category") or "其他"),
        summary=str(data.get("summary") or data.get("activity") or ""),
        task_label=optional_text(data.get("task_label")),
        project_hint=optional_text(data.get("project_hint")),
        screen_state=screen_state,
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
) -> ChatCompletionResponse:
    started = time.monotonic()

    def elapsed_ms() -> int:
        return max(0, round((time.monotonic() - started) * 1000))

    def header_request_id(headers: Any) -> str:
        if headers is None:
            return ""
        for name in ("x-request-id", "request-id", "x-moonshot-request-id"):
            value = headers.get(name)
            if value:
                return str(value)
        return ""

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
            status = int(getattr(response, "status", 200) or 200)
            request_id = header_request_id(getattr(response, "headers", None))
    except urllib.error.HTTPError as exc:
        try:
            error_body = exc.read(32769).decode("utf-8", errors="replace")
        except (OSError, ValueError):
            error_body = ""
        raise VisionRequestError(
            "http_error",
            http_status=exc.code,
            latency_ms=elapsed_ms(),
            request_id=header_request_id(getattr(exc, "headers", None)),
            raw_response=error_body,
        ) from exc
    except urllib.error.URLError as exc:
        code = (
            "timeout"
            if isinstance(exc.reason, (TimeoutError, socket.timeout))
            else "network_error"
        )
        raise VisionRequestError(code, latency_ms=elapsed_ms()) from exc
    except (TimeoutError, socket.timeout) as exc:
        raise VisionRequestError("timeout", latency_ms=elapsed_ms()) from exc
    try:
        parsed = json.loads(response_body)
    except json.JSONDecodeError as exc:
        raise VisionRequestError(
            "invalid_http_json",
            http_status=status,
            latency_ms=elapsed_ms(),
            request_id=request_id,
            raw_response=response_body,
        ) from exc
    if not isinstance(parsed, dict):
        raise VisionRequestError(
            "invalid_response",
            http_status=status,
            latency_ms=elapsed_ms(),
            request_id=request_id,
            raw_response=response_body,
        )
    return ChatCompletionResponse(
        payload=parsed,
        request_id=request_id or str(parsed.get("id") or ""),
        latency_ms=elapsed_ms(),
        http_status=status,
    )


def extract_message_content(response: Dict[str, Any]) -> str:
    try:
        content = response["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"unexpected response shape: {json.dumps(response)[:1000]}") from exc
    if not isinstance(content, str):
        raise RuntimeError("message content must be a string")
    return content


def extract_finish_reason(response: Dict[str, Any]) -> str:
    try:
        reason = response["choices"][0].get("finish_reason")
    except (KeyError, IndexError, TypeError, AttributeError):
        return ""
    return str(reason or "")


def extract_usage(response: Dict[str, Any]) -> tuple[int, int]:
    usage = response.get("usage") or {}
    if not isinstance(usage, dict):
        return 0, 0
    try:
        return (
            max(0, int(usage.get("prompt_tokens") or 0)),
            max(0, int(usage.get("completion_tokens") or 0)),
        )
    except (TypeError, ValueError):
        return 0, 0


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
        max_tokens: int = 4096,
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
        called = call_chat_completions(
            base_url=self.base_url,
            api_key=self.api_key,
            payload=payload,
            timeout=self.timeout_seconds,
        )
        if isinstance(called, ChatCompletionResponse):
            response = called.payload
            request_id = called.request_id
            latency_ms = called.latency_ms
            http_status = called.http_status
        else:
            # Preserve compatibility with small injected test doubles.
            response = called
            request_id = str(response.get("id") or "")
            latency_ms = 0
            http_status = 200
        try:
            raw_response = extract_message_content(response)
        except RuntimeError as exc:
            raise VisionRequestError(
                "invalid_response",
                http_status=http_status,
                latency_ms=latency_ms,
                request_id=request_id,
            ) from exc
        input_tokens, output_tokens = extract_usage(response)
        try:
            result = normalize_vision_result(parse_vision_json(raw_response))
        except (json.JSONDecodeError, ValueError) as exc:
            finish_reason = extract_finish_reason(response)
            error_code = (
                "model_output_truncated"
                if finish_reason == "length"
                else "empty_model_response"
                if not raw_response.strip()
                else "invalid_model_json"
            )
            raise VisionRequestError(
                error_code,
                http_status=http_status,
                latency_ms=latency_ms,
                request_id=request_id,
                raw_response=raw_response,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            ) from exc
        result.raw_response = raw_response
        result.request_id = request_id
        result.latency_ms = latency_ms
        result.input_tokens = input_tokens
        result.output_tokens = output_tokens
        return result


# Backwards-compatible import for the original feature branch and its verifier.
KimiVisionClient = OpenAICompatibleVisionClient
