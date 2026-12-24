"""Unit tests for plan-context resolution and feature-flag override paths.

Covers previously-untested code paths in ``farna.core.feature_flags``:
  - ``CommunityTier`` / ``LicenseKeyTier`` / ``DbPlanContext`` plan-context classes
  - ``resolve_plan_context`` resolution order and failure fall-through
  - ``FeatureFlagRegistry.resolve_flag`` override precedence
  - org/team/user override DB lookups (``_get_org_override`` etc.)
  - ``get_registry`` caching
"""

import asyncio
import uuid
from typing import Self
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import InvalidRequestError

from farna.core.feature_flags import (
    ASSISTANT_CAPABILITY_CHAT,
    ASSISTANT_CAPABILITY_EDIT,
    ASSISTANT_CAPABILITY_TIER_CHAT_ONLY,
    ASSISTANT_CAPABILITY_TIER_DISABLED,
    ASSISTANT_CAPABILITY_TIER_FULL,
    ASSISTANT_CAPABILITY_TIER_UI_READ,
    ASSISTANT_CAPABILITY_UI_READ,
    FLAG_POSITION_AVAILABLE,
    FLAG_POSITION_OFF,
    FLAG_POSITION_ON,
    CommunityTier,
    DbPlanContext,
    FeatureFlag,
    FeatureFlagRegistry,
    LicenseKeyTier,
    assistant_capabilities_for_plan,
    assistant_capability_enabled,
    assistant_capability_list,
    assistant_capability_tier_for_plan,
    assistant_capability_tier_from_stored,
    catalog_instance_availability,
    coerce_org_override,
    effective_assistant_capability_tier,
    effective_feature_flags,
    effective_flag_resolutions,
    feature_overrides_from_settings,
    flag_value_for_position,
    get_registry,
    org_flag_positions_from_settings,
    position_from_stored,
    resolve_flag_for_flag,
    resolve_flag_for_plan,
    resolve_plan_context,
)
from farna.core.license import LicenseData, LicenseValidation


def _license(tier: str = "team", features: list[str] | None = None) -> LicenseData:
    return LicenseData(
        tier=tier,
        features=features or [],
        expires_at="",
        org_id="org-1",
        raw_payload={},
        raw_key="k",
    )


def _valid_validation(tier: str = "team", features: list[str] | None = None) -> LicenseValidation:
    return LicenseValidation(valid=True, license_data=_license(tier, features))


def _invalid_validation() -> LicenseValidation:
    return LicenseValidation(valid=False, error="bad key")


class TestCommunityTier:
    def test_feature_enabled_community_flag(self) -> None:
        tier = CommunityTier()
        assert tier.feature_enabled("dashboard_charts") is True

    def test_feature_enabled_team_flag_is_off(self) -> None:
        tier = CommunityTier()
        assert tier.feature_enabled("sso") is False

    def test_feature_enabled_unknown_flag_is_false(self) -> None:
        tier = CommunityTier()
        assert tier.feature_enabled("nonexistent") is False

    def test_list_enabled_features_only_returns_active(self) -> None:
        tier = CommunityTier()
        names = {f.name for f in tier.list_enabled_features()}
        assert "dashboard_charts" in names
        assert "sso" not in names

    def test_tier_and_license_flag(self) -> None:
        tier = CommunityTier()
        assert tier.tier() == "community"
        assert tier.has_license_key() is False


class TestLicenseKeyTier:
    def test_license_feature_is_enabled(self) -> None:
        tier = LicenseKeyTier(_license(tier="community", features=["sso"]))
        assert tier.feature_enabled("sso") is True

    def test_community_flag_still_enabled(self) -> None:
        tier = LicenseKeyTier(_license(features=[]))
        assert tier.feature_enabled("dashboard_charts") is True

    def test_team_flag_without_license_feature_stays_off(self) -> None:
        tier = LicenseKeyTier(_license(tier="community", features=[]))
        assert tier.feature_enabled("sso") is False

    def test_unknown_flag_is_false(self) -> None:
        tier = LicenseKeyTier(_license(features=[]))
        assert tier.feature_enabled("nonexistent") is False

    def test_list_enabled_merges_tier_and_license_features(self) -> None:
        tier = LicenseKeyTier(_license(tier="community", features=["sso"]))
        names = {f.name for f in tier.list_enabled_features()}
        assert "dashboard_charts" in names
        assert "sso" in names

    def test_tier_and_license_flag(self) -> None:
        tier = LicenseKeyTier(_license(tier="team"))
        assert tier.tier() == "team"
        assert tier.has_license_key() is True


class TestDbPlanContext:
    async def _context(
        self,
        *,
        plan_id: str = "community",
        has_license_key: bool = False,
        license_features: set[str] | None = None,
    ) -> DbPlanContext:
        session = AsyncMock()
        with (
            patch("farna.db.crud.tier_catalog.list_tiers", new_callable=AsyncMock, return_value=[]),
            patch("farna.db.crud.tier_catalog.list_feature_flags", new_callable=AsyncMock, return_value=[]),
        ):
            return await DbPlanContext.from_db(session, plan_id, has_license_key, license_features)

    async def test_from_db_activates_license_features(self) -> None:
        ctx = await self._context(plan_id="community", has_license_key=True, license_features={"sso"})
        assert ctx.tier() == "community"
        assert ctx.has_license_key() is True
        assert ctx.feature_enabled("sso") is True
        assert ctx.feature_enabled("dashboard_charts") is True
        names = {f.name for f in ctx.list_enabled_features()}
        assert "sso" in names
        assert "dashboard_charts" in names

    async def test_from_db_without_license_features(self) -> None:
        ctx = await self._context(plan_id="community", has_license_key=False)
        assert ctx.feature_enabled("sso") is False
        assert ctx.feature_enabled("dashboard_charts") is True

    async def test_unknown_flag_is_false(self) -> None:
        ctx = await self._context(plan_id="team", has_license_key=True)
        assert ctx.feature_enabled("nonexistent") is False

    async def test_team_plan_activates_team_flags(self) -> None:
        ctx = await self._context(plan_id="team", has_license_key=True)
        assert ctx.feature_enabled("sso") is True
        names = {f.name for f in ctx.list_enabled_features()}
        assert "sso" in names


