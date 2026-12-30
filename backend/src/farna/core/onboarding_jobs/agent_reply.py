"""Shared helpers for onboarding job runtimes: agent reply parsing and git flags."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

GIT_QUIET = "--quiet"


def response_text(message: Any) -> str:
    content = getattr(message, "content", message)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, Mapping) and isinstance(item.get("text"), str):
                parts.append(str(item["text"]))
        return "".join(parts)
    return str(content)


def extract_json_object(text: str, *, error_type: type[Exception]) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = [line for line in cleaned.splitlines() if not line.strip().startswith("```")]
        cleaned = "\n".join(lines).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end <= start:
        raise error_type("agent reply did not contain a JSON object")
    try:
        parsed = json.loads(cleaned[start : end + 1])
    except json.JSONDecodeError as exc:
        raise error_type(f"agent reply was not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise error_type("agent reply must be a JSON object")
    return parsed
