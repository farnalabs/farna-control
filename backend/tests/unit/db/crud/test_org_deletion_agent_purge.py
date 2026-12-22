"""Unit coverage for the agent-data purge on the organisation confirmation path."""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from farna.db.crud import org_deletion


async def test_confirm_org_deletion_sets_context_and_purges_agent_data() -> None:
    org_id = uuid.uuid4()
    org = SimpleNamespace(id=org_id, deletion_token=None, deletion_token_expires_at=None)
    session = AsyncMock()
    lock_result = MagicMock()
    lock_result.scalar_one_or_none.return_value = org
    session.execute = AsyncMock(return_value=lock_result)
    session.delete = AsyncMock()
    session.flush = AsyncMock()
    with (
        patch("farna.db.crud.org_deletion._count_non_terminal_runs", AsyncMock(return_value=0)),
        patch("farna.db.crud.org_deletion._abort_org_live_sandboxes", AsyncMock(return_value=0)),
        patch("farna.db.crud.org_deletion.batch_delete_old_terminal_runs", AsyncMock(return_value=0)),
        patch("farna.db.crud.policy_gate_decision.purge_org_decision_records", AsyncMock()) as purge_decisions,
        patch("farna.db.crud.agent_version.purge_org_agent_data", AsyncMock(return_value=3)) as purge_agent_data,
        patch("farna.db.crud.agent_version.purge_org_snippet_data", AsyncMock(return_value=2)) as purge_snippet_data,
        patch("farna.db.rls.set_rls_org", AsyncMock()) as set_org,
    ):
        result = await org_deletion.confirm_org_deletion(session, org_id, token="ignored", immediate=True)
    set_org.assert_awaited_once_with(session, org_id)
    purge_decisions.assert_awaited_once_with(session, org_id)
    purge_agent_data.assert_awaited_once_with(session, org_id=org_id)
    purge_snippet_data.assert_awaited_once_with(session, org_id=org_id)
    session.delete.assert_awaited_once_with(org)
    session.flush.assert_awaited_once()
    assert result["deleted_organisation_id"] == str(org_id)
    assert result["hard_deleted_runs"] == 0
