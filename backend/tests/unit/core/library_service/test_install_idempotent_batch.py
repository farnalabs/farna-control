"""FAR-2883: idempotent, per-item collection install.

Unit coverage for the three acceptance behaviours:

* two consecutive installs return ``installed`` then ``already_installed`` with
  the SAME install id, expressed as an explicit result object (never an ORM
  marker);
* a batch of three with one already installed returns three per-item outcomes
  and leaves the other two installed, each in its own savepoint;
* a team-visible install records its owner team and is refused to a reader
  outside that team, through the SAME shared predicate core and REST use.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.api.routes.library import _install_response, _install_visible_to
from farna.core.library_service import install as install_mod
from farna.core.library_service.install import (
    CollectionInstallBatchItem,
    CollectionInstallError,
    LibraryItemInstallResult,
    _materialise_install,
    install_collection,
    install_collection_batch,
)
from farna.core.library_service.runnability import Readiness
from farna.core.team_visibility import install_visible_to_viewer
from farna.db.models.collection_install import CollectionInstall
from farna.db.models.library_primitive import LibraryPrimitive

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")
_TEAM_A = uuid.UUID("00000000-0000-0000-0000-00000000000a")
_TEAM_B = uuid.UUID("00000000-0000-0000-0000-00000000000b")


def _primitive(
    *,
    primitive_type: str = "library_collection",
    status: str = "published",
    version: str = "1.0",
    owner_team_id: uuid.UUID | None = None,
) -> LibraryPrimitive:
    return LibraryPrimitive(
        id=uuid.uuid4(),
        organisation_id=_ORG_ID,
        source="local",
        primitive_type=primitive_type,
        name="My Collection",
        slug="my-collection",
        author="a",
        version=version,
        content_json={},
        manifest_pins=[{"slug": "my-schema", "version": "1.0"}],
        owner_team_id=owner_team_id,
        status=status,
    )


def _install_row(
    *,
    owner_team_id: uuid.UUID | None = None,
    collection_id: uuid.UUID | None = None,
    checklist: list[dict[str, Any]] | None = None,
) -> CollectionInstall:
    install = CollectionInstall(
        install_id=uuid.uuid4(),
        collection_id=collection_id or uuid.uuid4(),
        collection_version="1.0",
        organisation_id=_ORG_ID,
        status="installed",
        created_at=datetime.now(UTC),
    )
    install.owner_team_id = owner_team_id
    install.connector_checklist = checklist
    install.registry_sourced = False
    install.agents_granted = False
    return install


class _AsyncNoopContext:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


class _BatchSession:
    """A session double exposing only what ``install_collection_batch`` uses."""

    def __init__(self) -> None:
        self.begin_nested = MagicMock(side_effect=lambda: _AsyncNoopContext())


# ---------------------------------------------------------------------------
# Idempotency (org, bundle, version)
# ---------------------------------------------------------------------------


class TestInstallCollectionIdempotency:
    async def test_second_install_returns_already_installed_with_the_same_id(self) -> None:
        collection = _primitive(owner_team_id=_TEAM_A)
        install_row = _install_row(owner_team_id=_TEAM_A, collection_id=collection.id)
        existing: list[CollectionInstall | None] = [None]
        materialise = AsyncMock(return_value=install_row)

        async def _find_live(_session: Any, _org: Any, _primitive: Any) -> CollectionInstall | None:
            return existing[0]

        session = MagicMock(name="session")
        with (
            patch.object(install_mod, "_resolve_visible_primitive", new=AsyncMock(return_value=collection)),
            patch.object(install_mod, "_resolve_manifest_pins", new=AsyncMock(return_value=[])),
            patch.object(
                install_mod,
                "_build_bundle_from_pins",
                return_value={"pipeline": {"graph_nodes_json": []}, "triggers": [], "agents": []},
            ),
            patch.object(install_mod, "_validate_trigger_declarations_pre_write", new=AsyncMock()),
            patch.object(install_mod, "_persist_collection_row", new=AsyncMock(return_value=collection.id)),
            patch.object(install_mod, "materialise_connector_bindings", new=AsyncMock()),
            patch.object(install_mod, "_find_live_install_for_slug", new=_find_live),
            patch.object(install_mod, "_materialise_install", new=materialise),
        ):
            first = await install_collection(session, _ORG_ID, _USER_ID, collection.id)
            existing[0] = first.install
            second = await install_collection(session, _ORG_ID, _USER_ID, collection.id)

        assert first.already_installed is False
        assert second.already_installed is True
        assert second.install.install_id == first.install.install_id
        # A repeat creates nothing: the materialiser ran once.
        assert materialise.await_count == 1
        # A team-visible collection's owner team is stamped onto its install.
        assert materialise.await_args.kwargs["owner_team_id"] == _TEAM_A

    async def test_a_different_live_version_directs_to_the_upgrade_flow(self) -> None:
        collection = _primitive(version="2.0")
        # A live install of the SAME slug's EARLIER version references that
        # version's library_primitives row — a DIFFERENT id from this v2.0
        # collection. Only the slug-lineage lookup can see it; an id-keyed
        # lookup on this version's row would miss it and install a second
        # pipeline. (The old test mocked the impossible state where an install
        # keyed to THIS row carried the other version.)
        existing = _install_row(collection_id=uuid.uuid4())
        existing.collection_version = "1.0"
        session = MagicMock(name="session")

        with (
            patch.object(install_mod, "_resolve_visible_primitive", new=AsyncMock(return_value=collection)),
            patch.object(install_mod, "_resolve_manifest_pins", new=AsyncMock(return_value=[])),
            patch.object(
                install_mod,
                "_build_bundle_from_pins",
                return_value={"pipeline": {"graph_nodes_json": []}, "triggers": [], "agents": []},
            ),
            patch.object(install_mod, "_validate_trigger_declarations_pre_write", new=AsyncMock()),
            patch.object(install_mod, "_persist_collection_row", new=AsyncMock(return_value=collection.id)),
            patch.object(install_mod, "_find_live_install_for_slug", new=AsyncMock(return_value=existing)),
            pytest.raises(CollectionInstallError, match="upgrade flow"),
        ):
            await install_collection(session, _ORG_ID, _USER_ID, collection.id)

    async def test_a_fresh_install_of_another_teams_collection_is_not_found(self) -> None:
        """FAR-2883 finding 3: the team boundary is applied to the collection
        itself, so a fresh install cannot materialise another team's content."""
        collection = _primitive(owner_team_id=_TEAM_A)
        materialise = AsyncMock()
        session = MagicMock(name="session")

        with (
            patch.object(install_mod, "_resolve_visible_primitive", new=AsyncMock(return_value=collection)),
            patch.object(install_mod, "_materialise_install", new=materialise),
            pytest.raises(CollectionInstallError, match="not found"),
        ):
            await install_collection(session, _ORG_ID, _USER_ID, collection.id, viewer_team_id=_TEAM_B)

        # A refused install writes nothing.
        assert materialise.await_count == 0

    async def test_a_repeat_of_another_teams_install_is_not_found(self) -> None:
        """FAR-2883 finding 3: the singular idempotent path applies the same
        boundary as the batch path instead of handing back the install id."""
        collection = _primitive(owner_team_id=None, version="1.0")
        existing = _install_row(owner_team_id=_TEAM_A, collection_id=uuid.uuid4())
        session = MagicMock(name="session")

        with (
            patch.object(install_mod, "_resolve_visible_primitive", new=AsyncMock(return_value=collection)),
            patch.object(install_mod, "_resolve_manifest_pins", new=AsyncMock(return_value=[])),
            patch.object(
                install_mod,
                "_build_bundle_from_pins",
                return_value={"pipeline": {"graph_nodes_json": []}, "triggers": [], "agents": []},
            ),
            patch.object(install_mod, "_validate_trigger_declarations_pre_write", new=AsyncMock()),
            patch.object(install_mod, "_persist_collection_row", new=AsyncMock(return_value=collection.id)),
            patch.object(install_mod, "_find_live_install_for_slug", new=AsyncMock(return_value=existing)),
            pytest.raises(CollectionInstallError, match="not found"),
        ):
            await install_collection(session, _ORG_ID, _USER_ID, collection.id, viewer_team_id=_TEAM_B)

    async def test_materialise_stamps_the_owner_team_on_the_provenance_row(self) -> None:
        primitive = _primitive(primitive_type="pipeline_template")
        session = MagicMock(name="session")
        session.add = MagicMock()
        session.flush = AsyncMock()
        bundle: dict[str, Any] = {"pipeline": {"graph_nodes_json": []}, "agents": []}
        materialise_import = AsyncMock(return_value={"schemas": {}, "agents": {}, "pipeline_id": None})

        with (
            patch.object(install_mod, "materialize_import", new=materialise_import),
            patch.object(install_mod, "_stamp_install_id", new=AsyncMock(return_value=[])),
            patch.object(install_mod, "_record_entities", new=MagicMock()),
            patch.object(install_mod, "snapshot_entity_fingerprints", new=AsyncMock(return_value={})),
        ):
            install = await _materialise_install(
                session,
                org_id=_ORG_ID,
                created_by=_USER_ID,
                primitive=primitive,
                collection_row_id=primitive.id,
                resolved_pins=[primitive],
                bundle=bundle,
                pipeline_name_override="P",
                owner_team_id=_TEAM_A,
            )

        added = session.add.call_args.args[0]
        assert added.owner_team_id == _TEAM_A
        assert install.owner_team_id == _TEAM_A
        # FAR-2883 finding 1: the owner team must reach the materialiser too, or
        # the pipeline/agents/schemas it creates stay org-scoped while the
        # provenance row claims a team (a content leak past the boundary).
        assert materialise_import.await_args.kwargs["owner_team_id"] == _TEAM_A


