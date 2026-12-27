"""Canonical contract-reference workloads for the runtime and gateway live parity seams.

Declares each seam's canonical workload input, deterministic output digest and
the contract-reference bindings whose recorded output the live parity result is
compared against.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from typing import Any, Final

from farna.canonical_json import canonical_json_bytes
from farna.core.model_endpoint_contract import LOCAL_GATEWAY_MODEL

RUNTIME_SEAM: Final[str] = "runtime"
GATEWAY_SEAM: Final[str] = "gateway"
RUNTIME_WORKLOAD_ID: Final[str] = "runtime-governed-step-v1"
GATEWAY_WORKLOAD_ID: Final[str] = "gateway-completion-v1"
RUNTIME_PARITY_WORKLOAD_KEY: Final[str] = "parity-workload"
RUNTIME_PARITY_TASK: Final[str] = "parity-task"
GATEWAY_PARITY_PROMPT: Final[str] = "parity prompt"
_CANONICAL_GATEWAY_CONTENT: Final[str] = "local-completion:c7f8a5524a0c6b3b"


class ReferenceWorkloadError(ValueError):
    """Invalid or unsupported contract-reference workload request."""


def canonical_digest(value: Mapping[str, Any]) -> str:
    """Return the canonical sha256 digest of a JSON mapping."""
    return f"sha256:{hashlib.sha256(canonical_json_bytes(value)).hexdigest()}"


def workload_input(seam: str) -> dict[str, Any]:
    """Return the canonical workload input for a load-bearing seam."""
    if seam == RUNTIME_SEAM:
        return {
            "workload_id": RUNTIME_WORKLOAD_ID,
            "workload_key": RUNTIME_PARITY_WORKLOAD_KEY,
            "task": RUNTIME_PARITY_TASK,
        }
    if seam == GATEWAY_SEAM:
        return {
            "workload_id": GATEWAY_WORKLOAD_ID,
            "prompt": GATEWAY_PARITY_PROMPT,
            "model": LOCAL_GATEWAY_MODEL,
        }
    raise ReferenceWorkloadError(f"unknown canonical workload seam {seam!r}")


def workload_digest(seam: str) -> str:
    """Return the canonical digest of a seam's canonical workload input."""
    return canonical_digest(workload_input(seam))


class ContractReferenceRuntimeBinding:
    """Contract-reference runtime binding producing the canonical runtime workload output."""

    def __init__(self) -> None:
        self._sessions: dict[str, dict[str, Any]] = {}

    def create_session(self, workload_key: str) -> dict[str, Any]:
        """Create or return the contract-reference session for a workload key."""
        session_id = "contract-reference-session-" + hashlib.sha256(workload_key.encode("utf-8")).hexdigest()[:12]
        session = self._sessions.setdefault(session_id, {"state": "created", "output": None, "artifact": None, "calls": 0})
        return {"session_id": session_id, "state": session["state"]}

    def execute(self, session_id: str, task: str) -> dict[str, Any]:
        """Return the canonical execution output for a task."""
        session = self._sessions[session_id]
        session["output"] = task
        session["artifact"] = task
        session["calls"] = int(session["calls"]) + 1
        session["state"] = "completed"
        return {"exit": 0, "output": task}

    def stream(self, session_id: str) -> list[dict[str, Any]]:
        """Return the canonical stream chunks for a session."""
        output = self._sessions[session_id]["output"]
        return [] if output is None else [{"seq": 0, "stream": "stdout", "data": output}]

    def artifact_read(self, session_id: str) -> str:
        """Return the canonical artifact content for a session."""
        return str(self._sessions[session_id]["artifact"])

    def log_tail(self, session_id: str) -> str:
        """Return the canonical log tail for a session."""
        return str(self._sessions[session_id]["output"])

    def usage_report(self, session_id: str) -> dict[str, int]:
        """Return the canonical usage report for a session."""
        return {"calls": int(self._sessions[session_id]["calls"]), "tokens": 0}

    def teardown(self, session_id: str) -> str:
        """Mark the session torn down and return its state."""
        self._sessions[session_id]["state"] = "torn_down"
        return "torn_down"

    def execute_canonical_workload(self) -> dict[str, Any]:
        """Execute the canonical runtime workload and return its recorded output."""
        inputs = workload_input(RUNTIME_SEAM)
        session_id = str(self.create_session(str(inputs["workload_key"]))["session_id"])
        executed = self.execute(session_id, str(inputs["task"]))
        artifact = self.artifact_read(session_id)
        log_tail = self.log_tail(session_id)
        usage = self.usage_report(session_id)
        streamed = self.stream(session_id)
        if not streamed or streamed[0]["data"] != executed["output"]:
            raise ReferenceWorkloadError("contract reference runtime stream did not match its execution")
        state = self.teardown(session_id)
        return {
            "workload": str(inputs["workload_id"]),
            "exit": executed["exit"],
            "output": executed["output"],
            "artifact": artifact,
            "log_tail": log_tail,
            "usage": usage,
            "state": state,
        }


