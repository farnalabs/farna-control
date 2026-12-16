"""FAR-3137 — schema-v2 (upgrade-facing) release manifest fields.

Extends the signed-manifest contract: a newly built manifest carries the
upgrade-facing fields, the parser validates them, and a schema-v1 manifest still
verifies unchanged so an N-1 published release keeps working.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from farna.launcher.manifest import (
    _KEY_ID_CURRENT,
    LEGACY_MANIFEST_SCHEMA_VERSION,
    MANIFEST_SCHEMA_VERSION,
    ManifestSecurityError,
    build_release_manifest,
    sign_release_bytes,
    verify_manifest,
)


def _signed(body: dict[str, Any], *, key_hex: str) -> tuple[bytes, dict[str, str]]:
    payload = json.dumps(body, indent=2, sort_keys=True).encode("utf-8")
    signature = sign_release_bytes(payload, key_id=_KEY_ID_CURRENT, private_key_hex=key_hex)
    return payload, signature


def _v2_body(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "manifest_version": 2,
        "release": "bundle-v0.4.7",
        "platform": "linux-amd64",
        "generated_at": "c" * 40,
        "components": {"python": "3.12"},
        "artifacts": [{"name": "bundle.tar.gz", "sha256": "a" * 64, "version": "0.4.7"}],
        "latest_version": "0.4.7",
        "channel": "stable",
        "minimum_upgrade_from": "0.4.6",
        "release_date": "2026-12-10",
        "notes_url": "https://example.test/releases",
        "advisories": [
            {
                "identifier": "CVE-2026-0001",
                "severity": "high",
                "fixed_in": "0.4.8",
                "summary": "Example advisory.",
                "url": "https://example.test/advisory",
            }
        ],
    }
    body.update(overrides)
    return body


def test_v2_manifest_verifies_and_carries_all_upgrade_fields(test_trust_store: dict, test_signing_key_hex: str) -> None:
    payload, signature = _signed(_v2_body(), key_hex=test_signing_key_hex)
    verified = verify_manifest(payload, signature, trust_store=test_trust_store)

    assert verified.schema_version == MANIFEST_SCHEMA_VERSION
    assert verified.latest_version == "0.4.7"
    assert verified.channel == "stable"
    assert verified.minimum_upgrade_from == "0.4.6"
    assert verified.release_date == "2026-12-10"
    assert verified.notes_url == "https://example.test/releases"
    assert len(verified.advisories) == 1
    assert verified.advisories[0].identifier == "CVE-2026-0001"
    assert verified.advisories[0].severity == "high"
    assert verified.advisories[0].fixed_in == "0.4.8"


def test_v1_manifest_still_verifies(test_trust_store: dict, test_signing_key_hex: str) -> None:
    """Backwards compatibility: an N-1 published (v1) manifest is accepted."""
    body = {
        "manifest_version": 1,
        "release": "bundle-v0.4.6",
        "platform": "linux-amd64",
        "generated_at": "d" * 40,
        "components": {"python": "3.12"},
        "artifacts": [{"name": "bundle.tar.gz", "sha256": "b" * 64, "version": "0.4.6"}],
    }
    payload, signature = _signed(body, key_hex=test_signing_key_hex)
    verified = verify_manifest(payload, signature, trust_store=test_trust_store)

    assert verified.schema_version == LEGACY_MANIFEST_SCHEMA_VERSION
    assert verified.latest_version is None
    assert not verified.advisories


@pytest.mark.parametrize("missing_field", ["latest_version", "channel", "release_date", "notes_url", "advisories"])
def test_v2_missing_required_upgrade_field_refuses(missing_field: str, test_trust_store: dict, test_signing_key_hex: str) -> None:
    body = _v2_body()
    del body[missing_field]
    payload, signature = _signed(body, key_hex=test_signing_key_hex)
    with pytest.raises(ManifestSecurityError, match="missing upgrade field"):
        verify_manifest(payload, signature, trust_store=test_trust_store)


def test_v2_malformed_advisory_refuses(test_trust_store: dict, test_signing_key_hex: str) -> None:
    body = _v2_body(advisories=[{"identifier": "CVE-2026-0001", "severity": "high"}])
    payload, signature = _signed(body, key_hex=test_signing_key_hex)
    with pytest.raises(ManifestSecurityError, match="every advisory"):
        verify_manifest(payload, signature, trust_store=test_trust_store)


def test_minimum_upgrade_from_may_be_empty(test_trust_store: dict, test_signing_key_hex: str) -> None:
    payload, signature = _signed(_v2_body(minimum_upgrade_from=""), key_hex=test_signing_key_hex)
    verified = verify_manifest(payload, signature, trust_store=test_trust_store)
    assert not verified.minimum_upgrade_from


def test_unsupported_schema_version_still_refuses(test_trust_store: dict, test_signing_key_hex: str) -> None:
    payload, signature = _signed(_v2_body(manifest_version=99), key_hex=test_signing_key_hex)
    with pytest.raises(ManifestSecurityError, match="unsupported manifest_version"):
        verify_manifest(payload, signature, trust_store=test_trust_store)


def test_build_release_manifest_emits_v2_when_latest_version_supplied() -> None:
    body = build_release_manifest(
        release="bundle-v0.4.7",
        platform="linux-amd64",
        generated_at="c" * 40,
        components={"python": "3.12"},
        artifacts=[{"name": "bundle.tar.gz", "sha256": "a" * 64, "version": "0.4.7"}],
        latest_version="0.4.7",
        channel="stable",
        minimum_upgrade_from="0.4.6",
        release_date="2026-12-10",
        notes_url="https://example.test/releases",
        advisories=[],
    )
    assert body["manifest_version"] == MANIFEST_SCHEMA_VERSION
    assert body["latest_version"] == "0.4.7"
    assert body["channel"] == "stable"
    assert body["minimum_upgrade_from"] == "0.4.6"


@pytest.mark.parametrize("missing_field", ["release_date", "notes_url"])
def test_build_release_manifest_requires_v2_fields_when_latest_version_supplied(missing_field: str) -> None:
    """A v2 manifest this module's own verifier would reject must not be built."""
    kwargs: dict[str, Any] = {
        "release": "bundle-v0.4.7",
        "platform": "linux-amd64",
        "generated_at": "c" * 40,
        "components": {"python": "3.12"},
        "artifacts": [{"name": "bundle.tar.gz", "sha256": "a" * 64, "version": "0.4.7"}],
        "latest_version": "0.4.7",
        "release_date": "2026-12-10",
        "notes_url": "https://example.test/releases",
    }
    kwargs[missing_field] = ""
    with pytest.raises(ValueError, match=missing_field):
        build_release_manifest(**kwargs)


