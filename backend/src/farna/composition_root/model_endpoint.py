"""Composition-root assembly for the loopback HTTP model-endpoint binding."""

from __future__ import annotations

from collections.abc import Mapping

from farna.adapters.model_endpoint import (
    MAX_PROMPT_CHARS,
    HttpModelEndpointAdapter,
    ModelEndpointError,
)
from farna.reference_bindings import LOOPBACK_GATEWAY_BINDING

MODEL_ENDPOINT_BINDING_NAME = LOOPBACK_GATEWAY_BINDING
MODEL_ENDPOINT_MAX_PROMPT_CHARS = MAX_PROMPT_CHARS


def build_model_endpoint_adapter(
    base_url: str,
    *,
    timeout_seconds: float | None = None,
    headers: Mapping[str, str] | None = None,
) -> HttpModelEndpointAdapter:
    """Assemble the named loopback HTTP model-endpoint adapter."""
    if timeout_seconds is None:
        return HttpModelEndpointAdapter(base_url, headers=headers)
    return HttpModelEndpointAdapter(base_url, timeout_seconds=timeout_seconds, headers=headers)


__all__ = [
    "MODEL_ENDPOINT_BINDING_NAME",
    "MODEL_ENDPOINT_MAX_PROMPT_CHARS",
    "ModelEndpointError",
    "build_model_endpoint_adapter",
]
