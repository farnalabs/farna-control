"""Opt-in version-notification update check.

Decision (2026-12-10): no unattended self-upgrade on customer infrastructure.
The operator is TOLD, not mutated. This service is the telling:

* The environment setting ``FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED`` is the
  hard egress ceiling and defaults OFF. While it is false the service constructs
  and calls NO HTTP client on any path, and the stored admin config can never
  override it. The stored in-app toggle controls AUTOMATIC checks only; a manual
  admin run is permitted whenever the ceiling allows egress.
* When allowed, a check is a plain ``GET`` of the operator-configured feed URL.
  The request carries no instance identifier, no version and no body — only the
  URL the operator chose. A feed on a private/internal (RFC1918) mirror is
  reachable only when the shared SSRF policy allows it (``SSRF_ALLOW_PRIVATE_RANGES``
  or an explicit ``allow_networks`` list); otherwise the failed check is recorded
  with an actionable error rather than an opaque 500.
* The feed (or an imported file) must carry a manifest signed by the pinned
  ed25519 trust anchor. Verification FAILS CLOSED: a tampered, unsigned or
  wrongly-keyed manifest is rejected rather than trusted for TLS alone.
* No telemetry, no beacon, no licence check, no phone-home of any other kind.

The wire contract (feed envelope + admin payload) is documented in
``docs/version-notification.md``.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from farna.core.ssrf import pinned_async_client
from farna.core.update_check.models import (
    MESSAGE_DISABLED,
    MESSAGE_UNKNOWN,
    STATUS_DISABLED,
    STATUS_UNKNOWN,
    STATUS_UP_TO_DATE,
    STATUS_UPDATE_AVAILABLE,
    AdvisoryView,
    PersistedCheckResult,
    UpdateCheckConfig,
    UpdateCheckState,
    UpdateCheckStatus,
    compare_versions,
    is_affected,
)

if TYPE_CHECKING:
    from farna.core.update_check.store import UpdateCheckStore
from farna.launcher.manifest import (
    ManifestSecurityError,
    ReleaseManifest,
    verify_manifest,
)
from farna.settings import Settings, get_settings

#: Default HTTP timeout for the single feed GET (seconds).
DEFAULT_TIMEOUT_SECONDS = 10.0

HttpClientFactory = Callable[[], httpx.AsyncClient]


class UpdateCheckError(RuntimeError):
    """Base error for the update check."""


class UpdateCheckVerificationError(UpdateCheckError):
    """The fetched/imported manifest failed signature or digest verification."""


class UpdateCheckEgressDisabledError(UpdateCheckError):
    """A manual check was requested while the egress ceiling is off.

    The ceiling is ``FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED``; stored admin
    config can never override it.
    """


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class UpdateCheckService:
    """Fetches, verifies and reports an operator's latest known release."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        trust_store: dict[str, Ed25519PublicKey] | None = None,
        http_client_factory: HttpClientFactory | None = None,
    ) -> None:
        self._settings = settings if settings is not None else get_settings()
        self._trust_store = trust_store
        # None => build the client through the pinned-IP egress factory lazily,
        # only when a check actually runs. A test may inject a mock-transport
        # factory instead.
        self._http_client_factory = http_client_factory

    # -- configuration ---------------------------------------------------

    async def resolve_config(self, store: UpdateCheckStore) -> UpdateCheckConfig:
        """Return the operator's config, falling back to settings defaults.

        The stored config decides only the feed URL, interval and automatic-check
        toggle. It can never grant egress permission: that ceiling comes from
        the environment setting alone.
        """
        stored = await store.get_config()
        if stored is not None:
            return stored
        return UpdateCheckConfig(
            auto_check_enabled=False,
            feed_url=self._settings.update_check_feed_url,
            interval_seconds=self._settings.update_check_interval_seconds,
        )

    # -- status ----------------------------------------------------------

    async def get_status(self, store: UpdateCheckStore, *, running_version: str) -> UpdateCheckStatus:
        config = await self.resolve_config(store)
        last_result = await store.get_last_result()
        return self.build_status(
            running_version=running_version,
            config=config,
            last_result=last_result,
            egress_allowed=self._settings.update_check_egress_allowed,
        )

    def build_status(
        self,
        *,
        running_version: str,
        config: UpdateCheckConfig,
        last_result: PersistedCheckResult | None,
        egress_allowed: bool,
    ) -> UpdateCheckStatus:
        """Compose the admin payload. Never implies up-to-date when unknown."""
        if not egress_allowed:
            # DISABLED: the egress ceiling forbids any check, so latest is
            # unknown. Do not surface a cached latest or an up_to_date verdict,
            # even if an earlier check (or an offline import) succeeded.
            return _base_status(
                running_version=running_version,
                config=config,
                last_result=last_result,
                egress_allowed=False,
                state=STATUS_DISABLED,
                message=MESSAGE_DISABLED,
            )
        if last_result is None or not last_result.ok:
            return _base_status(
                running_version=running_version,
                config=config,
                last_result=last_result,
                egress_allowed=True,
                state=STATUS_UNKNOWN,
                message=MESSAGE_UNKNOWN,
            )

        latest = last_result.latest_version
        relation = compare_versions(running_version, latest) if latest is not None else None
        state, update_available, message = _classify_status(latest, relation)
        return UpdateCheckStatus(
            egress_allowed=True,
            auto_check_enabled=config.auto_check_enabled,
            last_check_at=last_result.fetched_at,
            last_check_result="ok",
            last_check_error=None,
            latest_version=latest,
            update_available=update_available,
            state=state,
            message=message,
            channel=last_result.channel,
            minimum_upgrade_from=last_result.minimum_upgrade_from,
            release_date=last_result.release_date,
            notes_url=last_result.notes_url,
            advisories=_advisory_views(running_version, last_result.advisories),
            running_version=running_version,
            feed_url=config.feed_url,
            interval_seconds=config.interval_seconds,
        )

    # -- running a check -------------------------------------------------

    async def run_check(self, store: UpdateCheckStore, *, running_version: str) -> UpdateCheckStatus:
        """Run one manual check when egress is allowed, persist it and return status.

        Raises :class:`UpdateCheckEgressDisabledError` when the environment
        egress ceiling is off — no HTTP client is constructed and no store write
        happens. The stored automatic-check toggle does NOT gate a manual run.
        """
        if not self._settings.update_check_egress_allowed:
            raise UpdateCheckEgressDisabledError("update_check.egress_disabled: FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED is false, so the update check is not permitted to make outbound requests")
        config = await self.resolve_config(store)
        result = await self._fetch_and_verify(config)
        await store.set_last_result(result)
        return self.build_status(
            running_version=running_version,
            config=config,
            last_result=result,
            egress_allowed=True,
        )

    async def _fetch_and_verify(self, config: UpdateCheckConfig) -> PersistedCheckResult:
        fetched_at = _now_iso()
        if not config.feed_url:
            return PersistedCheckResult(
                fetched_at=fetched_at,
                ok=False,
                source="feed",
                error="update check has no feed URL configured",
            )
        # The ONE outbound request: GET the configured URL, nothing else. The
        # client is built through the shared pinned-IP egress factory so a
        # resolved hostname cannot be re-resolved at connect time (raw httpx
        # construction is a semgrep-blocked pattern).
        #
        # Construction is inside the guard: ``pinned_async_client`` performs DNS
        # resolution and SSRF validation up front and raises ``ValueError`` for
        # an unresolvable/private/internal/userinfo/malformed URL (and the
        # pinning layer can raise ``RuntimeError``). Those must be recorded as a
        # failed check, not escape as an opaque 500 that leaves the admin
        # surface stale.
        try:
            client = self._http_client_factory() if self._http_client_factory is not None else await pinned_async_client(config.feed_url, timeout=httpx.Timeout(DEFAULT_TIMEOUT_SECONDS))
        except (ValueError, RuntimeError) as exc:
            return PersistedCheckResult(
                fetched_at=fetched_at,
                ok=False,
                source="feed",
                error=f"feed client could not be initialised for the configured feed URL: {exc}",
            )
        try:
            async with client:
                response = await client.get(config.feed_url)
                response.raise_for_status()
                envelope: Any = response.json()
        except httpx.HTTPError as exc:
            return PersistedCheckResult(fetched_at=fetched_at, ok=False, source="feed", error=f"feed request failed: {exc}")
        except ValueError as exc:
            return PersistedCheckResult(fetched_at=fetched_at, ok=False, source="feed", error=f"feed returned invalid JSON: {exc}")
        try:
            manifest = self.verify_feed_envelope(envelope)
        except UpdateCheckVerificationError as exc:
            return PersistedCheckResult(fetched_at=fetched_at, ok=False, source="feed", error=f"feed manifest rejected: {exc}")
        return _result_from_manifest(manifest, fetched_at=fetched_at, source="feed")

    def verify_feed_envelope(self, envelope: Any) -> ReleaseManifest:
        """Verify a feed envelope ``{"manifest": "<exact JSON text>", "signature": {...}}``.

        The manifest is a STRING (the exact bytes that were signed), not a JSON
        object — re-serialising a parsed object would not reproduce the signed
        bytes.
        """
        if not isinstance(envelope, dict) or set(envelope) != {"manifest", "signature"}:
            raise UpdateCheckVerificationError("feed response must be an object with exactly 'manifest' and 'signature'")
        manifest_text = envelope["manifest"]
        if not isinstance(manifest_text, str):
            raise UpdateCheckVerificationError("feed 'manifest' must be the exact signed JSON text (a string)")
        try:
            return verify_manifest(manifest_text.encode("utf-8"), envelope["signature"], trust_store=self._trust_store)
        except ManifestSecurityError as exc:
            raise UpdateCheckVerificationError(str(exc)) from exc

    # -- offline / air-gapped import -------------------------------------

    async def import_manifest(
        self,
        store: UpdateCheckStore,
        *,
        manifest_bytes: bytes,
        signature: Any,
        artifacts: Mapping[str, bytes] | None = None,
        running_version: str,
    ) -> UpdateCheckStatus:
        """Import a manifest (+ optional artifacts) from disk, verified the same way.

        Verifies the signature against the pinned trust anchor and, when
        artifact bytes are supplied, verifies each against the digest the signed
        manifest names. Raises :class:`UpdateCheckVerificationError` on any
        mismatch; only a fully verified import is persisted.
        """
        manifest = self._verify_import(manifest_bytes, signature, artifacts or {})
        fetched_at = _now_iso()
        result = _result_from_manifest(manifest, fetched_at=fetched_at, source="file")
        await store.set_last_result(result)
        config = await self.resolve_config(store)
        return self.build_status(
            running_version=running_version,
            config=config,
            last_result=result,
            egress_allowed=self._settings.update_check_egress_allowed,
        )

    def _verify_import(self, manifest_bytes: bytes, signature: Any, artifacts: Mapping[str, bytes]) -> ReleaseManifest:
        try:
            manifest = verify_manifest(manifest_bytes, signature, trust_store=self._trust_store)
        except ManifestSecurityError as exc:
            raise UpdateCheckVerificationError(str(exc)) from exc
        for name, content in artifacts.items():
            try:
                expected = manifest.checksum_for(name)
            except ManifestSecurityError as exc:
                raise UpdateCheckVerificationError(str(exc)) from exc
            actual = hashlib.sha256(content).hexdigest()
            if actual != expected:
                raise UpdateCheckVerificationError(f"imported artifact '{name}' sha256 MISMATCH: expected {expected}, got {actual}")
        return manifest


