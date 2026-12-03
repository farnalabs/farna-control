"""FAR-2958 — the tier → backend mapping is captured at install and kept.

Entry 2 ships the risk-tiered review content, whose model backend cannot be
pinned by the shared entry: the operator binds one of the ORGANISATION's
backends to each review tier at install. These tests prove the mapping is:

* written onto the install record by the real install service body, serialised
  through :meth:`TierBackendMapping.to_install_config`;
* kept when the entry is edited afterwards (it is never re-derived from the
  entry on read);
* reported by the readiness check, naming each tier the install leaves unbound.

Only the DB edges are faked (pin resolution, RLS bookkeeping, the import
engine); the bundle building, the mapping freeze and the manifest write are the
real code an operator's install runs.
"""

from __future__ import annotations

import copy
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core.library import risk_tiered_review as r
from farna.core.library_service import _seed_data
from farna.core.library_service import install as install_mod
from farna.core.library_service.install import install_collection
from farna.core.library_service.runnability import compute_readiness

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a2")

_BACKENDS: dict[str, str] = {
    r.TIER_LIGHT: "backend-cheap",
    r.TIER_STANDARD: "backend-mid",
    r.TIER_DEEP: "backend-best",
}


def _entry_two() -> Any:
    """A private copy of the real entry-2 collection registry primitive.

    The content dict is deep-copied so a test can EDIT the entry afterwards
    without touching the module-level registry every other test reads.
    """
    prim = install_mod._clone_builtin(_seed_data._BUILTIN_BY_SLUG[("library_collection", r.COLLECTION_SLUG)])
    prim.content_json = copy.deepcopy(prim.content_json)
    return prim


#: The (primitive type, slug) of entry 2's two manifest pins.
_PIN_KEYS: tuple[tuple[str, str], ...] = (
    ("schema", r.SCHEMA_SLUG),
    ("pipeline_template", r.PIPELINE_SLUG),
)


def _entry_two_pins() -> list[Any]:
    """The registry primitives entry 2's manifest pins resolve to."""
    return [_seed_data._BUILTIN_BY_SLUG[key] for key in _PIN_KEYS]


async def _run_entry_two_install(collection: Any, mapping: dict[str, str] | None) -> Any:
    """Run ``install_collection`` over REAL entry-2 content.

    ``materialize_import``, pin resolution and the RLS/persistence edges are
    faked; everything between them — the mapping freeze, the bundle build and
    the resolved-manifest write — is the shipped path.
    """
    pins_by_slug = {pin.slug: pin for pin in _entry_two_pins()}
    session = MagicMock(name="session")
    session.add = MagicMock()
    session.flush = AsyncMock()

    async def _resolve_pin(_session: Any, _org: Any, slug: str, _version: str) -> Any:
        return pins_by_slug[slug]

    with (
        patch.object(install_mod, "_resolve_visible_primitive", new=AsyncMock(return_value=collection)),
        patch.object(install_mod, "_resolve_pin", new=AsyncMock(side_effect=_resolve_pin)),
        patch.object(install_mod, "_persist_collection_row", new=AsyncMock(return_value=collection.id)),
        patch.object(install_mod, "_find_live_install_for_slug", new=AsyncMock(return_value=None)),
        patch.object(install_mod, "materialise_connector_bindings", new=AsyncMock()),
        patch.object(
            install_mod,
            "materialize_import",
            new=AsyncMock(return_value={"schemas": {}, "agents": {}, "pipeline_id": str(uuid.uuid4())}),
        ),
        patch.object(install_mod, "_stamp_install_id", new=AsyncMock(return_value=[])),
        patch.object(install_mod, "_record_entities", new=MagicMock()),
    ):
        result = await install_collection(
            session,
            org_id=_ORG_ID,
            created_by=_USER_ID,
            collection_id=collection.id,
            tier_backend_mapping=mapping,
        )
        return result.install


async def _install_entry_two(mapping: dict[str, str] | None) -> Any:
    return await _run_entry_two_install(_entry_two(), mapping)