class TestResolvePlanContext:
    async def _resolve(
        self,
        *,
        org: object | None = None,
        system_license: LicenseData | None = None,
        settings_license_key: str = "",
        license_validation: LicenseValidation = _invalid_validation(),
        side_effect: Exception | None = None,
    ) -> tuple[object, AsyncMock, AsyncMock]:
        """Run resolve_plan_context with stub dependencies.

        Returns (result, from_db_mock, session) so callers can assert the exact
        DbPlanContext.from_db call made for the resolved plan.
        """
        session = AsyncMock()
        settings = MagicMock()
        settings.license_key = settings_license_key
        db_ctx = object()

        def _parse_and_verify(_key: str) -> LicenseValidation:
            if side_effect is not None:
                raise side_effect
            return license_validation

        with (
            patch(
                "farna.core.feature_flags.DbPlanContext.from_db",
                new_callable=AsyncMock,
                return_value=db_ctx,
            ) as from_db,
            patch("farna.core.license.get_license", return_value=system_license),
            patch("farna.core.license.parse_and_verify", side_effect=_parse_and_verify),
        ):
            result = await resolve_plan_context(settings, session, org)
        return result, from_db, session

    async def test_org_license_key_wins(self) -> None:
        org = MagicMock()
        # FAR-2060: the fixture licence claims "org-1"; the tenant must match.
        org.id = "org-1"
        org.settings_json = {"license_key": "org-key"}
        org.plan_id = "fallback-plan"
        result, from_db, session = await self._resolve(
            org=org,
            license_validation=_valid_validation(tier="team", features=["sso"]),
        )
        assert result is not None
        from_db.assert_awaited_once_with(session, "team", has_license_key=True, license_features={"sso"})

    async def test_org_license_invalid_falls_through_to_system_license(self) -> None:
        org = MagicMock()
        org.settings_json = {"license_key": "bad-org-key"}
        result, from_db, session = await self._resolve(
            org=org,
            license_validation=_invalid_validation(),
            system_license=_license(tier="team", features=[]),
        )
        assert result is not None
        from_db.assert_awaited_once_with(session, "team", has_license_key=True, license_features=set())

    async def test_org_license_parse_error_falls_through(self) -> None:
        org = MagicMock()
        org.settings_json = {"license_key": "boom"}
        result, from_db, session = await self._resolve(
            org=org,
            side_effect=RuntimeError("crypto failure"),
            system_license=_license(tier="team", features=[]),
        )
        assert result is not None
        from_db.assert_awaited_once_with(session, "team", has_license_key=True, license_features=set())

    async def test_org_license_cancelled_error_propagates(self) -> None:
        org = MagicMock()
        org.settings_json = {"license_key": "k"}
        with pytest.raises(asyncio.CancelledError):
            await self._resolve(org=org, side_effect=asyncio.CancelledError())

    async def test_system_license_used_without_org_key(self) -> None:
        org = MagicMock()
        org.settings_json = None
        result, from_db, session = await self._resolve(
            org=org,
            system_license=_license(tier="team", features=["audit_viewer"]),
        )
        assert result is not None
        from_db.assert_awaited_once_with(session, "team", has_license_key=True, license_features={"audit_viewer"})

    async def test_env_license_key_used_without_system_license(self) -> None:
        result, from_db, session = await self._resolve(
            settings_license_key="env-key",
            license_validation=_valid_validation(tier="team", features=["scim"]),
        )
        assert result is not None
        from_db.assert_awaited_once_with(session, "team", has_license_key=True, license_features={"scim"})

    async def test_env_license_cancelled_error_propagates(self) -> None:
        with pytest.raises(asyncio.CancelledError):
            await self._resolve(
                settings_license_key="env-key",
                side_effect=asyncio.CancelledError(),
            )

    async def test_env_license_parse_error_falls_through(self) -> None:
        result, from_db, session = await self._resolve(
            settings_license_key="env-key",
            side_effect=RuntimeError("crypto failure"),
        )
        assert result is not None
        from_db.assert_awaited_once_with(session, "community")

    async def test_env_license_invalid_falls_through_to_org_plan_id(self) -> None:
        org = MagicMock()
        org.settings_json = None
        org.plan_id = "custom-plan"
        result, from_db, session = await self._resolve(
            org=org,
            settings_license_key="env-key",
            license_validation=_invalid_validation(),
        )
        assert result is not None
        from_db.assert_awaited_once_with(session, "community")

    async def test_org_plan_id_fallback(self) -> None:
        org = MagicMock()
        org.settings_json = None
        org.plan_id = "custom-plan"
        result, from_db, session = await self._resolve(org=org)
        assert result is not None
        from_db.assert_awaited_once_with(session, "community")

    async def test_community_fallback(self) -> None:
        result, from_db, session = await self._resolve(org=None)
        assert result is not None
        from_db.assert_awaited_once_with(session, "community")


class TestResolveFlag:
    def _registry(self) -> FeatureFlagRegistry:
        registry = FeatureFlagRegistry()
        registry._get_org_override = AsyncMock(return_value=None)
        return registry

    async def test_system_force_on_does_not_erase_an_org_off(self) -> None:
        """FAR-3312: a system force-ON no longer silently erases an org OFF.

        The instance gate is open (a system override of True), so the org's
        position (Off) decides — the effective state is OFF. Before the fix,
        ``resolve_flag`` short-circuited on the system override and returned
        True while the admin list and plan payload reported False.
        """
        registry = self._registry()
        registry.set_override("sso", True)
        registry._get_org_override = AsyncMock(return_value=False)
        try:
            assert await registry.resolve_flag("sso", org_id=uuid.uuid4()) is False
        finally:
            registry.clear_override("sso")

    async def test_system_force_on_with_no_org_position_stays_on(self) -> None:
        registry = self._registry()
        registry.set_override("sso", True)
        registry._get_org_override = AsyncMock(return_value=None)
        try:
            assert await registry.resolve_flag("sso", org_id=uuid.uuid4()) is True
        finally:
            registry.clear_override("sso")

    async def test_system_kill_switch_turns_off_for_everyone(self) -> None:
        """A system kill switch closes the instance gate whatever the org chose."""
        registry = self._registry()
        registry.set_override("dashboard_charts", False)
        registry._get_org_override = AsyncMock(return_value=True)
        try:
            assert await registry.resolve_flag("dashboard_charts", org_id=uuid.uuid4()) is False
        finally:
            registry.clear_override("dashboard_charts")

    async def test_org_override_used_when_no_system_override(self) -> None:
        registry = self._registry()
        registry._get_org_override = AsyncMock(return_value=True)
        assert await registry.resolve_flag("sso", org_id=uuid.uuid4()) is True

    async def test_default_state_when_no_overrides(self) -> None:
        registry = self._registry()
        assert await registry.resolve_flag("sso") is False
        assert await registry.resolve_flag("dashboard_charts") is True

    async def test_unknown_flag_is_false(self) -> None:
        registry = self._registry()
        assert await registry.resolve_flag("nonexistent") is False

    async def test_no_db_calls_without_org_id(self) -> None:
        registry = FeatureFlagRegistry()
        with patch.object(registry, "_get_org_override", new_callable=AsyncMock) as org:
            assert await registry.resolve_flag("dashboard_charts") is True
        org.assert_not_awaited()


