"""FAR-3540 — the support-bundle licence readout applies the parked gate.

``resolve_licence`` must resolve the licence through the shared ladder
(``resolve_effective_license(settings, None)``) so a signed key carrying a
FUTURE ``starts_at`` is treated as not yet active, exactly as the plan gate
treats it. Real signed keys, hermetic keypair per test.
"""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

import farna.core.license as license_module
import farna.support.bundle as bundle
import tests.unit.support.conftest as support_conftest
from farna.core.license import LicenseData, clear_license, get_license, store_license, verify_license_key

_ACTIVE_EXPIRY = "2999-01-01T00:00:00+00:00"
_PRIOR_CONFIGURED_PUBLIC_KEY = "22" * 32
_PRIOR_ACTIVE = LicenseData(
    tier="team",
    features=["sso"],
    expires_at=_ACTIVE_EXPIRY,
    org_id="org-prior-active",
    raw_payload={},
    raw_key="prior-active",
)
_PRIOR_PARKED = LicenseData(
    tier="team",
    features=["sso"],
    expires_at=_ACTIVE_EXPIRY,
    org_id="org-prior-parked",
    raw_payload={},
    raw_key="prior-parked",
)


def _payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "tier": "team",
        "features": ["sso", "audit_viewer"],
        "expires_at": _ACTIVE_EXPIRY,
        "org_id": "org-support-bundle",
        "licence_id": "lic_support_1",
    }
    payload.update(overrides)
    return payload


def test_resolve_licence_excludes_a_parked_env_licence_key(
    licence_signer: Callable[[dict[str, Any]], str],
) -> None:
    key = licence_signer(_payload(starts_at="2099-01-01T00:00:00+00:00"))
    # The key verifies, but its signed start is in the future: the shared
    # ladder treats it as not yet active.
    assert verify_license_key(key) is not None
    assert get_license() is None

    payload = bundle.resolve_licence(SimpleNamespace(license_key=key))

    assert payload["tier"] == "community"
    assert payload["state"] == "none"
    assert payload["licence_id"] is None
    assert not payload["features"]


def test_build_licence_text_does_not_advertise_a_parked_env_key(
    licence_signer: Callable[[dict[str, Any]], str],
) -> None:
    key = licence_signer(_payload(starts_at="2099-01-01T00:00:00+00:00"))

    text = bundle.build_licence_text(SimpleNamespace(license_key=key))

    assert "tier: community" in text
    assert "state: none" in text
    assert "licence_id: (none)" in text


def test_resolve_licence_reports_a_current_env_licence_key_as_active(
    licence_signer: Callable[[dict[str, Any]], str],
) -> None:
    key = licence_signer(_payload())

    payload = bundle.resolve_licence(SimpleNamespace(license_key=key))

    assert payload["tier"] == "team"
    assert payload["state"] == "active"
    assert payload["licence_id"] == "lic_support_1"
    assert payload["features"] == ["sso", "audit_viewer"]


def test_resolve_licence_reports_no_key_as_unlicensed() -> None:
    clear_license()

    payload = bundle.resolve_licence(SimpleNamespace(license_key=""))

    assert payload["tier"] == "community"
    assert payload["state"] == "none"
    assert payload["expires_at"] is None
    assert payload["licence_id"] is None
    assert not payload["features"]


def test_resolve_licence_keeps_an_active_stored_licence(
    licence_signer: Callable[[dict[str, Any]], str],
) -> None:
    key = licence_signer(_payload())
    data = verify_license_key(key)
    assert data is not None
    store_license(key, data)

    payload = bundle.resolve_licence(None)

    assert payload["tier"] == "team"
    assert payload["state"] == "active"
    assert payload["licence_id"] == "lic_support_1"


def test_resolve_licence_ignores_a_parked_stored_successor(
    licence_signer: Callable[[dict[str, Any]], str],
) -> None:
    key = licence_signer(_payload(starts_at="2099-01-01T00:00:00+00:00"))
    data = verify_license_key(key)
    assert data is not None
    store_license(key, data)

    payload = bundle.resolve_licence(None)

    assert payload["tier"] == "community"
    assert payload["state"] == "none"
    assert payload["licence_id"] is None
    assert not payload["features"]


def test_licence_signer_fixture_restores_prior_licence_state() -> None:
    original_configured = license_module._configured_public_key_hex
    original_current = license_module._current_license
    original_parked = license_module._parked_successor
    license_module._configured_public_key_hex = _PRIOR_CONFIGURED_PUBLIC_KEY
    license_module._current_license = _PRIOR_ACTIVE
    license_module._parked_successor = _PRIOR_PARKED
    try:
        signer_gen = support_conftest.licence_signer.__wrapped__()
        signer = next(signer_gen)
        assert callable(signer)
        assert license_module._configured_public_key_hex != _PRIOR_CONFIGURED_PUBLIC_KEY
        assert license_module._current_license is None
        assert license_module._parked_successor is None
        with pytest.raises(StopIteration):
            next(signer_gen)
        assert license_module._configured_public_key_hex == _PRIOR_CONFIGURED_PUBLIC_KEY
        assert license_module._current_license is _PRIOR_ACTIVE
        assert license_module._parked_successor is _PRIOR_PARKED
    finally:
        license_module._configured_public_key_hex = original_configured
        license_module._current_license = original_current
        license_module._parked_successor = original_parked