def _readiness_session(install: Any, *, has_backend: bool) -> AsyncMock:
    """A session whose reads answer the install's graph and the org backend."""
    graph_result = MagicMock()
    graph_scalars = MagicMock()
    graph_scalars.all = MagicMock(return_value=[[{"id": "node-0", "node_type": "agent"}]])
    graph_result.scalars = MagicMock(return_value=graph_scalars)

    backend_result = MagicMock()
    backend_result.scalar_one_or_none = MagicMock(return_value=uuid.uuid4() if has_backend else None)

    session = AsyncMock()
    session.get = AsyncMock(return_value=install)
    session.execute = AsyncMock(side_effect=[graph_result, backend_result])
    return session


class TestInstallCapturesTheMapping:
    def test_entry_two_declares_the_mapping_step(self) -> None:
        assert r.entry_declares_tier_backend_mapping(_entry_two().content_json)

    async def test_install_records_the_operators_backends_per_tier(self) -> None:
        install = await _install_entry_two(_BACKENDS)

        manifest = install.resolved_manifest
        assert manifest[r.INSTALL_CONFIG_KEY] == _BACKENDS
        assert manifest["model_roles"] == {tier: r.TIER_MODEL_ROLES[tier].role for tier in r.TIER_ORDER}

    async def test_the_recorded_mapping_round_trips(self) -> None:
        install = await _install_entry_two(_BACKENDS)

        restored = r.tier_backend_mapping_from_install_config(install.resolved_manifest)

        assert restored.backend_for(r.TIER_DEEP) == "backend-best"

    async def test_install_without_a_body_still_records_the_step(self) -> None:
        """An entry that declares the step always records one, so readiness can report it."""
        install = await _install_entry_two(None)

        assert not install.resolved_manifest[r.INSTALL_CONFIG_KEY]
        assert r.unmapped_review_tiers(install.resolved_manifest) == r.TIER_ORDER

    async def test_a_partial_mapping_is_recorded_as_supplied(self) -> None:
        install = await _install_entry_two({r.TIER_LIGHT: "backend-cheap"})

        assert install.resolved_manifest[r.INSTALL_CONFIG_KEY] == {r.TIER_LIGHT: "backend-cheap"}
        assert r.unmapped_review_tiers(install.resolved_manifest) == (r.TIER_STANDARD, r.TIER_DEEP)

    async def test_every_tier_is_readable_from_the_record(self) -> None:
        install = await _install_entry_two(_BACKENDS)

        mapping = r.tier_backend_mapping_from_install_config(install.resolved_manifest)

        for tier in r.TIER_ORDER:
            assert mapping.backend_for(tier) == _BACKENDS[tier]

    def test_an_unknown_tier_refuses_before_any_write(self) -> None:
        """The freeze runs before the first write, so nothing is persisted on refusal."""
        collection = _entry_two()
        with pytest.raises(r.TierBackendMappingError, match="unknown review tier"):
            install_mod._freeze_install_tier_backend_mapping(collection, {**_BACKENDS, "paranoid": "x"})

    def test_a_blank_backend_id_refuses(self) -> None:
        with pytest.raises(r.TierBackendMappingError, match="empty backend id"):
            install_mod._freeze_install_tier_backend_mapping(_entry_two(), {**_BACKENDS, r.TIER_DEEP: "   "})

    def test_an_entry_without_the_step_freezes_nothing(self) -> None:
        template = copy.deepcopy(_seed_data._BUILTIN_BY_SLUG[("pipeline_template", r.PIPELINE_SLUG)])
        assert install_mod._freeze_install_tier_backend_mapping(template, None) is None


class TestTheMappingSurvivesEntryEdits:
    async def test_editing_the_entry_leaves_the_install_mapping_alone(self) -> None:
        collection = _entry_two()

        install = await _run_entry_two_install(collection, _BACKENDS)

        # Edit the entry AFTER the install, exactly as an author would.
        collection.content_json[r.INSTALL_CONFIG_KEY]["requires"] = [r.TIER_LIGHT]
        collection.content_json[r.INSTALL_CONFIG_KEY]["model_roles"][r.TIER_LIGHT] = "tampered"
        collection.content_json[r.INSTALL_CONFIG_KEY]["config_key"] = "something_else"

        assert install.resolved_manifest[r.INSTALL_CONFIG_KEY] == _BACKENDS
        assert not r.unmapped_review_tiers(install.resolved_manifest)