class TestReadersAgreeOnConflictingOverrides:
    """FAR-3312: a conflicting system + org override yields ONE state and ONE
    reason, and every reader (the engine ``resolve_flag``, the org-admin list's
    resolution, and the plan payload's per-flag resolution) agrees.

    ``analytics_page`` is a default-ON community flag, so both a system off and
    an org off are meaningful against it.
    """

    _FLAG = "analytics_page"

    def _registry(self, system_override: bool) -> FeatureFlagRegistry:
        FeatureFlagRegistry._overrides.clear()
        registry = FeatureFlagRegistry(current_tier="community")
        registry.set_override(self._FLAG, system_override)
        return registry

    async def _assert_all_readers(
        self,
        *,
        system_override: bool,
        org_override: bool,
        expected_active: bool,
        expected_source: str,
    ) -> None:
        registry = self._registry(system_override)
        try:
            # ``resolve_flag`` reads the org layer from the DB; patch the seam so
            # it sees the same org value the payload helpers are given.
            with patch.object(registry, "_get_org_override", new=AsyncMock(return_value=org_override)):
                engine = await registry.resolve_flag(self._FLAG, org_id=uuid.uuid4())

            plan_ctx = DbPlanContext(registry)
            resolutions = {flag.name: (flag, resolution) for flag, resolution in effective_flag_resolutions(plan_ctx, {self._FLAG: org_override})}
            payload_flag, resolution = resolutions[self._FLAG]

            effective_flags = {flag.name: flag for flag in effective_feature_flags(plan_ctx, {self._FLAG: org_override})}
            viewmodel_flag = effective_flags[self._FLAG]

            assert engine is expected_active
            assert resolution.active is expected_active
            assert resolution.source == expected_source
            assert payload_flag.currently_active is expected_active
            assert viewmodel_flag.currently_active is expected_active
        finally:
            registry.clear_override(self._FLAG)

    async def test_system_kill_beats_an_org_on(self) -> None:
        await self._assert_all_readers(
            system_override=False,
            org_override=True,
            expected_active=False,
            expected_source="instance",
        )

    async def test_org_off_beats_a_system_force_on(self) -> None:
        await self._assert_all_readers(
            system_override=True,
            org_override=False,
            expected_active=False,
            expected_source="organisation",
        )


class TestOverrideDbLookups:
    async def _lookup(
        self,
        fn: object,
        *,
        flag_name: str = "sso",
        org: object | None = None,
        org_error: Exception | None = None,
    ) -> object:
        session = AsyncMock()
        begin_cm = MagicMock()
        begin_cm.__aenter__ = AsyncMock(return_value=None)
        begin_cm.__aexit__ = AsyncMock(return_value=False)
        session.begin = MagicMock(return_value=begin_cm)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=session)
        cm.__aexit__ = AsyncMock(return_value=False)
        async_session = MagicMock(return_value=cm)
        with (
            patch("farna.api.dependencies.get_or_create_engine", return_value=MagicMock()),
            patch("farna.settings.get_settings", return_value=MagicMock()),
            patch("sqlalchemy.ext.asyncio.AsyncSession", async_session),
            patch(
                "farna.db.crud.organisation.get_organisation",
                new_callable=AsyncMock,
                return_value=org,
                side_effect=org_error,
            ),
        ):
            return await fn(flag_name, uuid.uuid4())

    async def test_org_override_returned(self) -> None:
        registry = FeatureFlagRegistry()
        org = MagicMock(settings_json={"feature_overrides": {"sso": True}})
        assert await self._lookup(registry._get_org_override, org=org) is True

    async def test_org_override_disabled(self) -> None:
        registry = FeatureFlagRegistry()
        org = MagicMock(settings_json={"feature_overrides": {"sso": False}})
        assert await self._lookup(registry._get_org_override, org=org) is False

    async def test_org_override_missing_flag_returns_none(self) -> None:
        registry = FeatureFlagRegistry()
        org = MagicMock(settings_json={"feature_overrides": {"other": True}})
        assert await self._lookup(registry._get_org_override, org=org) is None

    async def test_org_without_settings_returns_none(self) -> None:
        registry = FeatureFlagRegistry()
        org = MagicMock(settings_json=None)
        assert await self._lookup(registry._get_org_override, org=org) is None

    async def test_org_lookup_error_returns_none(self) -> None:
        registry = FeatureFlagRegistry()
        assert await self._lookup(registry._get_org_override, org_error=RuntimeError("db down")) is None

    async def test_org_cancelled_error_propagates(self) -> None:
        registry = FeatureFlagRegistry()
        with pytest.raises(asyncio.CancelledError):
            await self._lookup(registry._get_org_override, org_error=asyncio.CancelledError())


class _ExpiringEntity:
    """ORM-row double whose settings attribute expires on commit (FAR-820).

    Mirrors real AsyncSession semantics: ``expire_on_commit`` defaults to True,
    so once the transaction commits the attribute is expired and reading it
    triggers a refresh — which requires a new transaction and raises
    ``InvalidRequestError`` on an ``autobegin=False`` session.
    """

    def __init__(self, attr: str, value: dict | None) -> None:
        object.__setattr__(self, "_attr", attr)
        object.__setattr__(self, "_value", value)
        object.__setattr__(self, "_in_txn", False)

    def __getattr__(self, name: str) -> object:
        if name == object.__getattribute__(self, "_attr"):
            if not object.__getattribute__(self, "_in_txn"):
                raise InvalidRequestError("Autobegin is disabled on this Session")
            return object.__getattribute__(self, "_value")
        raise AttributeError(name)


class _AutobeginFalseSession:
    """Session double with real ``autobegin=False`` semantics.

    Freshly constructed, so ``in_transaction()`` is False; ``begin()`` opens a
    transaction for the duration of the ``async with`` block.
    """

    def __init__(self, entity: _ExpiringEntity) -> None:
        self._entity = entity

    def in_transaction(self) -> bool:
        return False

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    def begin(self) -> "_ExpiringTransaction":
        return _ExpiringTransaction(self._entity)


class _ExpiringTransaction:
    def __init__(self, entity: _ExpiringEntity) -> None:
        self._entity = entity

    async def __aenter__(self) -> None:
        self._entity._in_txn = True

    async def __aexit__(self, *exc: object) -> bool:
        self._entity._in_txn = False
        return False


