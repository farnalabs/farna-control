"""FAR-2935 — the baseline is captured at install for the right entry only.

Only the edges are faked (pin resolution, persistence, the import engine and the
baseline write itself); the config freeze and the install wiring are the real
code an operator's install runs. The DB proof that a baseline needs a real human
owner lives in ``test_licence_gate_persistence.py``.
"""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core.library_service import _seed_data
from farna.core.library_service import install as install_mod
from farna.core.library_service.install import CollectionInstallError, install_collection
from farna.core.licence_gate import content
from farna.core.licence_gate.baseline import BaselineError
from farna.core.licence_gate.policy import default_policy

_ORG_ID = uuid.UUID("00000000-0000-0000-0000-0000000000e1")
_USER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000e2")

_PIN_KEYS = (
    ("agent", content.AGENT_SLUG),
    ("pipeline_template", content.PIPELINE_SLUG),
)


def _collection(slug: str = content.COLLECTION_SLUG) -> Any:
    return install_mod._clone_builtin(_seed_data._BUILTIN_BY_SLUG[("library_collection", slug)])


def _pins() -> list[Any]:
    return [_seed_data._BUILTIN_BY_SLUG[key] for key in _PIN_KEYS]


async def _run_install(collection: Any, baseline: dict[str, Any] | None, *, capture_error: Exception | None = None) -> Any:
    pins_by_slug = {pin.slug: pin for pin in _pins()}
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
        patch.object(
            install_mod,
            "capture_baseline",
            new=AsyncMock(side_effect=capture_error) if capture_error is not None else AsyncMock(),
        ) as captured,
    ):
        result = await install_collection(
            session,
            org_id=_ORG_ID,
            created_by=_USER_ID,
            collection_id=collection.id,
            licence_gate_baseline=baseline,
        )
        return result.install, captured


_MANIFESTS = {"requirements.txt": "package==1.0.0\n"}


class TestSeedEntry:
    def test_the_collection_is_published_and_installable(self) -> None:
        collection = _collection()

        assert collection.primitive_type == "library_collection"
        assert collection.status == "published"

    def test_the_collection_ships_the_versioned_policy_and_baseline_contract(self) -> None:
        collection = _collection()

        assert collection.content_json["policy"]["policy_version"] == default_policy().version
        assert content.entry_declares_licence_gate_baseline(collection.content_json)
        assert collection.content_json[content.INSTALL_CONFIG_KEY]["requires_explicit_acceptance"] is True


