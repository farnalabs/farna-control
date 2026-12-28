"""Replay of recorded Okta and Microsoft Entra SCIM traffic (FAR-3239).

The fixtures under ``docs/scim/evidence/`` are anonymised recordings of what the
two identity providers actually sent. Every fixture of one IdP is replayed, in
recorded order, through the REAL SCIM routes against a REAL SQLite session, and
each response is compared with the recorded one.

A recorded status that a later fix superseded carries ``current_expectation`` in
the fixture: the recording stays as observed and the replay asserts the current
behaviour. A new recording is picked up by dropping its fixture into an evidence
folder; no change to this module is needed.

This is a regression check, not conformance evidence: SQLite stands in for
Postgres, and the two SECURITY DEFINER calls behind deactivate and delete are
replaced with the fakes from the lifecycle tests.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncGenerator, Generator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient
from scim_conformance.core import HttpRequest, HttpResponse, load_fixture, replay
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from farna.api.dependencies import _get_engine, get_db_session
from farna.api.main import app
from farna.auth.scim_auth import ScimPrincipal, get_scim_plan_context, get_scim_principal
from farna.core.feature_flags import DbPlanContext, FeatureFlagRegistry
from farna.db.models.account import Account
from farna.db.models.base import Base
from farna.db.models.organisation import Organisation
from farna.settings import get_settings
from tests.unit.scim.helpers import ORG_ID, make_settings
from tests.unit.scim.test_scim_lifecycle import _TABLES, _account, _fake_deactivate, _fake_delete, _membership

EVIDENCE = Path(__file__).resolve().parents[4] / "docs" / "scim" / "evidence"
_ADMIN_ID = uuid.UUID("00000000-0000-0000-0000-000000000010")
_REPLAY_BASE_URL = "http://testserver"


def _fixtures_for(idp: str) -> list[dict[str, Any]]:
    fixtures = [load_fixture(path) for path in EVIDENCE.glob(f"*-{idp}/*.json")]
    return sorted(fixtures, key=lambda fixture: fixture["provenance"]["recorded_at"])


def _expected_status(transaction: dict[str, Any]) -> int:
    return transaction.get("current_expectation", transaction["response"])["status"]


def _not_break_glass(_mapper: object, _connection: object, account: Account) -> None:
    """SQLite stores the ``"false"`` server default as a truthy string; Postgres does not."""
    if account.is_break_glass is None:
        account.is_break_glass = False


@pytest.fixture
def scim_app(tmp_path: Path) -> Generator[TestClient, None, None]:
    """The SCIM routes over an empty organisation holding one active admin."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'scim-replay.db'}")
    maker = async_sessionmaker(engine, expire_on_commit=False, autobegin=False)

    async def _seed() -> None:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync_conn: Base.metadata.create_all(sync_conn, tables=_TABLES))
        async with maker() as session, session.begin():
            session.add(Organisation(id=ORG_ID, name="SCIM Replay Org", slug="scim-replay-org"))
            session.add(_account(_ADMIN_ID, "replay-admin@example.com", "Replay Admin", created_at=datetime(2020, 1, 1, tzinfo=UTC)))
            session.add(_membership(_ADMIN_ID, role="admin"))

    async def _session() -> AsyncGenerator[AsyncSession, None]:
        async with maker() as session:
            yield session

    asyncio.run(_seed())
    overrides = {
        get_settings: lambda: make_settings(),
        get_db_session: _session,
        _get_engine: lambda: None,
        get_scim_principal: lambda: ScimPrincipal(organisation_id=ORG_ID),
        get_scim_plan_context: lambda: DbPlanContext(FeatureFlagRegistry(current_tier="team")),
    }
    app.dependency_overrides.update(overrides)
    event.listen(Account, "before_insert", _not_break_glass)
    try:
        with (
            patch("farna.api.routes.scim.set_rls_org", new=AsyncMock()),
            patch("farna.api.routes.scim._resolve_scim_admin_caller", new=AsyncMock(return_value=_ADMIN_ID)),
            patch("farna.api.routes.scim.scim_deactivate_user", new=AsyncMock(side_effect=_fake_deactivate)),
            patch("farna.api.routes.scim.scim_delete_user_by_id", new=AsyncMock(side_effect=_fake_delete)),
        ):
            yield TestClient(app)
    finally:
        event.remove(Account, "before_insert", _not_break_glass)
        for dependency in overrides:
            app.dependency_overrides.pop(dependency, None)
        asyncio.run(engine.dispose())