class TestOverrideFromEntitySessionSemantics:
    """FAR-820 regression: the settings column must be read INSIDE the open
    transaction.

    The prod failure: ``_override_from_entity`` builds an ``autobegin=False``
    session, loads the entity inside ``session.begin()``, then reads the
    settings attribute AFTER the block commits. On a real AsyncSession the
    commit expires ORM attributes, so the post-commit read triggers a refresh
    that requires a new transaction and raises ``InvalidRequestError`` —
    swallowed by the except block, so every org/team/user override resolved to
    the tier default (e.g. ``library_collection`` 404'd despite a persisted
    org override).
    """

    async def _resolve(
        self,
        flag_name: str,
        settings_attr: str,
        overrides: dict,
    ) -> object:
        registry = FeatureFlagRegistry()
        entity = _ExpiringEntity(settings_attr, {"feature_overrides": overrides})
        session = _AutobeginFalseSession(entity)
        with (
            patch("sqlalchemy.ext.asyncio.AsyncSession", return_value=session),
            patch("farna.api.dependencies.get_or_create_engine", return_value=MagicMock()),
            patch("farna.settings.get_settings", return_value=MagicMock()),
            patch(
                "farna.db.crud.organisation.get_organisation",
                new_callable=AsyncMock,
                return_value=entity,
            ),
        ):
            return await registry.resolve_flag(flag_name, org_id=uuid.uuid4())

    async def test_org_override_true_on_default_off_flag_resolves_true(self) -> None:
        """The prod failure mode: override persisted in settings_json, but
        resolve_flag fell through to the default-off value."""
        result = await self._resolve(
            "library_collection",
            "settings_json",
            {"library_collection": True},
        )
        assert result is True

    async def test_org_override_false_on_default_on_flag_resolves_false(self) -> None:
        result = await self._resolve(
            "dashboard_charts",
            "settings_json",
            {"dashboard_charts": False},
        )
        assert result is False


class TestInstanceLayerProvenance:
    """FAR-3323: the instance kill switch is its own layer with ``instance`` provenance.

    The catalog kill (``feature_flag_catalog.is_active = false``) is read into
    ``_inactive_flags`` / ``FeatureFlag.instance_available``. Provenance is
    derived from that layer, not from ``currently_active``, which also folds
    entitlement and default-OFF state.
    """

    async def _registry(self, *, inactive: set[str] | frozenset[str] = frozenset()) -> FeatureFlagRegistry:
        rows = [
            {
                "name": "analytics_page",
                "description": "Analytics",
                "tier_id": "community",
                "depends_on": None,
                "is_active": "analytics_page" not in inactive,
            },
            {
                "name": "sso",
                "description": "SSO",
                "tier_id": "team",
                "depends_on": None,
                "is_active": "sso" not in inactive,
            },
            {
                "name": "library_collection",
                "description": "Collections",
                "tier_id": "community",
                "depends_on": None,
                "is_active": "library_collection" not in inactive,
            },
        ]
        tiers = [
            {"tier_id": "community", "rank": 0},
            {"tier_id": "team", "rank": 1},
        ]
        with (
            patch("farna.db.crud.tier_catalog.list_tiers", new_callable=AsyncMock, return_value=tiers),
            patch("farna.db.crud.tier_catalog.list_feature_flags", new_callable=AsyncMock, return_value=rows),
        ):
            return await FeatureFlagRegistry.from_db(MagicMock(), current_tier="community", has_license_key=False)

    async def test_catalog_kill_reports_instance_source_and_beats_org_enable(self) -> None:
        registry = await self._registry(inactive={"analytics_page"})
        assert registry.is_instance_available("analytics_page") is False
        plan_ctx = DbPlanContext(registry)

        resolutions = {flag.name: (flag, resolution) for flag, resolution in effective_flag_resolutions(plan_ctx, {"analytics_page": True})}
        payload_flag, resolution = resolutions["analytics_page"]

        assert payload_flag.currently_active is False
        assert resolution.active is False
        assert resolution.source == "instance"

    async def test_instance_kill_beats_org_enable_without_reading_the_org_layer(self) -> None:
        registry = await self._registry(inactive={"analytics_page"})
        with patch.object(registry, "_get_org_override", new=AsyncMock(return_value=True)) as org_lookup:
            result = await registry.resolve_flag("analytics_page", org_id=uuid.uuid4())

        assert result is False
        org_lookup.assert_not_awaited()

    async def test_entitlement_miss_and_code_default_off_report_default_source(self) -> None:
        registry = await self._registry()
        assert registry.is_instance_available("sso") is True
        plan_ctx = DbPlanContext(registry)

        resolutions = {flag.name: (flag, resolution) for flag, resolution in effective_flag_resolutions(plan_ctx)}

        sso_flag, sso_resolution = resolutions["sso"]
        assert sso_flag.currently_active is False
        assert sso_resolution.source == "default"
        library_flag, library_resolution = resolutions["library_collection"]
        assert library_flag.currently_active is False
        assert library_resolution.source == "default"

    async def test_org_enable_still_works_when_the_instance_did_not_kill(self) -> None:
        registry = await self._registry()
        with patch.object(registry, "_get_org_override", new=AsyncMock(return_value=True)):
            assert await registry.resolve_flag("library_collection", org_id=uuid.uuid4()) is True

    def test_plan_contexts_expose_the_instance_layer(self) -> None:
        assert CommunityTier().instance_available("eval_system") is True
        licensed = LicenseKeyTier(_license(tier="team", features=["sso"]))
        assert licensed.instance_available("eval_system") is True

    async def test_helpers_read_the_instance_layer_without_a_caller_parameter(self) -> None:
        registry = await self._registry(inactive={"analytics_page"})
        plan_ctx = DbPlanContext(registry)
        flag = registry.get_flag("analytics_page")
        assert flag is not None

        from_plan = resolve_flag_for_plan(plan_ctx, "analytics_page", True)
        from_flag = resolve_flag_for_flag(flag, True)

        assert plan_ctx.instance_available("analytics_page") is False
        assert from_plan.active is False
        assert from_plan.source == "instance"
        assert from_flag.active is False
        assert from_flag.source == "instance"

    def test_plan_context_without_an_instance_layer_falls_back_to_available(self) -> None:
        class _BarePlan:
            def feature_enabled(self, name: str) -> bool:
                return True

        class _MockAnswerPlan:
            def feature_enabled(self, name: str) -> bool:
                return True

            def instance_available(self, name: str) -> object:
                return object()

        assert resolve_flag_for_plan(_BarePlan(), "eval_system", None).active is True  # type: ignore[arg-type]
        assert resolve_flag_for_plan(_MockAnswerPlan(), "eval_system", None).active is True  # type: ignore[arg-type]


