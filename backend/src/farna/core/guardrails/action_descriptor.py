from __future__ import annotations

import json
from enum import StrEnum
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from farna.core.guardrails.runtime_adapters import command_arg_field

ActionSeam = Literal["loop", "ingestion_edge", "node_output_edge"]
ActionDirection = Literal["before", "after"]

SEAM_LOOP: ActionSeam = "loop"

MAX_ACTION_DESCRIPTOR_ARGS_BYTES = 100_000


class ActionKind(StrEnum):
    COMMAND = "command"
    TOOL = "tool"


def _bound_args(args: Any, max_bytes: int) -> dict[str, Any]:
    if not isinstance(args, dict):
        return {}
    try:
        blob = json.dumps(args, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return {"_unserializable": True}
    if len(blob) > max_bytes:
        return {"_truncated": True, "_arg_count": len(args)}
    return cast("dict[str, Any]", json.loads(blob))


class ActionDescriptor(BaseModel):
    model_config = ConfigDict(frozen=True)

    seam: ActionSeam
    runtime: str
    tool: str
    kind: ActionKind
    subject: str
    args: dict[str, Any] = Field(default_factory=dict)
    direction: ActionDirection


def build_action_descriptor(
    *,
    seam: ActionSeam,
    runtime: str,
    tool: str,
    args: Any,
    direction: ActionDirection,
    max_args_bytes: int = MAX_ACTION_DESCRIPTOR_ARGS_BYTES,
) -> ActionDescriptor:
    bounded = _bound_args(args, max_args_bytes)
    kind = ActionKind.TOOL
    subject = tool
    field = command_arg_field(runtime, tool)
    if field is not None:
        candidate = bounded.get(field)
        if isinstance(candidate, str) and candidate:
            kind = ActionKind.COMMAND
            subject = candidate
    return ActionDescriptor(
        seam=seam,
        runtime=runtime,
        tool=tool,
        kind=kind,
        subject=subject,
        args=bounded,
        direction=direction,
    )


def split_command_segments(command: str) -> list[str]:
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    index = 0
    length = len(command)
    while index < length:
        char = command[index]
        nxt = command[index + 1] if index + 1 < length else ""
        if quote is not None:
            buf.append(char)
            if char == "\\" and quote == '"' and index + 1 < length:
                buf.append(nxt)
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char == "\\" and index + 1 < length:
            buf.append(char)
            buf.append(nxt)
            index += 2
            continue
        if char in ("'", '"', "`"):
            quote = char
            buf.append(char)
            index += 1
            continue
        if char in ("&", "|") and nxt == char:
            segments.append("".join(buf))
            buf = []
            index += 2
            continue
        if char in {";", "\n", "\r"}:
            segments.append("".join(buf))
            buf = []
            index += 2 if char == "\r" and nxt == "\n" else 1
            continue
        buf.append(char)
        index += 1
    if buf:
        segments.append("".join(buf))
    return [segment.strip() for segment in segments if segment.strip()]


def descriptor_variants(descriptor: ActionDescriptor) -> tuple[ActionDescriptor, ...]:
    if descriptor.kind is not ActionKind.COMMAND:
        return (descriptor,)
    segments = split_command_segments(descriptor.subject)
    if not segments:
        return (descriptor,)
    return tuple(descriptor.model_copy(update={"subject": segment}) for segment in segments)


def descriptor_evaluation_payload(descriptor: ActionDescriptor, *, result_summary: str = "") -> dict[str, Any]:
    return {
        "seam": str(descriptor.seam),
        "runtime": descriptor.runtime,
        "tool": descriptor.tool,
        "kind": str(descriptor.kind),
        "subject": descriptor.subject,
        "args": dict(descriptor.args),
        "direction": str(descriptor.direction),
        "result_summary": result_summary,
    }


__all__ = [
    "MAX_ACTION_DESCRIPTOR_ARGS_BYTES",
    "SEAM_LOOP",
    "ActionDescriptor",
    "ActionDirection",
    "ActionKind",
    "ActionSeam",
    "build_action_descriptor",
    "descriptor_evaluation_payload",
    "descriptor_variants",
    "split_command_segments",
]
