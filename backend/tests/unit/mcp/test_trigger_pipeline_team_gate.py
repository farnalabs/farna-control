"""FAR-2910: starting a run over MCP applies the pipeline's team check.

``trigger_pipeline`` answers to the same team decision as ``POST /api/v1/runs``:
a team-private pipeline may be run by members of the owning team and by org
admins.

The call goes through the real MCP tool dispatch, the real ``_session``,
``get_pipeline`` and ``_pipeline_team_gate``. Stubbed: token revocation check,
the database session, snapshot creation, run creation and dispatch. The session
double does not emulate Postgres row-level security, so these tests pin the
application-layer decision on its own.
"""

import json
import uuid
from collections.abc import Generator
from typing import Any, NamedTuple
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.api import mcp_server as ms
from tests.unit.api.mock_session import configure_mock_session

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000003")
_PIPELINE_ID = uuid.UUID("00000000-0000-0000-0000-000000000009")
_TEAM_A = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_TEAM_B = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
_NOT_MEMBER_DETAIL = "You are not a member of the team that owns this pipeline"


class _Outcome(NamedTuple):
    result: dict[str, Any]
    create_run: AsyncMock
    dispatch: AsyncMock
    snapshot: AsyncMock
    membership_reads: list[uuid.UUID]


@pytest.fixture(autouse=True)
def _auth_context() -> Generator[None, None, None]:
    variables = (ms._ctx_org_id, ms._ctx_role, ms._ctx_user_id, ms._ctx_key_id, ms._ctx_auth_token, ms._ctx_auth_type, ms._ctx_team_id)
    tokens = [(var, var.set(None)) for var in variables]
    ms._ctx_org_id.set(_ORG_ID)
    ms._ctx_user_id.set(_USER_ID)
    ms._ctx_auth_token.set("oauth-token")
    ms._ctx_auth_type.set("oauth")
    yield
    for var, token in reversed(tokens):
        var.reset(token)


def _session(
    owner_team_id: uuid.UUID | None,
    visibility: str,
    member_of: set[uuid.UUID],
    membership_reads: list[uuid.UUID],
) -> AsyncMock:
    session = configure_mock_session(AsyncMock())
    fallback = session.execute.side_effect
    pipeline = MagicMock()
    pipeline.id = _PIPELINE_ID
    pipeline.owner_team_id = owner_team_id
    pipeline.visibility = visibility

    def _execute(stmt: Any, *args: Any, **kwargs: Any) -> Any:
        sql = str(stmt)
        result = MagicMock()
        if "FROM team_memberships" in sql:
            team_id = next(v for k, v in stmt.compile().params.items() if k.startswith("team_id"))
            membership_reads.append(team_id)
            result.first.return_value = (uuid.uuid4(),) if team_id in member_of else None
            return result
        if "FROM pipelines" in sql:
            result.first.return_value = (owner_team_id, visibility)
            result.scalar_one_or_none.return_value = pipeline
            return result
        return fallback(stmt, *args, **kwargs)

    session.execute.side_effect = _execute
    return session


async def _call_trigger_pipeline(
    *,
    role: str,
    owner_team_id: uuid.UUID | None,
    visibility: str,
    member_of: set[uuid.UUID] | None = None,
    team_credential: uuid.UUID | None = None,
) -> _Outcome:
    ms._ctx_role.set(role)
    ms._ctx_team_id.set(team_credential)
    membership_reads: list[uuid.UUID] = []
    session = _session(owner_team_id, visibility, member_of or set(), membership_reads)
    scope = MagicMock()
    scope.__aenter__ = AsyncMock(return_value=session)
    scope.__aexit__ = AsyncMock(return_value=False)

    snapshot = MagicMock()
    snapshot.id = uuid.uuid4()
    snapshot.graph_json = {"nodes": [{"id": "n1"}]}
    run = MagicMock()
    run.id = uuid.uuid4()
    run.langgraph_thread_id = "thread-1"
    create_snapshot = AsyncMock(return_value=snapshot)
    create_run = AsyncMock(return_value=run)
    dispatch = AsyncMock()

    with (
        patch.object(ms, "validate_current_auth", new=AsyncMock(return_value=True)),
        patch.object(ms, "_get_session_factory", return_value=MagicMock(return_value=scope)),
        patch.object(ms, "_trigger_pipeline_rate_allowed", new=AsyncMock(return_value=True)),
        patch("farna.db.crud.pipeline_snapshot.create_snapshot_from_live_graph", new=create_snapshot),
        patch("farna.db.crud.run.create_run", new=create_run),
        patch.object(ms, "dispatch_run", new=dispatch),
    ):
        raw = await ms.mcp.call_tool("trigger_pipeline", {"pipeline_id": str(_PIPELINE_ID)})

    content = raw[0] if isinstance(raw, tuple) else raw
    blocks = getattr(content, "content", content)
    return _Outcome(json.loads(blocks[0].text), create_run, dispatch, create_snapshot, membership_reads)


@pytest.mark.parametrize("role", ["runner", "operator"])
async def test_trigger_pipeline_by_non_member_of_team_private_pipeline_is_refused(role: str) -> None:
    outcome = await _call_trigger_pipeline(role=role, owner_team_id=_TEAM_B, visibility="team")

    assert outcome.result == {"error": "team_boundary_violation", "detail": _NOT_MEMBER_DETAIL}
    assert outcome.membership_reads == [_TEAM_B]
    outcome.snapshot.assert_not_awaited()
    outcome.create_run.assert_not_awaited()
    outcome.dispatch.assert_not_awaited()


async def test_trigger_pipeline_with_credential_of_another_team_is_refused() -> None:
    outcome = await _call_trigger_pipeline(role="runner", owner_team_id=_TEAM_B, visibility="org", team_credential=_TEAM_A)

    assert outcome.result["error"] == "team_boundary_violation"
    assert str(_TEAM_A) in outcome.result["detail"]
    outcome.create_run.assert_not_awaited()
    outcome.dispatch.assert_not_awaited()


@pytest.mark.parametrize(
    ("role", "owner", "visibility", "member", "team_credential"),
    [
        ("runner", _TEAM_B, "team", True, None),
        ("admin", _TEAM_B, "team", False, None),
        ("runner", _TEAM_B, "org", False, None),
        ("runner", None, "org", False, None),
        ("runner", _TEAM_B, "team", False, _TEAM_B),
    ],
    ids=["team-member", "org-admin", "org-visible", "org-level", "own-team-credential"],
)
async def test_trigger_pipeline_stays_allowed(
    role: str,
    owner: uuid.UUID | None,
    visibility: str,
    member: bool,
    team_credential: uuid.UUID | None,
) -> None:
    outcome = await _call_trigger_pipeline(
        role=role,
        owner_team_id=owner,
        visibility=visibility,
        member_of={owner} if member and owner is not None else set(),
        team_credential=team_credential,
    )

    assert outcome.result["status"] == "pending", outcome.result
    outcome.create_run.assert_awaited_once()
    outcome.dispatch.assert_awaited_once()