class TestGetRegistry:
    def test_singleton_and_community_default(self) -> None:
        import farna.core.feature_flags as ff

        saved = ff._registry
        ff._registry = None
        try:
            first = get_registry()
            second = get_registry()
            assert first is second
            assert first.current_tier == "community"
            assert first.has_license_key is False
        finally:
            ff._registry = saved


class TestFeatureFlagRegistryDb:
    async def test_load_from_db_keeps_hardcoded_flags_when_db_empty(self) -> None:
        registry = FeatureFlagRegistry()
        session = AsyncMock()
        with (
            patch("farna.db.crud.tier_catalog.list_tiers", new_callable=AsyncMock, return_value=[]),
            patch("farna.db.crud.tier_catalog.list_feature_flags", new_callable=AsyncMock, return_value=[]),
        ):
            await registry.load_from_db(session)
        assert registry.get_flag("dashboard_charts") is not None
        assert registry.get_flag("sso") is not None

    async def test_load_from_db_lists_inactive_flags(self) -> None:
        registry = FeatureFlagRegistry()
        session = AsyncMock()
        db_flags = [
            {"name": "db_on", "description": "On", "tier_id": "team", "depends_on": None, "is_active": True},
            {"name": "db_off", "description": "Off", "tier_id": "team", "depends_on": None, "is_active": False},
        ]
        with (
            patch("farna.db.crud.tier_catalog.list_tiers", new_callable=AsyncMock, return_value=[]),
            patch("farna.db.crud.tier_catalog.list_feature_flags", new_callable=AsyncMock, return_value=db_flags),
        ):
            await registry.load_from_db(session)
        assert registry.get_flag("db_on") is not None
        off = registry.get_flag("db_off")
        assert off is not None
        assert off.currently_active is False

    async def test_load_from_db_applies_custom_tier_rank(self) -> None:
        registry = FeatureFlagRegistry()
        session = AsyncMock()
        db_tiers = [{"tier_id": "community", "rank": 0}, {"tier_id": "pro", "rank": 5}]
        db_flags = [
            {"name": "pro_flag", "description": "Pro", "tier_id": "pro", "depends_on": None, "is_active": True},
        ]
        with (
            patch("farna.db.crud.tier_catalog.list_tiers", new_callable=AsyncMock, return_value=db_tiers),
            patch("farna.db.crud.tier_catalog.list_feature_flags", new_callable=AsyncMock, return_value=db_flags),
        ):
            await registry.load_from_db(session)
            registry.refresh(current_tier="pro", has_license_key=True)
        flag = registry.get_flag("pro_flag")
        assert flag is not None
        assert flag.currently_active is True


class _CatalogSession:
    """Minimal session double for the catalog availability reader."""

    def __init__(self, *, in_txn: bool = False, async_flag: bool = False) -> None:
        self._in_txn = in_txn
        self._async_flag = async_flag
        self.begin_calls = 0

    def in_transaction(self) -> object:
        if self._async_flag:

            async def _value() -> bool:
                return self._in_txn

            return _value()
        return self._in_txn

    def begin(self) -> "_CatalogTxn":
        self.begin_calls += 1
        return _CatalogTxn()


class _CatalogTxn:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> bool:
        return False


class TestCatalogInstanceAvailability:
    async def test_killed_row_opens_transaction_when_needed(self) -> None:
        session = _CatalogSession(in_txn=False)
        rows = [{"name": "analytics_page", "is_active": False}]
        with patch("farna.db.crud.tier_catalog.list_feature_flags", new_callable=AsyncMock, return_value=rows):
            assert await catalog_instance_availability(session, "analytics_page") is False
        assert session.begin_calls == 1

    async def test_active_row_in_active_transaction_skips_begin(self) -> None:
        session = _CatalogSession(in_txn=True)
        rows = [{"name": "analytics_page", "is_active": True}]
        with patch("farna.db.crud.tier_catalog.list_feature_flags", new_callable=AsyncMock, return_value=rows):
            assert await catalog_instance_availability(session, "analytics_page") is True
        assert session.begin_calls == 0

    async def test_missing_row_is_available_and_async_in_transaction_is_awaited(self) -> None:
        session = _CatalogSession(in_txn=True, async_flag=True)
        rows = [{"name": "another_flag", "is_active": False}]
        with patch("farna.db.crud.tier_catalog.list_feature_flags", new_callable=AsyncMock, return_value=rows):
            assert await catalog_instance_availability(session, "analytics_page") is True
        assert session.begin_calls == 0


class TestGlobalRegistryCatalogKill:
    async def test_resolve_flag_refreshes_catalog_kill_and_skips_org_override(self) -> None:
        import farna.core.feature_flags as ff

        saved = ff._registry
        ff._registry = None
        try:
            registry = get_registry()
            rows = [
                {
                    "name": "library_collection",
                    "description": "Collections",
                    "tier_id": "community",
                    "depends_on": None,
                    "is_active": False,
                }
            ]
            session = _AutobeginFalseSession(_ExpiringEntity("settings_json", None))
            with (
                patch("sqlalchemy.ext.asyncio.AsyncSession", return_value=session),
                patch("farna.api.dependencies.get_or_create_engine", return_value=MagicMock()),
                patch("farna.settings.get_settings", return_value=MagicMock()),
                patch("farna.db.crud.tier_catalog.list_feature_flags", new_callable=AsyncMock, return_value=rows),
                patch.object(registry, "_get_org_override", new=AsyncMock(return_value=True)) as org_lookup,
            ):
                result = await registry.resolve_flag("library_collection", org_id=uuid.uuid4())
            assert result is False
            org_lookup.assert_not_awaited()
            assert registry.is_instance_available("library_collection") is False
            flag = registry.get_flag("library_collection")
            assert flag is not None
            assert flag.instance_available is False
        finally:
            ff._registry = saved

    async def test_resolve_flag_restores_availability_when_catalog_row_is_active(self) -> None:
        import farna.core.feature_flags as ff

        saved = ff._registry
        ff._registry = None
        try:
            registry = get_registry()
            registry._inactive_flags.add("dashboard_charts")
            rows = [
                {
                    "name": "dashboard_charts",
                    "description": "Charts",
                    "tier_id": "community",
                    "depends_on": None,
                    "is_active": True,
                }
            ]
            session = _AutobeginFalseSession(_ExpiringEntity("settings_json", None))
            with (
                patch("sqlalchemy.ext.asyncio.AsyncSession", return_value=session),
                patch("farna.api.dependencies.get_or_create_engine", return_value=MagicMock()),
                patch("farna.settings.get_settings", return_value=MagicMock()),
                patch("farna.db.crud.tier_catalog.list_feature_flags", new_callable=AsyncMock, return_value=rows),
            ):
                assert await registry.resolve_flag("dashboard_charts") is True
            assert registry.is_instance_available("dashboard_charts") is True
            flag = registry.get_flag("dashboard_charts")
            assert flag is not None
            assert flag.instance_available is True
        finally:
            ff._registry = saved