class ContractReferenceGatewayBinding:
    """Contract-reference gateway binding producing the canonical gateway workload output."""

    def complete(self, prompt: str, *, model: str = LOCAL_GATEWAY_MODEL) -> dict[str, Any]:
        """Return the recorded canonical completion for the canonical prompt."""
        if prompt != GATEWAY_PARITY_PROMPT:
            raise ReferenceWorkloadError(f"contract-reference gateway binding records only the canonical workload prompt; got {prompt!r}")
        tokens = len(prompt.split())
        return {
            "model": model,
            "content": _CANONICAL_GATEWAY_CONTENT,
            "usage": {"prompt_tokens": tokens, "completion_tokens": 2, "total_tokens": tokens + 2},
        }

    def health(self) -> dict[str, Any]:
        """Return the canonical gateway health payload."""
        return {"status": "ok", "model": LOCAL_GATEWAY_MODEL}

    def models(self) -> dict[str, Any]:
        """Return the canonical gateway model list."""
        return {"models": [LOCAL_GATEWAY_MODEL]}

    def execute_canonical_workload(self) -> dict[str, Any]:
        """Execute the canonical gateway workload and return its recorded output."""
        return gateway_workload_output(self)


def gateway_workload_output(binding: Any) -> dict[str, Any]:
    """Execute the canonical gateway workload against a gateway binding and return its output."""
    inputs = workload_input(GATEWAY_SEAM)
    prompt = str(inputs["prompt"])
    model = str(inputs["model"])
    return {
        "workload": str(inputs["workload_id"]),
        "completion": binding.complete(prompt, model=model),
        "health": binding.health(),
        "models": binding.models(),
    }


def reference_workload_output(seam: str) -> dict[str, Any]:
    """Return the contract-reference canonical workload output for a seam."""
    if seam == RUNTIME_SEAM:
        return ContractReferenceRuntimeBinding().execute_canonical_workload()
    if seam == GATEWAY_SEAM:
        return ContractReferenceGatewayBinding().execute_canonical_workload()
    raise ReferenceWorkloadError(f"unknown canonical workload seam {seam!r}")


def reference_output_digest(seam: str) -> str:
    """Return the canonical digest of a seam's contract-reference workload output."""
    return canonical_digest(reference_workload_output(seam))


__all__ = [
    "GATEWAY_PARITY_PROMPT",
    "GATEWAY_SEAM",
    "GATEWAY_WORKLOAD_ID",
    "LOCAL_GATEWAY_MODEL",
    "RUNTIME_PARITY_TASK",
    "RUNTIME_PARITY_WORKLOAD_KEY",
    "RUNTIME_SEAM",
    "RUNTIME_WORKLOAD_ID",
    "ContractReferenceGatewayBinding",
    "ContractReferenceRuntimeBinding",
    "ReferenceWorkloadError",
    "canonical_digest",
    "gateway_workload_output",
    "reference_output_digest",
    "reference_workload_output",
    "workload_digest",
    "workload_input",
]
