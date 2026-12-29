"""Canonical action descriptor for the loop guardrail seam.

One descriptor is produced at the loop edge per tool event (seam, runtime,
tool, kind, subject, bounded args, direction). Command tools are split into
top-level, unquoted segments for per-segment rule matching; detection resolves
regex/json_schema ``field`` paths against the descriptor payload.
"""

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
    # Classify kind/subject from the RAW args before bounding: an over-cap args
    # payload is truncated to a marker, and classifying from the truncated copy
    # would silently degrade an oversized command to kind=tool, letting a
    # command-scoped or subject-anchored guardrail miss it.
    if field is not None and isinstance(args, dict):
        candidate = args.get(field)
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


def _scan_quoted(command: str, index: int, quote: str, buf: list[str]) -> tuple[int, str | None]:
    char = command[index]
    buf.append(char)
    if char == "\\" and quote == '"' and index + 1 < len(command):
        buf.append(command[index + 1])
        return index + 2, quote
    if char == quote:
        return index + 1, None
    return index + 1, quote


def _scan_escape(command: str, index: int, buf: list[str]) -> int:
    buf.append(command[index])
    if index + 1 < len(command):
        buf.append(command[index + 1])
        return index + 2
    return index + 1


def _segment_break(command: str, index: int) -> int | None:
    char = command[index]
    nxt = command[index + 1] if index + 1 < len(command) else ""
    if char in ("&", "|"):
        # Both the doubled forms (&&, ||) and the single top-level forms
        # (background &, pipe |) separate commands; quoted/escaped occurrences
        # never reach here.
        return index + 2 if nxt == char else index + 1
    if char in {";", "\n", "\r"}:
        return index + 2 if char == "\r" and nxt == "\n" else index + 1
    return None


def split_command_segments(command: str) -> list[str]:
    segments: list[str] = []
    buf: list[str] = []
    quote: str | None = None
    index = 0
    length = len(command)
    while index < length:
        if quote is not None:
            index, quote = _scan_quoted(command, index, quote, buf)
            continue
        char = command[index]
        if char == "\\":
            index = _scan_escape(command, index, buf)
            continue
        if char in {"'", '"', "`"}:
            quote = char
            buf.append(char)
            index += 1
            continue
        break_at = _segment_break(command, index)
        if break_at is not None:
            segments.append("".join(buf))
            buf = []
            index = break_at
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