class TestFreezeAndWiring:
    def test_a_declined_baseline_freezes_to_nothing(self) -> None:
        frozen = install_mod._freeze_licence_gate_baseline(_collection(), {"accepted": False, "manifests": _MANIFESTS})

        assert frozen is None

    def test_an_explicit_acceptance_freezes_the_scan_findings(self) -> None:
        frozen = install_mod._freeze_licence_gate_baseline(
            _collection(),
            {"accepted": True, "manifests": _MANIFESTS, "licence_inventory": {"package": "AGPL-3.0"}, "reason": "reviewed"},
        )

        assert frozen is not None
        assert [finding.package_name for finding in frozen.findings] == ["package"]

    def test_a_baseline_on_a_non_gate_entry_is_refused(self) -> None:
        with pytest.raises(CollectionInstallError, match="does not declare"):
            install_mod._freeze_licence_gate_baseline(_collection("license-checker"), {"accepted": True, "manifests": _MANIFESTS})

    def test_a_malformed_manifest_refuses_before_the_baseline(self) -> None:
        with pytest.raises(CollectionInstallError, match="could not scan"):
            install_mod._freeze_licence_gate_baseline(
                _collection(),
                {"accepted": True, "manifests": {"package.json": "{not json"}, "reason": "reviewed"},
            )

    def test_a_baseline_without_a_reason_is_refused(self) -> None:
        with pytest.raises(CollectionInstallError, match="reason"):
            install_mod._freeze_licence_gate_baseline(
                _collection(),
                {"accepted": True, "manifests": _MANIFESTS, "reason": "   "},
            )

    def test_a_non_object_baseline_config_is_refused(self) -> None:
        with pytest.raises(CollectionInstallError, match="must be an object"):
            install_mod._freeze_licence_gate_baseline(_collection(), ["not", "a", "mapping"])

    def test_a_baseline_without_manifests_is_refused(self) -> None:
        with pytest.raises(CollectionInstallError, match="non-empty 'manifests'"):
            install_mod._freeze_licence_gate_baseline(_collection(), {"accepted": True, "reason": "reviewed"})

    def test_baseline_manifest_values_must_be_text(self) -> None:
        with pytest.raises(CollectionInstallError, match="path strings to file text strings"):
            install_mod._freeze_licence_gate_baseline(
                _collection(),
                {"accepted": True, "manifests": {"package.json": 1}, "reason": "reviewed"},
            )

    def test_baseline_manifest_paths_must_be_text(self) -> None:
        with pytest.raises(CollectionInstallError, match="path strings to file text strings"):
            install_mod._freeze_licence_gate_baseline(
                _collection(),
                {"accepted": True, "manifests": {1: "text"}, "reason": "reviewed"},
            )

    def test_baseline_licence_inventory_must_be_a_string_mapping(self) -> None:
        with pytest.raises(CollectionInstallError, match="licence_inventory"):
            install_mod._freeze_licence_gate_baseline(
                _collection(),
                {"accepted": True, "manifests": _MANIFESTS, "licence_inventory": {"pkg": 1}, "reason": "reviewed"},
            )

    def test_baseline_licence_inventory_must_be_a_mapping(self) -> None:
        with pytest.raises(CollectionInstallError, match="licence_inventory"):
            install_mod._freeze_licence_gate_baseline(
                _collection(),
                {"accepted": True, "manifests": _MANIFESTS, "licence_inventory": ["pkg"], "reason": "reviewed"},
            )

    def test_baseline_expiry_must_be_a_datetime(self) -> None:
        with pytest.raises(CollectionInstallError, match="expires_at"):
            install_mod._freeze_licence_gate_baseline(
                _collection(),
                {"accepted": True, "manifests": _MANIFESTS, "reason": "reviewed", "expires_at": "tomorrow"},
            )

    def test_an_explicit_expiry_is_frozen(self) -> None:
        from datetime import UTC, datetime

        expiry = datetime(2027, 1, 1, tzinfo=UTC)

        frozen = install_mod._freeze_licence_gate_baseline(
            _collection(),
            {"accepted": True, "manifests": _MANIFESTS, "reason": "reviewed", "expires_at": expiry},
        )

        assert frozen is not None
        assert frozen.expires_at == expiry


class TestInstallCapturesBaseline:
    async def test_an_accepted_baseline_is_written_by_the_real_install_body(self) -> None:
        install, captured = await _run_install(
            _collection(),
            {"accepted": True, "manifests": _MANIFESTS, "licence_inventory": {"package": "AGPL-3.0"}, "reason": "reviewed at install"},
        )

        captured.assert_awaited_once()
        kwargs = captured.await_args.kwargs
        assert kwargs["accepted"] is True
        assert kwargs["install_id"] == install.install_id
        assert kwargs["reason"] == "reviewed at install"
        assert [finding.package_name for finding in kwargs["findings"]] == ["package"]

    async def test_no_baseline_is_written_when_the_operator_declines(self) -> None:
        _install, captured = await _run_install(_collection(), {"accepted": False, "manifests": _MANIFESTS})

        captured.assert_not_awaited()

    async def test_no_baseline_is_written_when_none_is_supplied(self) -> None:
        _install, captured = await _run_install(_collection(), None)

        captured.assert_not_awaited()

    async def test_a_refused_baseline_fails_the_install(self) -> None:
        with pytest.raises(CollectionInstallError, match="not recorded"):
            await _run_install(
                _collection(),
                {"accepted": True, "manifests": _MANIFESTS, "reason": "reviewed"},
                capture_error=BaselineError("no owner"),
            )