def _result_state(last_result: PersistedCheckResult | None) -> Literal["ok", "failed", "never"]:
    if last_result is None:
        return "never"
    return "ok" if last_result.ok else "failed"


def _base_status(
    *,
    running_version: str,
    config: UpdateCheckConfig,
    last_result: PersistedCheckResult | None,
    egress_allowed: bool,
    state: UpdateCheckState,
    message: str,
) -> UpdateCheckStatus:
    """A status whose latest version is unknown (egress disallowed, or unverified)."""
    return UpdateCheckStatus(
        egress_allowed=egress_allowed,
        auto_check_enabled=config.auto_check_enabled,
        last_check_at=last_result.fetched_at if last_result is not None else None,
        last_check_result=_result_state(last_result),
        last_check_error=last_result.error if last_result is not None else None,
        latest_version=None,
        update_available=None,
        state=state,
        message=message,
        running_version=running_version,
        feed_url=config.feed_url,
        interval_seconds=config.interval_seconds,
    )


def _advisory_views(running_version: str, advisories: list[dict[str, str]]) -> list[AdvisoryView]:
    return [
        AdvisoryView(
            identifier=str(item.get("identifier", "")),
            severity=str(item.get("severity", "")),
            fixed_in=str(item.get("fixed_in", "")),
            summary=str(item.get("summary", "")),
            url=str(item.get("url", "")),
            affected=is_affected(running_version, str(item.get("fixed_in", ""))),
        )
        for item in advisories
    ]


