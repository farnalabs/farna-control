"""Farna Control-owned runtime-adapter table for the loop action descriptor.

Maps a runtime family (the text before ``@`` in ``opencode@<version>``) to a
table of tool ids that carry a shell command. A tool id present here yields
``kind=command`` with the named arg field as the descriptor subject; an
unknown runtime or tool falls back to ``kind=tool`` with the verbatim tool id.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass


@dataclass(frozen=True)
class RuntimeAdapter:
    family: str
    command_arg_fields: Mapping[str, str]


RUNTIME_ADAPTERS: Mapping[str, RuntimeAdapter] = {
    "opencode": RuntimeAdapter(family="opencode", command_arg_fields={"bash": "command"}),
}


def runtime_family(runtime: str) -> str:
    return runtime.split("@", 1)[0].strip().lower()


def resolve_runtime_adapter(runtime: str) -> RuntimeAdapter | None:
    if not runtime:
        return None
    return RUNTIME_ADAPTERS.get(runtime_family(runtime))


def command_arg_field(runtime: str, tool: str) -> str | None:
    adapter = resolve_runtime_adapter(runtime)
    if adapter is None:
        return None
    return adapter.command_arg_fields.get(tool)


__all__ = [
    "RUNTIME_ADAPTERS",
    "RuntimeAdapter",
    "command_arg_field",
    "resolve_runtime_adapter",
    "runtime_family",
]
