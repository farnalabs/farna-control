"""Integration test: unbound required slot refused before any sandbox job starts (ARCH-04)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from farna.api.routes import environment_profiles as ep
from farna.composition_root import REQUIRED_INSTALLATION_SLOTS
from farna.ports import SLOT_EXECUTION_ENVIRONMENT

pytestmark = pytest.mark.integration


class _UnboundSlotHub:
    def resolve(self, profile: object) -> None:
        return None


async def test_missing_required_binding_fails_at_mint_before_any_job_starts() -> None:
    profile = SimpleNamespace(id=uuid4(), provider_type="local_docker")
    with patch.object(ep, "_get_hub", return_value=_UnboundSlotHub()):
        events = [event async for event in ep._sandbox_test_stream(profile)]
    body = "".join(events)
    requirement = REQUIRED_INSTALLATION_SLOTS[0]
    assert '"event": "failed"' in body
    assert SLOT_EXECUTION_ENVIRONMENT in body
    assert requirement.requirement in body
    assert '"event": "provisioned"' not in body
    assert '"event": "command_start"' not in body
    assert '"event": "destroyed"' not in body