def test_build_release_manifest_emits_v1_without_latest_version() -> None:
    """An older caller that passes no upgrade metadata still builds a v1 manifest."""
    body = build_release_manifest(
        release="bundle-v0.4.6",
        platform="linux-amd64",
        generated_at="d" * 40,
        components={"python": "3.12"},
        artifacts=[{"name": "bundle.tar.gz", "sha256": "b" * 64, "version": "0.4.6"}],
    )
    assert body["manifest_version"] == LEGACY_MANIFEST_SCHEMA_VERSION
    assert "latest_version" not in body


def test_v2_empty_required_string_refuses(test_trust_store: dict, test_signing_key_hex: str) -> None:
    payload, signature = _signed(_v2_body(latest_version=""), key_hex=test_signing_key_hex)
    with pytest.raises(ManifestSecurityError, match="latest_version"):
        verify_manifest(payload, signature, trust_store=test_trust_store)


def test_v2_non_string_floor_refuses(test_trust_store: dict, test_signing_key_hex: str) -> None:
    payload, signature = _signed(_v2_body(minimum_upgrade_from=123), key_hex=test_signing_key_hex)
    with pytest.raises(ManifestSecurityError, match="minimum_upgrade_from"):
        verify_manifest(payload, signature, trust_store=test_trust_store)


def test_v2_non_list_advisories_refuses(test_trust_store: dict, test_signing_key_hex: str) -> None:
    payload, signature = _signed(_v2_body(advisories={"identifier": "x"}), key_hex=test_signing_key_hex)
    with pytest.raises(ManifestSecurityError, match="advisories"):
        verify_manifest(payload, signature, trust_store=test_trust_store)


def test_v2_non_string_advisory_url_refuses(test_trust_store: dict, test_signing_key_hex: str) -> None:
    payload, signature = _signed(_v2_body(advisories=[{"identifier": "x", "severity": "high", "fixed_in": "0.4.8", "summary": "s", "url": 5}]), key_hex=test_signing_key_hex)
    with pytest.raises(ManifestSecurityError, match="url"):
        verify_manifest(payload, signature, trust_store=test_trust_store)


def test_build_release_manifest_carries_supplied_advisories() -> None:
    advisory = {"identifier": "CVE-1", "severity": "high", "fixed_in": "0.4.8", "summary": "s", "url": "u"}
    body = build_release_manifest(
        release="bundle-v0.4.7",
        platform="linux-amd64",
        generated_at="c" * 40,
        components={"python": "3.12"},
        artifacts=[{"name": "bundle.tar.gz", "sha256": "a" * 64, "version": "0.4.7"}],
        latest_version="0.4.7",
        release_date="2026-12-10",
        notes_url="https://example.test/releases",
        advisories=[advisory],
    )
    assert body["advisories"] == [advisory]
