"""Integration test: composition-root mint rejects unbound required slots (ARCH-04)."""

from __future__ import annotations

from typing import Any, cast

import pytest

from farna.composition_root import (
    REQUIRED_INSTALLATION_SLOTS,
    InstallationBindingSelection,
    mint_installation_bindings,
)
from farna.core.runtime_provider import RuntimeProvider
from farna.ports import SLOT_EXECUTION_ENVIRONMENT, UnboundSlotError


class _RecordingProvider:
    provider_id = "recording-provider"

    def __init__(self) -> None:
        self.job_calls: list[str] = []

    async def create_workspace(self, spec: Any) -> str:
        self.job_calls.append("create_workspace")
        return "workspace-ref"

    async def exec_command(self, provider_ref: str, command: list[str], **kwargs: Any) -> Any:
        self.job_calls.append("exec_command")
        raise AssertionError("no job command may start")

    async def destroy_workspace(self, provider_ref: str) -> None:
        self.job_calls.append("destroy_workspace")


async def test_missing_required_binding_fails_at_mint_before_any_job_starts() -> None:
    provider = cast("RuntimeProvider", _RecordingProvider())
    started_jobs: list[str] = []
    selection = InstallationBindingSelection(execution_environment=None)

    async def start_installation_job() -> None:
        bindings = mint_installation_bindings(selection)
        started_jobs.append(bindings.execution_environment.adapter_identity)
        await provider.create_workspace(object())

    with pytest.raises(UnboundSlotError) as exc_info:
        await start_installation_job()

    error = exc_info.value
    requirement = REQUIRED_INSTALLATION_SLOTS[0]
    assert error.slot == SLOT_EXECUTION_ENVIRONMENT
    assert error.requirement == requirement.requirement
    assert SLOT_EXECUTION_ENVIRONMENT in str(error)
    assert requirement.requirement in str(error)
    assert not started_jobs
    assert not cast("_RecordingProvider", provider).job_calls
