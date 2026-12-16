"""Shared helpers for the version-notification update-check tests (FAR-3137).

Not a test module (no ``test_`` prefix), so pytest does not collect it. Provides
a throwaway ed25519 keypair, helpers to build + sign schema-v1/v2 release
manifests, and an in-memory ``UpdateCheckStore`` fake.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from farna.core.update_check.models import PersistedCheckResult, UpdateCheckConfig

TEST_KEY_ID = "test-key"


def generate_keypair() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def trust_store_for(signing_key: Ed25519PrivateKey) -> dict[str, Ed25519PublicKey]:
    return {TEST_KEY_ID: signing_key.public_key()}


def sign_bytes(payload: bytes, signing_key: Ed25519PrivateKey) -> dict[str, str]:
    return {"key_id": TEST_KEY_ID, "signature": signing_key.sign(payload).hex()}


def advisory(*, identifier: str = "CVE-2026-0001", severity: str = "high", fixed_in: str = "0.4.8", summary: str = "Example advisory.", url: str = "https://example.test/advisory") -> dict[str, str]:
    return {"identifier": identifier, "severity": severity, "fixed_in": fixed_in, "summary": summary, "url": url}


def v2_manifest_body(
    *,
    latest_version: str = "0.4.7",
    artifact_name: str = "farna-control-bundle.tar.gz",
    artifact_bytes: bytes = b"bundle-bytes",
    advisories: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    return {
        "manifest_version": 2,
        "release": f"bundle-v{latest_version}",
        "platform": "linux-amd64",
        "generated_at": "c" * 40,
        "components": {"python": "3.12"},
        "artifacts": [{"name": artifact_name, "sha256": hashlib.sha256(artifact_bytes).hexdigest(), "version": latest_version}],
        "latest_version": latest_version,
        "channel": "stable",
        "minimum_upgrade_from": "",
        "release_date": "2026-12-10",
        "notes_url": "https://example.test/releases",
        "advisories": list(advisories or []),
    }


def v1_manifest_body(*, version: str = "0.4.6", artifact_name: str = "farna-control-bundle.tar.gz", artifact_bytes: bytes = b"bundle-bytes") -> dict[str, Any]:
    return {
        "manifest_version": 1,
        "release": f"bundle-v{version}",
        "platform": "linux-amd64",
        "generated_at": "d" * 40,
        "components": {"python": "3.12"},
        "artifacts": [{"name": artifact_name, "sha256": hashlib.sha256(artifact_bytes).hexdigest(), "version": version}],
    }


def canonical_bytes(body: dict[str, Any]) -> bytes:
    return json.dumps(body, indent=2, sort_keys=True).encode("utf-8")


class DictStore:
    """An in-memory ``UpdateCheckStore`` that records writes.

    Share one instance (or its backing dict) across service instances to prove
    the last result survives a fresh service.
    """

    def __init__(self, *, config: UpdateCheckConfig | None = None, last_result: PersistedCheckResult | None = None) -> None:
        self._config = config
        self._last_result = last_result
        self.config_writes: list[UpdateCheckConfig] = []
        self.result_writes: list[PersistedCheckResult] = []

    async def get_config(self) -> UpdateCheckConfig | None:
        return self._config

    async def set_config(self, config: UpdateCheckConfig) -> None:
        self._config = config
        self.config_writes.append(config)

    async def get_last_result(self) -> PersistedCheckResult | None:
        return self._last_result

    async def set_last_result(self, result: PersistedCheckResult) -> None:
        self._last_result = result
        self.result_writes.append(result)