class TestGlobalRegistryCatalogFailures:
    async def _registry(self) -> FeatureFlagRegistry:
        import farna.core.feature_flags as ff

        saved = ff._registry
        ff._registry = None

        def restore() -> None:
            ff._registry = saved

        registry = get_registry()
        # Caller restores ff._registry in a finally after the assertions.
        registry._test_restore = restore  # type: ignore[attr-defined]
        return registry

    async def test_unreadable_catalog_warns_and_keeps_existing_instance_layer(self) -> None:
        registry = await self._registry()
        try:
            with (
                patch("farna.core.feature_flags._catalog_rows", new_callable=AsyncMock, side_effect=RuntimeError("db down")),
                patch.object(registry, "_get_org_override", new=AsyncMock(return_value=True)),
            ):
                assert await registry.resolve_flag("library_collection", org_id=uuid.uuid4()) is True
            assert registry.is_instance_available("library_collection") is True
        finally:
            registry._test_restore()  # type: ignore[attr-defined]

    async def test_unreadable_catalog_raises_on_strict_enforcement_path(self) -> None:
        registry = await self._registry()
        try:
            with (
                patch("farna.core.feature_flags._catalog_rows", new_callable=AsyncMock, side_effect=RuntimeError("db down")),
                pytest.raises(RuntimeError),
            ):
                await registry.resolve_flag("mcp_human_linked_hitl_authority", org_id=uuid.uuid4(), raise_on_error=True)
        finally:
            registry._test_restore()  # type: ignore[attr-defined]

    async def test_cancelled_catalog_refresh_propagates(self) -> None:
        registry = await self._registry()
        try:
            with (
                patch("farna.core.feature_flags._catalog_rows", new_callable=AsyncMock, side_effect=asyncio.CancelledError()),
                pytest.raises(asyncio.CancelledError),
            ):
                await registry.refresh_catalog_availability()
        finally:
            registry._test_restore()  # type: ignore[attr-defined]


class TestOrganisationPositions:
    """FAR-3345: three-position organisation enablement and the legacy mapping."""

    def test_legacy_boolean_maps_true_to_on_and_false_to_off(self) -> None:
        assert position_from_stored(True) == FLAG_POSITION_ON
        assert position_from_stored(False) == FLAG_POSITION_OFF

    def test_canonical_positions_pass_through(self) -> None:
        assert position_from_stored("off") == FLAG_POSITION_OFF
        assert position_from_stored("available") == FLAG_POSITION_AVAILABLE
        assert position_from_stored("on") == FLAG_POSITION_ON

    def test_junk_values_map_to_none(self) -> None:
        assert position_from_stored(1) is None
        assert position_from_stored(0) is None
        assert position_from_stored("yes") is None
        assert position_from_stored(None) is None

    def test_positions_reader_accepts_both_shapes_and_ignores_junk(self) -> None:
        positions = org_flag_positions_from_settings(
            {
                "feature_overrides": {
                    "legacy_true": True,
                    "legacy_false": False,
                    "available": "available",
                    "on": "on",
                    "off": "off",
                    "junk_int": 1,
                    "junk_text": "yes",
                }
            }
        )

        assert positions == {
            "legacy_true": "on",
            "legacy_false": "off",
            "available": "available",
            "on": "on",
            "off": "off",
        }

    def test_positions_reader_malformed_settings_is_empty(self) -> None:
        assert not org_flag_positions_from_settings(None)
        assert not org_flag_positions_from_settings("junk")
        assert not org_flag_positions_from_settings({"feature_overrides": ["x"]})

    def test_bool_reader_maps_available_and_on_true_off_false(self) -> None:
        assert feature_overrides_from_settings(
            {
                "feature_overrides": {
                    "available": "available",
                    "on": "on",
                    "off": "off",
                    "legacy_true": True,
                    "legacy_false": False,
                }
            }
        ) == {
            "available": True,
            "on": True,
            "off": False,
            "legacy_true": True,
            "legacy_false": False,
        }

    def test_available_position_is_allowed(self) -> None:
        """Available sets the server flag true; it is never a refusal."""
        assert flag_value_for_position("available") is True
        assert flag_value_for_position("on") is True
        assert flag_value_for_position("off") is False
        assert flag_value_for_position(None) is None

    def test_absent_entry_is_absent_from_positions_map(self) -> None:
        assert org_flag_positions_from_settings({"feature_overrides": {"other": "on"}}) == {"other": "on"}

    def test_resolver_accepts_position_strings_through_shared_helpers(self) -> None:
        registry = FeatureFlagRegistry(current_tier="community")
        flag = registry.get_flag("analytics_page")
        assert flag is not None

        available = resolve_flag_for_flag(flag, "available")
        assert available.active is True
        assert available.source == "organisation"

        off = resolve_flag_for_flag(flag, "off")
        assert off.active is False
        assert off.source == "organisation"

        plan_ctx = DbPlanContext(registry)
        from_plan = resolve_flag_for_plan(plan_ctx, "analytics_page", "available")
        assert from_plan.active is True
        assert from_plan.source == "organisation"

    def test_instance_kill_wins_over_available_and_off_positions(self) -> None:
        flag = FeatureFlag(
            name="analytics_page",
            description="Analytics",
            currently_active=False,
            instance_available=False,
        )
        for position in ("off", "available", "on"):
            resolution = resolve_flag_for_flag(flag, position)
            assert resolution.active is False
            assert resolution.source == "instance"


