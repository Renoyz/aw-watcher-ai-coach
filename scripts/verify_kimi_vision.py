#!/usr/bin/env python
"""Verify whether a Kimi-compatible endpoint can analyze screenshots.

This is a local feasibility probe, not a production backend. It reads credentials
from environment variables and never writes API keys or images to disk.
"""

from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Dict


DEFAULT_BASE_URL = "https://api.moonshot.cn/v1"
DEFAULT_MODEL = "kimi-k2.7-code"
DEFAULT_USER_AGENT = "aw-watcher-ai-coach-kimi-vision-verify/0.1"
DEFAULT_PROMPT = """你是一个用于工作日报的截图理解模型。
请分析这张屏幕截图，并只返回 JSON，不要输出 Markdown。
JSON 字段：
- feasible: 这个模型是否看懂了截图并能用于活动时间线，布尔值
- activity: 一句话描述用户正在做的工作
- category: 工作分类，如 编程、沟通、设计、业务分析、文档、其他
- visible_text: 你能稳定识别出的关键文字，数组
- ui_entities: 页面中的关键业务对象或数值，数组
- summary: 可用于日报时间线的一段中文总结
- confidence: 0 到 1 的数字
- concerns: 识别不确定或隐私相关风险，数组
"""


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


def image_to_data_url(path: Path) -> str:
    if not path.exists():
        raise FileNotFoundError(str(path))
    mime_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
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
        error_body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {error_body[:2000]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"request failed: {exc.reason}") from exc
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


def summarize_response_metadata(response: Dict[str, Any]) -> Dict[str, Any]:
    choices = response.get("choices") or []
    first_choice = choices[0] if choices else {}
    return {
        "id": response.get("id"),
        "finish_reason": first_choice.get("finish_reason"),
        "usage": response.get("usage"),
    }


def resolve_api_key() -> str:
    for name in ("KIMI_API_KEY", "MOONSHOT_API_KEY", "OPENAI_API_KEY"):
        value = os.getenv(name)
        if value:
            return value
    raise RuntimeError("set KIMI_API_KEY or MOONSHOT_API_KEY before running this script")


def make_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Verify a Kimi-compatible vision chat completion endpoint.",
    )
    parser.add_argument("--image", required=True, type=Path, help="Screenshot image to analyze")
    parser.add_argument(
        "--base-url",
        default=os.getenv("KIMI_API_BASE")
        or os.getenv("MOONSHOT_BASE_URL")
        or os.getenv("OPENAI_BASE_URL")
        or DEFAULT_BASE_URL,
        help=f"OpenAI-compatible base URL, default: {DEFAULT_BASE_URL}",
    )
    parser.add_argument(
        "--model",
        default=os.getenv("KIMI_MODEL") or DEFAULT_MODEL,
        help=f"Model name, default: {DEFAULT_MODEL}",
    )
    parser.add_argument("--timeout", type=float, default=60.0)
    parser.add_argument("--max-tokens", type=int, default=1600)
    parser.add_argument(
        "--temperature",
        type=float,
        default=float(os.getenv("KIMI_TEMPERATURE") or "0.1"),
        help="Sampling temperature. Kimi Code's kimi-for-coding currently requires 1.",
    )
    parser.add_argument("--prompt", default=DEFAULT_PROMPT)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Build the request and print a sanitized summary without calling the API",
    )
    parser.add_argument(
        "--raw",
        action="store_true",
        help="Print raw message content before parsed JSON",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = make_parser().parse_args(argv)
    try:
        api_key = resolve_api_key()
        data_url = image_to_data_url(args.image)
        payload = build_payload(
            model=args.model,
            data_url=data_url,
            prompt=args.prompt,
            max_tokens=args.max_tokens,
            temperature=args.temperature,
        )
        if args.dry_run:
            print(json.dumps({
                "ok": True,
                "mode": "dry_run",
                "base_url": args.base_url,
                "model": args.model,
                "image": str(args.image),
                "image_bytes": args.image.stat().st_size,
                "data_url_bytes": len(data_url),
                "temperature": args.temperature,
                "user_agent": DEFAULT_USER_AGENT,
                "has_api_key": bool(api_key),
            }, ensure_ascii=False, indent=2))
            return 0

        response = call_chat_completions(
            base_url=args.base_url,
            api_key=api_key,
            payload=payload,
            timeout=args.timeout,
        )
        raw_content = extract_message_content(response)
        if args.raw:
            print("RAW_MESSAGE:")
            print(raw_content)
            print("PARSED_JSON:")
        try:
            result = parse_vision_json(raw_content)
        except Exception as exc:
            print(json.dumps({
                "ok": False,
                "error": f"failed to parse model JSON: {exc}",
                "metadata": summarize_response_metadata(response),
                "raw_prefix": raw_content[:2000],
            }, ensure_ascii=False, indent=2), file=sys.stderr)
            return 2
        print(json.dumps({
            "ok": True,
            "base_url": args.base_url,
            "model": args.model,
            "metadata": summarize_response_metadata(response),
            "result": result,
        }, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(json.dumps({
            "ok": False,
            "error": str(exc),
        }, ensure_ascii=False, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
