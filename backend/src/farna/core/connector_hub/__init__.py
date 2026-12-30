"""ConnectorHub — run-scoped credential decryption and connector lifecycle.

Usage:
    hub = ConnectorHub(secrets_backend=secrets_backend)
    async with hub:
        await hub.initialise(connector_instances)
        connector = hub.get(connector_id)
        result = await connector.query(...)

All connector operations (query, write, health_check) are automatically wrapped
in OpenTelemetry spans with connector_type, operation_name, and org_id attributes.
Sensitive data (credentials, API keys, user content) is never included in span attributes.
"""

import asyncio
import copy
import inspect
import json
import logging
import uuid
from collections.abc import Callable, Sequence
from typing import Any, Self, TypedDict, cast

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from farna._types import _DICT_STR_ANY
from farna.connectors._rate_bucket import SharedBudgetUnavailableError
from farna.connectors.asana import AsanaConnector
from farna.connectors.azure_key_vault import AzureKeyVaultConnector
from farna.connectors.azure_pipelines import AzurePipelinesConnector
from farna.connectors.azure_repos import AzureReposConnector
from farna.connectors.base import (
    ACL_OPERATION_BY_CONNECTOR_METHOD,
    CIRun,
    CIRunLog,
    CIRunStatus,
    CompensationContext,
    CompensationOperation,
    CompensationResult,
    ConnectorACL,
    ConnectorBase,
    ConnectorPayload,
    ConnectorQuery,
    ConnectorResult,
    ConnectorType,
    HealthResult,
)
from farna.connectors.bitbucket import BitbucketConnector
from farna.connectors.buildkite import BuildkiteConnector
from farna.connectors.ci_runner import CIRunnerBase, GitHubActionsCIRunner, GitLabCIRunner, WoodpeckerCIRunner
from farna.connectors.circleci import CircleCIConnector
from farna.connectors.code_source import (
    CodeSource,
    CodeSourceAdapter,
    CodeSourceList,
    CodeSourceOperationParams,
    capabilities_for_connector,
    capability_for_operation,
    native_terminology,
    provider_for_connector,
)
from farna.connectors.codeclimate import CodeClimateConnector
from farna.connectors.confluence import ConfluenceConnector
from farna.connectors.credential_issuance import (
    AgentIdentity,
    ConnectorCredentialRequest,
    IssuedConnectorCredential,
)
from farna.connectors.datadog import DatadogConnector
from farna.connectors.discord import DiscordConnector
from farna.connectors.dropbox_paper import DropboxPaperConnector
from farna.connectors.filesystem import FilesystemConnector
from farna.connectors.forgejo import ForgejoConnector
from farna.connectors.gitea import GiteaConnector
from farna.connectors.github import GitHubConnector
from farna.connectors.github.app_auth import github_app_credentials_from_config
from farna.connectors.gitlab import GitLabConnector
from farna.connectors.grafana import GrafanaConnector
from farna.connectors.jenkins import JenkinsConnector
from farna.connectors.jira import JiraConnector
from farna.connectors.linear import LinearConnector
from farna.connectors.microsoft_teams import MicrosoftTeamsConnector
from farna.connectors.monday import MondayConnector
from farna.connectors.n8n import N8NConnector
from farna.connectors.notion import NotionConnector
from farna.connectors.npm import NpmConnector
from farna.connectors.onepassword import OnePasswordConnector
from farna.connectors.opsgenie import OpsgenieConnector
from farna.connectors.pagerduty import PagerDutyConnector
from farna.connectors.plane import PlaneConnector
from farna.connectors.pypi import PyPIConnector
from farna.connectors.rest import RestConnector, SecurityGuard
from farna.connectors.security import CredentialRedactor
from farna.connectors.sentry import SentryConnector
from farna.connectors.sharepoint import SharePointConnector
from farna.connectors.shell import ShellConnector
from farna.connectors.shortcut import ShortcutConnector
from farna.connectors.slack import SlackConnector
from farna.connectors.snyk import SnykConnector
from farna.connectors.sonarqube import SonarQubeConnector
from farna.connectors.teamcity import TeamCityConnector
from farna.connectors.trello import TrelloConnector
from farna.connectors.youtrack import YouTrackConnector
from farna.core import air_gap
from farna.core.plugin_registry import get_plugin_registry
from farna.core.secrets_backend import SecretsBackend
from farna.db.models.connector_instance import ConnectorInstance

logger = logging.getLogger(__name__)

_SAMPLE_LIMIT: int = 200
_SKIP_SUMMARY_LIMIT: int = 2000
_OTEL_ATTR_CONNECTOR_RESOURCE = "connector.resource"
_OTEL_ATTR_CONNECTOR_ORG_ID = "connector.org_id"


def _code_source_list_payload(result: CodeSourceList) -> dict[str, Any]:
    return {
        "provider": result.provider.value,
        "items": result.items,
        "next_cursor": result.next_cursor,
        "limit": result.limit,
    }


_LOCALHOST_8080: str = "http://localhost:8080"
_LOCALHOST_3000: str = "http://localhost:3000"
_LOCALHOST_5678: str = "http://localhost:5678"
_LOCALHOST_8111: str = "http://localhost:8111"
_LOCALHOST_9000: str = "http://localhost:9000"

# FAR-496 read-side heal: the REST create/update endpoints store `credentials`
# as a bare string, Fernet-encrypted into `credentials_ciphertext`. Token-keyed
# connector types below read a DIFFERENT credential key in ``_build_connector``,
# so legacy bare-token ciphertext rows for those types always failed
# instantiation with "Missing credential key 'token'". The bare-scalar fallback
# wrap in ``initialise()`` therefore wraps a decrypted bare scalar under the
# connector type's OWN single credential key (see ``_bare_credential_key``),
# healing legacy rows at read time — no write-side migration needed. Multi-key
# types (jira, trello, jenkins, confluence, datadog, rest, ticket-tracker)
# require JSON-dict credentials and keep the legacy "api_key" default, as do
# plugin types.

# Process-lifetime dedup for connector skip-warnings (FAR-465): a fresh hub is
# built per run/request, so one persistently misconfigured connector used to
# re-log its FULL traceback on every initialise() and flood worker logs. The
# first sighting of a (instance, type, "ExcType: message") key logs the full
# traceback; later sightings log a concise repeat line. The key space is
# bounded by the number of connector instances in the deployment, so the set
# cannot grow unbounded within a process.
_SKIP_WARN_SEEN: set[tuple[str, str, str]] = set()


class ConnectorNotFoundError(KeyError):
    """Raised when hub.get() is called with an unregistered connector ID."""

    def __init__(self, connector_id: uuid.UUID) -> None:
        super().__init__(f"Connector not found: {connector_id}")
        self.connector_id = connector_id


class ConnectorDecryptError(ValueError):
    """Raised when credentials cannot be decrypted (wrong key or corrupted data)."""

    def __init__(self, connector_id: uuid.UUID) -> None:
        super().__init__(f"Failed to decrypt credentials for connector {connector_id}")
        self.connector_id = connector_id


def decrypt_connector_ciphertext(ci: ConnectorInstance, *, fernet_key: str | None = None) -> str:
    ciphertext = getattr(ci, "credentials_ciphertext", None)
    if not (ciphertext and isinstance(ciphertext, bytes) and ciphertext != b""):
        return "{}"
    try:
        from cryptography.fernet import Fernet

        key = fernet_key
        if key is None:
            from farna.settings import get_settings

            key = get_settings().fernet_key
        plaintext = Fernet(key.encode()).decrypt(ciphertext).decode("utf-8")
        try:
            parsed_plain = json.loads(plaintext)
        except json.JSONDecodeError:
            parsed_plain = None
        if isinstance(parsed_plain, dict):
            return plaintext
        cred_key = _bare_credential_key(ci.connector_type_id)
        return json.dumps({cred_key: plaintext})
    except Exception:
        logger.warning("Failed to decrypt credentials_ciphertext for connector %s", ci.id, exc_info=True)
        raise ConnectorDecryptError(ci.id) from None


async def fetch_connector_raw_credentials(
    ci: ConnectorInstance,
    *,
    secrets_backend: SecretsBackend,
    fernet_key: str | None = None,
) -> str | None:
    try:
        return await asyncio.wait_for(
            secrets_backend.get_secret(str(ci.id)),
            timeout=30.0,
        )
    except KeyError:
        return decrypt_connector_ciphertext(ci, fernet_key=fernet_key)


class AirGapConnectorRefusedError(ValueError):
    """Raised when air-gap mode blocks a configured connector's use (FAR-2978).

    Subclasses :class:`ValueError`: the connector node resolves the connector
    inside an ``except Exception`` guard, so it fails with a clear "connector
    error: ..." node result rather than an uncaught 500, while the sibling
    health/determination/compensation callers (all ``except Exception`` too)
    degrade gracefully. It is deliberately NOT a ``ConnectorNotFoundError``
    (a ``KeyError``): the record exists and is visible — only its use is
    refused, and callers that special-case "not found" must not misreport it.
    """

    def __init__(self, *, connector_name: str, connector_type: str) -> None:
        self.connector_name = connector_name
        self.connector_type = connector_type
        super().__init__(air_gap.connector_air_gap_refusal_message(connector_name, connector_type))


