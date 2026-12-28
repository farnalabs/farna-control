"""FAR-3137 / FAR-3579 — the opt-in update-check service.

Covers the egress ceiling contract (env false = zero HTTP clients even with a
stored config; env true = one bare GET for a manual run regardless of the
automatic-check toggle), manifest verification (fail closed on tamper/unsigned),
advisories, schema compatibility, persistence across a fresh service, and
air-gapped import.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx
import pytest

from farna.core.update_check import service as service_module
from farna.core.update_check.models import STATUS_DISABLED, STATUS_UNKNOWN, STATUS_UPDATE_AVAILABLE, UpdateCheckConfig
from farna.core.update_check.service import (
    UpdateCheckEgressDisabledError,
    UpdateCheckService,
    UpdateCheckVerificationError,
)
from farna.settings import Settings
from tests.unit.core.update_check.helpers import (
    DictStore,
    advisory,
    canonical_bytes,
    generate_keypair,
    sign_bytes,
    trust_store_for,
    v1_manifest_body,
    v2_manifest_body,
)

_FEED_URL = "https://mirror.internal.example/farna-control/feed.json"


def _settings(*, egress_allowed: bool, feed_url: str = _FEED_URL) -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key="a" * 32,
        fernet_key="a" * 32,
        update_check_egress_allowed=egress_allowed,
        update_check_feed_url=feed_url,
    )


def _factory(handler: Callable[[httpx.Request], httpx.Response]) -> Callable[[], httpx.AsyncClient]:
    transport = httpx.MockTransport(handler)
    return lambda: httpx.AsyncClient(transport=transport)


def _envelope(payload: bytes, signature: dict[str, str]) -> dict[str, object]:
    return {"manifest": payload.decode("utf-8"), "signature": signature}


def _signed_v2(*, advisories: list[dict[str, str]] | None = None, latest_version: str = "0.4.7") -> tuple[bytes, dict[str, str]]:
    key = generate_keypair()
    body = v2_manifest_body(latest_version=latest_version, advisories=advisories)
    payload = canonical_bytes(body)
    return payload, sign_bytes(payload, key)


@pytest.mark.asyncio
async def test_egress_false_stored_auto_true_constructs_no_client_for_status_or_run() -> None:
    def exploding_factory() -> httpx.AsyncClient:
        raise AssertionError("no HTTP client may be constructed while egress is disallowed")

    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url=_FEED_URL))
    service = UpdateCheckService(settings=_settings(egress_allowed=False), http_client_factory=exploding_factory)

    status = await service.get_status(store, running_version="0.4.6")

    assert status.egress_allowed is False
    assert status.auto_check_enabled is True
    assert status.state == STATUS_DISABLED
    assert status.latest_version is None
    assert status.update_available is None
    assert "FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED" in status.message
    assert not store.result_writes

    with pytest.raises(UpdateCheckEgressDisabledError, match="FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED"):
        await service.run_check(store, running_version="0.4.6")
    assert not store.result_writes


@pytest.mark.asyncio
async def test_egress_false_status_never_implies_up_to_date_even_after_a_prior_success() -> None:
    key = generate_keypair()
    body = v2_manifest_body(latest_version="0.4.7")
    payload = canonical_bytes(body)
    good = _envelope(payload, sign_bytes(payload, key))

    # First run with egress allowed to persist a verified latest.
    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url=_FEED_URL))
    on_service = UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key), http_client_factory=_factory(lambda _r: httpx.Response(200, json=good)))
    await on_service.run_check(store, running_version="0.4.6")

    # Now the operator sets the environment ceiling false while the stored
    # automatic-check toggle stays true: status must say disabled, not up_to_date.
    off_service = UpdateCheckService(settings=_settings(egress_allowed=False))
    status = await off_service.get_status(store, running_version="0.4.7")

    assert status.egress_allowed is False
    assert status.auto_check_enabled is True
    assert status.state == STATUS_DISABLED
    assert status.latest_version is None
    assert status.update_available is None
    assert "FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED" in status.message


@pytest.mark.asyncio
async def test_manual_run_fetches_when_egress_allowed_even_if_auto_toggle_is_off() -> None:
    key = generate_keypair()
    payload = canonical_bytes(v2_manifest_body())
    signature = sign_bytes(payload, key)
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=_envelope(payload, signature))

    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=False, feed_url=_FEED_URL))
    service = UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key), http_client_factory=_factory(handler))

    status = await service.run_check(store, running_version="0.4.6")

    assert len(captured) == 1
    assert status.egress_allowed is True
    assert status.auto_check_enabled is False
    assert status.state == STATUS_UPDATE_AVAILABLE
    assert len(store.result_writes) == 1


@pytest.mark.asyncio
async def test_enabled_request_is_a_bare_get_to_the_configured_mirror() -> None:
    key = generate_keypair()
    body = v2_manifest_body()
    payload = canonical_bytes(body)
    signature = sign_bytes(payload, key)
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json=_envelope(payload, signature))

    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url=_FEED_URL))
    service = UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key), http_client_factory=_factory(handler))
    status = await service.run_check(store, running_version="0.4.6")

    assert status.state == STATUS_UPDATE_AVAILABLE
    assert len(captured) == 1
    request = captured[0]
    assert request.method == "GET"
    assert str(request.url) == _FEED_URL
    assert not request.url.query
    assert not request.content
    header_names = {name.lower() for name in request.headers}
    assert "authorization" not in header_names
    assert not any(name.startswith("x-") for name in header_names)


@pytest.mark.asyncio
async def test_tampered_feed_manifest_is_rejected() -> None:
    key = generate_keypair()
    body = v2_manifest_body()
    payload = canonical_bytes(body)
    signature = sign_bytes(payload, key)
    tampered = payload.replace(b"0.4.7", b"9.9.9", 1)

    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url=_FEED_URL))
    service = UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key), http_client_factory=_factory(lambda _r: httpx.Response(200, json=_envelope(tampered, signature))))
    status = await service.run_check(store, running_version="0.4.6")

    assert status.state == STATUS_UNKNOWN
    assert status.latest_version is None
    assert status.last_check_result == "failed"
    assert status.last_check_error is not None
    assert "rejected" in status.last_check_error


@pytest.mark.asyncio
async def test_unsigned_feed_manifest_is_rejected() -> None:
    payload = canonical_bytes(v2_manifest_body())
    unknown_key_signature = {"key_id": "rogue-not-in-store", "signature": "0" * 128}

    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url=_FEED_URL))
    # Empty trust store: fail closed regardless of the signature.
    service = UpdateCheckService(settings=_settings(egress_allowed=True), trust_store={}, http_client_factory=_factory(lambda _r: httpx.Response(200, json=_envelope(payload, unknown_key_signature))))
    status = await service.run_check(store, running_version="0.4.6")

    assert status.state == STATUS_UNKNOWN
    assert status.latest_version is None
    assert status.last_check_result == "failed"


@pytest.mark.asyncio
async def test_advisories_surface_and_older_version_is_affected() -> None:
    key = generate_keypair()
    body = v2_manifest_body(advisories=[advisory(fixed_in="0.4.8", severity="critical", identifier="CVE-2026-9999")])
    payload = canonical_bytes(body)
    signature = sign_bytes(payload, key)

    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url=_FEED_URL))
    service = UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key), http_client_factory=_factory(lambda _r: httpx.Response(200, json=_envelope(payload, signature))))

    older = await service.run_check(store, running_version="0.4.6")
    assert older.advisories[0].identifier == "CVE-2026-9999"
    assert older.advisories[0].severity == "critical"
    assert older.advisories[0].fixed_in == "0.4.8"
    assert older.advisories[0].affected is True

    patched = await service.get_status(store, running_version="0.4.8")
    assert patched.advisories[0].affected is False


@pytest.mark.asyncio
async def test_schema_v1_manifest_still_verifies_through_the_service() -> None:
    key = generate_keypair()
    payload = canonical_bytes(v1_manifest_body(version="0.4.6"))
    signature = sign_bytes(payload, key)

    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url=_FEED_URL))
    service = UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key), http_client_factory=_factory(lambda _r: httpx.Response(200, json=_envelope(payload, signature))))
    status = await service.run_check(store, running_version="0.4.6")

    # A v1 manifest verifies (no rejection), but carries no latest_version.
    assert status.last_check_result == "ok"
    assert status.latest_version is None
    assert status.state == STATUS_UNKNOWN


@pytest.mark.asyncio
async def test_persistence_survives_a_fresh_service_instance() -> None:
    key = generate_keypair()
    payload = canonical_bytes(v2_manifest_body(latest_version="0.4.7"))
    signature = sign_bytes(payload, key)
    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url=_FEED_URL))

    first = UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key), http_client_factory=_factory(lambda _r: httpx.Response(200, json=_envelope(payload, signature))))
    await first.run_check(store, running_version="0.4.6")

    # A brand-new service reads the persisted result from the same store.
    second = UpdateCheckService(settings=_settings(egress_allowed=True))
    status = await second.get_status(store, running_version="0.4.6")

    assert status.latest_version == "0.4.7"
    assert status.state == STATUS_UPDATE_AVAILABLE
    assert status.last_check_at is not None


@pytest.mark.asyncio
async def test_enabled_without_feed_url_fails_without_constructing_a_client() -> None:
    def exploding_factory() -> httpx.AsyncClient:
        raise AssertionError("no HTTP client may be constructed without a feed URL")

    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url=""))
    service = UpdateCheckService(settings=_settings(egress_allowed=True, feed_url=""), http_client_factory=exploding_factory)
    status = await service.run_check(store, running_version="0.4.6")

    assert status.state == STATUS_UNKNOWN
    assert status.last_check_result == "failed"
    assert status.last_check_error is not None
    assert "no feed URL" in status.last_check_error


@pytest.mark.asyncio
async def test_import_valid_manifest_with_matching_artifacts() -> None:
    key = generate_keypair()
    artifact_bytes = b"the released bundle bytes"
    body = v2_manifest_body(artifact_name="bundle.tar.gz", artifact_bytes=artifact_bytes)
    payload = canonical_bytes(body)
    signature = sign_bytes(payload, key)

    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url=_FEED_URL))
    service = UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key))
    status = await service.import_manifest(
        store,
        manifest_bytes=payload,
        signature=signature,
        artifacts={"bundle.tar.gz": artifact_bytes},
        running_version="0.4.6",
    )

    assert status.latest_version == "0.4.7"
    assert status.state == STATUS_UPDATE_AVAILABLE
    assert store.result_writes[-1].source == "file"


@pytest.mark.asyncio
async def test_import_rejects_an_artifact_that_does_not_match_the_digest() -> None:
    key = generate_keypair()
    body = v2_manifest_body(artifact_name="bundle.tar.gz", artifact_bytes=b"the real bytes")
    payload = canonical_bytes(body)
    signature = sign_bytes(payload, key)

    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url=_FEED_URL))
    service = UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key))
    with pytest.raises(UpdateCheckVerificationError, match="sha256 MISMATCH"):
        await service.import_manifest(
            store,
            manifest_bytes=payload,
            signature=signature,
            artifacts={"bundle.tar.gz": b"tampered bytes"},
            running_version="0.4.6",
        )
    assert not store.result_writes


@pytest.mark.asyncio
async def test_import_rejects_a_tampered_manifest() -> None:
    key = generate_keypair()
    payload = canonical_bytes(v2_manifest_body())
    signature = sign_bytes(payload, key)
    tampered = payload.replace(b"0.4.7", b"9.9.9", 1)

    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url=_FEED_URL))
    service = UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key))
    with pytest.raises(UpdateCheckVerificationError):
        await service.import_manifest(store, manifest_bytes=tampered, signature=signature, running_version="0.4.6")


def test_signature_from_a_different_key_is_not_accepted() -> None:
    """A manifest signed by a key outside the trust anchor is rejected."""
    signing_key = generate_keypair()
    other_key = generate_keypair()
    payload = canonical_bytes(v2_manifest_body())
    signature = sign_bytes(payload, other_key)

    service = UpdateCheckService(settings=_settings(egress_allowed=False), trust_store=trust_store_for(signing_key))
    with pytest.raises(UpdateCheckVerificationError, match="FAILED to verify"):
        service.verify_feed_envelope(json.loads(json.dumps(_envelope(payload, signature))))


@pytest.mark.asyncio
async def test_enabled_reports_up_to_date_when_running_is_current() -> None:
    key = generate_keypair()
    payload = canonical_bytes(v2_manifest_body(latest_version="0.4.7"))
    signature = sign_bytes(payload, key)
    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url=_FEED_URL))
    service = UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key), http_client_factory=_factory(lambda _r: httpx.Response(200, json=_envelope(payload, signature))))

    status = await service.run_check(store, running_version="0.4.7")

    assert status.state == "up_to_date"
    assert status.update_available is False


@pytest.mark.asyncio
async def test_uncomparable_latest_version_reports_unknown() -> None:
    key = generate_keypair()
    payload = canonical_bytes(v2_manifest_body(latest_version="0.4.7-rc1"))
    signature = sign_bytes(payload, key)
    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url=_FEED_URL))
    service = UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key), http_client_factory=_factory(lambda _r: httpx.Response(200, json=_envelope(payload, signature))))

    status = await service.run_check(store, running_version="0.4.6")

    assert status.state == STATUS_UNKNOWN
    assert status.latest_version == "0.4.7-rc1"
    assert status.update_available is None


@pytest.mark.asyncio
async def test_feed_http_error_is_recorded_as_failed() -> None:
    key = generate_keypair()
    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url=_FEED_URL))
    service = UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key), http_client_factory=_factory(lambda _r: httpx.Response(503)))

    status = await service.run_check(store, running_version="0.4.6")

    assert status.last_check_result == "failed"
    assert status.last_check_error is not None
    assert "feed request failed" in status.last_check_error


@pytest.mark.asyncio
async def test_feed_invalid_json_is_recorded_as_failed() -> None:
    key = generate_keypair()
    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url=_FEED_URL))
    service = UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key), http_client_factory=_factory(lambda _r: httpx.Response(200, content=b"not-json")))

    status = await service.run_check(store, running_version="0.4.6")

    assert status.last_check_result == "failed"
    assert status.last_check_error is not None
    assert "invalid JSON" in status.last_check_error


@pytest.mark.asyncio
async def test_client_construction_error_is_recorded_as_failed() -> None:
    """A private/unresolvable feed URL raises at client construction (SSRF).
    That must become a persisted failed check, not an opaque 500."""
    key = generate_keypair()

    def raising_factory() -> httpx.AsyncClient:
        raise ValueError("URL targets a private/internal network address: 127.0.0.1")

    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url="http://127.0.0.1:9/feed.json"))
    service = UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key), http_client_factory=raising_factory)

    status = await service.run_check(store, running_version="0.4.6")

    assert status.state == STATUS_UNKNOWN
    assert status.last_check_result == "failed"
    assert status.last_check_error is not None
    assert "could not be initialised" in status.last_check_error
    assert store.result_writes[-1].ok is False


@pytest.mark.asyncio
async def test_enabled_without_injected_factory_builds_the_pinned_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no injected factory the real pinned-egress factory is used."""
    key = generate_keypair()
    payload = canonical_bytes(v2_manifest_body())
    signature = sign_bytes(payload, key)
    transport = httpx.MockTransport(lambda _r: httpx.Response(200, json=_envelope(payload, signature)))
    captured: list[str] = []

    async def fake_pinned(url: str, **_kwargs: object) -> httpx.AsyncClient:
        captured.append(url)
        return httpx.AsyncClient(transport=transport)

    monkeypatch.setattr(service_module, "pinned_async_client", fake_pinned)
    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url=_FEED_URL))
    service = UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key))

    status = await service.run_check(store, running_version="0.4.6")

    assert status.state == STATUS_UPDATE_AVAILABLE
    assert captured == [_FEED_URL]


@pytest.mark.parametrize(
    "envelope",
    [
        {},
        {"manifest": "{}"},
        {"manifest": 42, "signature": {}},
        {"manifest": "{}", "signature": {}, "extra": True},
    ],
)
def test_verify_feed_envelope_rejects_a_bad_shape(envelope: object) -> None:
    service = UpdateCheckService(settings=_settings(egress_allowed=False), trust_store={})
    with pytest.raises(UpdateCheckVerificationError):
        service.verify_feed_envelope(envelope)


@pytest.mark.asyncio
async def test_import_rejects_an_artifact_the_manifest_does_not_cover() -> None:
    key = generate_keypair()
    payload = canonical_bytes(v2_manifest_body(artifact_name="bundle.tar.gz"))
    signature = sign_bytes(payload, key)
    store = DictStore(config=UpdateCheckConfig(auto_check_enabled=True, feed_url=_FEED_URL))
    service = UpdateCheckService(settings=_settings(egress_allowed=True), trust_store=trust_store_for(key))

    with pytest.raises(UpdateCheckVerificationError, match="does not cover"):
        await service.import_manifest(store, manifest_bytes=payload, signature=signature, artifacts={"other-name.tar.gz": b"x"}, running_version="0.4.6")
