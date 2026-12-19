"""Shared lazy lookup of concrete provider/adapter implementation classes."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any


def resolve_provider_class(
    sources: Mapping[str, tuple[str, str]],
    provider: str | None,
    import_module: Callable[[str], Any],
) -> type[Any] | None:
    """Return the concrete class named in *sources* for *provider*, else ``None``."""
    normalized = (provider or "").strip().lower()
    source = sources.get(normalized)
    if source is None:
        return None
    module_name, class_name = source
    try:
        module = import_module(module_name)
    except ImportError:
        return None
    candidate = getattr(module, class_name, None)
    return candidate if isinstance(candidate, type) else None
