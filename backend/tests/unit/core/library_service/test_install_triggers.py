"""Unit tests for FAR-2931 trigger materialisation on library install.

Covers declaration validation, the ``Trigger``-row materialisation, and the
end-to-end ``_materialise_install`` path proving an entry's trigger is created
(including a trigger shipped INACTIVE) and recorded against the install.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core.library_service import install as install_mod
from farna.core.library_service.install import (
    CollectionInstallError,
    _materialise_bundle_triggers,
    _materialise_install,
    _normalise_trigger_declaration,
    collect_trigger_declarations,
)
from farna.db.models.collection_install import CollectionInstallEntity
from farna.db.models.library_primitive import LibraryPrimitive
from farna.db.models.trigger import Trigger

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a2")


def _primitive() -> LibraryPrimitive:
    return LibraryPrimitive(
        id=uuid.uuid4(),
        source="local",
        primitive_type="pipeline_template",
        name="Tpl",
        slug="tpl",
        author="a",
        version="1.0",
        content_json={},
        organisation_id=_ORG_ID,
    )


def _cron(declaration: dict[str, Any] | None = None, *, active: bool = True) -> dict[str, Any]:
    base: dict[str, Any] = {"name": "Hourly", "trigger_type": "cron", "cron_expression": "0 * * * *", "active": active}
    if declaration:
        base.update(declaration)
    return base


class TestNormaliseTriggerDeclaration:
    def test_minimal_cron(self) -> None:
        fields = _normalise_trigger_declaration(_cron(), owner="Tpl", seen_names=set())
        assert fields["name"] == "Hourly"
        assert fields["trigger_type"] == "cron"
        assert fields["cron_expression"] == "0 * * * *"
        assert fields["active"] is True

    def test_inactive_is_preserved(self) -> None:
        fields = _normalise_trigger_declaration(_cron(active=False), owner="Tpl", seen_names=set())
        assert fields["active"] is False

    def test_missing_name_refused(self) -> None:
        with pytest.raises(CollectionInstallError, match="no name"):
            _normalise_trigger_declaration({"trigger_type": "cron", "cron_expression": "0 * * * *"}, owner="Tpl", seen_names=set())

    def test_duplicate_name_refused(self) -> None:
        seen: set[str] = {"Hourly"}
        with pytest.raises(CollectionInstallError, match="more than one trigger"):
            _normalise_trigger_declaration(_cron(), owner="Tpl", seen_names=seen)

    def test_unknown_type_refused(self) -> None:
        with pytest.raises(CollectionInstallError, match="unknown trigger_type"):
            _normalise_trigger_declaration({"name": "X", "trigger_type": "telepathy"}, owner="Tpl", seen_names=set())

    def test_non_boolean_active_refused(self) -> None:
        with pytest.raises(CollectionInstallError, match="non-boolean 'active'"):
            _normalise_trigger_declaration(_cron({"active": "yes"}), owner="Tpl", seen_names=set())

    def test_cron_without_expression_refused(self) -> None:
        with pytest.raises(CollectionInstallError, match="must declare a cron_expression"):
            _normalise_trigger_declaration({"name": "X", "trigger_type": "cron"}, owner="Tpl", seen_names=set())

    def test_blank_cron_expression_refused(self) -> None:
        with pytest.raises(CollectionInstallError, match="must declare a cron_expression"):
            _normalise_trigger_declaration(_cron({"cron_expression": "   "}), owner="Tpl", seen_names=set())

    def test_invalid_cron_expression_refused(self) -> None:
        with pytest.raises(CollectionInstallError, match="invalid cron_expression"):
            _normalise_trigger_declaration(_cron({"cron_expression": "not a cron"}), owner="Tpl", seen_names=set())

    def test_ongoing_without_spend_limit_refused(self) -> None:
        with pytest.raises(CollectionInstallError, match="daily_spend_limit"):
            _normalise_trigger_declaration({"name": "Daemon", "trigger_type": "ongoing"}, owner="Tpl", seen_names=set())

    def test_ongoing_with_spend_limit_is_preserved(self) -> None:
        fields = _normalise_trigger_declaration({"name": "Daemon", "trigger_type": "ongoing", "daily_spend_limit": 5.0}, owner="Tpl", seen_names=set())
        assert fields["trigger_type"] == "ongoing"
        assert fields["daily_spend_limit"] == 5.0
        assert fields["cron_expression"] is None

    def test_non_object_config_refused(self) -> None:
        with pytest.raises(CollectionInstallError, match="non-object 'config_json'"):
            _normalise_trigger_declaration(_cron({"config_json": "nope"}), owner="Tpl", seen_names=set())

    def test_bad_max_concurrent_refused(self) -> None:
        with pytest.raises(CollectionInstallError, match="max_concurrent_runs"):
            _normalise_trigger_declaration(_cron({"max_concurrent_runs": 0}), owner="Tpl", seen_names=set())


class TestCollectTriggerDeclarations:
    def test_top_level_and_nested(self) -> None:
        content = {
            "triggers": [{"name": "a", "trigger_type": "cron", "cron_expression": "0 * * * *"}],
            "bundle": {
                "triggers": [{"name": "b", "trigger_type": "cron", "cron_expression": "0 * * * *"}],
                "pipeline": {"triggers": [{"name": "c", "trigger_type": "cron", "cron_expression": "0 * * * *"}]},
            },
        }
        names = [decl["name"] for decl in collect_trigger_declarations(content, owner="X")]
        assert names == ["a", "b", "c"]

    def test_absent_yields_nothing(self) -> None:
        assert not collect_trigger_declarations({}, owner="X")
        assert not collect_trigger_declarations(None, owner="X")


class TestMaterialiseBundleTriggers:
    async def test_creates_inactive_trigger_and_tracks_it(self) -> None:
        session = MagicMock(name="session")
        session.add = MagicMock()
        session.flush = AsyncMock()
        pipeline_id = uuid.uuid4()

        entities = await _materialise_bundle_triggers(
            session,
            org_id=_ORG_ID,
            created_by=_USER_ID,
            pipeline_id=pipeline_id,
            declarations=[_cron(active=False)],
            owner="Tpl",
        )

        triggers = [call.args[0] for call in session.add.call_args_list if isinstance(call.args[0], Trigger)]
        assert len(triggers) == 1
        trigger = triggers[0]
        assert trigger.active is False
        assert trigger.pipeline_id == pipeline_id
        assert trigger.account_id == _USER_ID
        assert trigger.organisation_id == _ORG_ID
        assert trigger.name == "Hourly"
        assert entities == [{"entity_type": "trigger", "entity_id": str(trigger.id)}]

    async def test_no_declarations_creates_nothing(self) -> None:
        session = MagicMock(name="session")
        session.add = MagicMock()
        session.flush = AsyncMock()
        entities = await _materialise_bundle_triggers(
            session,
            org_id=_ORG_ID,
            created_by=_USER_ID,
            pipeline_id=uuid.uuid4(),
            declarations=[],
            owner="Tpl",
        )
        assert not entities
        session.add.assert_not_called()


class TestInstallMaterialisesTriggers:
    """End-to-end ``_materialise_install`` with triggers carried on the bundle."""

    async def _run(self, declarations: list[dict[str, Any]]) -> tuple[Any, MagicMock, uuid.UUID]:
        pipeline_id = uuid.uuid4()
        bundle: dict[str, Any] = {
            "format_version": 1,
            "pipeline": {"graph_nodes_json": [{"id": "n0", "node_type": "agent"}], "run_context_defaults": {}, "retry_policy": {}},
            "agents": [],
            "schemas": [],
            "edges": [],
            "redacted_credentials": [],
            "triggers": declarations,
        }
        session = MagicMock(name="session")
        session.add = MagicMock()
        session.flush = AsyncMock()
        with (
            patch.object(install_mod, "materialize_import", new=AsyncMock(return_value={"pipeline_id": str(pipeline_id), "schemas": {}, "agents": {}})),
            patch.object(install_mod, "_stamp_install_id", new=AsyncMock(return_value=[])),
        ):
            install = await _materialise_install(
                session,
                org_id=_ORG_ID,
                created_by=_USER_ID,
                primitive=_primitive(),
                collection_row_id=uuid.uuid4(),
                resolved_pins=[],
                bundle=bundle,
                pipeline_name_override="P",
            )
        return install, session, pipeline_id

    async def test_trigger_created_and_recorded(self) -> None:
        install, session, pipeline_id = await self._run([_cron(active=False)])

        triggers = [call.args[0] for call in session.add.call_args_list if isinstance(call.args[0], Trigger)]
        assert len(triggers) == 1
        trigger = triggers[0]
        assert trigger.active is False
        assert trigger.pipeline_id == pipeline_id

        entity_rows = [call.args[0] for call in session.add.call_args_list if isinstance(call.args[0], CollectionInstallEntity)]
        assert len(entity_rows) == 1
        assert entity_rows[0].entity_type == "trigger"
        assert entity_rows[0].entity_id == trigger.id

        # The bundle's trigger list is consumed here, not handed to the importer.
        assert install.resolved_manifest["trigger_ids"] == [str(trigger.id)]

    async def test_no_triggers_creates_none(self) -> None:
        _install, session, _pipeline_id = await self._run([])
        triggers = [call.args[0] for call in session.add.call_args_list if isinstance(call.args[0], Trigger)]
        assert not triggers