class TestAnUnmappedTierIsNotReady:
    async def test_a_missing_tier_is_named_in_the_readiness_report(self) -> None:
        install = await _install_entry_two({r.TIER_LIGHT: "backend-cheap", r.TIER_DEEP: "backend-best"})
        session = _readiness_session(install, has_backend=True)

        readiness = await compute_readiness(session, install.install_id)

        assert readiness.runnable is False
        assert [requirement.code for requirement in readiness.unmet] == ["tier_backend.unmapped"]
        assert "'standard'" in readiness.unmet[0].detail

    async def test_a_complete_mapping_is_ready(self) -> None:
        install = await _install_entry_two(_BACKENDS)
        session = _readiness_session(install, has_backend=True)

        readiness = await compute_readiness(session, install.install_id)

        assert readiness.runnable is True
        assert not readiness.unmet

    async def test_an_install_with_no_mapping_at_all_names_every_tier(self) -> None:
        install = await _install_entry_two(None)
        session = _readiness_session(install, has_backend=True)

        readiness = await compute_readiness(session, install.install_id)

        assert readiness.runnable is False
        assert len(readiness.unmet) == len(r.TIER_ORDER)
        for requirement in readiness.unmet:
            assert requirement.code == "tier_backend.unmapped"


class TestCompletingAnExistingInstall:
    """The in-place remedy for an install that landed with a tier unbound."""

    def _session(self, *, install: Any, primitive: Any) -> AsyncMock:
        session = AsyncMock()

        async def _get(model: Any, _identifier: Any) -> Any:
            if model is install_mod.CollectionInstall:
                return install
            if model is install_mod.LibraryPrimitive:
                return primitive
            return None

        session.get = AsyncMock(side_effect=_get)
        session.flush = AsyncMock()
        return session

    def _install(self, *, mapping: dict[str, str] | None = None, **over: Any) -> MagicMock:
        install = MagicMock()
        install.install_id = uuid.uuid4()
        install.collection_id = uuid.uuid4()
        install.organisation_id = _ORG_ID
        install.resolved_manifest = {"tier_backend_mapping": mapping if mapping is not None else {r.TIER_LIGHT: "backend-cheap"}}
        # A bare MagicMock auto-creates deleted_at as a truthy mock.
        install.deleted_at = None
        for key, value in over.items():
            setattr(install, key, value)
        return install

    def _declaring_primitive(self) -> MagicMock:
        primitive = MagicMock()
        primitive.content_json = _entry_two().content_json
        return primitive

    def _plain_primitive(self) -> MagicMock:
        primitive = MagicMock()
        primitive.content_json = {"agents": []}
        return primitive

    async def test_the_patch_completes_the_mapping_and_readiness_flips(self) -> None:
        install = self._install(mapping={r.TIER_LIGHT: "backend-cheap"})
        session = self._session(install=install, primitive=self._declaring_primitive())

        written = await install_mod.set_install_tier_backend_mapping(
            session,
            org_id=_ORG_ID,
            install_id=install.install_id,
            collection_id=install.collection_id,
            tier_backend_mapping=_BACKENDS,
        )

        assert written is install
        assert install.resolved_manifest[r.INSTALL_CONFIG_KEY] == _BACKENDS
        assert not r.unmapped_review_tiers(install.resolved_manifest)
        session.flush.assert_awaited_once()

    async def test_the_patch_keeps_every_other_manifest_key(self) -> None:
        install = self._install()
        install.resolved_manifest = {"pipeline_id": "pipe-1", "warnings": ["w"], r.INSTALL_CONFIG_KEY: {}}
        session = self._session(install=install, primitive=self._declaring_primitive())

        await install_mod.set_install_tier_backend_mapping(
            session,
            org_id=_ORG_ID,
            install_id=install.install_id,
            collection_id=install.collection_id,
            tier_backend_mapping=_BACKENDS,
        )

        assert install.resolved_manifest["pipeline_id"] == "pipe-1"
        assert install.resolved_manifest["warnings"] == ["w"]

    async def test_an_omitted_tier_becomes_unbound(self) -> None:
        install = self._install(mapping=_BACKENDS)
        session = self._session(install=install, primitive=self._declaring_primitive())

        await install_mod.set_install_tier_backend_mapping(
            session,
            org_id=_ORG_ID,
            install_id=install.install_id,
            collection_id=install.collection_id,
            tier_backend_mapping={r.TIER_LIGHT: "backend-cheap"},
        )

        assert r.unmapped_review_tiers(install.resolved_manifest) == (r.TIER_STANDARD, r.TIER_DEEP)

    async def test_an_unknown_tier_is_refused_and_nothing_is_written(self) -> None:
        install = self._install(mapping=_BACKENDS)
        session = self._session(install=install, primitive=self._declaring_primitive())

        with pytest.raises(r.TierBackendMappingError, match="unknown review tier"):
            await install_mod.set_install_tier_backend_mapping(
                session,
                org_id=_ORG_ID,
                install_id=install.install_id,
                collection_id=install.collection_id,
                tier_backend_mapping={**_BACKENDS, "paranoid": "x"},
            )

        assert install.resolved_manifest[r.INSTALL_CONFIG_KEY] == _BACKENDS
        session.flush.assert_not_awaited()

    async def test_a_blank_backend_id_is_refused(self) -> None:
        install = self._install()
        session = self._session(install=install, primitive=self._declaring_primitive())

        with pytest.raises(r.TierBackendMappingError, match="empty backend id"):
            await install_mod.set_install_tier_backend_mapping(
                session,
                org_id=_ORG_ID,
                install_id=install.install_id,
                collection_id=install.collection_id,
                tier_backend_mapping={r.TIER_STANDARD: "   "},
            )

    async def test_a_missing_install_is_not_found(self) -> None:
        session = self._session(install=None, primitive=self._declaring_primitive())

        with pytest.raises(install_mod.InstallTierBackendMappingNotFoundError):
            await install_mod.set_install_tier_backend_mapping(
                session,
                org_id=_ORG_ID,
                install_id=uuid.uuid4(),
                collection_id=uuid.uuid4(),
                tier_backend_mapping=_BACKENDS,
            )

    async def test_a_retired_install_is_not_found(self) -> None:
        install = self._install(deleted_at=object())
        session = self._session(install=install, primitive=self._declaring_primitive())

        with pytest.raises(install_mod.InstallTierBackendMappingNotFoundError):
            await install_mod.set_install_tier_backend_mapping(
                session,
                org_id=_ORG_ID,
                install_id=install.install_id,
                collection_id=install.collection_id,
                tier_backend_mapping=_BACKENDS,
            )

    async def test_an_install_of_another_collection_is_not_found(self) -> None:
        install = self._install()
        session = self._session(install=install, primitive=self._declaring_primitive())

        with pytest.raises(install_mod.InstallTierBackendMappingNotFoundError):
            await install_mod.set_install_tier_backend_mapping(
                session,
                org_id=_ORG_ID,
                install_id=install.install_id,
                collection_id=uuid.uuid4(),
                tier_backend_mapping=_BACKENDS,
            )

    async def test_an_install_of_another_organisation_is_not_found(self) -> None:
        install = self._install()
        session = self._session(install=install, primitive=self._declaring_primitive())

        with pytest.raises(install_mod.InstallTierBackendMappingNotFoundError):
            await install_mod.set_install_tier_backend_mapping(
                session,
                org_id=uuid.UUID("00000000-0000-0000-0000-0000000000ff"),
                install_id=install.install_id,
                collection_id=install.collection_id,
                tier_backend_mapping=_BACKENDS,
            )

    async def test_an_entry_without_the_step_is_not_applicable(self) -> None:
        install = self._install()
        install.resolved_manifest = {"pipeline_id": "pipe-1"}
        session = self._session(install=install, primitive=self._plain_primitive())

        with pytest.raises(install_mod.TierBackendMappingNotApplicableError):
            await install_mod.set_install_tier_backend_mapping(
                session,
                org_id=_ORG_ID,
                install_id=install.install_id,
                collection_id=install.collection_id,
                tier_backend_mapping=_BACKENDS,
            )

    async def test_an_install_that_already_carries_a_mapping_is_patchable(self) -> None:
        """The record is the authority: a stored mapping is completed even if the entry since dropped the step."""
        install = self._install(mapping={})
        session = self._session(install=install, primitive=self._plain_primitive())

        await install_mod.set_install_tier_backend_mapping(
            session,
            org_id=_ORG_ID,
            install_id=install.install_id,
            collection_id=install.collection_id,
            tier_backend_mapping=_BACKENDS,
        )

        assert install.resolved_manifest[r.INSTALL_CONFIG_KEY] == _BACKENDS
