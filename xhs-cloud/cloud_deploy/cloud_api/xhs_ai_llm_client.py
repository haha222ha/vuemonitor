# -*- coding: utf-8 -*-
"""XHS_AI_* OpenAI 兼容客户端（AI SaaS 立项评估专用）。"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


class XhsAIError(RuntimeError):
    pass


@dataclass
class XhsAIUsage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model: str = ""


def _env(key: str, default: str = "") -> str:
    return (os.environ.get(key) or default).strip()


def ai_configured() -> bool:
    return bool(_env("XHS_AI_API_KEY"))


def _parse_json_content(content: str) -> dict[str, Any]:
    text = (content or "").strip()
    if not text:
        raise XhsAIError("LLM 返回空内容")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    m = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if m:
        return json.loads(m.group(1).strip())
    m = re.search(r"\{[\s\S]*\}", text)
    if m:
        return json.loads(m.group(0))
    raise XhsAIError(f"LLM 响应非 JSON: {text[:200]}")


def chat_json_with_usage(
    system: str,
    user: str,
    *,
    temperature: float = 0.25,
) -> tuple[dict[str, Any], XhsAIUsage]:
    base = (_env("XHS_AI_API_BASE") or "https://api.openai.com/v1").rstrip("/")
    model = _env("XHS_AI_MODEL") or "gpt-4o-mini"
    key = _env("XHS_AI_API_KEY")
    if not key:
        raise XhsAIError("XHS_AI_API_KEY 未配置")
    timeout = int(_env("XHS_AI_TIMEOUT") or "120")
    payload: dict[str, Any] = {
        "model": model,
        "temperature": temperature,
        "messages": [
            {
                "role": "system",
                "content": system + "\n\n你必须只输出一个 JSON 对象，不要 markdown 代码块。",
            },
            {"role": "user", "content": user},
        ],
        "response_format": {"type": "json_object"},
    }
    url = f"{base}/chat/completions"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")[:400]
        raise XhsAIError(f"HTTP {e.code}: {err_body}") from e
    content = body["choices"][0]["message"]["content"]
    parsed = _parse_json_content(content)
    usage_raw = body.get("usage") or {}
    usage = XhsAIUsage(
        prompt_tokens=int(usage_raw.get("prompt_tokens") or 0),
        completion_tokens=int(usage_raw.get("completion_tokens") or 0),
        model=model,
    )
    return parsed, usage