class TestOverrideDbLookupsPositions:
    """FAR-3345: the DB org-override lookup accepts canonical position strings."""

    async def _lookup(self, stored: object) -> object:
        registry = FeatureFlagRegistry()
        org = MagicMock(settings_json={"feature_overrides": {"sso": stored}})
        session = AsyncMock()
        begin_cm = MagicMock()
        begin_cm.__aenter__ = AsyncMock(return_value=None)
        begin_cm.__aexit__ = AsyncMock(return_value=False)
        session.begin = MagicMock(return_value=begin_cm)
        cm = MagicMock()
        cm.__aenter__ = AsyncMock(return_value=session)
        cm.__aexit__ = AsyncMock(return_value=False)
        async_session = MagicMock(return_value=cm)
        with (
            patch("farna.api.dependencies.get_or_create_engine", return_value=MagicMock()),
            patch("farna.settings.get_settings", return_value=MagicMock()),
            patch("sqlalchemy.ext.asyncio.AsyncSession", async_session),
            patch(
                "farna.db.crud.organisation.get_organisation",
                new_callable=AsyncMock,
                return_value=org,
            ),
        ):
            return await registry._get_org_override("sso", uuid.uuid4())

    async def test_available_position_resolves_true(self) -> None:
        assert await self._lookup("available") is True

    async def test_on_position_resolves_true(self) -> None:
        assert await self._lookup("on") is True

    async def test_off_position_resolves_false(self) -> None:
        assert await self._lookup("off") is False

    async def test_junk_position_is_absent(self) -> None:
        assert await self._lookup("yes") is None

    def test_coerce_org_override_accepts_both_shapes_and_ignores_junk(self) -> None:
        assert coerce_org_override(None) is None
        assert coerce_org_override(True) is True
        assert coerce_org_override(False) is False
        assert coerce_org_override("available") is True
        assert coerce_org_override("on") is True
        assert coerce_org_override("off") is False
        assert coerce_org_override("sometimes") is None


