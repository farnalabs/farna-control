"""FAR-2971 — an entry can pin an eval, and install/update apply it.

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
from farna.core.library_service import upgrade as upgrade_mod
from farna.core.library_service.install import (
    CollectionInstallError,
    _build_bundle_from_pins,
    _materialise_install,
    _resolve_pin,
    create_eval_from_pin,
    eval_pin_definition,
    eval_pin_name,
)
from farna.core.library_service.primitive_types import COLLECTION_PIN_TYPES, NON_ENTRY_PRIMITIVE_TYPES, PRIMITIVE_TYPES
from farna.core.library_service.upgrade import EvalPinDriftError, _assert_eval_pins_healthy
from farna.db.models.eval import Eval
from farna.db.models.library_primitive import LibraryPrimitive

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c1")
_ACCOUNT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c2")


def _pin(
    *,
    primitive_type: str = "eval",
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
        content_json=content_json if content_json is not None else {"eval_type": "model_judge", "config_json": {"rubric": "quality"}, "pass_threshold": 0.7},
        deleted_at=deleted_at,
    )


def _collection(manifest_pins: list[dict[str, str]]) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name="Eval Entry",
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


def test_eval_is_a_primitive_type_and_a_pinnable_non_entry() -> None:
    assert "eval" in PRIMITIVE_TYPES
    assert "eval" in COLLECTION_PIN_TYPES
    assert "eval" in NON_ENTRY_PRIMITIVE_TYPES


def test_non_eval_pin_types_are_unchanged() -> None:
    assert frozenset({"schema", "agent", "workflow", "pipeline_template", "eval"}) == COLLECTION_PIN_TYPES


# ---------------------------------------------------------------------------
# Pin resolution / definition / naming
# ---------------------------------------------------------------------------


async def test_resolve_pin_finds_an_eval_primitive() -> None:
    pin = _pin()
    session = MagicMock()
    with patch.object(install_mod, "get_primitive_by_slug", new=AsyncMock(side_effect=[None, None, None, None, pin])):
        resolved = await _resolve_pin(session, _ORG_ID, pin.slug, pin.version)
    assert resolved is pin


def test_eval_pin_definition_normalises_and_rejects_bad_input() -> None:
    definition = eval_pin_definition(_pin())
    assert definition["eval_type"] == "model_judge"
    assert definition["config_json"] == {"rubric": "quality"}
    assert definition["pass_threshold"] == pytest.approx(0.7)

    with pytest.raises(CollectionInstallError, match="unsupported eval_type"):
        eval_pin_definition(_pin(content_json={"eval_type": "telepathy", "config_json": {}}))
    with pytest.raises(CollectionInstallError, match="non-object config_json"):
        eval_pin_definition(_pin(content_json={"eval_type": "regex", "config_json": "nope"}))
    with pytest.raises(CollectionInstallError, match="pass_threshold"):
        eval_pin_definition(_pin(content_json={"eval_type": "regex", "config_json": {}, "pass_threshold": 1.5}))


def test_eval_name_carries_the_full_installed_id_and_truncates_the_title() -> None:
    eval_id = uuid.uuid4()
    name = eval_pin_name("x" * 400, eval_id)
    assert len(name) <= 255
    assert name.endswith(f" [{eval_id}]")
    # Two pins with the same display name still get unique names.
    other = eval_pin_name("x" * 400, uuid.uuid4())
    assert name != other


def test_create_eval_from_pin_binds_the_installed_pipeline() -> None:
    session = MagicMock()
    added: list[Any] = []
    session.add.side_effect = added.append
    pipeline_id = uuid.uuid4()
    pin = _pin()

    row = create_eval_from_pin(session, org_id=_ORG_ID, account_id=_ACCOUNT_ID, pipeline_id=pipeline_id, pin=pin)

    assert row in added
    assert row.pipeline_id == pipeline_id
    assert row.organisation_id == _ORG_ID
    assert row.account_id == _ACCOUNT_ID
    assert row.eval_type == "model_judge"
    assert str(row.id) in (row.name or "")
    assert row.node_id is None


# ---------------------------------------------------------------------------
# Bundle acceptance: an eval contributes no bundle entity, but is accepted
# ---------------------------------------------------------------------------


def test_build_bundle_from_pins_accepts_an_eval_without_emitting_one() -> None:
    bundle = _build_bundle_from_pins([_pin()])
    assert not bundle["agents"]
    assert not bundle["schemas"]
    assert not (bundle.get("pipeline") or {}).get("graph_nodes_json")


def test_build_bundle_from_pins_still_refuses_an_unknown_type() -> None:
    with pytest.raises(CollectionInstallError, match="unsupported primitive type"):
        _build_bundle_from_pins([_pin(primitive_type="telepathy")])


# ---------------------------------------------------------------------------
# Install: materialise the eval and record it on the pin→entity map
# ---------------------------------------------------------------------------


def _fake_session() -> tuple[MagicMock, list[Any]]:
    session = MagicMock()
    added: list[Any] = []
    session.add.side_effect = added.append
    session.flush = AsyncMock()
    return session, added


async def test_materialise_install_creates_a_pipeline_scoped_eval() -> None:
    session, added = _fake_session()
    pipeline_id = uuid.uuid4()
    eval_pin = _pin()
    collection = _collection([{"slug": eval_pin.slug, "version": eval_pin.version}])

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
            resolved_pins=[eval_pin],
            bundle={"triggers": []},
            pipeline_name_override="Eval Entry",
        )

    evals = [obj for obj in added if isinstance(obj, Eval)]
    assert len(evals) == 1
    row = evals[0]
    assert row.pipeline_id == pipeline_id
    manifest = install.resolved_manifest
    assert manifest is not None
    assert manifest["pins"] == [{"slug": eval_pin.slug, "version": eval_pin.version, "primitive_type": "eval"}]
    assert manifest["pin_entity_ids"][eval_pin.slug]["eval"] == [str(row.id)]
    assert manifest["evals"][eval_pin.slug] == str(row.id)


async def test_materialise_install_without_eval_pins_is_unchanged() -> None:
    """An existing non-eval bundle materialises exactly as before."""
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

    assert not [obj for obj in added if isinstance(obj, Eval)]
    manifest = install.resolved_manifest
    assert manifest is not None
    assert not manifest["evals"]


# ---------------------------------------------------------------------------
# Upgrade: apply an eval pin, update it in place, preserve an edited one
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


async def test_upgrade_applies_an_added_eval_pin() -> None:
    session, added = _fake_session()
    pin = _pin()
    reconciler = _reconciler(session, {}, pin)
    delta = {
        "evals": [
            {
                "slug": pin.slug,
                "entity_type": "eval",
                "change": "added",
                "entities": [],
                "from_version": None,
                "to_version": "1.0",
                "action": "report",
            }
        ]
    }

    await reconciler.reconcile_delta(delta)

    evals = [obj for obj in added if isinstance(obj, Eval)]
    assert len(evals) == 1
    assert reconciler.reconciled == [{"slug": pin.slug, "entity_type": "eval", "entity_id": str(evals[0].id)}]
    assert reconciler._pin_entity_ids[pin.slug]["eval"] == [str(evals[0].id)]


async def test_upgrade_rewrites_an_unmodified_eval_in_place() -> None:
    session, _ = _fake_session()
    eval_id = uuid.uuid4()
    existing = Eval(
        id=eval_id,
        organisation_id=_ORG_ID,
        pipeline_id=uuid.uuid4(),
        name="Old name",
        account_id=_ACCOUNT_ID,
        eval_type="regex",
        config_json={"pattern": "old"},
    )
    session.get = AsyncMock(return_value=existing)
    pin = _pin(content_json={"eval_type": "json_schema", "config_json": {"schema": {}}, "pass_threshold": 0.5})
    reconciler = _reconciler(session, {pin.slug: {"eval": [str(eval_id)]}}, pin)
    delta = {
        "evals": [
            {
                "slug": pin.slug,
                "entity_type": "eval",
                "change": "changed",
                "entities": [{"entity_type": "eval", "entity_id": str(eval_id), "modified": False}],
                "from_version": "1.0",
                "to_version": "1.1",
                "action": "report",
            }
        ]
    }

    await reconciler.reconcile_delta(delta)

    assert existing.eval_type == "json_schema"
    assert existing.config_json == {"schema": {}}
    assert existing.pass_threshold == pytest.approx(0.5)
    assert str(eval_id) in (existing.name or "")
    assert reconciler.reconciled == [{"slug": pin.slug, "entity_type": "eval", "entity_id": str(eval_id)}]


async def test_upgrade_preserves_an_operator_modified_eval() -> None:
    session, _ = _fake_session()
    eval_id = uuid.uuid4()
    pin = _pin()
    reconciler = _reconciler(session, {pin.slug: {"eval": [str(eval_id)]}}, pin)
    delta = {
        "evals": [
            {
                "slug": pin.slug,
                "entity_type": "eval",
                "change": "changed",
                "entities": [{"entity_type": "eval", "entity_id": str(eval_id), "modified": True}],
                "from_version": "1.0",
                "to_version": "1.1",
                "action": "report",
            }
        ]
    }

    await reconciler.reconcile_delta(delta)

    assert reconciler.preserved == [{"slug": pin.slug, "entity_type": "eval", "entity_id": str(eval_id)}]
    assert not reconciler.reconciled


# ---------------------------------------------------------------------------
# Drift refusal: loud, never a silent no-op
# ---------------------------------------------------------------------------


def test_drift_refuses_when_no_installed_eval_is_recorded() -> None:
    with pytest.raises(EvalPinDriftError, match="no installed eval recorded"):
        _assert_eval_pins_healthy(
            [{"slug": "q", "version": "1.0", "primitive_type": "eval"}],
            [{"slug": "q", "version": "1.0", "primitive_type": "eval"}],
            {},
            {},
            {"q": _pin()},
        )


def test_drift_refuses_when_the_installed_eval_is_missing() -> None:
    eid = str(uuid.uuid4())
    with pytest.raises(EvalPinDriftError, match="no longer exists"):
        _assert_eval_pins_healthy(
            [{"slug": "q", "version": "1.0", "primitive_type": "eval"}],
            [{"slug": "q", "version": "1.0", "primitive_type": "eval"}],
            {"q": {"eval": [eid]}},
            {eid: "missing"},
            {"q": _pin()},
        )


def test_drift_refuses_when_a_changed_pin_no_longer_resolves() -> None:
    eid = str(uuid.uuid4())
    with pytest.raises(EvalPinDriftError, match="no longer resolves"):
        _assert_eval_pins_healthy(
            [{"slug": "q", "version": "1.0", "primitive_type": "eval"}],
            [{"slug": "q", "version": "2.0", "primitive_type": "eval"}],
            {"q": {"eval": [eid]}},
            {eid: "unmodified"},
            {},
        )


def test_drift_refuses_when_a_pin_changes_type() -> None:
    eid = str(uuid.uuid4())
    with pytest.raises(EvalPinDriftError, match="not an eval primitive"):
        _assert_eval_pins_healthy(
            [{"slug": "q", "version": "1.0", "primitive_type": "eval"}],
            [{"slug": "q", "version": "2.0", "primitive_type": "schema"}],
            {"q": {"eval": [eid]}},
            {eid: "unmodified"},
            {"q": _pin(primitive_type="schema")},
        )


def test_healthy_pin_set_is_accepted() -> None:
    eid = str(uuid.uuid4())
    _assert_eval_pins_healthy(
        [{"slug": "q", "version": "1.0", "primitive_type": "eval"}],
        [{"slug": "q", "version": "1.0", "primitive_type": "eval"}],
        {"q": {"eval": [eid]}},
        {eid: "unmodified"},
        {"q": _pin()},
    )


async def test_upgrade_collection_refuses_a_drifted_eval_pin_before_any_write() -> None:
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
    old_pin = {"slug": "q", "version": "1.0", "primitive_type": "eval"}

    with (
        patch.object(upgrade_mod, "_load_install", new=AsyncMock(return_value=install)),
        patch.object(upgrade_mod, "find_newer_version", new=AsyncMock(return_value=collection)),
        patch.object(upgrade_mod, "_load_old_pins", new=AsyncMock(return_value=[old_pin])),
        patch.object(upgrade_mod, "_load_new_pins", new=AsyncMock(return_value=([old_pin], {"q": _pin()}))),
        patch.object(upgrade_mod, "_load_pin_entity_ids", new=AsyncMock(return_value={"q": {"eval": [eid]}})),
        patch.object(upgrade_mod, "_classify_entities", new=AsyncMock(return_value={eid: "missing"})),
        patch.object(upgrade_mod, "_pipeline_state", new=AsyncMock(return_value=(str(uuid.uuid4()), False))),
        pytest.raises(EvalPinDriftError, match="no longer exists"),
    ):
        await upgrade_mod.upgrade_collection(session, _ORG_ID, _ACCOUNT_ID, install.install_id, collection.id)

    session.flush.assert_not_awaited()
