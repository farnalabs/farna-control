from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

from tests.unit.api.pipeline_team_gate_harness import (
    NON_MEMBER_DETAIL,
    ORG_ID,
    PIPELINE_ID,
    TEAM_ID,
    client_for,
    make_gate_session,
)

_OPERATOR = "operator"
_BUNDLE = "persona-specification-implementer"


def _team_private_pipeline_row() -> MagicMock:
    row = MagicMock()
    row.visibility = "team"
    row.owner_team_id = TEAM_ID
    row.deleted_at = None
    row.id = PIPELINE_ID
    row.organisation_id = ORG_ID
    return row


def test_add_catalogue_agent_denies_team_private_non_member_403() -> None:
    session = make_gate_session(
        is_member=False,
        resolver_scope=(TEAM_ID, "team"),
        locked_row=_team_private_pipeline_row(),
    )
    with client_for(session, role=_OPERATOR) as http:
        response = http.post(f"/api/v1/pipelines/{PIPELINE_ID}/catalogue-agents/{_BUNDLE}")
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == NON_MEMBER_DETAIL


def test_add_catalogue_agent_rechecks_team_gate_inside_mutation_txn() -> None:
    session = make_gate_session(
        is_member=True,
        resolver_scope=(TEAM_ID, "team"),
        locked_row=_team_private_pipeline_row(),
    )
    with (
        client_for(session, role=_OPERATOR) as http,
        patch("farna.api.routes.pipelines.team_membership_exists", new=AsyncMock(return_value=False)),
    ):
        response = http.post(f"/api/v1/pipelines/{PIPELINE_ID}/catalogue-agents/{_BUNDLE}")
    assert response.status_code == 403, response.text
    assert response.json()["detail"] == NON_MEMBER_DETAIL