class TestAssistantCapabilityTiers:
    """FAR-3443: system-wide assistant capability tiers and Alpha reconciliation."""

    def test_tier_capability_catalogue_is_ordered_and_additive(self) -> None:
        assert not assistant_capability_list(ASSISTANT_CAPABILITY_TIER_DISABLED)
        assert assistant_capability_list(ASSISTANT_CAPABILITY_TIER_CHAT_ONLY) == [ASSISTANT_CAPABILITY_CHAT]
        assert assistant_capability_list(ASSISTANT_CAPABILITY_TIER_UI_READ) == [
            ASSISTANT_CAPABILITY_CHAT,
            ASSISTANT_CAPABILITY_UI_READ,
        ]
        assert assistant_capability_list(ASSISTANT_CAPABILITY_TIER_FULL) == [
            ASSISTANT_CAPABILITY_CHAT,
            ASSISTANT_CAPABILITY_UI_READ,
            ASSISTANT_CAPABILITY_EDIT,
        ]
        assert not assistant_capability_list("unknown")

    def test_stored_tier_parser_accepts_valid_and_fails_closed_on_junk(self) -> None:
        assert assistant_capability_tier_from_stored({"tier": "full"}) == "full"
        assert assistant_capability_tier_from_stored({"tier": " UI_READ "}) == "ui_read"
        assert assistant_capability_tier_from_stored("chat_only") == "chat_only"
        assert assistant_capability_tier_from_stored({"tier": "bogus"}) == "disabled"
        assert assistant_capability_tier_from_stored({}) == "disabled"
        assert assistant_capability_tier_from_stored(None) == "disabled"
        assert assistant_capability_tier_from_stored(123) == "disabled"

    def test_effective_tier_is_disabled_while_alpha_hard_disabled(self) -> None:
        assert effective_assistant_capability_tier("full") == "disabled"
        assert effective_assistant_capability_tier(None) == "disabled"

    def test_effective_tier_reads_stored_policy_after_hard_disable_lifted(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.core.feature_flags as ff

        monkeypatch.setattr(ff, "HARD_DISABLED_FLAGS", frozenset())
        assert effective_assistant_capability_tier("ui_read") == "ui_read"
        assert effective_assistant_capability_tier("bogus") == "disabled"

    def test_non_org_overridable_is_decoupled_from_hard_disabled(self) -> None:
        import farna.core.feature_flags as ff

        assert "assistant" in ff.NON_ORG_OVERRIDABLE_FLAGS
        assert ff.NON_ORG_OVERRIDABLE_FLAGS is not ff.HARD_DISABLED_FLAGS

    def test_plan_tier_uses_reported_tier_string(self) -> None:
        class _Plan:
            def assistant_capability_tier(self) -> str:
                return "ui_read"

            def feature_enabled(self, name: str) -> bool:
                return True

        plan = _Plan()
        assert assistant_capability_tier_for_plan(plan) == "ui_read"
        assert assistant_capabilities_for_plan(plan) == frozenset({ASSISTANT_CAPABILITY_CHAT, ASSISTANT_CAPABILITY_UI_READ})
        assert assistant_capability_enabled(plan, ASSISTANT_CAPABILITY_EDIT) is False

    def test_plan_tier_falls_back_to_feature_enabled_for_test_doubles(self) -> None:
        mock_plan = MagicMock()
        mock_plan.feature_enabled.return_value = True
        assert assistant_capability_tier_for_plan(mock_plan) == "chat_only"
        assert assistant_capability_enabled(mock_plan, ASSISTANT_CAPABILITY_CHAT) is True
        assert assistant_capability_enabled(mock_plan, ASSISTANT_CAPABILITY_UI_READ) is False
        assert assistant_capability_enabled(mock_plan, ASSISTANT_CAPABILITY_EDIT) is False

        disabled_plan = MagicMock()
        disabled_plan.feature_enabled.return_value = False
        assert assistant_capability_tier_for_plan(disabled_plan) == "disabled"
        assert assistant_capability_enabled(disabled_plan, ASSISTANT_CAPABILITY_CHAT) is False

    def test_plan_tier_fallback_handles_raising_or_non_string_tier_and_missing_feature(self) -> None:
        class _RaisingPlan:
            def assistant_capability_tier(self) -> str:
                raise RuntimeError("tier lookup failed")

            def feature_enabled(self, name: str) -> bool:
                return True

        class _InvalidStringPlan:
            def assistant_capability_tier(self) -> str:
                return "bogus"

            def feature_enabled(self, name: str) -> bool:
                return True

        class _BadTierPlan:
            def assistant_capability_tier(self) -> object:
                return object()

            def feature_enabled(self, name: str) -> bool:
                return False

        class _FeatureRaisesPlan:
            def feature_enabled(self, name: str) -> bool:
                raise RuntimeError("feature lookup failed")

        class _NoFeaturePlan:
            pass

        assert assistant_capability_tier_for_plan(_RaisingPlan()) == "disabled"
        assert assistant_capability_tier_for_plan(_InvalidStringPlan()) == "disabled"
        assert assistant_capability_tier_for_plan(_BadTierPlan()) == "disabled"
        assert assistant_capability_tier_for_plan(_FeatureRaisesPlan()) == "disabled"
        assert assistant_capability_tier_for_plan(_NoFeaturePlan()) == "disabled"

    def test_synchronous_plan_contexts_default_assistant_tier_to_disabled(self) -> None:
        assert CommunityTier().assistant_capability_tier() == "disabled"
        assert LicenseKeyTier(_license(features=["assistant"])).assistant_capability_tier() == "disabled"
        assert DbPlanContext(FeatureFlagRegistry()).assistant_capability_tier() == "disabled"

    async def test_registry_loads_stored_tier_from_system_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.core.feature_flags as ff

        monkeypatch.setattr(ff, "HARD_DISABLED_FLAGS", frozenset())

        def _session_for(value: object) -> AsyncMock:
            row = MagicMock()
            row.value = value
            result = MagicMock()
            result.scalar_one_or_none.return_value = row
            session = AsyncMock()
            session.execute = AsyncMock(return_value=result)
            return session

        registry = FeatureFlagRegistry()
        await registry._load_assistant_capability_tier(_session_for({"tier": "ui_read"}))
        assert registry.assistant_capability_tier() == "ui_read"
        assert registry.assistant_capability_enabled(ASSISTANT_CAPABILITY_UI_READ) is True
        assert registry.assistant_capability_enabled(ASSISTANT_CAPABILITY_EDIT) is False

        await registry._load_assistant_capability_tier(_session_for({"tier": "bogus"}))
        assert registry.assistant_capability_tier() == "disabled"

        no_row_session = AsyncMock()
        result = MagicMock()
        result.scalar_one_or_none.return_value = None
        no_row_session.execute = AsyncMock(return_value=result)
        await registry._load_assistant_capability_tier(no_row_session)
        assert registry.assistant_capability_tier() == "disabled"

    async def test_registry_load_from_db_reads_stored_assistant_policy(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import farna.core.feature_flags as ff

        monkeypatch.setattr(ff, "HARD_DISABLED_FLAGS", frozenset())
        row = MagicMock()
        row.value = {"tier": "ui_read"}
        result = MagicMock()
        result.scalar_one_or_none.return_value = row
        session = MagicMock()
        session.in_transaction = MagicMock(return_value=True)
        session.execute = AsyncMock(return_value=result)
        with (
            patch("farna.db.crud.tier_catalog.list_tiers", new_callable=AsyncMock, return_value=[]),
            patch("farna.db.crud.tier_catalog.list_feature_flags", new_callable=AsyncMock, return_value=[]),
        ):
            registry = FeatureFlagRegistry()
            await registry.load_from_db(session)
        assert registry.assistant_capability_tier() == "ui_read"

    async def test_registry_policy_read_failure_fails_closed_to_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.core.feature_flags as ff

        monkeypatch.setattr(ff, "HARD_DISABLED_FLAGS", frozenset())
        registry = FeatureFlagRegistry()
        session = AsyncMock()
        session.execute = AsyncMock(side_effect=RuntimeError("db down"))
        await registry._load_assistant_capability_tier(session)
        assert registry.assistant_capability_tier() == "disabled"

    async def test_registry_ignores_async_result_reader_double(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.core.feature_flags as ff

        monkeypatch.setattr(ff, "HARD_DISABLED_FLAGS", frozenset())
        registry = FeatureFlagRegistry()
        async_result = AsyncMock()
        session = AsyncMock()
        session.execute = AsyncMock(return_value=async_result)
        await registry._load_assistant_capability_tier(session)
        assert registry.assistant_capability_tier() == "disabled"

    def test_registry_hard_disable_wins_over_stored_tier(self) -> None:
        registry = FeatureFlagRegistry()
        registry._assistant_capability_tier = "full"
        registry._refresh()
        assert registry.get_flag("assistant") is not None
        assert registry.get_flag("assistant").currently_active is False
        assert registry.assistant_capability_tier() == "disabled"

    def test_registry_policy_tier_is_the_switch_after_lift(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.core.feature_flags as ff

        monkeypatch.setattr(ff, "HARD_DISABLED_FLAGS", frozenset())
        monkeypatch.setattr(ff, "DEFAULT_OFF_FLAGS", frozenset())
        registry = FeatureFlagRegistry()
        registry._assistant_capability_tier = "full"
        registry._refresh()
        assistant = registry.get_flag("assistant")
        assert assistant is not None
        assert assistant.currently_active is True

        registry._assistant_capability_tier = "chat_only"
        registry._refresh()
        assert assistant.currently_active is True
        assert registry.assistant_capability_enabled(ASSISTANT_CAPABILITY_EDIT) is False

        registry._assistant_capability_tier = "disabled"
        registry._refresh()
        assert assistant.currently_active is False

    def test_license_key_tier_hard_disable_hides_assistant_from_all_lists(self) -> None:
        tier = LicenseKeyTier(_license(features=["assistant"]))
        assert tier.feature_enabled("assistant") is False
        assert "assistant" not in {f.name for f in tier.list_enabled_features()}
        assert {f.name: f.currently_active for f in tier.list_all_features()}["assistant"] is False

    def test_license_key_tier_cannot_bypass_disabled_policy_tier(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import farna.core.feature_flags as ff

        monkeypatch.setattr(ff, "HARD_DISABLED_FLAGS", frozenset())
        monkeypatch.setattr(ff, "DEFAULT_OFF_FLAGS", frozenset())
        tier = LicenseKeyTier(_license(features=["assistant"]))
        assert tier.feature_enabled("assistant") is False
        assert "assistant" not in {f.name for f in tier.list_enabled_features()}
        by_name = {f.name: f.currently_active for f in tier.list_all_features()}
        assert by_name["assistant"] is False

        tier._registry._assistant_capability_tier = "full"
        tier._registry._refresh()
        assert tier.feature_enabled("assistant") is True
        assert "assistant" in {f.name for f in tier.list_enabled_features()}
        by_name = {f.name: f.currently_active for f in tier.list_all_features()}
        assert by_name["assistant"] is True

    def test_effective_flag_resolutions_forces_assistant_inactive_without_chat_capability(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import farna.core.feature_flags as ff

        monkeypatch.setattr(ff, "HARD_DISABLED_FLAGS", frozenset())

        class _PayloadPlan:
            def __init__(self, tier: str) -> None:
                self._tier = tier

            def assistant_capability_tier(self) -> str:
                return self._tier

            def feature_enabled(self, name: str) -> bool:
                return True

            def list_all_features(self) -> list[FeatureFlag]:
                return [FeatureFlag(name="assistant", description="Assistant", currently_active=True)]

        disabled = {flag.name: resolution.active for flag, resolution in effective_flag_resolutions(_PayloadPlan("disabled"))}
        assert disabled["assistant"] is False

        enabled = {flag.name: resolution.active for flag, resolution in effective_flag_resolutions(_PayloadPlan("chat_only"))}
        assert enabled["assistant"] is True