def _replay_through(client: TestClient, transactions: list[dict[str, Any]]) -> list[HttpResponse]:
    """Replay with the harness (which remaps created ids) and keep every response."""
    responses: list[HttpResponse] = []

    def _send(request: HttpRequest) -> HttpResponse:
        raw = client.request(request.method, request.url, headers=request.headers, content=request.body)
        response = HttpResponse(status=raw.status_code, headers=dict(raw.headers), body=raw.text)
        responses.append(response)
        return response

    replay({"transactions": transactions}, base_url=_REPLAY_BASE_URL, transport=_send)
    return responses


def _user_names(bodies: list[dict[str, Any]]) -> dict[str, str]:
    """Map every user id seen in ``bodies`` to its userName."""
    return {body["id"]: body["userName"] for body in bodies if "userName" in body}


def _view(body: dict[str, Any], user_names: dict[str, str]) -> dict[str, Any]:
    """The parts of a resource that must not differ between install and replay."""
    view = {key: body.get(key) for key in ("userName", "externalId", "displayName", "active", "name", "emails")}
    view["members"] = sorted(user_names.get(member["value"], member["value"]) for member in body.get("members", []))
    view["groups"] = sorted(group.get("display", "") for group in body.get("groups", []))
    return view


def _assert_same_outcome(transaction: dict[str, Any], replayed: dict[str, Any], recorded_names: dict[str, str], replayed_names: dict[str, str]) -> None:
    recorded = json.loads(transaction["response"]["body"])
    if "Resources" in recorded:
        # An unfiltered list counts whatever else the recorded install held.
        if "filter=" in transaction["request"]["query"]:
            assert replayed["totalResults"] == recorded["totalResults"], transaction["name"]
            assert [item["userName"] for item in replayed["Resources"]] == [item["userName"] for item in recorded["Resources"]]
        return
    assert _view(replayed, replayed_names) == _view(recorded, recorded_names), transaction["name"]


@pytest.mark.parametrize("idp", ["okta", "entra"])
def test_recorded_idp_traffic_replays_with_current_behaviour(idp: str, scim_app: TestClient) -> None:
    transactions = [transaction for fixture in _fixtures_for(idp) for transaction in fixture["transactions"]]
    assert transactions, f"no recorded {idp} fixtures under {EVIDENCE}"

    responses = _replay_through(scim_app, transactions)

    observed = [(transaction["name"], response.status) for transaction, response in zip(transactions, responses, strict=True)]
    assert observed == [(transaction["name"], _expected_status(transaction)) for transaction in transactions]

    recorded_names = _user_names([json.loads(t["response"]["body"]) for t in transactions if t["response"]["body"]])
    replayed_names = _user_names([json.loads(response.body) for response in responses if response.body])
    for transaction, response in zip(transactions, responses, strict=True):
        # A superseded exchange recorded an error body, so there is no resource to compare.
        if response.status < 300 and response.body and "current_expectation" not in transaction:
            _assert_same_outcome(transaction, json.loads(response.body), recorded_names, replayed_names)


def test_okta_shapes_that_failed_before_far_3644_now_apply(scim_app: TestClient) -> None:
    transactions = [transaction for fixture in _fixtures_for("okta") for transaction in fixture["transactions"]]

    responses = _replay_through(scim_app, transactions)

    superseded = [(transaction["response"]["status"], json.loads(response.body)) for transaction, response in zip(transactions, responses, strict=True) if "current_expectation" in transaction]
    assert [status for status, _ in superseded] == [400, 400]
    for _, group in superseded:
        assert group["displayName"] == "scim-okta-conformance"
        assert len(group["members"]) == 2


def test_entra_recreate_after_delete_reuses_the_deleted_resource_id(scim_app: TestClient) -> None:
    """Observed behaviour: the revived membership keeps the account, so the id returns."""
    transactions = [transaction for fixture in _fixtures_for("entra") for transaction in fixture["transactions"]]

    responses = _replay_through(scim_app, transactions)

    delete_index = next(i for i, t in enumerate(transactions) if t["request"]["method"] == "DELETE")
    deleted_id = transactions[delete_index]["request"]["path"].rsplit("/", 1)[-1]
    recreate = next(i for i in range(delete_index, len(transactions)) if transactions[i]["request"]["method"] == "POST")
    assert responses[delete_index].status == 204
    assert responses[recreate].status == 201
    assert json.loads(transactions[recreate]["response"]["body"])["id"] == deleted_id
    replayed_delete_id = json.loads(responses[recreate].body)["id"]
    created_ids = [json.loads(r.body)["id"] for t, r in zip(transactions[:delete_index], responses, strict=False) if t["request"]["method"] == "POST"]
    assert replayed_delete_id == created_ids[-1]
