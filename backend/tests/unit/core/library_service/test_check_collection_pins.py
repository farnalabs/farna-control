"""FAR-2971 — an entry can pin an check, and install/update apply it.

Covers the whole capability at the service layer (no DB): the primitive-type
vocabulary, pin resolution, bundle acceptance, materialisation onto the
installed pipeline, upgrade application, and the loud drift refusal.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core.library_service import install as install_mod
from farna.core.library_service import uninstall as uninstall_mod
from farna.core.library_service import upgrade as upgrade_mod
from farna.core.library_service.install import (
    CollectionInstallError,
    _build_bundle_from_pins,
    _map_pin_entity_ids,
    _materialise_check_pins,
    _materialise_install,
    _resolve_pin,
    check_entity_fingerprint,
    check_pin_definition,
    check_pin_name,
    compute_entity_fingerprint,
    create_check_from_pin,
    snapshot_entity_fingerprints,
)
from farna.core.library_service.primitive_types import COLLECTION_PIN_TYPES, NON_ENTRY_PRIMITIVE_TYPES, PRIMITIVE_TYPES
from farna.core.library_service.uninstall import _check_unmodified, _delete_entity, uninstall_collection
from farna.core.library_service.upgrade import CheckPinDriftError, _action_for_change, _assert_check_pins_healthy, _classify_entity, _entity_exists
from farna.db.models.check import Check
from farna.db.models.library_primitive import LibraryPrimitive

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c1")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c2")


def _pin(
    *,
    primitive_type: str = "check",
    slug: str = "quality-gate",
    name: str = "Quality Gate",
    version: str = "1.0",
    content_json: dict[str, Any] | None = None,
    deleted_at: Any = None,
) -> LibraryPrimitive:
    return LibraryPrimitive(
        id=uuid.uuid4(),
        organisation_id=_ORG_ID,
        source="farna_control",
        primitive_type=primitive_type,
        name=name,
        slug=slug,
        author="Farna Control",
        version=version,
        content_json=content_json if content_json is not None else {"check_type": "model_judge", "config_json": {"rubric": "quality"}, "pass_threshold": 0.7},
        deleted_at=deleted_at,
    )


def _collection(manifest_pins: list[dict[str, str]]) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="Check Entry",
        version="1.0",
        source="farna_control",
        primitive_type="library_collection",
        content_json={},
        manifest_pins=manifest_pins,
        deleted_at=None,
    )


# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------


def test_check_is_a_primitive_type_and_a_pinnable_non_entry() -> None:
    assert "check" in PRIMITIVE_TYPES
    assert "check" in COLLECTION_PIN_TYPES
    assert "check" in NON_ENTRY_PRIMITIVE_TYPES


def test_non_check_pin_types_are_unchanged() -> None:
    assert frozenset({"schema", "agent", "workflow", "pipeline_template", "check"}) == COLLECTION_PIN_TYPES


# ---------------------------------------------------------------------------
# Pin resolution / definition / naming
# ---------------------------------------------------------------------------


async def test_resolve_pin_finds_an_check_primitive() -> None:
    pin = _pin()
    session = MagicMock()
    with patch.object(install_mod, "get_primitive_by_slug", new=AsyncMock(side_effect=[None, None, None, None, pin])):
        resolved = await _resolve_pin(session, _ORG_ID, pin.slug, pin.version)
    assert resolved is pin


def test_check_pin_definition_normalises_and_rejects_bad_input() -> None:
    definition = check_pin_definition(_pin())
    assert definition["check_type"] == "model_judge"
    assert definition["config_json"] == {"rubric": "quality"}
    assert definition["pass_threshold"] == pytest.approx(0.7)

    with pytest.raises(CollectionInstallError, match="unsupported check_type"):
        check_pin_definition(_pin(content_json={"check_type": "telepathy", "config_json": {}}))
    with pytest.raises(CollectionInstallError, match="non-object config_json"):
        check_pin_definition(_pin(content_json={"check_type": "regex", "config_json": "nope"}))
    with pytest.raises(CollectionInstallError, match="pass_threshold"):
        check_pin_definition(_pin(content_json={"check_type": "regex", "config_json": {}, "pass_threshold": 1.5}))


def test_check_pin_definition_accepts_an_absent_config_and_threshold() -> None:
    definition = check_pin_definition(_pin(content_json={"check_type": "regex", "config_json": None}))
    assert not definition["config_json"]
    assert definition["pass_threshold"] is None


def test_check_pin_definition_rejects_a_boolean_threshold() -> None:
    with pytest.raises(CollectionInstallError, match="pass_threshold must be a number"):
        check_pin_definition(_pin(content_json={"check_type": "regex", "config_json": {}, "pass_threshold": True}))
    with pytest.raises(CollectionInstallError, match="pass_threshold must be a number"):
        check_pin_definition(_pin(content_json={"check_type": "regex", "config_json": {}, "pass_threshold": "0.5"}))


def test_check_name_carries_the_full_installed_id_and_truncates_the_title() -> None:
    check_id = uuid.uuid4()
    name = check_pin_name("x" * 400, check_id)
    assert len(name) <= 255
    assert name.endswith(f" [{check_id}]")
    # Two pins with the same display name still get unique names.
    other = check_pin_name("x" * 400, uuid.uuid4())
    assert name != other


def test_create_check_from_pin_binds_the_installed_pipeline() -> None:
    session = MagicMock()
    added: list[Any] = []
    session.add.side_effect = added.append
    pipeline_id = uuid.uuid4()
    pin = _pin()

    row = create_check_from_pin(session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, pipeline_id=pipeline_id, pin=pin)

    assert row in added
    assert row.pipeline_id == pipeline_id
    assert row.organisation_id == _ORG_ID
    assert row.account_id == _ACCOUNT_ID
    assert row.check_type == "model_judge"
    assert str(row.id) in (row.name or "")
    assert row.node_id is None


# ---------------------------------------------------------------------------
# Bundle acceptance: an check contributes no bundle entity, but is accepted
# ---------------------------------------------------------------------------


def test_build_bundle_from_pins_accepts_an_check_without_emitting_one() -> None:
    bundle = _build_bundle_from_pins([_pin()])
    assert not bundle["agents"]
    assert not bundle["schemas"]
    assert not (bundle.get("pipeline") or {}).get("graph_nodes_json")


def test_build_bundle_from_pins_still_refuses_an_unknown_type() -> None:
    with pytest.raises(CollectionInstallError, match="unsupported primitive type"):
        _build_bundle_from_pins([_pin(primitive_type="telepathy")])


# ---------------------------------------------------------------------------
# Install: materialise the check and record it on the pin→entity map
# ---------------------------------------------------------------------------


def _fake_session() -> tuple[MagicMock, list[Any]]:
    session = MagicMock()
    added: list[Any] = []
    session.add.side_effect = added.append
    session.flush = AsyncMock()
    return session, added


async def test_materialise_install_creates_a_pipeline_scoped_check() -> None:
    session, added = _fake_session()
    pipeline_id = uuid.uuid4()
    check_pin = _pin()
    collection = _collection([{"slug": check_pin.slug, "version": check_pin.version}])

    with (
        patch.object(install_mod, "materialize_import", new=AsyncMock(return_value={"schemas": {}, "agents": {}, "pipeline_id": str(pipeline_id)})),
        patch.object(install_mod, "_stamp_install_id", new=AsyncMock(return_value=[])),
        patch.object(install_mod, "snapshot_entity_fingerprints", new=AsyncMock(return_value={})),
        patch.object(install_mod, "_record_entities", new=MagicMock()),
    ):
        install = await _materialise_install(
            session,
            org_id=_ORG_ID,
            created_by=_ACCOUNT_ID,
            primitive=collection,
            collection_row_id=collection.id,
            resolved_pins=[check_pin],
            bundle={"triggers": []},
            pipeline_name_override="Check Entry",
        )

    checks = [obj for obj in added if isinstance(obj, Check)]
    assert len(checks) == 1
    row = checks[0]
    assert row.pipeline_id == pipeline_id
    manifest = install.resolved_manifest
    assert manifest is not None
    assert manifest["pins"] == [{"slug": check_pin.slug, "version": check_pin.version, "primitive_type": "check"}]
    assert manifest["pin_entity_ids"][check_pin.slug]["check"] == [str(row.id)]
    assert manifest["checks"][check_pin.slug] == str(row.id)


def test_materialise_check_pins_refuses_a_bundle_with_no_pipeline() -> None:
    session = MagicMock()
    with pytest.raises(CollectionInstallError, match="no pipeline"):
        _materialise_check_pins(session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, pipeline_id=None, resolved_pins=[_pin()])


async def test_materialise_install_without_check_pins_is_unchanged() -> None:
    """An existing non-check bundle materialises exactly as before."""
    session, added = _fake_session()
    pipeline_id = uuid.uuid4()
    collection = _collection([{"slug": "my-schema", "version": "1.0"}])
    schema_pin = _pin(primitive_type="schema", slug="my-schema", name="My Schema", content_json={"fields": []})

    with (
        patch.object(install_mod, "materialize_import", new=AsyncMock(return_value={"schemas": {}, "agents": {}, "pipeline_id": str(pipeline_id)})),
        patch.object(install_mod, "_stamp_install_id", new=AsyncMock(return_value=[])),
        patch.object(install_mod, "snapshot_entity_fingerprints", new=AsyncMock(return_value={})),
        patch.object(install_mod, "_record_entities", new=MagicMock()),
    ):
        install = await _materialise_install(
            session,
            org_id=_ORG_ID,
            created_by=_ACCOUNT_ID,
            primitive=collection,
            collection_row_id=collection.id,
            resolved_pins=[schema_pin],
            bundle={"triggers": []},
            pipeline_name_override="Schema Entry",
        )

    assert not [obj for obj in added if isinstance(obj, Check)]
    manifest = install.resolved_manifest
    assert manifest is not None
    assert not manifest["checks"]


# ---------------------------------------------------------------------------
# Upgrade: apply an check pin, update it in place, preserve an edited one
# ---------------------------------------------------------------------------


def _reconciler(session: MagicMock, pin_entity_ids: dict[str, dict[str, list[str]]], new_prim: LibraryPrimitive | None) -> Any:
    prims = {new_prim.slug: new_prim} if new_prim is not None else {}
    return upgrade_mod._CollectionReconciler(
        session,
        _ORG_ID,
        pin_entity_ids,
        prims,
        {},
        {},
        created_by=_ACCOUNT_ID,
        pipeline_id=str(uuid.uuid4()),
    )


async def test_upgrade_applies_an_added_check_pin() -> None:
    session, added = _fake_session()
    pin = _pin()
    reconciler = _reconciler(session, {}, pin)
    delta = {
        "checks": [
            {
                "slug": pin.slug,
                "entity_type": "check",
                "change": "added",
                "entities": [],
                "from_version": None,
                "to_version": "1.0",
                "action": "report",
            }
        ]
    }

    await reconciler.reconcile_delta(delta)

    checks = [obj for obj in added if isinstance(obj, Check)]
    assert len(checks) == 1
    assert reconciler.reconciled == [{"slug": pin.slug, "entity_type": "check", "entity_id": str(checks[0].id)}]
    assert reconciler._pin_entity_ids[pin.slug]["check"] == [str(checks[0].id)]


async def test_upgrade_rewrites_an_unmodified_check_in_place() -> None:
    session, _ = _fake_session()
    check_id = uuid.uuid4()
    existing = Check(
        id=check_id,
        organisation_id=_ORG_ID,
        pipeline_id=uuid.uuid4(),
        name="Old name",
        account_id=_ACCOUNT_ID,
        check_type="regex",
        config_json={"pattern": "old"},
    )
    session.get = AsyncMock(return_value=existing)
    pin = _pin(content_json={"check_type": "json_schema", "config_json": {"schema": {}}, "pass_threshold": 0.5})
    reconciler = _reconciler(session, {pin.slug: {"check": [str(check_id)]}}, pin)
    delta = {
        "checks": [
            {
                "slug": pin.slug,
                "entity_type": "check",
                "change": "changed",
                "entities": [{"entity_type": "check", "entity_id": str(check_id), "modified": False}],
                "from_version": "1.0",
                "to_version": "1.1",
                "action": "report",
            }
        ]
    }

    await reconciler.reconcile_delta(delta)

    assert existing.check_type == "json_schema"
    assert existing.config_json == {"schema": {}}
    assert existing.pass_threshold == pytest.approx(0.5)
    assert str(check_id) in (existing.name or "")
    # FAR-2971 finding 3: the shared update path stamps the definition version
    # and records the pre-edit content, so check_results.check_definition_version
    # still identifies what scored a historical result.
    assert existing.version == 2
    assert existing.pre_version_raw == {"config_json": {"pattern": "old"}}
    assert reconciler.reconciled == [{"slug": pin.slug, "entity_type": "check", "entity_id": str(check_id)}]


async def test_upgrade_preserves_an_operator_modified_check() -> None:
    session, _ = _fake_session()
    check_id = uuid.uuid4()
    pin = _pin()
    reconciler = _reconciler(session, {pin.slug: {"check": [str(check_id)]}}, pin)
    delta = {
        "checks": [
            {
                "slug": pin.slug,
                "entity_type": "check",
                "change": "changed",
                "entities": [{"entity_type": "check", "entity_id": str(check_id), "modified": True}],
                "from_version": "1.0",
                "to_version": "1.1",
                "action": "report",
            }
        ]
    }

    await reconciler.reconcile_delta(delta)

    assert reconciler.preserved == [{"slug": pin.slug, "entity_type": "check", "entity_id": str(check_id)}]
    assert not reconciler.reconciled


# ---------------------------------------------------------------------------
# Drift refusal: loud, never a silent no-op
# ---------------------------------------------------------------------------


def test_drift_refuses_when_no_installed_check_is_recorded() -> None:
    with pytest.raises(CheckPinDriftError, match="no installed check recorded"):
        _assert_check_pins_healthy(
            [{"slug": "q", "version": "1.0", "primitive_type": "check"}],
            [{"slug": "q", "version": "1.0", "primitive_type": "check"}],
            {},
            {},
            {"q": _pin()},
        )


def test_drift_refuses_when_the_installed_check_is_missing() -> None:
    eid = str(uuid.uuid4())
    with pytest.raises(CheckPinDriftError, match="no longer exists"):
        _assert_check_pins_healthy(
            [{"slug": "q", "version": "1.0", "primitive_type": "check"}],
            [{"slug": "q", "version": "1.0", "primitive_type": "check"}],
            {"q": {"check": [eid]}},
            {eid: "missing"},
            {"q": _pin()},
        )


def test_drift_refuses_when_a_changed_pin_no_longer_resolves() -> None:
    eid = str(uuid.uuid4())
    with pytest.raises(CheckPinDriftError, match="no longer resolves"):
        _assert_check_pins_healthy(
            [{"slug": "q", "version": "1.0", "primitive_type": "check"}],
            [{"slug": "q", "version": "2.0", "primitive_type": "check"}],
            {"q": {"check": [eid]}},
            {eid: "unmodified"},
            {},
        )


def test_drift_refuses_when_a_pin_changes_type() -> None:
    eid = str(uuid.uuid4())
    with pytest.raises(CheckPinDriftError, match="not an check primitive"):
        _assert_check_pins_healthy(
            [{"slug": "q", "version": "1.0", "primitive_type": "check"}],
            [{"slug": "q", "version": "2.0", "primitive_type": "schema"}],
            {"q": {"check": [eid]}},
            {eid: "unmodified"},
            {"q": _pin(primitive_type="schema")},
        )


def test_healthy_pin_set_is_accepted() -> None:
    eid = str(uuid.uuid4())
    _assert_check_pins_healthy(
        [{"slug": "q", "version": "1.0", "primitive_type": "check"}],
        [{"slug": "q", "version": "1.0", "primitive_type": "check"}],
        {"q": {"check": [eid]}},
        {eid: "unmodified"},
        {"q": _pin()},
    )


async def test_upgrade_collection_refuses_a_drifted_check_pin_before_any_write() -> None:
    """The update entry point raises the typed refusal, it does not no-op."""
    session = MagicMock()
    session.flush = AsyncMock()
    collection = _collection([{"slug": "q", "version": "1.0"}])
    install = SimpleNamespace(
        install_id=uuid.uuid4(),
        collection_id=collection.id,
        organisation_id=_ORG_ID,
        collection_version="1.0",
        resolved_manifest={"pins": [], "pin_entity_ids": {}, "pipeline_id": str(uuid.uuid4())},
        deleted_at=None,
    )
    session.get = AsyncMock(return_value=collection)
    eid = str(uuid.uuid4())
    old_pin = {"slug": "q", "version": "1.0", "primitive_type": "check"}

    with (
        patch.object(upgrade_mod, "_load_install", new=AsyncMock(return_value=install)),
        patch.object(upgrade_mod, "find_newer_version", new=AsyncMock(return_value=collection)),
        patch.object(upgrade_mod, "_load_old_pins", new=AsyncMock(return_value=[old_pin])),
        patch.object(upgrade_mod, "_load_new_pins", new=AsyncMock(return_value=([old_pin], {"q": _pin()}))),
        patch.object(upgrade_mod, "_load_pin_entity_ids", new=AsyncMock(return_value={"q": {"check": [eid]}})),
        patch.object(upgrade_mod, "_classify_entities", new=AsyncMock(return_value={eid: "missing"})),
        patch.object(upgrade_mod, "_pipeline_state", new=AsyncMock(return_value=(str(uuid.uuid4()), False))),
        pytest.raises(CheckPinDriftError, match="no longer exists"),
    ):
        await upgrade_mod.upgrade_collection(session, _ORG_ID, _ACCOUNT_ID, install.install_id, collection.id)

    session.flush.assert_not_awaited()


# ---------------------------------------------------------------------------
# Coverage of the classification / reconciler branches the gate measures
# ---------------------------------------------------------------------------


async def test_entity_exists_reads_an_check_row() -> None:
    session = MagicMock()
    session.get = AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))
    assert await _entity_exists(session, "check", uuid.uuid4()) is not None


async def test_classify_check_is_unmodified_when_bound_to_the_install_pipeline() -> None:
    pipeline_id = uuid.uuid4()
    install = SimpleNamespace(install_id=uuid.uuid4(), resolved_manifest={"pipeline_id": str(pipeline_id)})
    session = MagicMock()
    session.get = AsyncMock(return_value=SimpleNamespace(pipeline_id=pipeline_id))
    states: dict[str, str] = {}

    await _classify_entity(session, _ORG_ID, install, {}, "check", str(uuid.uuid4()), states)

    assert list(states.values()) == ["unmodified"]


async def test_classify_check_is_modified_when_bound_to_another_pipeline() -> None:
    install = SimpleNamespace(install_id=uuid.uuid4(), resolved_manifest={"pipeline_id": str(uuid.uuid4())})
    session = MagicMock()
    session.get = AsyncMock(return_value=SimpleNamespace(pipeline_id=uuid.uuid4()))
    states: dict[str, str] = {}

    await _classify_entity(session, _ORG_ID, install, {}, "check", str(uuid.uuid4()), states)

    assert list(states.values()) == ["modified"]


def test_drift_accepts_a_removed_check_pin() -> None:
    eid = str(uuid.uuid4())
    _assert_check_pins_healthy(
        [{"slug": "q", "version": "1.0", "primitive_type": "check"}],
        [],
        {"q": {"check": [eid]}},
        {eid: "unmodified"},
        {},
    )


def test_drift_refuses_an_unresolvable_added_check_pin() -> None:
    with pytest.raises(CheckPinDriftError, match="does not resolve"):
        _assert_check_pins_healthy(
            [],
            [{"slug": "new-q", "version": "1.0", "primitive_type": "check"}],
            {},
            {},
            {},
        )


async def test_reconciler_reports_a_removed_check_pin() -> None:
    session, _ = _fake_session()
    pin = _pin()
    reconciler = _reconciler(session, {pin.slug: {"check": [str(uuid.uuid4())]}}, pin)
    delta = {"checks": [{"slug": pin.slug, "entity_type": "check", "change": "removed", "entities": []}]}

    await reconciler.reconcile_delta(delta)

    assert reconciler.reported == [{"slug": pin.slug, "change": "removed", "entity_type": "check"}]


async def test_reconciler_skips_an_unchanged_check_pin() -> None:
    session, _ = _fake_session()
    pin = _pin()
    reconciler = _reconciler(session, {pin.slug: {"check": [str(uuid.uuid4())]}}, pin)
    delta = {"checks": [{"slug": pin.slug, "entity_type": "check", "change": "unchanged", "entities": []}]}

    await reconciler.reconcile_delta(delta)

    assert not reconciler.reconciled


async def test_reconciler_refuses_a_changed_check_pin_that_did_not_resolve() -> None:
    session, _ = _fake_session()
    reconciler = _reconciler(session, {}, None)
    delta = {"checks": [{"slug": "q", "entity_type": "check", "change": "changed", "entities": [], "to_version": "2.0"}]}

    with pytest.raises(CheckPinDriftError, match="could not be resolved"):
        await reconciler.reconcile_delta(delta)


async def test_reconciler_refuses_an_check_pin_with_no_install_pipeline() -> None:
    session, _ = _fake_session()
    pin = _pin()
    reconciler = upgrade_mod._CollectionReconciler(
        session,
        _ORG_ID,
        {},
        {pin.slug: pin},
        {},
        {},
        created_by=_ACCOUNT_ID,
        pipeline_id=None,
    )
    delta = {"checks": [{"slug": pin.slug, "entity_type": "check", "change": "added", "entities": []}]}

    with pytest.raises(CheckPinDriftError, match="records no pipeline"):
        await reconciler.reconcile_delta(delta)


async def test_reconciler_skips_non_check_entity_entries() -> None:
    """A defensive mixed-entity entry does not crash or update the wrong row."""
    session, _ = _fake_session()
    pin = _pin()
    eid = uuid.uuid4()
    existing = Check(
        id=eid,
        organisation_id=_ORG_ID,
        pipeline_id=uuid.uuid4(),
        name="Gate",
        account_id=_ACCOUNT_ID,
        check_type="regex",
        config_json={"pattern": "old"},
    )
    session.get = AsyncMock(return_value=existing)
    reconciler = _reconciler(session, {pin.slug: {"check": [str(eid)]}}, pin)
    delta = {
        "checks": [
            {
                "slug": pin.slug,
                "entity_type": "check",
                "change": "changed",
                "entities": [
                    {"entity_type": "schema", "entity_id": str(uuid.uuid4()), "modified": False},
                    {"entity_type": "check", "entity_id": str(eid), "modified": False},
                ],
                "from_version": "1.0",
                "to_version": "1.1",
            }
        ]
    }

    await reconciler.reconcile_delta(delta)

    assert reconciler.reconciled == [{"slug": pin.slug, "entity_type": "check", "entity_id": str(eid)}]


async def test_reconciler_refuses_a_vanished_check_row() -> None:
    session, _ = _fake_session()
    pin = _pin()
    eid = uuid.uuid4()
    session.get = AsyncMock(return_value=None)
    reconciler = _reconciler(session, {pin.slug: {"check": [str(eid)]}}, pin)
    delta = {
        "checks": [
            {
                "slug": pin.slug,
                "entity_type": "check",
                "change": "changed",
                "entities": [{"entity_type": "check", "entity_id": str(eid), "modified": False}],
                "from_version": "1.0",
                "to_version": "1.1",
            }
        ]
    }

    with pytest.raises(CheckPinDriftError, match="no longer exists"):
        await reconciler.reconcile_delta(delta)


# ---------------------------------------------------------------------------
# Uninstall symmetry: a pinned check is retired with its entry (FAR-2971)
# ---------------------------------------------------------------------------


class _FakeSavepoint:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc_info: object) -> bool:
        return False


class _FakeScalarRows:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def __iter__(self):
        return iter(self._rows)


async def test_check_unmodified_check_tracks_the_installed_pipeline() -> None:
    pipeline_id = uuid.uuid4()
    session = MagicMock()
    session.scalar = AsyncMock(return_value=SimpleNamespace(pipeline_id=pipeline_id))

    assert await _check_unmodified(session, "check", uuid.uuid4(), uuid.uuid4(), pipeline_id=str(pipeline_id)) is True
    assert await _check_unmodified(session, "check", uuid.uuid4(), uuid.uuid4(), pipeline_id=str(uuid.uuid4())) is False
    assert await _check_unmodified(session, "check", uuid.uuid4(), uuid.uuid4()) is False
    session.scalar = AsyncMock(return_value=None)
    assert await _check_unmodified(session, "check", uuid.uuid4(), uuid.uuid4(), pipeline_id=str(pipeline_id)) is False


async def test_uninstall_retires_the_pinned_check_and_leaves_other_entities_unchanged() -> None:
    """A pinned check is soft-deleted; a schema on the same install is still hard-deleted."""
    pipeline_id = uuid.uuid4()
    check_id = uuid.uuid4()
    schema_id = uuid.uuid4()
    install = SimpleNamespace(
        install_id=uuid.uuid4(),
        organisation_id=_ORG_ID,
        collection_id=uuid.uuid4(),
        deleted_at=None,
        resolved_manifest={"pipeline_id": str(pipeline_id)},
    )
    check_obj = Check(
        id=check_id,
        organisation_id=_ORG_ID,
        pipeline_id=pipeline_id,
        name="Quality Gate",
        account_id=_ACCOUNT_ID,
        check_type="model_judge",
        config_json={},
    )
    assert check_obj.deleted_at is None
    schema_obj = SimpleNamespace(id=schema_id, collection_install_id=install.install_id)

    session = MagicMock()
    session.get = AsyncMock(return_value=install)
    session.execute = AsyncMock(
        return_value=SimpleNamespace(
            scalars=MagicMock(
                return_value=_FakeScalarRows(
                    [
                        SimpleNamespace(entity_type="check", entity_id=check_id),
                        SimpleNamespace(entity_type="schema", entity_id=schema_id),
                    ]
                )
            )
        )
    )
    # Deletion order (check before schema): one lookup per entity in _delete_entity.
    session.scalar = AsyncMock(side_effect=[check_obj, schema_obj])
    session.delete = AsyncMock()
    session.flush = AsyncMock()
    session.begin_nested = MagicMock(return_value=_FakeSavepoint())

    with (
        patch.object(uninstall_mod, "_entity_exists", new=AsyncMock(return_value=True)),
        patch.object(uninstall_mod, "_check_unmodified", new=AsyncMock(return_value=True)),
    ):
        report = await uninstall_collection(session, _ORG_ID, install.install_id)

    # The check row is gone per the model's delete semantics (soft-deleted, not skipped).
    assert check_obj.deleted_at is not None
    session.delete.assert_awaited_once_with(schema_obj)
    assert report["deleted"] == [
        {"entity_type": "check", "entity_id": str(check_id)},
        {"entity_type": "schema", "entity_id": str(schema_id)},
    ]
    # The rest of the uninstall is unchanged: the install provenance row is retired.
    assert install.deleted_at is not None
    session.flush.assert_awaited()


async def test_uninstall_entity_exists_reads_a_live_check() -> None:
    session = MagicMock()
    session.scalar = AsyncMock(return_value=SimpleNamespace(id=uuid.uuid4()))
    assert await uninstall_mod._entity_exists(session, "check", uuid.uuid4()) is True
    session.scalar = AsyncMock(return_value=None)
    assert await uninstall_mod._entity_exists(session, "check", uuid.uuid4()) is False


async def test_uninstall_preserves_an_check_bound_to_another_pipeline() -> None:
    """A re-bound check belongs to other work: preserve it and report detachment."""
    check_id = uuid.uuid4()
    install = SimpleNamespace(
        install_id=uuid.uuid4(),
        organisation_id=_ORG_ID,
        collection_id=uuid.uuid4(),
        deleted_at=None,
        resolved_manifest={"pipeline_id": str(uuid.uuid4())},
    )
    check_obj = Check(
        id=check_id,
        organisation_id=_ORG_ID,
        pipeline_id=uuid.uuid4(),
        name="Other Pipeline Gate",
        account_id=_ACCOUNT_ID,
        check_type="regex",
        config_json={},
    )

    session = MagicMock()
    session.get = AsyncMock(return_value=install)
    session.execute = AsyncMock(return_value=SimpleNamespace(scalars=MagicMock(return_value=_FakeScalarRows([SimpleNamespace(entity_type="check", entity_id=check_id)]))))
    session.flush = AsyncMock()

    with (
        patch.object(uninstall_mod, "_entity_exists", new=AsyncMock(return_value=True)),
        patch.object(uninstall_mod, "_check_unmodified", new=AsyncMock(return_value=False)),
    ):
        report = await uninstall_collection(session, _ORG_ID, install.install_id)

    assert check_obj.deleted_at is None
    assert report["detached"] == [{"entity_type": "check", "entity_id": str(check_id)}]
    assert not report["deleted"]


# ---------------------------------------------------------------------------
# Finding 2: check content fingerprints detect operator edits
# ---------------------------------------------------------------------------


def _check_row(**overrides: Any) -> Check:
    fields: dict[str, Any] = {
        "id": uuid.uuid4(),
        "organisation_id": _ORG_ID,
        "pipeline_id": uuid.uuid4(),
        "name": "Quality Gate",
        "account_id": _ACCOUNT_ID,
        "check_type": "regex",
        "config_json": {"pattern": "ok"},
        "pass_threshold": 0.5,
        "version": 1,
    }
    fields.update(overrides)
    return Check(**fields)


def test_check_fingerprint_changes_for_every_operator_editable_field() -> None:
    baseline = check_entity_fingerprint(_check_row())
    mutations = [
        {"name": "Operator Renamed"},
        {"check_type": "json_schema"},
        {"config_json": {"pattern": "different"}},
        {"pass_threshold": 0.9},
        {"node_id": uuid.uuid4()},
    ]
    for mutation in mutations:
        assert check_entity_fingerprint(_check_row(**mutation)) != baseline, mutation


async def test_snapshot_entity_fingerprints_includes_an_check() -> None:
    row = _check_row()
    session = MagicMock()
    session.get = AsyncMock(return_value=row)

    fingerprints = await snapshot_entity_fingerprints(
        session,
        _ORG_ID,
        [{"entity_type": "check", "entity_id": str(row.id)}],
    )

    assert fingerprints == {str(row.id): check_entity_fingerprint(row)}


async def test_upgrade_classifies_an_operator_edited_check_as_modified() -> None:
    row = _check_row()
    stored = check_entity_fingerprint(row)
    row.config_json = {"pattern": "operator edited"}
    install = SimpleNamespace(install_id=uuid.uuid4(), resolved_manifest={"pipeline_id": str(row.pipeline_id)})
    session = MagicMock()
    session.get = AsyncMock(return_value=row)
    states: dict[str, str] = {}

    await _classify_entity(session, _ORG_ID, install, {str(row.id): stored}, "check", str(row.id), states)

    assert states[str(row.id)] == "modified"


async def test_upgrade_classifies_an_unedited_check_as_unmodified() -> None:
    row = _check_row()
    stored = check_entity_fingerprint(row)
    install = SimpleNamespace(install_id=uuid.uuid4(), resolved_manifest={"pipeline_id": str(row.pipeline_id)})
    session = MagicMock()
    session.get = AsyncMock(return_value=row)
    states: dict[str, str] = {}

    await _classify_entity(session, _ORG_ID, install, {str(row.id): stored}, "check", str(row.id), states)

    assert states[str(row.id)] == "unmodified"


async def test_uninstall_check_unmodified_preserves_an_operator_edited_check() -> None:
    row = _check_row()
    stored = check_entity_fingerprint(row)
    row.config_json = {"pattern": "operator edited"}
    session = MagicMock()
    session.scalar = AsyncMock(return_value=row)
    session.get = AsyncMock(return_value=row)

    assert (
        await _check_unmodified(
            session,
            "check",
            row.id,
            uuid.uuid4(),
            pipeline_id=str(row.pipeline_id),
            org_id=_ORG_ID,
            fingerprints={str(row.id): stored},
        )
        is False
    )


# ---------------------------------------------------------------------------
# Finding 1 (unit half): an check-bearing uninstall retires the pipeline
# ---------------------------------------------------------------------------


async def test_delete_entity_retires_an_check_bearing_pipeline() -> None:
    session = MagicMock()
    session.delete = AsyncMock()
    pipeline = SimpleNamespace(id=uuid.uuid4(), deleted_at=None)
    session.scalar = AsyncMock(return_value=pipeline)

    await _delete_entity(session, "pipeline", pipeline.id, retire_pipeline=True)

    assert pipeline.deleted_at is not None
    session.delete.assert_not_awaited()


async def test_delete_entity_still_hard_deletes_a_non_check_pipeline() -> None:
    session = MagicMock()
    session.delete = AsyncMock()
    pipeline = SimpleNamespace(id=uuid.uuid4(), deleted_at=None)
    session.scalar = AsyncMock(return_value=pipeline)

    await _delete_entity(session, "pipeline", pipeline.id, retire_pipeline=False)

    session.delete.assert_awaited_once_with(pipeline)
    assert pipeline.deleted_at is None


# ---------------------------------------------------------------------------
# Finding 4: the update-preview dto must carry the checks bucket
# ---------------------------------------------------------------------------


def test_update_preview_delta_keeps_the_checks_bucket() -> None:
    from farna.api.routes.library import CollectionUpdateDelta

    entry = {
        "entity_type": "check",
        "slug": "quality-gate",
        "from_version": "1.0",
        "to_version": "1.1",
        "change": "changed",
        "action": "upgrade",
        "entities": [{"entity_type": "check", "entity_id": str(uuid.uuid4()), "modified": False}],
    }
    delta = CollectionUpdateDelta(schemas=[], agents=[], checks=[entry], pipelines=[])

    assert len(delta.checks) == 1
    assert delta.checks[0].action == "upgrade"


def test_changed_unmodified_check_action_is_applied_not_reported() -> None:
    assert _action_for_change("changed", [{"entity_type": "check", "modified": False}]) == "upgrade"
    assert _action_for_change("changed", [{"entity_type": "check", "modified": True}]) == "report"


# ---------------------------------------------------------------------------
# Branch-complete coverage of the fingerprint / delete edges
# ---------------------------------------------------------------------------


async def test_uninstall_check_unmodified_accepts_a_matching_check_fingerprint() -> None:
    row = _check_row()
    session = MagicMock()
    session.scalar = AsyncMock(return_value=row)
    session.get = AsyncMock(return_value=row)

    assert (
        await _check_unmodified(
            session,
            "check",
            row.id,
            uuid.uuid4(),
            pipeline_id=str(row.pipeline_id),
            org_id=_ORG_ID,
            fingerprints={str(row.id): check_entity_fingerprint(row)},
        )
        is True
    )


async def test_uninstall_check_unmodified_accepts_when_the_entity_vanished_mid_check() -> None:
    row = _check_row()
    session = MagicMock()
    session.scalar = AsyncMock(return_value=row)
    session.get = AsyncMock(return_value=None)

    assert (
        await _check_unmodified(
            session,
            "check",
            row.id,
            uuid.uuid4(),
            pipeline_id=str(row.pipeline_id),
            org_id=_ORG_ID,
            fingerprints={str(row.id): "stale"},
        )
        is True
    )


async def test_delete_entity_check_missing_is_a_noop() -> None:
    session = MagicMock()
    session.delete = AsyncMock()
    session.scalar = AsyncMock(return_value=None)

    await _delete_entity(session, "check", uuid.uuid4())

    session.delete.assert_not_awaited()


async def test_compute_entity_fingerprint_check_missing_or_wrong_org() -> None:
    session = MagicMock()
    session.get = AsyncMock(return_value=None)
    assert await compute_entity_fingerprint(session, _ORG_ID, "check", uuid.uuid4()) is None

    session.get = AsyncMock(return_value=_check_row(organisation_id=uuid.uuid4()))
    assert await compute_entity_fingerprint(session, _ORG_ID, "check", uuid.uuid4()) is None


def test_map_pin_entity_ids_records_check_only_when_the_pin_was_materialised() -> None:
    pin = _pin()
    assert not _map_pin_entity_ids([pin], {"checks": {}})
    assert _map_pin_entity_ids([pin], {"checks": {pin.slug: "check-id"}}) == {pin.slug: {"check": ["check-id"]}}