def resolve_shared_rate_limit_redis(org_id: str | None) -> Any | None:
    """Resolve the shared rate-limit Redis client for an org, fail-closed (FAR-439).

    This is the single composition root BOTH the run-executor path (through
    ``ConnectorHub``) and the trigger/polling path (FAR-442) use to wire a shared
    per-destination rate budget into REST connectors. It returns ``None`` ONLY when
    a shared budget genuinely does not exist:

    * Redis is not configured (no ``settings.redis_url`` or the DB is SQLite), or
    * no ``org_id`` is supplied (a non-tenant probe path, e.g. health-check /
      schema-inference). Wiring a shared budget without a tenant would bucket every
      organisation under a single ``"default"`` key — a cross-tenant leak. The
      guard is truthiness-based: an empty-string ``org_id`` is also treated as a
      non-tenant probe (a non-empty tenant id is required to compose a Redis key).

    On a tenant path (``org_id`` present) where Redis IS configured the client is
    AUTHORITATIVE and FAIL-CLOSED: a settings-read failure or a client construction
    failure raises :class:`SharedBudgetUnavailableError` rather than returning
    ``None``. Returning ``None`` there would make the REST connector fall back to its
    per-process local bucket, silently reconstructing the fleet-wide ``N x burst``
    fail-open FAR-439 removed.
    """
    try:
        settings = _read_rate_limit_settings()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        _handle_settings_read_failure(exc, org_id)
        return None

    if _shared_redis_unconfigured(settings):
        # Redis is genuinely NOT configured — the connector-local bucket is correct
        # (no shared budget exists to multiply).
        return None
    if not org_id:
        # Non-tenant probe path (None or an empty string): never wire a shared
        # budget — every org would otherwise land on the "default" tenant key and
        # share one Redis budget across distinct orgs (cross-tenant leak). These
        # short-lived probes stay on the connector-local bucket, which is correct.
        return None

    return _build_shared_redis_client(settings)


def _read_rate_limit_settings() -> Any:
    """Read app settings (the source of ``redis_url`` for the shared budget)."""
    from farna.settings import get_settings

    return get_settings()


def _handle_settings_read_failure(exc: Exception, org_id: str | None) -> None:
    """Fail-closed on the tenant path, degrade to the local bucket on a probe path."""
    if org_id:
        logger.error(
            "Settings could not be read on the tenant path — fail-closed (no local-bucket fallback)",
            exc_info=exc,
        )
        raise SharedBudgetUnavailableError(f"settings could not be read to wire the shared rate-limit budget: {exc}") from exc
    logger.warning(
        "Unable to read settings for the shared Redis rate limiter — using the local bucket",
        exc_info=exc,
    )


def _shared_redis_unconfigured(settings: Any) -> bool:
    """True when no shared Redis budget exists and the connector-local bucket is correct."""
    return not settings.redis_url or settings.db.lower() == "sqlite"


def _build_shared_redis_client(settings: Any) -> Any:
    """Construct the shared Redis client, fail-closed on any construction error (FAR-439)."""
    try:
        from redis.asyncio import Redis

        return Redis.from_url(settings.redis_url, decode_responses=False, socket_connect_timeout=5, socket_timeout=10)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Redis IS configured (tenant path) but the client could not be constructed.
        # `Redis.from_url` only parses the URL, so a failure here is a
        # malformed/unsupported `redis_url` — a hard config error. Never degrade to
        # the local bucket (that would reconstruct the fleet-wide fail-open FAR-439
        # removed).
        logger.exception(
            "Shared Redis client construction failed — fail-closed (no local-bucket fallback)",
        )
        raise SharedBudgetUnavailableError(f"shared rate-limit Redis client is configured but could not be constructed: {exc}") from exc


