"""Wire models for authenticated runtime tool-event ingest."""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from farna.core.guardrails.action_descriptor import (
    MAX_ACTION_DESCRIPTOR_ARGS_BYTES,
    ActionDescriptor,
    ActionDirection,
    ActionKind,
    ActionSeam,
)

MAX_TOOL_EVENT_SUBJECT_CHARS = 16_384


class ToolEventRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    call_id: str = Field(min_length=1, max_length=128)
    seq: int = Field(ge=1)
    seam: ActionSeam
    runtime: str = Field(min_length=1, max_length=128)
    tool: str = Field(min_length=1, max_length=255)
    kind: ActionKind
    subject: str = Field(min_length=1, max_length=MAX_TOOL_EVENT_SUBJECT_CHARS)
    args: dict[str, Any] = Field(default_factory=dict)
    direction: ActionDirection
    plugin_hash: str = Field(min_length=1, max_length=128)

    @field_validator("args")
    @classmethod
    def _bound_args(cls, value: dict[str, Any]) -> dict[str, Any]:
        size = len(json.dumps(value, separators=(",", ":"), default=str))
        if size > MAX_ACTION_DESCRIPTOR_ARGS_BYTES:
            raise ValueError("args exceeds the action descriptor size bound")
        return value

    @model_validator(mode="after")
    def _bound_witnessed_via(self) -> ToolEventRequest:
        if len(self.runtime) + len("/plugin@") + len(self.plugin_hash) > 255:
            raise ValueError("runtime and plugin_hash together exceed the witnessed_via column bound")
        return self

    def to_descriptor(self) -> ActionDescriptor:
        return ActionDescriptor(
            seam=self.seam,
            runtime=self.runtime,
            tool=self.tool,
            kind=self.kind,
            subject=self.subject,
            args=self.args,
            direction=self.direction,
        )


class ToolEventIngestResponse(BaseModel):
    status: Literal["accepted", "duplicate"]
    call_id: str
    seq: int
    provenance: Literal["reported"]
    witnessed_via: str
    stream_unavailable: bool
