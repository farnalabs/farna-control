"""Unit tests for FAR-2931 trigger materialisation on library install.

Covers declaration validation, the ``Trigger``-row materialisation, and the
end-to-end ``_materialise_install`` path proving an entry's trigger is created
(including a trigger shipped INACTIVE) and recorded against the install.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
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
    install_collection,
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

    def test_invalid_cron_timezone_refused_before_any_write(self) -> None:
        """An invalid cron_timezone is refused by the shared validator, not left
        to raise ZoneInfoNotFoundError during materialisation (after writes)."""
        with pytest.raises(CollectionInstallError, match="cron_timezone"):
            _normalise_trigger_declaration(_cron({"cron_timezone": "Not/AZone"}), owner="Tpl", seen_names=set())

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

    def test_ongoing_zero_spend_limit_refused(self) -> None:
        """A zero spend limit would breach the DB CHECK as an opaque IntegrityError; refuse it."""
        with pytest.raises(CollectionInstallError, match="daily_spend_limit"):
            _normalise_trigger_declaration({"name": "Daemon", "trigger_type": "ongoing", "daily_spend_limit": 0}, owner="Tpl", seen_names=set())

    def test_ongoing_negative_spend_limit_refused(self) -> None:
        with pytest.raises(CollectionInstallError, match="daily_spend_limit"):
            _normalise_trigger_declaration({"name": "Daemon", "trigger_type": "ongoing", "daily_spend_limit": -3}, owner="Tpl", seen_names=set())

    def test_ongoing_max_concurrent_above_twenty_refused(self) -> None:
        """An ongoing target above 20 breaches ``ck_triggers_ongoing_target_range``; refuse it."""
        with pytest.raises(CollectionInstallError, match="between 1 and 20"):
            _normalise_trigger_declaration({"name": "Daemon", "trigger_type": "ongoing", "daily_spend_limit": 5.0, "max_concurrent_runs": 21}, owner="Tpl", seen_names=set())

    def test_plaintext_secret_config_refused(self) -> None:
        """A library entry must never persist a secret in the clear."""
        with pytest.raises(CollectionInstallError, match="ships secret config field"):
            _normalise_trigger_declaration(_cron({"config_json": {"hmac_secret": "super-secret"}}), owner="Tpl", seen_names=set())

    def test_recognised_non_secret_config_accepted(self) -> None:
        fields = _normalise_trigger_declaration(_cron({"config_json": {"input_template": {"branch": "main"}}}), owner="Tpl", seen_names=set())
        assert fields["config_json"] == {"input_template": {"branch": "main"}}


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


class TestMaterialisedTriggerNextFireAt:
    """FAR-2931 review fix: an installed ACTIVE trigger must be DUE, not NULL.

    The cron/polling due scans require ``next_fire_at IS NOT NULL`` and
    ``<= now``, so a materialised trigger without a first fire time can never
    fire (the earlier tests only shipped an INACTIVE trigger, hiding this).
    """

    async def _materialise(self, declaration: dict[str, Any]) -> Trigger:
        session = MagicMock(name="session")
        session.add = MagicMock()
        session.flush = AsyncMock()
        await _materialise_bundle_triggers(
            session,
            org_id=_ORG_ID,
            created_by=_USER_ID,
            pipeline_id=uuid.uuid4(),
            declarations=[declaration],
            owner="Tpl",
        )
        triggers = [call.args[0] for call in session.add.call_args_list if isinstance(call.args[0], Trigger)]
        assert len(triggers) == 1
        return triggers[0]

    async def test_active_cron_trigger_gets_a_future_due_time(self) -> None:
        trigger = await self._materialise(_cron())
        assert trigger.active is True
        assert trigger.next_fire_at is not None
        # Hourly cron: the first fire is a real, future instant the due scan
        # will select once time reaches it.
        assert trigger.next_fire_at > datetime.now(UTC)

    async def test_active_polling_trigger_gets_interval_due_time(self) -> None:
        declaration = {
            "name": "Poll",
            "trigger_type": "polling",
            "config_json": {"poll_interval_seconds": 120},
        }
        trigger = await self._materialise(declaration)
        assert trigger.next_fire_at is not None
        remaining = (trigger.next_fire_at - datetime.now(UTC)).total_seconds()
        assert 100 <= remaining <= 130

    async def test_active_ongoing_trigger_is_due_immediately(self) -> None:
        declaration = {"name": "Daemon", "trigger_type": "ongoing", "daily_spend_limit": 5.0}
        trigger = await self._materialise(declaration)
        assert trigger.next_fire_at is not None
        assert trigger.next_fire_at <= datetime.now(UTC)

    async def test_non_time_trigger_leaves_next_fire_at_none(self) -> None:
        declaration = {"name": "Hook", "trigger_type": "webhook"}
        trigger = await self._materialise(declaration)
        assert trigger.next_fire_at is None

    def test_cron_without_expression_has_no_next_fire_at(self) -> None:
        fields: dict[str, Any] = {"trigger_type": "cron", "cron_expression": None, "cron_timezone": None}
        assert install_mod._initial_next_fire_at(fields) is None

    @pytest.mark.parametrize("bad_interval", [0, -5, True, "60", None])
    def test_invalid_polling_interval_defaults_to_sixty_seconds(self, bad_interval: object) -> None:
        fields: dict[str, Any] = {"trigger_type": "polling", "config_json": {"poll_interval_seconds": bad_interval}}
        next_fire = install_mod._initial_next_fire_at(fields)
        assert next_fire is not None
        remaining = (next_fire - datetime.now(UTC)).total_seconds()
        assert 50 <= remaining <= 70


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


class TestPreWriteTriggerValidation:
    """FAR-2931 review fix: declaration validation runs BEFORE any install write."""

    async def test_install_collection_refuses_invalid_trigger_before_persisting(self) -> None:
        collection = MagicMock()
        collection.id = uuid.uuid4()
        collection.primitive_type = "library_collection"
        collection.status = "published"
        collection.name = "Coll"
        collection.content_json = {}
        bundle = {"triggers": [{"name": "Daemon", "trigger_type": "ongoing", "daily_spend_limit": 0}], "pipeline": {"graph_nodes_json": []}}
        session = MagicMock()
        with (
            patch.object(install_mod, "_resolve_visible_primitive", new=AsyncMock(return_value=collection)),
            patch.object(install_mod, "_resolve_manifest_pins", new=AsyncMock(return_value=[])),
            patch.object(install_mod, "_build_bundle_from_pins", new=MagicMock(return_value=bundle)),
            patch.object(install_mod, "_persist_collection_row", new=AsyncMock()) as persist,
            pytest.raises(CollectionInstallError, match="daily_spend_limit"),
        ):
            await install_collection(session, _ORG_ID, _USER_ID, collection.id)
        persist.assert_not_awaited()

    async def test_unknown_config_key_refused_pre_write(self) -> None:
        session = MagicMock()
        declaration = _cron({"config_json": {"bogus_key": 1}})
        with pytest.raises(CollectionInstallError, match="does not read"):
            await install_mod._validate_trigger_declarations_pre_write(session, org_id=_ORG_ID, declarations=[declaration], owner="Tpl")

    async def test_invalid_work_selector_refused_pre_write(self) -> None:
        session = MagicMock()
        declaration = _cron({"config_json": {"work_selector": {"kind": "telepathy"}}})
        with pytest.raises(CollectionInstallError, match="invalid work_selector"):
            await install_mod._validate_trigger_declarations_pre_write(session, org_id=_ORG_ID, declarations=[declaration], owner="Tpl")


class TestSnapshotPinRefusedPreWrite:
    async def test_declaration_pinning_a_snapshot_is_refused(self) -> None:
        session = MagicMock()
        declaration = _cron({"config_json": {"snapshot_id": str(uuid.uuid4())}})
        with pytest.raises(CollectionInstallError, match="cannot pin a snapshot_id"):
            await install_mod._validate_trigger_declarations_pre_write(session, org_id=_ORG_ID, declarations=[declaration], owner="Tpl")


class TestConnectorTeamScopeGate:
    """FAR-2931 review fix: install applies the connector team-scope gate pre-write."""

    async def test_no_connector_is_a_noop(self) -> None:
        session = MagicMock()
        with patch("farna.core.team_visibility.find_connector_team_mismatches", new=AsyncMock()) as finder:
            await install_mod._validate_trigger_connector_scope(session, org_id=_ORG_ID, config_json={}, selector=None, owner="Tpl", name="T")
        finder.assert_not_awaited()

    async def test_non_uuid_connector_id_is_skipped(self) -> None:
        session = MagicMock()
        with patch("farna.core.team_visibility.find_connector_team_mismatches", new=AsyncMock()) as finder:
            await install_mod._validate_trigger_connector_scope(session, org_id=_ORG_ID, config_json={"connector_instance_id": "not-a-uuid"}, selector=None, owner="Tpl", name="T")
        finder.assert_not_awaited()

    async def test_resolvable_connector_passes(self) -> None:
        session = MagicMock()
        selector = SimpleNamespace(connector_instance_id=uuid.uuid4())
        with patch("farna.core.team_visibility.find_connector_team_mismatches", new=AsyncMock(return_value=[])) as finder:
            await install_mod._validate_trigger_connector_scope(session, org_id=_ORG_ID, config_json={"connector_instance_id": str(uuid.uuid4())}, selector=selector, owner="Tpl", name="T")
        finder.assert_awaited_once()
        bindings = finder.await_args.kwargs["connector_bindings"]
        assert len(bindings) == 2

    async def test_ticket_to_pr_nested_connectors_are_judged(self) -> None:
        from farna.core.team_visibility import connector_team_mismatch_detail

        session = MagicMock()
        tracker_id = uuid.uuid4()
        source_id = uuid.uuid4()
        mismatch = SimpleNamespace(
            connector_name="secret-source-host",
            connector_id=source_id,
            connector_owner_team_id=uuid.uuid4(),
            pipeline_owner_team_id=None,
        )
        config = {
            "ticket_to_pr": {
                "repository": "acme/repo",
                "tracker_connector_instance_id": str(tracker_id),
                "source_host_connector_instance_id": str(source_id),
            }
        }
        with (
            patch("farna.core.team_visibility.find_connector_team_mismatches", new=AsyncMock(return_value=[mismatch])) as finder,
            pytest.raises(CollectionInstallError, match="connector_team_mismatch"),
        ):
            await install_mod._validate_trigger_connector_scope(session, org_id=_ORG_ID, config_json=config, selector=None, owner="Tpl", name="T")
        bindings = finder.await_args.kwargs["connector_bindings"]
        assert {binding["connector_instance_id"] for binding in bindings} == {str(tracker_id), str(source_id)}
        assert "team-private" in connector_team_mismatch_detail([mismatch])

    async def test_cross_team_connector_refused(self) -> None:
        from farna.core.team_visibility import connector_team_mismatch_detail

        mismatch = SimpleNamespace(
            connector_name="secret-connector",
            connector_id=uuid.uuid4(),
            connector_owner_team_id=uuid.uuid4(),
            pipeline_owner_team_id=None,
        )
        session = MagicMock()
        with patch("farna.core.team_visibility.find_connector_team_mismatches", new=AsyncMock(return_value=[mismatch])), pytest.raises(CollectionInstallError, match="connector_team_mismatch"):
            await install_mod._validate_trigger_connector_scope(session, org_id=_ORG_ID, config_json={"connector_instance_id": str(uuid.uuid4())}, selector=None, owner="Tpl", name="T")
        # The refusal message is the shared gate's detail, not a bespoke one.
        assert "team-private" in connector_team_mismatch_detail([mismatch])

    async def test_unresolvable_connector_refused(self) -> None:
        from farna.core.team_visibility import ConnectorBindingMissingError

        session = MagicMock()
        missing = ConnectorBindingMissingError([(uuid.uuid4(), None)])
        with patch("farna.core.team_visibility.find_connector_team_mismatches", new=AsyncMock(side_effect=missing)), pytest.raises(CollectionInstallError, match="cannot be team-validated"):
            await install_mod._validate_trigger_connector_scope(session, org_id=_ORG_ID, config_json={"connector_instance_id": str(uuid.uuid4())}, selector=None, owner="Tpl", name="T")


class TestPreWriteValidationCoverage:
    """Branches of the pre-write gate that the happy paths do not reach."""

    async def test_empty_declarations_is_a_noop(self) -> None:
        session = MagicMock()
        result = await install_mod._validate_trigger_declarations_pre_write(session, org_id=_ORG_ID, declarations=[], owner="Tpl")
        # No declaration means the pre-write gate touches nothing (no read,
        # write or flush on the session) and reports its no-op None.
        assert not session.mock_calls
        assert result is None

    async def test_valid_work_selector_is_accepted(self) -> None:
        session = MagicMock()
        declaration = _cron(
            {
                "config_json": {
                    "work_selector": {
                        "kind": "linear",
                        "connector_instance_id": str(uuid.uuid4()),
                        "poll_query": "issues",
                        "wip_limit": 2,
                    }
                }
            }
        )
        with patch("farna.core.team_visibility.find_connector_team_mismatches", new=AsyncMock(return_value=[])) as finder:
            await install_mod._validate_trigger_declarations_pre_write(session, org_id=_ORG_ID, declarations=[declaration], owner="Tpl")
        # The nested selector connector is judged too.
        finder.assert_awaited_once()


class TestInstallLibraryItemPreWriteValidation:
    """The single-item entry point refuses an invalid trigger before persisting."""

    async def test_install_library_item_refuses_before_persisting(self) -> None:
        primitive = _primitive()
        primitive.primitive_type = "pipeline_template"
        bundle = {"triggers": [{"name": "Daemon", "trigger_type": "ongoing", "daily_spend_limit": -1}], "pipeline": {"graph_nodes_json": [{"id": "n0"}]}}
        session = MagicMock()
        with (
            patch.object(install_mod, "_resolve_visible_primitive", new=AsyncMock(return_value=primitive)),
            patch.object(install_mod, "_find_live_install_for_slug", new=AsyncMock(return_value=None)),
            patch.object(install_mod, "_build_bundle_from_pins", new=MagicMock(return_value=bundle)),
            patch.object(install_mod, "_persist_collection_row", new=AsyncMock()) as persist,
            pytest.raises(CollectionInstallError, match="daily_spend_limit"),
        ):
            await install_mod.install_library_item(session, _ORG_ID, _USER_ID, primitive.id)
        persist.assert_not_awaited()


class TestObservabilityAlertInstallTrigger:
    async def test_pre_write_validation_resolves_provider(self) -> None:
        session = MagicMock()
        declaration = {
            "name": "Alert",
            "trigger_type": "observability_alert",
            "config_json": {"connector_instance_id": str(uuid.uuid4())},
        }
        resolve = AsyncMock(return_value="sentry")
        with (
            patch.object(install_mod, "_validate_trigger_connector_scope", new=AsyncMock()),
            patch(
                "farna.core.trigger_engine.observability_alert.resolve_alert_provider_from_config",
                new=resolve,
            ),
        ):
            await install_mod._validate_trigger_declarations_pre_write(session, org_id=_ORG_ID, declarations=[declaration], owner="Tpl")

        assert resolve.await_count == 1

    async def test_pre_write_validation_rejects_unresolvable_connector(self) -> None:
        from farna.core.trigger_engine.observability_alert import ObservabilityAlertConfigError

        session = MagicMock()
        declaration = {
            "name": "Alert",
            "trigger_type": "observability_alert",
            "config_json": {"connector_instance_id": str(uuid.uuid4())},
        }
        with (
            patch.object(install_mod, "_validate_trigger_connector_scope", new=AsyncMock()),
            patch(
                "farna.core.trigger_engine.observability_alert.resolve_alert_provider_from_config",
                new=AsyncMock(side_effect=ObservabilityAlertConfigError("connector not found")),
            ),
            pytest.raises(CollectionInstallError, match="connector not found"),
        ):
            await install_mod._validate_trigger_declarations_pre_write(session, org_id=_ORG_ID, declarations=[declaration], owner="Tpl")

    async def test_materialise_sets_stored_type_and_provider(self) -> None:
        session = MagicMock(name="session")
        session.add = MagicMock()
        session.flush = AsyncMock()
        declaration = {
            "name": "Alert",
            "trigger_type": "observability_alert",
            "config_json": {"connector_instance_id": str(uuid.uuid4())},
        }
        with patch(
            "farna.core.trigger_engine.observability_alert.resolve_alert_provider_from_config",
            new=AsyncMock(return_value="datadog"),
        ):
            await _materialise_bundle_triggers(
                session,
                org_id=_ORG_ID,
                created_by=_USER_ID,
                pipeline_id=uuid.uuid4(),
                declarations=[declaration],
                owner="Tpl",
            )

        triggers = [call.args[0] for call in session.add.call_args_list if isinstance(call.args[0], Trigger)]
        assert len(triggers) == 1
        assert triggers[0].stored_trigger_type == "webhook"
        assert triggers[0].alert_provider == "datadog"
        assert triggers[0].trigger_type == "observability_alert"

    async def test_materialise_rejects_unresolvable_connector(self) -> None:
        from farna.core.trigger_engine.observability_alert import ObservabilityAlertConfigError

        session = MagicMock(name="session")
        session.add = MagicMock()
        session.flush = AsyncMock()
        declaration = {
            "name": "Alert",
            "trigger_type": "observability_alert",
            "config_json": {"connector_instance_id": str(uuid.uuid4())},
        }
        with (
            patch(
                "farna.core.trigger_engine.observability_alert.resolve_alert_provider_from_config",
                new=AsyncMock(side_effect=ObservabilityAlertConfigError("connector not found")),
            ),
            pytest.raises(CollectionInstallError, match="connector not found"),
        ):
            await _materialise_bundle_triggers(
                session,
                org_id=_ORG_ID,
                created_by=_USER_ID,
                pipeline_id=uuid.uuid4(),
                declarations=[declaration],
                owner="Tpl",
            )

        session.add.assert_not_called()
