"""Contract-reference canonical workloads for the runtime and gateway seams.

The contract reference defines what each load-bearing seam must return for one
canonical workload. Live parity compares a second binding's observed workload
output against these contract-reference outputs.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Final

RUNTIME_SEAM: Final[str] = "runtime"
GATEWAY_SEAM: Final[str] = "gateway"
LIVE_PARITY_SEAMS: Final[tuple[str, str]] = (RUNTIME_SEAM, GATEWAY_SEAM)
RUNTIME_WORKLOAD_ID: Final[str] = "runtime-governed-step-v1"
GATEWAY_WORKLOAD_ID: Final[str] = "gateway-completion-v1"
RUNTIME_PARITY_WORKLOAD_KEY: Final[str] = "parity-workload"
RUNTIME_PARITY_TASK: Final[str] = "parity-task"
GATEWAY_PARITY_PROMPT: Final[str] = "parity prompt"
LOCAL_GATEWAY_MODEL: Final[str] = "farna-local-gateway"


class ReferenceWorkloadError(ValueError):
    """A canonical workload seam is unknown."""


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def canonical_digest(value: Any) -> str:
    """Return the canonical ``sha256:<hex>`` digest of *value*."""
    return f"sha256:{hashlib.sha256(_canonical_json(value).encode('utf-8')).hexdigest()}"


def workload_input(seam: str) -> dict[str, Any]:
    """Return the canonical workload inputs the reference compares on *seam*."""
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
    """Return the canonical digest of the workload inputs for *seam*."""
    return canonical_digest(workload_input(seam))


def reference_workload_output(seam: str) -> dict[str, Any]:
    """Return the contract-reference output for the canonical workload of *seam*."""
    if seam == RUNTIME_SEAM:
        task = str(workload_input(seam)["task"])
        return {
            "workload": RUNTIME_WORKLOAD_ID,
            "exit": 0,
            "output": task,
            "artifact": task,
            "log_tail": task,
            "usage": {"calls": 1, "tokens": 0},
            "state": "torn_down",
        }
    if seam == GATEWAY_SEAM:
        inputs = workload_input(seam)
        prompt = str(inputs["prompt"])
        model = str(inputs["model"])
        prompt_tokens = len(prompt.split())
        return {
            "workload": GATEWAY_WORKLOAD_ID,
            "completion": {
                "model": model,
                "content": f"echo: {prompt}",
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": 2,
                    "total_tokens": prompt_tokens + 2,
                },
            },
            "health": {"status": "ok", "model": model},
            "models": {"models": [model]},
        }
    raise ReferenceWorkloadError(f"unknown canonical workload seam {seam!r}")


def reference_output_digest(seam: str) -> str:
    """Return the canonical digest of the contract-reference output for *seam*."""
    return canonical_digest(reference_workload_output(seam))


__all__ = [
    "GATEWAY_PARITY_PROMPT",
    "GATEWAY_SEAM",
    "GATEWAY_WORKLOAD_ID",
    "LIVE_PARITY_SEAMS",
    "LOCAL_GATEWAY_MODEL",
    "RUNTIME_PARITY_TASK",
    "RUNTIME_PARITY_WORKLOAD_KEY",
    "RUNTIME_SEAM",
    "RUNTIME_WORKLOAD_ID",
    "ReferenceWorkloadError",
    "canonical_digest",
    "reference_output_digest",
    "reference_workload_output",
    "workload_digest",
    "workload_input",
]