class ConnectorHub:
    """Decrypts connector credentials once at run-start; discards them on exit.

    Not thread-safe. Each run gets its own ConnectorHub instance.
    All public methods raise ConnectorNotFoundError if called before initialise().
    """

    def __init__(
        self,
        secrets_backend: SecretsBackend,
        org_id: str | None = None,
        runtime_provider: Any = None,
        runtime_provider_hub: Any = None,
    ) -> None:
        self._secrets_backend = secrets_backend
        self._connectors: dict[uuid.UUID, ConnectorBase] = {}
        self._acls: dict[uuid.UUID, ConnectorACL] = {}
        # FAR-2978: the instance's connector-type id and display name, so
        # air-gap refusal can decide against the SAME catalogue id the registry
        # uses (the connector object's ``connector_type`` enum collapses every
        # CI runner to ``ci-runner``, losing gitlab_ci vs github_actions_ci) and
        # name the offending connector.
        self._connector_types: dict[uuid.UUID, str] = {}
        self._connector_names: dict[uuid.UUID, str] = {}
        # Instances that failed to initialise during the last initialise() call
        # (FAR-495), mapped to a "{ExcType}: {message}" summary. EVERY failure
        # class lands here — typed errors and unexpected exceptions alike —
        # except the fail-closed propagations (SharedBudgetUnavailableError,
        # CancelledError), which abort the run instead. Callers persist a
        # degraded marker from this so operators can see broken connectors.
        self.skipped: dict[uuid.UUID, str] = {}
        # Per-instance credential redactors built from the DECRYPTED creds dict
        # (FAR-1651Fix3), kept for the lifetime of the last initialise() pass so
        # health-sweep / skip-summary error text can be credential-scrubbed even
        # when the exception carries reflected auth headers (basic-auth wire
        # forms) that a bare ``str(exc)`` would leak. Cleared by close() and by
        # each initialise() pass reset alongside skipped/healthy.
        self._redactors: dict[uuid.UUID, CredentialRedactor] = {}
        # Instances successfully initialised during the last initialise() call
        # (FAR-495). The executor clears stale degraded markers for these so a
        # connector fixed via a config/plugin change stops being flagged
        # degraded (credential updates clear the marker at the API layer).
        self.healthy: set[uuid.UUID] = set()
        self._tracer = trace.get_tracer("modulo.connector_hub")
        self._org_id = org_id
        self._runtime_provider = runtime_provider
        self._runtime_provider_hub = runtime_provider_hub
        # NOTE (FAR-1618): there is NO request-visibility axis here. Teams are
        # a visibility grouping, not a credential trust boundary, so an
        # org-visibility connector is shared across the organisation and binds
        # to ANY pipeline, including team-owned ones. (The former
        # ``request_visibility`` plumbing threaded a run's scoping axis into
        # every ACL check — FAR-516's run-gate — and was removed with it.)
        self._initialised = False
        self._init_lock = asyncio.Lock()
        # Lazily-built shared Redis client used to wire the REST connector's
        # shared per-destination rate-limit budget (FAR-439). Owned by the hub
        # (closed at teardown), never by an individual connector. When the client
        # is configured but cannot be constructed (bad redis_url), the failure is
        # recorded so every later call fails closed.
        self._shared_redis: Any = None
        self._redis_attempted = False
        self._redis_error: Exception | None = None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._close_connectors()
        self.close()

    async def _close_connectors(self) -> None:
        """Close every held connector's async resources (e.g. pooled clients).

        Consumers that serve streaming/connection-pooled connectors (REST's
        ``httpx.AsyncClient``) need their async ``close()`` awaited at teardown or
        keepalive sockets leak. Only connectors that expose a ``close()`` are
        touched; a connector that does not is left to garbage collection. A
        failing ``close()`` is logged and does not abort the teardown of the rest.
        """
        for connector in self._connectors.values():
            close = getattr(connector, "close", None)
            if close is None:
                continue
            try:
                result = close()
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.warning("Failed to close connector", exc_info=True)
        # The shared Redis client (FAR-439) is owned by the hub, not a connector —
        # close it here so the rate-limit budget never leaks a pool connection.
        shared_redis = self._shared_redis
        self._shared_redis = None
        if shared_redis is not None:
            try:
                await shared_redis.aclose()
            except Exception:
                logger.warning("Failed to close shared Redis client", exc_info=True)

    def _shared_redis_client(self) -> Any | None:
        """Return the lazily-built shared Redis client, or None when NOT configured.

        Thin caching wrapper over :func:`resolve_shared_rate_limit_redis` — the
        fail-closed composition root used by both the executor hub and the
        trigger/polling path (FAR-442). The shared client is ONLY wired on a
        tenant path — a ``ConnectorHub`` constructed with an ``org_id``.
        Non-executor hubs (health-check probes, schema-inference, determination
        scanning) carry no ``org_id``: wiring them to Redis would bucket every
        organisation's rate-limited REST connector under a single ``default``
        tenant key, sharing ONE budget across distinct orgs (a cross-tenant
        leak). Those short-lived probes stay on the connector-local per-process
        bucket, which is correct — there is no fleet-wide budget to multiply.

        When Redis *is* wired (tenant path, ``settings.redis_url`` set and the DB
        is not SQLite), the shared client is AUTHORITATIVE. Any settings-read or
        construction failure FAILS CLOSED (raises
        :class:`SharedBudgetUnavailableError`) and is recorded so every later
        call fails too; we NEVER degrade a configured Redis to ``None``, because
        returning ``None`` would make the REST connector fall back to its
        per-process local bucket, silently reconstructing the fleet-wide
        ``N x burst`` fail-open FAR-439 removed. Only the genuinely
        not-configured / non-tenant paths return ``None`` (correct, not a
        degrade).
        """
        if self._redis_error is not None:
            raise SharedBudgetUnavailableError(f"shared rate-limit Redis client is configured but could not be constructed: {self._redis_error}") from self._redis_error
        if self._shared_redis is not None or self._redis_attempted:
            return self._shared_redis
        self._redis_attempted = True
        try:
            client = resolve_shared_rate_limit_redis(self._org_id)
        except SharedBudgetUnavailableError as exc:
            # Record the failure so EVERY later call also fails closed (never
            # degrades to the per-process local bucket on a subsequent call).
            self._redis_error = exc
            raise
        self._shared_redis = client
        return client

    def close(self) -> None:
        """Release every held connector and its decrypted credentials.

        Drops the hub's references to all connectors and ACLs so the
        connector objects (and the credential-bearing state they carry)
        become unreachable and are eligible for garbage collection. The hub
        is marked uninitialised; a subsequent ``initialise()`` rebuilds it
        for the next run. Safe to call multiple times and without an
        ``async with`` block.

        Note: asynchronous connector resources (e.g. the REST connector's pooled
        ``httpx.AsyncClient``) are closed by :meth:`_close_connectors`, which the
        ``async with`` teardown path awaits before this synchronous pruning.
        """
        self._connectors.clear()
        self._acls.clear()
        self._connector_types.clear()
        self._connector_names.clear()
        self.skipped.clear()
        self._redactors.clear()
        self.healthy.clear()
        self._initialised = False

    def credential_redactor_for(self, connector_id: uuid.UUID) -> CredentialRedactor | None:
        """The redactor bound to a connector's decrypted creds for this initialise pass.

        Returns ``None`` when no redactor exists (not initialised, out of
        fetch scope, or the failure crossed the fail-closed propagations).
        Callers of detail-building paths (`_record_skip`, the health sweep)
        MUST redact any error text they persist through it — with a fallback
        to a non-content-bearing placeholder when absent, since an unbound
        summary is exactly the leak FAR-1651 closes.
        """
        return self._redactors.get(connector_id)

    def _record_skip(self, instance: ConnectorInstance, exc: Exception) -> None:
        """Record an instance that failed to initialise (FAR-495) so callers can persist a degraded marker.

        The summary is credential-redacted through the connector's own
        redactor when one was bound (FAR-1651Fix3): skip summaries are
        persisted into ``connector_instances.last_health_check_error`` /
        degraded markers, and initialisation failures can echo reflected auth
        headers or config the raw creds derive.

        Exceptions raised BEFORE the creds dict is parsed
        (ConnectorDecryptError, secrets-backend timeouts, JSON decode errors)
        are structurally credential-free — the redactor cannot be bound
        because no plaintext existed — so a missing entry here is not a fail-open:
        those exception types carry only the instance id.
        The summary is then NUL-stripped and truncated to 2000 chars:
        Postgres rejects NUL bytes in SQL text (a NUL in any summary would fail the
        whole batch UPDATE so NO instance gets marked), and 2000 matches the
        sibling ``last_health_check_error`` String(2000) column.
        """
        redactor = self._redactors.get(instance.id)
        summary = f"{type(exc).__name__}: {redactor.redact(str(exc))}" if redactor is not None else f"{type(exc).__name__}: {exc}"
        self.skipped[instance.id] = summary.replace("\x00", "")[:_SKIP_SUMMARY_LIMIT]

    async def initialise(
        self,
        instances: Sequence[ConnectorInstance],
        *,
        allowed_connectors: Sequence[str] | None = None,
    ) -> None:
        """Decrypt credentials and initialise connectors. Call once at run start.

        ACLs are built from instance visibility and allowed_operations columns.
        Connectors that fail to initialise are skipped and logged individually
        so that one misconfigured connector does not block the rest.

        Fetch-time scoping (FAR-418): when *allowed_connectors* is provided it
        gates the FETCH set BEFORE any credential is decrypted — the hub decrypts
        only the named instance-ids/types, so connectors outside the scope never
        expose credentials (deny-by-default within the scope). When *None* (the
        default) the hub is unrestricted and fetches every instance, preserving
        the pre-scope behaviour exactly.
        """
        if self._initialised:
            logger.warning("ConnectorHub already initialised — skipping")
            return
        async with self._init_lock:
            if self._initialised:
                logger.warning("ConnectorHub already initialised — skipping")
                return
            # FAR-498: reset the per-initialise tracking state at entry. The
            # attribute docs promise skipped/healthy describe "the last
            # initialise() call"; a re-initialisation attempt on a hub whose
            # previous pass aborted mid-loop (never reached close()) must not
            # carry stale entries into the new pass. close() also clears them;
            # this covers the aborted-pass path. Placed AFTER the guard checks
            # so an already-initialised hub is left untouched. .clear() matches
            # close()'s mechanism and preserves object identity for any
            # reference a caller captured.
            self.skipped.clear()
            self.healthy.clear()
            self._redactors.clear()
            self._connector_types.clear()
            self._connector_names.clear()
            fetch_scope: set[str] | None = set(allowed_connectors) if allowed_connectors is not None else None
            for ci in instances:
                await self._initialise_one(ci, fetch_scope)
            self._initialised = True

    async def _initialise_one(self, ci: ConnectorInstance, fetch_scope: set[str] | None) -> None:
        """Initialise a single instance within an ``initialise()`` pass.

        Out-of-scope instances (FAR-418 fetch scoping) are skipped before any
        credential is decrypted. Failures are classified exactly as the
        monolithic ``initialise`` loop did:

        - ``ValueError``/``TypeError``/``KeyError``/``OSError`` (incl.
          :class:`ConnectorDecryptError`, a ``ValueError``): recorded as a
          skip (FAR-495) with a deduplicated warning (FAR-465).
        - :class:`SharedBudgetUnavailableError`: a configured-but-unconstructable
          shared Redis client is a hard config error (FAR-439) — propagate so
          the run fails closed (loudly) instead of silently mis-limiting;
          degrading to the local bucket would reconstruct the fleet-wide fail-open.
        - ``asyncio.CancelledError``: re-raised untouched.
        - any other ``Exception``: recorded as a skip too (FAR-495 — every
          skipped instance must reach the degraded-marker persist, regardless
          of failure class) and logged as a programming bug.
        """
        if fetch_scope is not None and not _in_fetch_scope(ci, fetch_scope):
            return
        try:
            creds = await self._decrypt_credentials(ci)
            self._register_connector(ci, creds)
        except (
            ValueError,
            TypeError,
            KeyError,
            OSError,
        ) as exc:
            # FAR-495: record the degraded marker so callers can persist it.
            # FAR-465: dedup the skip-warning so one misconfigured connector
            # does not flood worker logs with full tracebacks on every
            # initialise(). Check-and-add is synchronous (no await between)
            # so it is race-free under asyncio.
            self._record_skip(ci, exc)
            self._warn_skip_once(ci, exc)
        except SharedBudgetUnavailableError:
            raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._record_skip(ci, exc)
            logger.exception(
                "Unexpected error skipping connector %s (%s) — programming bug",
                ci.id,
                ci.connector_type_id,
            )

    def _warn_skip_once(self, ci: ConnectorInstance, exc: Exception) -> None:
        """FAR-465: log a skip warning once per (id, type, message); repeats get a one-liner."""
        skip_key = (str(ci.id), ci.connector_type_id, type(exc).__name__ + ": " + str(exc))
        if skip_key in _SKIP_WARN_SEEN:
            logger.warning(
                "Skipping connector %s (%s) (repeat; full traceback logged earlier)",
                ci.id,
                ci.connector_type_id,
            )
        else:
            # ``exc_info=exc`` (not ``True``): the helper is no longer lexically
            # inside the ``except`` block, so pass the caught exception
            # explicitly — logging formats the same traceback.
            logger.warning(
                "Skipping connector %s (%s)",
                ci.id,
                ci.connector_type_id,
                exc_info=exc,
            )
            _SKIP_WARN_SEEN.add(skip_key)

    async def _decrypt_credentials(self, ci: ConnectorInstance) -> dict[str, Any]:
        """Fetch and parse an instance's credentials into a dict.

        Raises :class:`ConnectorDecryptError` on unparseable or non-dict
        credential text. A ``None`` secret (or ciphertext fallback) becomes
        ``"{}"`` — an empty-creds dict, matching the pre-extraction path.
        """
        raw_str = await self._fetch_raw_credentials(ci)
        if raw_str is None:
            raw_str = "{}"
        try:
            parsed = json.loads(raw_str)
        except json.JSONDecodeError as exc:
            raise ConnectorDecryptError(ci.id) from exc
        if not isinstance(parsed, dict):
            raise ConnectorDecryptError(ci.id) from TypeError(f"Expected dict, got {type(parsed).__name__}")
        creds: dict[str, Any] = parsed
        return creds

    async def _fetch_raw_credentials(self, ci: ConnectorInstance) -> str | None:
        """Fetch the raw credential text: secrets backend first, ciphertext column on KeyError."""
        return await fetch_connector_raw_credentials(ci, secrets_backend=self._secrets_backend)

    def _register_connector(self, ci: ConnectorInstance, creds: dict[str, Any]) -> None:
        """Bind a redactor, build + wrap the connector, and store it with its ACL."""
        # FAR-2978: record the instance's own type id for air-gap refusal — the
        # buildable-set registry key, which is precise for the hub-native CI
        # runner types the ``ConnectorType`` enum does not distinguish.
        self._connector_types[ci.id] = str(ci.connector_type_id).strip().lower()
        name = getattr(ci, "name", None)
        if name:
            self._connector_names[ci.id] = str(name)
        # FAR-1651Fix3: bind a redactor to the decrypted creds BEFORE
        # attempting the build. Exceptions raised during the build (e.g. a
        # stem check that echoes ``auth_target``) and any later health-sweep
        # error on this instance redact through the connector's own redactor —
        # the reflected-auth-header wire forms (_.basic b64) are NOT covered
        # by raw credential values, which is precisely what _record_skip / the
        # health sweep must scrub.
        self._redactors[ci.id] = CredentialRedactor.from_creds(creds)
        connector = _build_connector(
            ci.connector_type_id,
            ci.config_json,
            creds,
            runtime_provider=self._runtime_provider,
            runtime_provider_hub=self._runtime_provider_hub,
            # NOTE (FAR-439 trade-off): the shared Redis client is
            # constructed for EVERY connector row here, not only for
            # rate-limited REST connectors. A malformed ``redis_url``
            # therefore fail-closes runs whose connectors would never
            # touch the shared budget (GitHub / Linear / non-rate-limited
            # REST). This is accepted deliberately: a misconfigured
            # Redis URL is a fleet-wide configuration error and must fail
            # loud rather than silently per-process for some connectors
            # and shared for others. ``get_settings()`` is re-read here
            # after the executor already read it; the cache makes this a
            # cheap lookup, not a second DB round-trip.
            redis_client=self._shared_redis_client(),
            tenant_id=str(self._org_id) if self._org_id else None,
        )
        # FAR-1564: the raw column is passed through unchanged —
        # ``None``/``[]`` mean UNRESTRICTED (the unset value every
        # REST/MCP/UI-created connector stores), a non-empty list is
        # the allowlist. ConnectorACL owns that interpretation.
        # FAR-1616: the instance's OWN type is threaded in so a
        # mis-typed legacy allowlist entry (``github.write`` on a
        # filesystem connector) is REJECTED (fail closed) instead
        # of granting bare ``write`` on the wrong surface.
        acl = ConnectorACL(
            visibility=ci.visibility,
            allowed_operations=ci.allowed_operations,
            connector_type_id=ci.connector_type_id,
        )
        traced = _TracedConnector(
            connector,
            tracer=self._tracer,
            org_id=self._org_id,
            acl=acl,
        )
        self._connectors[ci.id] = traced
        self._acls[ci.id] = acl
        self.healthy.add(ci.id)

    def _assert_air_gap_allows(self, connector_id: uuid.UUID) -> None:
        """Refuse to hand out a connector that cannot run in air-gap mode (FAR-2978).

        The record stays registered and visible; only its use is blocked. The
        decision uses the instance's OWN ``connector_type_id`` — the same
        catalogue id the air-gap registry names — rather than the wrapped
        connector's enum, which collapses every CI runner to ``ci-runner``.
        """
        if not air_gap.is_air_gap_mode_enabled():
            return
        connector_type = self._connector_types.get(connector_id)
        if connector_type is None:
            connector_type = getattr(self._connectors[connector_id].connector_type, "value", None)
        if connector_type is not None and air_gap.connector_type_is_air_gap_capable(connector_type):
            return
        name = self._connector_names.get(connector_id) or str(connector_id)
        raise AirGapConnectorRefusedError(
            connector_name=name,
            connector_type=connector_type or "unknown",
        )

    def _get_or_raise(self, connector_id: uuid.UUID) -> ConnectorBase:
        if not self._initialised:
            raise ConnectorNotFoundError(connector_id)
        try:
            return self._connectors[connector_id]
        except KeyError:
            raise ConnectorNotFoundError(connector_id) from None

    def get(self, connector_id: uuid.UUID, *, operation: str | None = None) -> ConnectorBase:
        """Return the initialised connector. Raises ConnectorNotFoundError if absent.

        When air-gap mode is on and this connector's type is not in-perimeter,
        raises :class:`AirGapConnectorRefusedError` BEFORE returning it: the
        record is retained and visible, but its use is refused (FAR-2978).
        When *operation* is provided, ACL is checked before returning the connector.
        Callers that already enforce ACL at a higher layer may omit it.
        """
        connector = self._get_or_raise(connector_id)
        self._assert_air_gap_allows(connector_id)
        if operation is not None:
            self._acls[connector_id].check(operation)
        return connector

    def connector_ids_of_type(self, connector_type: str) -> list[uuid.UUID]:
        """IDs of initialised connectors whose connector type matches *connector_type*.

        Read-only lookup so a platform-side helper (for example the
        ``diff_policy`` observed changed-set lookup) can find the
        organisation's connector of a type without a node binding. Access still
        goes through :meth:`get`, so air-gap refusal and the per-connector ACL
        apply unchanged. Empty before initialise.
        """
        if not self._initialised:
            return []
        target = connector_type.strip().lower()
        ids: list[uuid.UUID] = []
        for connector_id, connector in self._connectors.items():
            registered_type = str(self._connector_types.get(connector_id) or "").strip().lower()
            enum_type = str(getattr(connector.connector_type, "value", "")).strip().lower()
            if target and target in {registered_type, enum_type}:
                ids.append(connector_id)
        return ids

    def acl(self, connector_id: uuid.UUID) -> ConnectorACL:
        """Return the ACL for a connector. Raises ConnectorNotFoundError if absent."""
        self._get_or_raise(connector_id)
        return self._acls[connector_id]

    async def sample(
        self,
        connector_id: uuid.UUID,
        resource: str,
        filters: dict[str, Any] | None = None,
        limit: int = _SAMPLE_LIMIT,
    ) -> list[dict[str, Any]]:
        """Sample data from a connector by querying the given resource.

        Convenience method that wraps get() + query() into a single call.
        ACL is enforced for 'read' operation.
        """
        connector = self.get(connector_id, operation="read")
        query = ConnectorQuery(
            resource=resource,
            filters=filters or {},
            limit=limit,
        )
        result = await connector.query(query)
        return result.records

    def code_source_descriptor(self, connector_id: uuid.UUID) -> dict[str, Any]:
        """Return the code-source provider, declared capabilities and UI terms."""
        connector = self.get(connector_id)
        provider = provider_for_connector(connector.connector_type)
        return {
            "provider": provider.value,
            "capabilities": sorted(capability.value for capability in capabilities_for_connector(connector.connector_type)),
            "terminology": native_terminology(provider),
        }

    async def code_source_repositories(
        self,
        connector_id: uuid.UUID,
        *,
        limit: int = 50,
        cursor: str | None = None,
        owner: str | None = None,
    ) -> CodeSourceList:
        connector = self.get(connector_id)
        provider = provider_for_connector(connector.connector_type)
        return await CodeSourceAdapter(connector, provider, owner=owner).list_repositories(
            limit=limit,
            cursor=cursor,
            owner=owner,
        )

    async def code_source_branches(
        self,
        connector_id: uuid.UUID,
        *,
        repository: str,
        owner: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> CodeSourceList:
        connector = self.get(connector_id)
        provider = provider_for_connector(connector.connector_type)
        return await CodeSourceAdapter(connector, provider, owner=owner, repository=repository).list_branches(
            repository=repository,
            owner=owner,
            limit=limit,
            cursor=cursor,
        )

    async def code_source_pull_requests(
        self,
        connector_id: uuid.UUID,
        *,
        repository: str,
        owner: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> CodeSourceList:
        connector = self.get(connector_id)
        provider = provider_for_connector(connector.connector_type)
        return await CodeSourceAdapter(connector, provider, owner=owner, repository=repository).list_open_pull_requests(
            repository=repository,
            owner=owner,
            limit=limit,
            cursor=cursor,
        )

    async def code_source_operation(
        self,
        connector_id: uuid.UUID,
        operation: str,
        params: CodeSourceOperationParams,
    ) -> dict[str, Any]:
        """Run one provider-neutral code-source operation through the connector."""
        connector = self.get(connector_id)
        provider = provider_for_connector(connector.connector_type)
        source = CodeSource(
            provider=provider,
            repository=params.repository,
            owner=params.owner,
            workspace=params.workspace,
            ref=params.ref,
            subfolder=params.subfolder,
            capabilities=capabilities_for_connector(connector.connector_type),
        )
        capability = capability_for_operation(operation)
        if capability is not None:
            source.require(capability)
        adapter = CodeSourceAdapter(
            connector,
            provider,
            owner=source.owner,
            repository=source.repository,
            workspace=source.workspace,
        )
        match operation:
            case "get_repository":
                return await adapter.get_repository(owner=source.owner, repository=source.repository)
            case "resolve_ref":
                return await adapter.resolve_ref(source.ref, owner=source.owner, repository=source.repository)
            case "read_file":
                return await adapter.read_file(params.path or "", ref=source.ref, owner=source.owner, repository=source.repository)
            case "list_files":
                return _code_source_list_payload(
                    await adapter.list_files(ref=source.ref, subfolder=source.subfolder, owner=source.owner, repository=source.repository, limit=params.limit, cursor=params.cursor),
                )
            case "get_pull_request":
                return await adapter.get_pull_request(params.number or "", owner=source.owner, repository=source.repository)
            case "create_branch":
                return await adapter.create_branch(params.branch or "", from_ref=params.from_ref, owner=source.owner, repository=source.repository)
            case "push_branch":
                return await adapter.push_branch(params.branch or "", params.path or "", params.content, message=params.message, owner=source.owner, repository=source.repository)
            case "create_pull_request":
                return await adapter.create_pull_request(
                    params.title,
                    params.source_branch,
                    params.target_branch,
                    description=params.description,
                    owner=source.owner,
                    repository=source.repository,
                )
            case "post_pull_request_review":
                return await adapter.post_pull_request_review(params.number or "", params.decision, body=params.body, owner=source.owner, repository=source.repository)
            case "tracker_read":
                return _code_source_list_payload(
                    await adapter.tracker_read(owner=source.owner, repository=source.repository, limit=params.limit, cursor=params.cursor),
                )
            case _:
                raise ValueError(f"unsupported code-source operation: {operation!r}")

    @property
    def connector_ids(self) -> frozenset[uuid.UUID]:
        return frozenset(self._connectors)


class _TracedConnector(ConnectorBase):
    """Proxy wrapper that adds OTel spans and ACL enforcement around every connector operation.

    Spans carry connector_type, operation_name, and org_id attributes but NEVER
    include credentials, API keys, or user content (queries, payloads).
    ACL is checked before each operation when an ACL object is provided.
    """

    def __init__(
        self,
        inner: ConnectorBase,
        tracer: trace.Tracer,
        org_id: str | None = None,
        acl: ConnectorACL | None = None,
    ) -> None:
        self._inner = inner
        self._tracer = tracer
        self._acl = acl
        self.credential_class = getattr(inner, "credential_class", ConnectorBase.credential_class)
        self._base_attrs: dict[str, str] = {}
        if org_id is not None:
            self._base_attrs[_OTEL_ATTR_CONNECTOR_ORG_ID] = org_id

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    @property
    def connector_type(self) -> ConnectorType:
        return self._inner.connector_type

    def _enforce_acl(self, operation: str) -> None:
        if self._acl is not None:
            self._acl.check(operation)

    async def _run_with_tracing(
        self,
        span_name: str,
        operation: str,
        method: Any,
        *args: Any,
        extra_attrs: dict[str, Any] | None = None,
        post_span: Callable[..., Any] | None = None,
        acl_operation: str | None = None,
        **kwargs: Any,
    ) -> Any:
        if acl_operation is not None:
            self._enforce_acl(acl_operation)
        attrs = self._base_attrs | {
            "connector.type": str(self._inner.connector_type),
            "connector.operation": operation,
        }
        if extra_attrs:
            attrs |= extra_attrs
        with self._tracer.start_as_current_span(span_name, attributes=attrs) as span:
            try:
                result = await method(*args, **kwargs)
                span.set_status(Status(StatusCode.OK))
                if post_span:
                    try:
                        post_span(span, result)
                    except Exception as meta_exc:
                        logger.warning("post_span callback failed: %s", meta_exc, exc_info=True)
                return result
            except asyncio.CancelledError:
                span.set_status(Status(StatusCode.ERROR, f"{operation} cancelled"))
                raise
            except Exception as exc:
                span.set_status(Status(StatusCode.ERROR, f"{operation} failed"))
                span.set_attribute("connector.error_type", type(exc).__name__)
                raise

    async def health_check(self) -> HealthResult:
        return cast(
            "HealthResult",
            await self._run_with_tracing(
                f"connector.{self._inner.connector_type}.health_check",
                "health_check",
                self._inner.health_check,
                post_span=lambda span, result: span.set_attribute("connector.healthy", result.ok),
                acl_operation=ACL_OPERATION_BY_CONNECTOR_METHOD["health_check"],
            ),
        )

    async def query(self, q: ConnectorQuery) -> ConnectorResult:
        result = cast(
            "ConnectorResult",
            await self._run_with_tracing(
                f"connector.{self._inner.connector_type}.query",
                "query",
                self._inner.query,
                q,
                extra_attrs={_OTEL_ATTR_CONNECTOR_RESOURCE: q.resource, "connector.limit": q.limit},
                post_span=lambda span, result: span.set_attribute("connector.result_total", result.total) if result.total is not None else None,
                acl_operation=ACL_OPERATION_BY_CONNECTOR_METHOD["query"],
            ),
        )
        return self._redact_traced_ci_result(result)

    async def write(self, payload: ConnectorPayload) -> dict[str, Any]:
        payload = copy.deepcopy(payload)
        from farna.core.pipeline_engine.output_filter import filter_payload_for_injection

        filter_payload_for_injection(payload)
        return cast(
            _DICT_STR_ANY,
            await self._run_with_tracing(
                f"connector.{self._inner.connector_type}.write",
                "write",
                self._inner.write,
                payload,
                extra_attrs={_OTEL_ATTR_CONNECTOR_RESOURCE: payload.resource},
                acl_operation=ACL_OPERATION_BY_CONNECTOR_METHOD["write"],
            ),
        )

    async def write_code_source(self, payload: ConnectorPayload) -> dict[str, Any]:
        return cast(
            _DICT_STR_ANY,
            await self._run_with_tracing(
                f"connector.{self._inner.connector_type}.write_code_source",
                "write_code_source",
                self._inner.write_code_source,
                payload,
                extra_attrs={_OTEL_ATTR_CONNECTOR_RESOURCE: payload.resource},
                acl_operation=ACL_OPERATION_BY_CONNECTOR_METHOD["write"],
            ),
        )

    def _redact_traced_ci_run(self, run: CIRun) -> CIRun:
        return self._inner._redact_retrieved_run(run)

    def _redact_traced_ci_log(self, log: CIRunLog) -> CIRunLog:
        return self._inner._redact_retrieved_log(log)

    def _redact_traced_ci_runs(self, runs: list[CIRun]) -> list[CIRun]:
        return self._inner._redact_retrieved_runs(runs)

    def _redact_traced_ci_result(self, result: ConnectorResult) -> ConnectorResult:
        return self._inner._redact_retrieved_result(result)

    async def trigger_run(
        self,
        pipeline_id: str,
        branch: str = "",
        variables: dict[str, str] | None = None,
    ) -> CIRun:
        """FAR-1141: traced + ACL-gated CI trigger (was reached UNTRACED via ``__getattr__``).

        ``trigger_run`` MUTATES the remote system (it starts a job), so its ACL
        operation is ``write`` — matching the query→read / write→write
        convention. Span attributes carry the pipeline id only: never the
        ``variables`` payload.
        """
        ci = cast("CIRunnerBase", self._inner)
        result = cast(
            "CIRun",
            await self._run_with_tracing(
                f"connector.{self._inner.connector_type}.trigger_run",
                "trigger_run",
                ci.trigger_run,
                pipeline_id,
                branch=branch,
                variables=variables,
                extra_attrs={"connector.pipeline_id": pipeline_id},
                acl_operation=ACL_OPERATION_BY_CONNECTOR_METHOD["trigger_run"],
            ),
        )
        return self._redact_traced_ci_run(result)

    async def get_run_status(self, run_id: str) -> CIRun:
        """FAR-1141: traced + ACL-gated CI status read."""
        ci = cast("CIRunnerBase", self._inner)
        result = cast(
            "CIRun",
            await self._run_with_tracing(
                f"connector.{self._inner.connector_type}.get_run_status",
                "get_run_status",
                ci.get_run_status,
                run_id,
                extra_attrs={"connector.run_id": run_id},
                acl_operation=ACL_OPERATION_BY_CONNECTOR_METHOD["get_run_status"],
            ),
        )
        return self._redact_traced_ci_run(result)

    async def get_run_logs(self, run_id: str, cursor: str | None = None) -> CIRunLog:
        """FAR-1141: traced + ACL-gated CI log read.

        The span never carries log body content — only the run id.
        """
        ci = cast("CIRunnerBase", self._inner)
        result = cast(
            "CIRunLog",
            await self._run_with_tracing(
                f"connector.{self._inner.connector_type}.get_run_logs",
                "get_run_logs",
                ci.get_run_logs,
                run_id,
                cursor=cursor,
                extra_attrs={"connector.run_id": run_id},
                acl_operation=ACL_OPERATION_BY_CONNECTOR_METHOD["get_run_logs"],
            ),
        )
        return self._redact_traced_ci_log(result)

    async def list_runs(
        self,
        pipeline_id: str | None = None,
        status: CIRunStatus | None = None,
        limit: int = 20,
    ) -> list[CIRun]:
        """FAR-1141: traced + ACL-gated CI run listing."""
        extra_attrs: dict[str, Any] = {"connector.limit": limit}
        if pipeline_id is not None:
            extra_attrs["connector.pipeline_id"] = pipeline_id
        ci = cast("CIRunnerBase", self._inner)
        result = cast(
            "list[CIRun]",
            await self._run_with_tracing(
                f"connector.{self._inner.connector_type}.list_runs",
                "list_runs",
                ci.list_runs,
                pipeline_id=pipeline_id,
                status=status,
                limit=limit,
                extra_attrs=extra_attrs,
                acl_operation=ACL_OPERATION_BY_CONNECTOR_METHOD["list_runs"],
            ),
        )
        return self._redact_traced_ci_runs(result)

    async def resolve(self, issue_ref: str) -> dict[str, Any]:
        """Traced + ACL-gated tracker issue resolution."""
        inner = cast("Any", self._inner)
        return cast(
            _DICT_STR_ANY,
            await self._run_with_tracing(
                f"connector.{self._inner.connector_type}.resolve",
                "resolve",
                inner.resolve,
                issue_ref,
                acl_operation=ACL_OPERATION_BY_CONNECTOR_METHOD["resolve"],
            ),
        )

    async def get_ticket(self, ticket_id: str) -> Any:
        """Traced + ACL-gated tracker ticket read."""
        inner = cast("Any", self._inner)
        return await self._run_with_tracing(
            f"connector.{self._inner.connector_type}.get_ticket",
            "get_ticket",
            inner.get_ticket,
            ticket_id,
            acl_operation=ACL_OPERATION_BY_CONNECTOR_METHOD["get_ticket"],
        )

    async def list_tickets(self, filter: Any = None) -> list[Any]:
        """Traced + ACL-gated tracker ticket listing."""
        inner = cast("Any", self._inner)
        return cast(
            "list[Any]",
            await self._run_with_tracing(
                f"connector.{self._inner.connector_type}.list_tickets",
                "list_tickets",
                inner.list_tickets,
                filter,
                acl_operation=ACL_OPERATION_BY_CONNECTOR_METHOD["list_tickets"],
            ),
        )

    async def update_status(self, issue_ref: str, status: str) -> dict[str, Any]:
        """Traced + ACL-gated tracker status update."""
        from farna.core.pipeline_engine.output_filter import filter_payload_for_injection

        filter_payload_for_injection(ConnectorPayload(resource="tracker.update_status", data={"issue_ref": issue_ref, "status": status}))
        inner = cast("Any", self._inner)
        return cast(
            _DICT_STR_ANY,
            await self._run_with_tracing(
                f"connector.{self._inner.connector_type}.update_status",
                "update_status",
                inner.update_status,
                issue_ref,
                status,
                acl_operation=ACL_OPERATION_BY_CONNECTOR_METHOD["update_status"],
            ),
        )

    async def comment(self, issue_ref: str, body: str) -> dict[str, Any]:
        """Traced + ACL-gated tracker comment write."""
        from farna.core.pipeline_engine.output_filter import filter_payload_for_injection

        filter_payload_for_injection(ConnectorPayload(resource="tracker.comment", data={"issue_ref": issue_ref, "body": body}))
        inner = cast("Any", self._inner)
        return cast(
            _DICT_STR_ANY,
            await self._run_with_tracing(
                f"connector.{self._inner.connector_type}.comment",
                "comment",
                inner.comment,
                issue_ref,
                body,
                acl_operation=ACL_OPERATION_BY_CONNECTOR_METHOD["comment"],
            ),
        )

    async def create_branch(self, owner_repo: str, branch: str, *, from_ref: str = "main") -> dict[str, Any]:
        """Traced + ACL-gated source-host branch creation."""
        from farna.core.pipeline_engine.output_filter import filter_payload_for_injection

        filter_payload_for_injection(ConnectorPayload(resource="source_host.create_branch", data={"owner_repo": owner_repo, "branch": branch, "from_ref": from_ref}))
        inner = cast("Any", self._inner)
        return cast(
            _DICT_STR_ANY,
            await self._run_with_tracing(
                f"connector.{self._inner.connector_type}.create_branch",
                "create_branch",
                inner.create_branch,
                owner_repo,
                branch,
                from_ref=from_ref,
                acl_operation=ACL_OPERATION_BY_CONNECTOR_METHOD["create_branch"],
            ),
        )

    async def get_repository(self, owner_repo: str) -> dict[str, Any]:
        """Traced + ACL-gated source-host repository read."""
        inner = cast("Any", self._inner)
        return cast(
            _DICT_STR_ANY,
            await self._run_with_tracing(
                f"connector.{self._inner.connector_type}.get_repository",
                "get_repository",
                inner.get_repository,
                owner_repo,
                acl_operation=ACL_OPERATION_BY_CONNECTOR_METHOD["get_repository"],
            ),
        )

    def with_agent_identity(self, identity: AgentIdentity) -> ConnectorBase:
        wrapped = self._inner.with_agent_identity(identity)
        if wrapped is self._inner:
            return self
        return _TracedConnector(
            wrapped,
            tracer=self._tracer,
            org_id=self._base_attrs.get(_OTEL_ATTR_CONNECTOR_ORG_ID),
            acl=self._acl,
        )

    def with_issued_credential(self, credential: IssuedConnectorCredential) -> ConnectorBase:
        wrapped = self._inner.with_issued_credential(credential)
        if wrapped is self._inner:
            return self
        return _TracedConnector(
            wrapped,
            tracer=self._tracer,
            org_id=self._base_attrs.get(_OTEL_ATTR_CONNECTOR_ORG_ID),
            acl=self._acl,
        )

    async def issue_connector_credential(  # NOSONAR python:S7503 — async connector credential issuance capability contract
        self,
        request: ConnectorCredentialRequest,
    ) -> IssuedConnectorCredential | None:
        return await self._inner.issue_connector_credential(request)

    async def revoke_connector_credential(  # NOSONAR python:S7503 — async connector credential issuance capability contract
        self,
        credential: IssuedConnectorCredential,
    ) -> bool:
        return await self._inner.revoke_connector_credential(credential)

    async def compensate(
        self,
        operation: CompensationOperation,
        *,
        context: CompensationContext,
        error: str,
    ) -> CompensationResult:
        """Forward a compensating callback to the wrapped connector (FAR-213).

        Compensation is best-effort run-termination undo — no ACL gate (the node
        already performed the write through this connector; compensation is not
        a new capability grant) and never raw payloads in span attributes.
        """
        return cast(
            "CompensationResult",
            await self._run_with_tracing(
                f"connector.{self._inner.connector_type}.compensate",
                "compensate",
                self._inner.compensate,
                operation,
                context=context,
                error=error,
                extra_attrs={_OTEL_ATTR_CONNECTOR_RESOURCE: operation.resource},
                acl_operation=None,
            ),
        )


def _in_fetch_scope(instance: ConnectorInstance, fetch_scope: set[str]) -> bool:
    """Return True when a connector instance is inside the run's fetch scope.

    An instance is fetched when its UUID (string) OR its connector type is
    explicitly named in the scope. The scope is a deny-by-default allow-list:
    anything not named is never decrypted.
    """
    return str(instance.id) in fetch_scope or instance.connector_type_id in fetch_scope


# Token-keyed connector types whose single credential is read under the key
# "token" (see the `_get_cred(creds, "token", type_id)` calls in `_build_connector`
# below). A bare (non-JSON) ciphertext scalar for these types must be wrapped
# under "token" on the read-side fallback, NOT the legacy "api_key" wrapper
# (FAR-496).
#
# FAR-526C — single source of truth: these sets DERIVE from
# ``definitions.py``'s ``credential_fields`` (the canonical credential-key
# declarations), UNION a curated fallback for the hub-native connector types the
# library does not carry. A ``_get_cred`` read in ``_build_connector`` that
# disagrees with the type's declared credential key is now caught by the parity
# guard in ``tests/unit/connector_hub/test_definitions_credential_parity.py`` at
# TEST time, not by a connector failing at run time.


def _definition_single_credential_types() -> tuple[frozenset[str], dict[str, str]]:
    """Derive the token-keyed set + single-token key overrides from definitions.

    ``definitions.py``'s ``credential_fields`` is the single source of truth for
    the credential keys a connector type consumes. A DEFINED type with exactly
    one credential field is a single-credential connector:

    * the field is the canonical ``token`` → token-keyed (a bare-scalar
      ciphertext heals under ``token``);
    * the single field is a non-default token name (``bot_token``,
      ``personal_access_token``) → token-keyed, with an override mapping the
      type to its actual key.

    Multi-field types (jira, confluence, rest, datadog, jenkins) and the
    family/plugin labels (``ci_runner``, ``custom``) carry no single-field
    contract and are excluded so the derivation never mis-classifies them.
    Single ``api_key`` fields keep the legacy default wrapper and are excluded.
    The lazy import keeps ``definitions`` out of the connector-hub import-time
    coupling (it is pure data).
    """
    from farna.core.library.integrations import __all__ as _integration_exports
    from farna.core.library.integrations import definitions as _integration_defs

    family_labels = frozenset({"ci_runner", "custom"})
    token_types: set[str] = set()
    overrides: dict[str, str] = {}
    for name in _integration_exports:
        definition = getattr(_integration_defs, name)
        type_id = definition.get("connector_type")
        if not type_id or type_id in family_labels:
            continue
        fields = definition.get("credential_fields") or {}
        if len(fields) == 1:
            key = next(iter(fields))
            if key == "token":
                token_types.add(type_id)
            else:
                overrides[type_id] = key
            continue
        required_keys = [key for key, spec in fields.items() if bool((spec or {}).get("required", False))]
        if required_keys == ["token"]:
            token_types.add(type_id)
    return frozenset(token_types), overrides


# Hub-native token-keyed connector types with NO library definition (the library
# carries only the 24 canonical integrations; these are connector types the
# platform ships outside that catalog). Their single credential is the token, so
# a bare-scalar ciphertext heals under "token" (FAR-496).
_HUB_NATIVE_TOKEN_TYPES: frozenset[str] = frozenset(
    {
        "gitea",
        "forgejo",
        "azure_repos",
        "github",
        "github_actions_ci",
        "gitlab_ci",
        "woodpecker",
        "linear",
        "sharepoint",
        "shortcut",
        "youtrack",
        "npm",
        "pypi",
        "dropbox_paper",
        "buildkite",
        "teamcity",
        "azure_key_vault",
        "grafana",
        "onepassword",
        "codeclimate",
        "plane",
    }
)

# Hub-native single-token types whose credential key is not "token".
_HUB_NATIVE_SINGLE_KEY_OVERRIDES: dict[str, str] = {
    "asana": "personal_access_token",
}

_DEFINITION_TOKEN_TYPES, _DEFINITION_KEY_OVERRIDES = _definition_single_credential_types()

# The token-keyed set + overrides are the definitions-derived values UNION the
# curated hub-native fallback (see the module note above).
_TOKEN_CRED_TYPES: frozenset[str] = _DEFINITION_TOKEN_TYPES | _HUB_NATIVE_TOKEN_TYPES
_BARE_CRED_KEY_OVERRIDES: dict[str, str] = _DEFINITION_KEY_OVERRIDES | _HUB_NATIVE_SINGLE_KEY_OVERRIDES


def _bare_credential_key(type_id: str) -> str:
    """Return the credential key a bare (non-JSON) ciphertext scalar is wrapped under.

    Token-keyed connectors read a credential key other than "api_key" (FAR-496):
    wrapping a bare token under "api_key" guarantees instantiation failure with
    ``Missing credential key 'token'``. We therefore wrap under the connector
    type's OWN credential key. api_key-keyed single types (monday, opsgenie, ...)
    and multi-key types (jira, datadog, rest, confluence, trello, jenkins,
    ticket-tracker, ...) keep the legacy "api_key" default — multi-key types
    require a JSON-dict credential anyway, so a bare scalar can never be valid
    for them and their shape must not change.
    """
    if type_id in _BARE_CRED_KEY_OVERRIDES:
        return _BARE_CRED_KEY_OVERRIDES[type_id]
    if type_id in _TOKEN_CRED_TYPES:
        return "token"
    return "api_key"


def _get_cred(creds: dict[str, Any], key: str, type_id: str) -> Any:
    try:
        return creds[key]
    except KeyError:
        raise ValueError(f"Missing credential key {key!r} for connector type {type_id!r}") from None


def _webhook_signing_secret(creds: dict[str, Any]) -> str:
    return str(creds.get("webhook_signing_secret") or "")


def _require_config(config: dict[str, Any] | None, key: str, label: str) -> str:
    """Extract and validate a required config value. Raises ValueError if missing, TypeError if not a string."""
    cfg = config or {}
    if key not in cfg:
        raise ValueError(f"{label} requires {key!r} in config_json")
    value = cfg[key]
    if not isinstance(value, str):
        raise TypeError(f"{label} config key {key!r} must be a string, got {type(value).__name__}")
    return value


def _build_github_connector(config: dict[str, Any], creds: dict[str, Any]) -> GitHubConnector:
    base_url = _optional_base_url(config, "GitHubConnector")
    app = _github_app_credentials(config, creds)
    if app is None:
        token = _get_cred(creds, "token", "github")
        if base_url is None:
            return GitHubConnector(token=token)
        return GitHubConnector(token=token, base_url=base_url)
    raw_token = creds.get("token")
    fallback_token = raw_token if isinstance(raw_token, str) and raw_token else None
    if base_url is None:
        return GitHubConnector(token=fallback_token, app=app)
    return GitHubConnector(token=fallback_token, base_url=base_url, app=app)


def _github_app_credentials(config: dict[str, Any] | None, creds: dict[str, Any]) -> Any:
    return github_app_credentials_from_config(config, creds)


def _optional_base_url(config: dict[str, Any], label: str) -> str | None:
    """Optional ``base_url`` config (GHES / self-hosted instances), FAR-1762.

    Returns ``None`` when the key is absent, null, or blank — the caller then
    builds the connector with its own default (github.com). Raises ``TypeError``
    when present but not a string: a mis-typed ``base_url`` must fail loudly at
    build time rather than be stored verbatim and blow up inside the pinned
    transport at request time.
    """
    if "base_url" not in config:
        return None
    value = config["base_url"]
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError(f"{label} config key 'base_url' must be a string, got {type(value).__name__}")
    return value.strip() or None


class _GitHubBaseUrlKwargs(TypedDict, total=False):
    """Optional keyword arguments for a GitHub connector's ``base_url``."""

    base_url: str


def _github_base_url_kwargs(config: dict[str, Any], label: str) -> _GitHubBaseUrlKwargs:
    """Return the optional ``base_url`` kwarg for a GitHub connector.

    Omitting the kwarg when unset lets the connector apply its own github.com
    default; *label* names the connector in the ``_optional_base_url`` error.
    """
    base_url = _optional_base_url(config, label)
    if base_url is None:
        return {}
    return {"base_url": base_url}


def _core_security_guard() -> SecurityGuard:
    """Wire the production ``farna.core`` SSRF + output-injection guards at the root.

    The REST connector depends on the (connector-local) ``SecurityGuard`` port
    rather than importing ``farna.core`` directly; this is the single place that
    binds the port to the real ``farna.core`` implementations. Imports are lazy
    to avoid pulling ``pipeline_engine`` / ``ssrf`` at connector-hub import time.
    """

    async def validate_url(url: str) -> None:
        from farna.core.ssrf import validate_outbound_url_async

        await validate_outbound_url_async(url)

    def filter_strings(values: Sequence[str], resource: str) -> None:
        from farna.core.pipeline_engine.output_filter import (
            OutputRejectedError,
            filter_output_for_injection,
        )

        for value in values:
            result = filter_output_for_injection(value)
            if not result.passed:
                raise OutputRejectedError(f"{result.reason} (REST resource: {resource!r})")

    return SecurityGuard(validate_url=validate_url, filter_strings=filter_strings)


#: The connector-type ids ``_build_connector`` handles in its OWN ``match``
#: arms (before the plugin-registry fallback). Deliberately NOT the
#: ``ConnectorType`` enum: ``github_actions_ci`` / ``gitlab_ci`` are hub-native
#: (they have no enum member — see ``connectors/base.py``), while enum members
#: ``ci-runner`` and ``custom`` are abstract labels the hub cannot build and
#: therefore must NOT be listed here. ``buildable_connector_type_ids`` is the
#: public view of this set; ``tests/unit/connector_hub/test_buildable_type_ids.py``
#: pins it to the ``case`` literals in ``_build_connector``'s source, so adding
#: or removing an arm without updating this set fails the suite.
_HUB_BUILT_TYPE_IDS: frozenset[str] = frozenset(
    {
        "filesystem",
        "gitea",
        "forgejo",
        "azure_repos",
        "bitbucket",
        "github",
        "github_actions_ci",
        "gitlab_ci",
        "woodpecker",
        "gitlab",
        "shell",
        "jira",
        "linear",
        "slack",
        "sharepoint",
        "shortcut",
        "trello",
        "asana",
        "monday",
        "youtrack",
        "notion",
        "npm",
        "pypi",
        "dropbox_paper",
        "buildkite",
        "circleci",
        "jenkins",
        "confluence",
        "teamcity",
        "azure_key_vault",
        "azure_pipelines",
        "datadog",
        "sentry",
        "pagerduty",
        "grafana",
        "microsoft_teams",
        "discord",
        "onepassword",
        "opsgenie",
        "sonarqube",
        "codeclimate",
        "snyk",
        "n8n",
        "rest",
        "ticket-tracker",
        "plane",
    }
)


def buildable_connector_type_ids() -> frozenset[str]:
    """Every connector-type id ``_build_connector`` can actually build.

    The hub's own ``match`` arms plus any plugin-registered connector type —
    the two things the ``case _`` fallback consults. This is the set the
    ``GET /api/v1/connectors/types`` endpoint must offer (FAR-1764): the
    Admin UI builds its create-form type dropdown from that endpoint, so an id
    outside this set is a type a user can select but the hub can never
    instantiate (``Unknown connector type`` at health-check/run time).
    """
    return _HUB_BUILT_TYPE_IDS | get_plugin_registry().connector_types


def _build_connector(
    type_id: str,
    config: dict[str, Any] | None,
    creds: dict[str, Any],
    runtime_provider: Any = None,
    runtime_provider_hub: Any = None,
    *,
    redis_client: Any = None,
    tenant_id: str | None = None,
) -> ConnectorBase:
    config = config or {}
    match type_id:
        case "filesystem":
            base_path = _require_config(config, "base_path", "FilesystemConnector")
            return FilesystemConnector(base_path=base_path)
        case "gitea":
            base_url = config.get("base_url", "https://codeberg.org")
            return GiteaConnector(token=_get_cred(creds, "token", type_id), base_url=base_url)
        case "forgejo":
            base_url = config.get("base_url", "https://codeberg.org")
            return ForgejoConnector(token=_get_cred(creds, "token", type_id), base_url=base_url)
        case "azure_repos":
            organization = _require_config(config, "organization", "AzureReposConnector")
            return AzureReposConnector(token=_get_cred(creds, "token", type_id), organization=organization)
        case "bitbucket":
            return BitbucketConnector(token=_get_cred(creds, "token", type_id))
        case "github":
            return _build_github_connector(config, creds)
        case "github_actions_ci":
            return GitHubActionsCIRunner(
                token=_get_cred(creds, "token", type_id),
                **_github_base_url_kwargs(config, "GitHubActionsCIRunner"),
            )
        case "gitlab_ci":
            base_url = config.get("base_url", "https://gitlab.com/api/v4")
            return GitLabCIRunner(token=_get_cred(creds, "token", type_id), base_url=base_url)
        case "woodpecker":
            # Self-hosted Woodpecker/Drone CI (FAR-1766): base_url is REQUIRED
            # (an air-gapped instance has no sensible public default) and the
            # PAT is a single token credential.
            base_url = _require_config(config, "base_url", "WoodpeckerCIRunner")
            return WoodpeckerCIRunner(token=_get_cred(creds, "token", type_id), base_url=base_url)
        case "gitlab":
            base_url = config.get("base_url", "https://gitlab.com/api/v4")
            return GitLabConnector(token=_get_cred(creds, "token", type_id), base_url=base_url)
        case "shell":
            allowed = config.get("allowed_commands")
            env_profile_id = config.get("environment_profile_id")
            return ShellConnector(
                runtime_provider=runtime_provider,
                runtime_provider_hub=runtime_provider_hub,
                environment_profile_id=env_profile_id,
                allowed_commands=allowed,
                org_id=tenant_id,
            )
        case "jira":
            instance = config.get("instance", "")
            base_url = config.get("base_url")
            if not instance and not base_url:
                raise ValueError("JiraConnector requires 'instance' or 'base_url' in config_json")
            return JiraConnector(
                instance=instance,
                creds=creds,
                base_url=base_url,
                api_version=config.get("api_version", 3),
            )
        case "linear":
            return LinearConnector(token=_get_cred(creds, "token", type_id))
        case "slack":
            return SlackConnector(bot_token=_get_cred(creds, "bot_token", type_id))
        case "sharepoint":
            return SharePointConnector(token=_get_cred(creds, "token", type_id))
        case "shortcut":
            return ShortcutConnector(token=_get_cred(creds, "token", type_id))
        case "trello":
            return TrelloConnector(
                api_key=_get_cred(creds, "api_key", type_id),
                token=_get_cred(creds, "token", type_id),
            )
        case "asana":
            return AsanaConnector(personal_access_token=_get_cred(creds, "personal_access_token", type_id))
        case "monday":
            return MondayConnector(api_key=_get_cred(creds, "api_key", type_id))
        case "youtrack":
            return YouTrackConnector(
                token=_get_cred(creds, "token", type_id),
                base_url=_require_config(config, "base_url", "YouTrackConnector"),
            )
        case "notion":
            return NotionConnector(token=_get_cred(creds, "token", type_id))
        case "npm":
            return NpmConnector(token=_get_cred(creds, "token", type_id))
        case "pypi":
            return PyPIConnector(token=_get_cred(creds, "token", type_id))
        case "dropbox_paper":
            return DropboxPaperConnector(token=_get_cred(creds, "token", type_id))
        case "buildkite":
            return BuildkiteConnector(token=_get_cred(creds, "token", type_id))
        case "circleci":
            return CircleCIConnector(token=_get_cred(creds, "token", type_id))
        case "jenkins":
            return JenkinsConnector(
                username=_get_cred(creds, "username", type_id),
                token=_get_cred(creds, "token", type_id),
                base_url=config.get("base_url", _LOCALHOST_8080),
            )
        case "confluence":
            instance = _require_config(config, "instance", "ConfluenceConnector")
            return ConfluenceConnector(instance=instance, creds=creds)
        case "teamcity":
            return TeamCityConnector(
                token=_get_cred(creds, "token", type_id),
                base_url=config.get("base_url", _LOCALHOST_8111),
            )
        case "azure_key_vault":
            vault_url = _require_config(config, "vault_url", "AzureKeyVaultConnector")
            return AzureKeyVaultConnector(
                token=_get_cred(creds, "token", type_id),
                vault_url=vault_url,
            )
        case "azure_pipelines":
            organization = _require_config(config, "organization", "AzurePipelinesConnector")
            project = config.get("project", "")
            return AzurePipelinesConnector(
                token=_get_cred(creds, "token", type_id),
                organization=organization,
                project=project,
            )
        case "datadog":
            return DatadogConnector(
                api_key=_get_cred(creds, "api_key", type_id),
                app_key=_get_cred(creds, "application_key", type_id),
                site=config.get("site", "us"),
                webhook_signing_secret=_webhook_signing_secret(creds),
            )
        case "sentry":
            return SentryConnector(
                token=_get_cred(creds, "token", type_id),
                organization=config.get("organization", ""),
                base_url=config.get("base_url", "https://sentry.io"),
                webhook_signing_secret=_webhook_signing_secret(creds),
            )
        case "pagerduty":
            return PagerDutyConnector(token=_get_cred(creds, "token", type_id))
        case "grafana":
            return GrafanaConnector(token=_get_cred(creds, "token", type_id), base_url=config.get("base_url", _LOCALHOST_3000))
        case "microsoft_teams":
            return MicrosoftTeamsConnector(token=_get_cred(creds, "token", type_id))
        case "discord":
            return DiscordConnector(token=_get_cred(creds, "token", type_id))
        case "onepassword":
            return OnePasswordConnector(
                token=_get_cred(creds, "token", type_id),
                base_url=config.get("base_url", _LOCALHOST_8080),
            )
        case "opsgenie":
            return OpsgenieConnector(api_key=_get_cred(creds, "api_key", type_id))
        case "sonarqube":
            return SonarQubeConnector(
                token=_get_cred(creds, "token", type_id),
                base_url=config.get("base_url", _LOCALHOST_9000),
            )
        case "codeclimate":
            return CodeClimateConnector(token=_get_cred(creds, "token", type_id))
        case "snyk":
            return SnykConnector(token=_get_cred(creds, "token", type_id))
        case "n8n":
            return N8NConnector(
                token=_get_cred(creds, "token", type_id),
                base_url=config.get("base_url", _LOCALHOST_5678),
            )
        case "rest":
            # Generic REST connector: config_json + decrypted creds dict.
            # Multi-field auth (auth_mode/token/api_key/username/password/...)
            # arrives as a JSON dict via secrets_backend OR credentials_ciphertext
            # — not the single api_key fallback (see initialise()).
            return RestConnector(
                config=config,
                creds=creds,
                security_guard=_core_security_guard(),
                redis_client=redis_client,
                tenant_id=tenant_id,
            )
        case "ticket-tracker":
            provider = config.get("provider", "github")
            if provider == "github":
                from farna.connectors.ticket_tracker.github import GitHubTicketTracker

                return GitHubTicketTracker(config, creds)
            if provider == "trello":
                from farna.connectors.ticket_tracker.trello import TrelloTicketTracker

                return TrelloTicketTracker(config, creds)
            raise ValueError(f"Unknown ticket-tracker provider: {provider!r}")
        case "plane":
            # Self-hosted / air-gapped Plane issue tracking (FAR-1767): both
            # base_url (the API root) and workspace_slug are REQUIRED — an
            # air-gapped instance has no public default, and every route is
            # workspace-scoped.
            return PlaneConnector(
                token=_get_cred(creds, "token", type_id),
                base_url=_require_config(config, "base_url", "PlaneConnector"),
                workspace_slug=_require_config(config, "workspace_slug", "PlaneConnector"),
            )
        case _:
            registry = get_plugin_registry()
            if registry.has_connector_type(type_id):
                return registry.build_connector(type_id, config, creds)
            raise ValueError(f"Unknown connector type: {type_id!r}")