def _classify_status(latest: str | None, relation: int | None) -> tuple[UpdateCheckState, bool | None, str]:
    if latest is None or relation is None:
        return STATUS_UNKNOWN, None, MESSAGE_UNKNOWN
    if relation < 0:
        return STATUS_UPDATE_AVAILABLE, True, f"A newer version ({latest}) is available."
    return STATUS_UP_TO_DATE, False, f"Running the latest known version ({latest})."


def _result_from_manifest(manifest: ReleaseManifest, *, fetched_at: str, source: Literal["feed", "file"]) -> PersistedCheckResult:
    return PersistedCheckResult(
        fetched_at=fetched_at,
        ok=True,
        source=source,
        error=None,
        latest_version=manifest.latest_version,
        channel=manifest.channel,
        minimum_upgrade_from=manifest.minimum_upgrade_from,
        release_date=manifest.release_date,
        notes_url=manifest.notes_url,
        advisories=[
            {
                "identifier": advisory.identifier,
                "severity": advisory.severity,
                "fixed_in": advisory.fixed_in,
                "summary": advisory.summary,
                "url": advisory.url,
            }
            for advisory in manifest.advisories
        ],
    )


__all__ = [
    "DEFAULT_TIMEOUT_SECONDS",
    "UpdateCheckEgressDisabledError",
    "UpdateCheckError",
    "UpdateCheckService",
    "UpdateCheckVerificationError",
]