# ---------------------------------------------------------------------------
# Batch per-item outcomes
# ---------------------------------------------------------------------------


def _result(
    *,
    already_installed: bool,
    owner_team_id: uuid.UUID | None = None,
    checklist: list[dict[str, Any]] | None = None,
) -> LibraryItemInstallResult:
    install = _install_row(owner_team_id=owner_team_id, checklist=checklist)
    return LibraryItemInstallResult(install=install, already_installed=already_installed, primitive_type="pipeline_template")


class TestInstallCollectionBatch:
    async def test_three_items_one_already_installed_returns_three_outcomes(self) -> None:
        already = _result(already_installed=True)
        new_one = _result(already_installed=False, checklist=[{"connector_type_id": "github", "status": "pending"}])
        new_two = _result(already_installed=False)
        ids = [already.install.collection_id, new_one.install.collection_id, new_two.install.collection_id]
        session = _BatchSession()

        with patch.object(
            install_mod,
            "install_library_item",
            new=AsyncMock(side_effect=[already, new_one, new_two]),
        ):
            outcomes = await install_collection_batch(session, _ORG_ID, _USER_ID, ids)

        assert [item.outcome for item in outcomes] == ["already_installed", "installed", "installed"]
        assert len(outcomes) == 3
        assert all(item.install is not None for item in outcomes)
        assert outcomes[1].pending_prerequisites == [{"connector_type_id": "github", "status": "pending"}]
        # One savepoint per bundle keeps materialisation atomic and independent.
        assert session.begin_nested.call_count == 3

    async def test_a_failed_item_does_not_abort_the_others(self) -> None:
        first = _result(already_installed=False)
        third = _result(already_installed=False)
        ids = [first.install.collection_id, uuid.uuid4(), third.install.collection_id]
        session = _BatchSession()

        with patch.object(
            install_mod,
            "install_library_item",
            new=AsyncMock(side_effect=[first, CollectionInstallError("bad pin"), third]),
        ):
            outcomes = await install_collection_batch(session, _ORG_ID, _USER_ID, ids)

        assert [item.outcome for item in outcomes] == ["installed", "failed", "installed"]
        assert outcomes[1].reason == "bad pin"
        assert outcomes[1].install is None
        assert outcomes[2].install is third.install

    async def test_an_out_of_team_already_installed_item_is_refused(self) -> None:
        hidden = _result(already_installed=True, owner_team_id=_TEAM_A)
        visible = _result(already_installed=False, owner_team_id=_TEAM_B)
        ids = [hidden.install.collection_id, visible.install.collection_id]
        session = _BatchSession()

        with patch.object(
            install_mod,
            "install_library_item",
            new=AsyncMock(side_effect=[hidden, visible]),
        ):
            outcomes = await install_collection_batch(session, _ORG_ID, _USER_ID, ids, viewer_team_id=_TEAM_B)

        assert outcomes[0].outcome == "failed"
        assert "cannot see" in (outcomes[0].reason or "")
        assert outcomes[1].outcome == "installed"

    async def test_a_fresh_out_of_team_install_is_refused_not_returned(self) -> None:
        """FAR-2883 finding 6: the boundary covers a FRESH install too, not only
        an already-installed one — a fresh install stamped with another team's
        owner team must not be returned to an outside caller."""
        hidden = _result(already_installed=False, owner_team_id=_TEAM_A)
        visible = _result(already_installed=False, owner_team_id=_TEAM_B)
        ids = [hidden.install.collection_id, visible.install.collection_id]
        session = _BatchSession()

        with patch.object(
            install_mod,
            "install_library_item",
            new=AsyncMock(side_effect=[hidden, visible]),
        ):
            outcomes = await install_collection_batch(session, _ORG_ID, _USER_ID, ids, viewer_team_id=_TEAM_B)

        assert outcomes[0].outcome == "failed"
        assert outcomes[0].install is None
        assert "cannot see" in (outcomes[0].reason or "")
        assert outcomes[1].outcome == "installed"
        assert outcomes[1].install is visible.install

    async def test_batch_item_carries_request_order_and_ids(self) -> None:
        ids = [uuid.uuid4(), uuid.uuid4()]
        one = _result(already_installed=False)
        two = _result(already_installed=False)
        session = _BatchSession()

        with patch.object(install_mod, "install_library_item", new=AsyncMock(side_effect=[one, two])):
            outcomes = await install_collection_batch(session, _ORG_ID, _USER_ID, ids)

        assert [item.collection_id for item in outcomes] == ids
        assert isinstance(outcomes[0], CollectionInstallBatchItem)


