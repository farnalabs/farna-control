from __future__ import annotations

import hashlib
from typing import Final

MAX_PROMPT_CHARS: Final[int] = 4096
MAX_INPUT_CHARS: Final[int] = 4096
DEFAULT_MODEL: Final[str] = "farna-local-gateway"
DEFAULT_TIMEOUT_SECONDS: Final[float] = 5.0
LOCAL_GATEWAY_MODEL: Final[str] = DEFAULT_MODEL


def completion_content(model: str, prompt: str) -> str:
    digest = hashlib.sha256(f"{model}:{prompt}".encode()).hexdigest()[:16]
    return f"local-completion:{digest}"


__all__ = [
    "DEFAULT_MODEL",
    "DEFAULT_TIMEOUT_SECONDS",
    "LOCAL_GATEWAY_MODEL",
    "MAX_INPUT_CHARS",
    "MAX_PROMPT_CHARS",
    "completion_content",
]