# ---------------------------------------------------------------------------
# Team visibility on read — shared predicate used by core AND REST
# ---------------------------------------------------------------------------


class TestTeamScopedInstallVisibility:
    def test_owner_team_is_readable_only_by_that_team(self) -> None:
        install = _install_row(owner_team_id=_TEAM_A)
        assert install_visible_to_viewer(install.owner_team_id, _TEAM_A) is True
        assert install_visible_to_viewer(install.owner_team_id, _TEAM_B) is False
        # The REST wrapper delegates to the SAME predicate.
        assert _install_visible_to(install, SimpleNamespace(team_id=_TEAM_A)) is True
        assert _install_visible_to(install, SimpleNamespace(team_id=_TEAM_B)) is False

    def test_org_scoped_install_is_readable_by_everyone(self) -> None:
        install = _install_row(owner_team_id=None)
        assert install_visible_to_viewer(None, _TEAM_B) is True
        assert install_visible_to_viewer(None, None) is True
        assert _install_visible_to(install, SimpleNamespace(team_id=_TEAM_B)) is True

    def test_unbound_credential_sees_a_team_owned_install(self) -> None:
        install = _install_row(owner_team_id=_TEAM_A)
        assert install_visible_to_viewer(install.owner_team_id, None) is True
        assert _install_visible_to(install, SimpleNamespace(team_id=None)) is True

    def test_response_reports_already_installed_boolean(self) -> None:
        install = _install_row()
        facts = SimpleNamespace(
            runnable=False,
            readiness=Readiness(runnable=False, unmet=[]),
            update_available=False,
            available_version=None,
        )

        fresh = _install_response(install, [], facts, already_installed=False)
        repeat = _install_response(install, [], facts, already_installed=True)

        assert fresh.already_installed is False
        assert repeat.already_installed is True
        assert repeat.install_id == fresh.install_id
        # The stored status is untouched by the response marker.
        assert repeat.status == "installed"


@pytest.mark.parametrize("failed_type", [CollectionInstallError, ValueError])
async def test_batch_treats_domain_errors_as_per_item_failures(failed_type: type[Exception]) -> None:
    """A malformed bundle refuses ONE item, never the whole selection."""
    good = _result(already_installed=False)
    session = _BatchSession()

    with patch.object(
        install_mod,
        "install_library_item",
        new=AsyncMock(side_effect=[good, failed_type("nope")]),
    ):
        outcomes = await install_collection_batch(session, _ORG_ID, _USER_ID, [uuid.uuid4(), uuid.uuid4()])

    assert [item.outcome for item in outcomes] == ["installed", "failed"]


class TestInstallCollectionBatchPermission:
    async def test_secret_use_permission_denied_aborts_batch(self) -> None:
        from farna.auth.permissions import PermissionDenied

        session = _BatchSession()
        ids = [uuid.uuid4(), uuid.uuid4()]
        denied = PermissionDenied(permission="secret.use", required_role="operator", actual_role=None, reason="not_granted")
        with (
            patch.object(
                install_mod,
                "install_library_item",
                new=AsyncMock(side_effect=denied),
            ),
            pytest.raises(PermissionDenied, match=r"secret\.use"),
        ):
            await install_collection_batch(session, _ORG_ID, _USER_ID, ids)
        assert session.begin_nested.call_count == 1


def test_bundle_secret_use_enforcement_helper() -> None:
    from farna.auth.permissions import PermissionDenied

    assert install_mod._bundle_declares_secret_refs({"agents": [{"name": "No refs", "secret_refs": []}]}) is False
    assert install_mod._bundle_declares_secret_refs({"agents": [{"name": "Refs", "secret_refs": [{"env_var": "API_KEY"}]}]}) is True
    assert install_mod._bundle_declares_secret_refs({"agents": ["bad"]}) is False
    assert install_mod._bundle_declares_secret_refs({}) is False
    install_mod._enforce_bundle_secret_use({"agents": []}, False)
    install_mod._enforce_bundle_secret_use({"agents": [{"secret_refs": [{"mode": "remove"}]}]}, True)
    with pytest.raises(PermissionDenied, match=r"secret\.use"):
        install_mod._enforce_bundle_secret_use({"agents": [{"secret_refs": [{"mode": "remove"}]}]}, False)
