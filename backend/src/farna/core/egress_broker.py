"""Control-plane egress broker tokens and container credential guard.

The broker mints an opaque, short-lived, audience-bound token for a single run.
The job container receives only that token; provider credentials are sealed
inside the authenticated-encryption token payload (readable only by a broker
holding the signing key) and injected host-side by the production proxy
consumer, so they never enter the container environment, mounted files or
visible configuration. Because the credential is carried in the encrypted token
rather than a process-local dict, any broker process (or a restarted broker)
sharing the signing key can verify and redeem it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import threading
import uuid
from collections import deque
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, NoReturn, cast
from urllib.parse import quote, urlsplit, urlunsplit

from cryptography.fernet import Fernet, InvalidToken

from farna.core.egress_metrics import record_broker_token_denied
from farna.core.provider_endpoints import PROVIDER_BASE_URLS
from farna.endpoint_profiles import EndpointProfileConfigurationError, endpoint_profile_from_config
from farna.fernet_key import canonicalise_fernet_key

_log = logging.getLogger(__name__)

__all__ = [
    "PROVIDER_OPENCODE_IDS",
    "PROVIDER_UPSTREAM_URLS",
    "build_egress_broker_proxy_base_url",
    "build_opencode_egress_config",
    "inspect_container_snapshot_for_provider_credentials",
    "reset_default_egress_broker",
]

EGRESS_AUDIENCE_MODEL = "model-egress"
EGRESS_AUDIENCE_GENERAL = "general-egress"
SEALED_EGRESS_SELECTED = "selected"
SEALED_EGRESS_OUTBOUND = "outbound"
EGRESS_BROKER_TOKEN_ENV = "FARNA_CONTROL_EGRESS_BROKER_TOKEN"
EGRESS_BROKER_AUDIENCE_ENV = "FARNA_CONTROL_EGRESS_BROKER_AUDIENCE"
EGRESS_BROKER_URL_ENV = "FARNA_CONTROL_EGRESS_BROKER_URL"
EGRESS_BROKER_URL_DOCKER_ENV = "FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER"
EGRESS_TOKEN_KEY_ENV = "FARNA_CONTROL_EGRESS_TOKEN_KEY"
EGRESS_TOKEN_KEY_OLD_ENV = "FARNA_CONTROL_EGRESS_TOKEN_KEY_OLD"
_SIGNING_KEY_NOT_CONFIGURED = "egress broker signing key is not configured"
EGRESS_TOKEN_KEY_PURPOSE_MODEL = "model"
EGRESS_TOKEN_KEY_PURPOSE_GENERAL = "general"
_EGRESS_TOKEN_KEY_DOMAINS = {
    EGRESS_TOKEN_KEY_PURPOSE_MODEL: b"farna-egress-token-key-v1:model:",
    EGRESS_TOKEN_KEY_PURPOSE_GENERAL: b"farna-egress-token-key-v1:general:",
}
_OPENCODE_GO_PROVIDER_ID = "opencode-go"
EGRESS_BROKER_PROXY_PATH_TEMPLATE = "/api/v1/egress/broker/{run_id}/proxy"
DOCKER_PROVIDER_TYPES = frozenset({"runner_docker", "docker", "local_docker"})


def derive_egress_token_key(fernet_key: str, *, purpose: str = EGRESS_TOKEN_KEY_PURPOSE_GENERAL) -> str:
    domain = _EGRESS_TOKEN_KEY_DOMAINS.get(purpose)
    if domain is None:
        raise ValueError(f"unknown egress token key purpose {purpose!r}")
    canonical = canonicalise_fernet_key(str(fernet_key))
    digest = hashlib.sha256(domain + canonical.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii")


def docker_broker_url_applies(provider_type: str | None) -> bool:
    provider = (provider_type or "").strip().lower()
    if provider not in DOCKER_PROVIDER_TYPES:
        return False
    from farna.core.egress_mediation import EgressMediationMode, egress_mediation_mode

    return egress_mediation_mode() is EgressMediationMode.REQUIRED


#: Upper bound on the in-memory denial ledger (the authoritative record is the
#: structured log + denied-token metric + optional denial_sink). Entries also
#: age out after the retention window.
MAX_RECORDED_DENIALS = 500
DENIAL_RETENTION_SECONDS = 3600

#: Canonical mediated provider table, in credential selection priority order:
#: credential env name -> (OpenCode provider ids, upstream base URL). Endpoint
#: profile bindings (direct provider vs external gateway) are the separate
#: EGRESS-03 deliverable; a credential that is not in this table has no mediated
#: endpoint and is refused, never forwarded to a different provider.
_MEDIATED_PROVIDERS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    ("OPENCODE_API_KEY", (_OPENCODE_GO_PROVIDER_ID, "opencode"), PROVIDER_BASE_URLS["opencode"]),
    ("FARNA_CONTROL_OPENCODE_API_KEY", (_OPENCODE_GO_PROVIDER_ID, "opencode"), PROVIDER_BASE_URLS["opencode"]),
    ("OPENAI_API_KEY", ("openai",), PROVIDER_BASE_URLS["openai"]),
    ("ANTHROPIC_API_KEY", ("anthropic",), f"{PROVIDER_BASE_URLS['anthropic']}/v1"),
    ("OPENROUTER_API_KEY", ("openrouter",), PROVIDER_BASE_URLS["openrouter"]),
    ("DEEPSEEK_API_KEY", ("deepseek",), PROVIDER_BASE_URLS["deepseek"]),
    ("GROQ_API_KEY", ("groq",), PROVIDER_BASE_URLS["groq"]),
    ("MISTRAL_API_KEY", ("mistral",), PROVIDER_BASE_URLS["mistral"]),
    ("TOGETHER_API_KEY", ("togetherai",), PROVIDER_BASE_URLS["togetherai"]),
    ("FIREWORKS_API_KEY", ("fireworks",), PROVIDER_BASE_URLS["fireworks"]),
    ("XAI_API_KEY", ("xai",), PROVIDER_BASE_URLS["xai"]),
    ("GROK_API_KEY", ("xai",), PROVIDER_BASE_URLS["xai"]),
)

#: Credential selection priority for the mediated model proxy. Recognised
#: mediated provider credential env names are injected; anything unrecognised
#: is ignored.
_CREDENTIAL_PRIORITY: tuple[str, ...] = tuple(name for name, _, _ in _MEDIATED_PROVIDERS)

#: Direct provider endpoints the mediated proxy can forward to, keyed by the
#: bound credential env name.
PROVIDER_UPSTREAM_URLS: dict[str, str] = {name: url for name, _, url in _MEDIATED_PROVIDERS}

#: OpenCode provider ids configured to route through the broker for each bound
#: provider credential env name.
PROVIDER_OPENCODE_IDS: dict[str, tuple[str, ...]] = {name: ids for name, ids, _ in _MEDIATED_PROVIDERS}

DEFAULT_EGRESS_TOKEN_TTL_SECONDS = 900
EGRESS_TOKEN_TTL_GRACE_SECONDS = 300
#: Sandbox dispatch timeouts are capped by ``SAQ_RUN_TIMEOUT`` (max 86400s);
#: the token lifetime must cover that timeout plus the expiry grace so a
#: legitimate long-running sandbox never gets 401s mid-run with no refresh.
MAX_EGRESS_TOKEN_TTL_SECONDS = 86_400 + EGRESS_TOKEN_TTL_GRACE_SECONDS

_TOKEN_PREFIX = "fecb1_"
_PAYLOAD_VERSION = 1
_EGRESS_TOKEN_CHARSET = re.compile(r"^fecb1_[A-Za-z0-9_=-]+$")

DENIAL_INVALID_TOKEN = "invalid_token"
DENIAL_EXPIRED = "expired"
DENIAL_WRONG_RUN = "wrong_run"
DENIAL_WRONG_AUDIENCE = "wrong_audience"
ERROR_CODE_PROVIDER_CREDENTIAL_IN_CONTAINER = "egress.provider_credential_in_container"
ERROR_CODE_BROKER_UNAVAILABLE = "egress.broker_unavailable"
ERROR_CODE_TOKEN_DENIED = "egress.broker_token_denied"
ERROR_CODE_BINDING_UNSUPPORTED = "egress.broker_binding_unsupported"

SURFACE_ENVIRONMENT = "environment"
SURFACE_FILES = "files"
SURFACE_CONFIGURATION = "configuration"

_ALLOWED_PLATFORM_CREDENTIAL_ENV_VARS: frozenset[str] = frozenset(
    {
        "FARNA_CONTROL_API_KEY",
        "FARNA_CONTROL_CREDENTIAL_PROVENANCE",
        "FARNA_CONTROL_EGRESS_BROKER_TOKEN",
        "FARNA_CONTROL_EGRESS_BROKER_AUDIENCE",
    }
)

#: Provider credential env names the container guard recognises and refuses
#: by name. This is a broad detection list, not the mediated-endpoint list:
#: credentials without a mediated endpoint (for example GEMINI_API_KEY) are
#: still refused in the container and as runner bindings, failing closed.
PROVIDER_CREDENTIAL_ENV_VARS: frozenset[str] = frozenset(
    {
        "API_KEY",
        "PROVIDER_API_KEY",
        "OPENCODE_API_KEY",
        "FARNA_CONTROL_OPENCODE_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "AZURE_OPENAI_API_KEY",
        "DEEPSEEK_API_KEY",
        "GROQ_API_KEY",
        "MISTRAL_API_KEY",
        "COHERE_API_KEY",
        "PERPLEXITY_API_KEY",
        "TOGETHER_API_KEY",
        "TOGETHERAI_API_KEY",
        "FIREWORKS_API_KEY",
        "OPENROUTER_API_KEY",
        "XAI_API_KEY",
        "GROK_API_KEY",
        "AI21_API_KEY",
        "QWEN_API_KEY",
        "DASHSCOPE_API_KEY",
        "WATSONX_APIKEY",
        "WATSONX_API_KEY",
        "BEDROCK_API_KEY",
        "VERTEXAI_API_KEY",
        "OLLAMA_API_KEY",
        "LM_STUDIO_API_KEY",
        "LOCALAI_API_KEY",
        "VLLM_API_KEY",
        "TGI_API_KEY",
        "LLAMACPP_API_KEY",
        "JAN_API_KEY",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_ACCESS_KEY_ID",
    }
)

_PROVIDER_ENV_PREFIXES: tuple[str, ...] = (
    "OPENAI",
    "ANTHROPIC",
    "GEMINI",
    "GOOGLE",
    "AZURE_OPENAI",
    "DEEPSEEK",
    "GROQ",
    "MISTRAL",
    "COHERE",
    "PERPLEXITY",
    "TOGETHER",
    "FIREWORKS",
    "OPENROUTER",
    "XAI",
    "GROK",
    "AI21",
    "QWEN",
    "DASHSCOPE",
    "WATSONX",
    "BEDROCK",
    "VERTEX",
    "OLLAMA",
    "LM_STUDIO",
    "LOCALAI",
    "VLLM",
    "TGI",
    "LLAMACPP",
    "JAN",
    "OPENCODE",
    "FARNA_CONTROL_OPENCODE",
    "PROVIDER",
    "AWS",
)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _required_text(value: Any, label: str) -> str:
    if value is None:
        raise ValueError(f"{label} is required")
    text = str(value).strip()
    if not text:
        raise ValueError(f"{label} must not be empty")
    return text


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _valid_host_credentials(host_credentials_expected: Any, raw_host_credentials: Any) -> bool:
    if host_credentials_expected is True:
        if not isinstance(raw_host_credentials, Mapping) or not raw_host_credentials:
            return False
        return not any(not isinstance(key, str) or not isinstance(value, str) for key, value in raw_host_credentials.items())
    return raw_host_credentials in (None, {})


def _sealed_policy_from_payload(raw: Any) -> SealedEgressPolicy | None:
    if not isinstance(raw, Mapping):
        return None
    mode = raw.get("m")
    allowlist = raw.get("a")
    if not isinstance(allowlist, list) or any(not isinstance(entry, str) for entry in allowlist):
        return None
    try:
        return SealedEgressPolicy(mode=str(mode), allowlist=tuple(allowlist))
    except ValueError:
        return None


def _sealed_endpoint_profile_from_payload(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    try:
        return endpoint_profile_from_config(raw)
    except EndpointProfileConfigurationError:
        return None


def _valid_optional_claims(payload: Mapping[str, Any]) -> bool:
    if not isinstance(payload.get("nid"), (str, type(None))):
        return False
    if "egr" in payload and _sealed_policy_from_payload(payload["egr"]) is None:
        return False
    return "epr" not in payload or _sealed_endpoint_profile_from_payload(payload["epr"]) is not None


def _valid_token_claims(payload: Mapping[str, Any], *, token_id: Any, presented_run: str | None, presented_audience: str | None, issued_raw: Any, expires_raw: Any) -> bool:
    host_credentials_expected = payload.get("hcr", False)
    return (
        payload.get("v") == _PAYLOAD_VERSION
        and isinstance(token_id, str)
        and presented_run is not None
        and presented_audience is not None
        and isinstance(host_credentials_expected, bool)
        and _valid_host_credentials(host_credentials_expected, payload.get("hcred"))
        and _valid_optional_claims(payload)
        and not isinstance(issued_raw, bool)
        and isinstance(issued_raw, (int, float))
        and not isinstance(expires_raw, bool)
        and isinstance(expires_raw, (int, float))
    )


def resolve_egress_token_ttl(sandbox_timeout: int | None) -> int:
    """Return the token lifetime in seconds for a sandbox dispatch timeout."""
    if sandbox_timeout is None:
        return DEFAULT_EGRESS_TOKEN_TTL_SECONDS
    if isinstance(sandbox_timeout, bool):
        return DEFAULT_EGRESS_TOKEN_TTL_SECONDS
    try:
        timeout = int(sandbox_timeout)
    except (TypeError, ValueError):
        return DEFAULT_EGRESS_TOKEN_TTL_SECONDS
    if timeout <= 0:
        return DEFAULT_EGRESS_TOKEN_TTL_SECONDS
    return min(MAX_EGRESS_TOKEN_TTL_SECONDS, max(DEFAULT_EGRESS_TOKEN_TTL_SECONDS, timeout + EGRESS_TOKEN_TTL_GRACE_SECONDS))


class EgressBrokerError(RuntimeError):
    """Base error for egress broker and container credential guard failures."""

    error_code = "egress.broker_error"

    def __init__(self, message: str, *, error_code: str | None = None) -> None:
        super().__init__(message)
        self.error_code = error_code or type(self).error_code


class EgressBrokerUnavailableError(EgressBrokerError):
    """The broker cannot mint or verify tokens because its signing key is unavailable."""

    error_code = ERROR_CODE_BROKER_UNAVAILABLE


class EgressTokenDeniedError(EgressBrokerError):
    """A presented broker token was denied for run scope, audience or expiry."""

    error_code = ERROR_CODE_TOKEN_DENIED

    def __init__(self, denial: EgressTokenDenial) -> None:
        super().__init__(f"egress broker token denied: {denial.reason}", error_code=ERROR_CODE_TOKEN_DENIED)
        self.denial = denial
        self.reason = denial.reason


class EgressTokenMintDeniedError(EgressBrokerError):
    """A new broker token was refused because the run's key state denies minting (KEYS-04).

    Raised BEFORE ``mint_token`` runs, so no token is issued: a revoked run
    credential (or a revoked owner state / grant state) cannot mint a new
    broker token.
    """

    error_code = ERROR_CODE_TOKEN_DENIED

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(f"egress broker token minting denied: {reason}", error_code=ERROR_CODE_TOKEN_DENIED)


class EgressBrokerBindingUnsupportedError(EgressBrokerError):
    """A runner binding cannot be mediated without exposing a provider credential."""

    error_code = ERROR_CODE_BINDING_UNSUPPORTED


class ProviderCredentialLeakError(EgressBrokerError):
    """A provider credential was found in a surface visible to the job container."""

    error_code = ERROR_CODE_PROVIDER_CREDENTIAL_IN_CONTAINER

    def __init__(self, findings: Sequence[CredentialLeakFinding]) -> None:
        self.findings = tuple(findings)
        surfaces = ", ".join(sorted({finding.surface for finding in self.findings}))
        super().__init__(f"provider credential found in job container {surfaces}; refusing dispatch", error_code=ERROR_CODE_PROVIDER_CREDENTIAL_IN_CONTAINER)


@dataclass(frozen=True)
class CredentialLeakFinding:
    """One provider-credential leak observed on a container-visible surface."""

    surface: str
    source: str
    kind: str


@dataclass(frozen=True)
class EgressTokenDenial:
    """A recorded token denial; the raw token is never stored or rendered."""

    reason: str
    token_hash: str
    expected_run_id: str
    expected_audience: str
    presented_run_id: str | None
    presented_audience: str | None
    org_id: str | None
    occurred_at: datetime


@dataclass(frozen=True)
class IssuedEgressToken:
    """A minted broker token; the token value is omitted from repr and equality."""

    token: str = field(repr=False, compare=False)
    token_id: str
    run_id: str
    audience: str
    org_id: str | None
    issued_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class SealedEgressPolicy:
    mode: str
    allowlist: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.mode not in {SEALED_EGRESS_SELECTED, SEALED_EGRESS_OUTBOUND}:
            raise ValueError(f"unrecognised sealed egress mode {self.mode!r}")
        if self.mode == SEALED_EGRESS_SELECTED and not self.allowlist:
            raise ValueError("a selected egress policy needs at least one approved destination")
        if self.mode == SEALED_EGRESS_OUTBOUND and self.allowlist:
            raise ValueError("an outbound egress policy cannot carry an allowlist")


@dataclass(frozen=True)
class EgressTokenClaims:
    """Verified claims carried inside an encrypted broker token.

    ``host_credentials`` is excluded from repr and equality so a provider
    credential sealed in the token is never rendered in a log line or a test
    failure message.
    """

    token_id: str
    run_id: str
    audience: str
    org_id: str | None
    issued_at: datetime
    expires_at: datetime
    host_credentials_expected: bool = False
    host_credentials: Mapping[str, str] = field(default_factory=dict, repr=False, compare=False)
    node_id: str | None = None
    egress_policy: SealedEgressPolicy | None = None
    endpoint_profile: Mapping[str, Any] = field(default_factory=dict, repr=False)


class EgressTokenBroker:
    """Mints and verifies per-run, audience-bound, short-lived broker tokens."""

    def __init__(
        self,
        *,
        signing_key: str | None = None,
        clock: Callable[[], datetime] | None = None,
        denial_sink: Callable[[EgressTokenDenial], None] | None = None,
    ) -> None:
        self._signing_key = signing_key
        self._clock = clock or _utc_now
        self._denial_sink = denial_sink
        self._denials: deque[EgressTokenDenial] = deque(maxlen=MAX_RECORDED_DENIALS)
        self._model_keys: tuple[Fernet, Fernet | None] | None = None
        self._general_keys: tuple[Fernet, Fernet | None] | None = None
        self._fernet_resolved = False
        self._lock = threading.Lock()

    @staticmethod
    def _derive_fernet(key_material: Any) -> Fernet | None:
        if not key_material or not str(key_material).strip():
            return None
        derived = base64.urlsafe_b64encode(hashlib.sha256(str(key_material).encode("utf-8")).digest())
        return Fernet(derived)

    @staticmethod
    def _configured_master_keys() -> tuple[Any, Any]:
        try:
            from farna.settings import get_settings

            settings = get_settings()
            master = getattr(settings, "fernet_key", None)
            old_master = getattr(settings, "fernet_key_old", None)
        except Exception:
            master = None
            old_master = None
        return (
            master if master is not None else os.environ.get("FERNET_KEY"),
            old_master if old_master is not None else os.environ.get("FERNET_KEY_OLD"),
        )

    def _resolve_fernet_keys(self) -> None:
        if self._fernet_resolved:
            return
        if self._signing_key is not None:
            current = self._derive_fernet(self._signing_key)
            if current is None:
                raise EgressBrokerUnavailableError(_SIGNING_KEY_NOT_CONFIGURED)
            self._model_keys = (current, None)
            self._general_keys = (current, None)
            self._fernet_resolved = True
            return
        env_general = os.environ.get(EGRESS_TOKEN_KEY_ENV, "").strip()
        if env_general:
            current = cast(Fernet, self._derive_fernet(env_general))
            old_env = os.environ.get(EGRESS_TOKEN_KEY_OLD_ENV, "").strip() or None
            self._general_keys = (current, self._derive_fernet(old_env))
            self._model_keys = None
            self._fernet_resolved = True
            return
        master, old_master = self._configured_master_keys()
        model_material = derive_egress_token_key(str(master), purpose=EGRESS_TOKEN_KEY_PURPOSE_MODEL) if master else None
        general_material = derive_egress_token_key(str(master), purpose=EGRESS_TOKEN_KEY_PURPOSE_GENERAL) if master else None
        model_current = self._derive_fernet(model_material)
        if model_current is None:
            raise EgressBrokerUnavailableError(_SIGNING_KEY_NOT_CONFIGURED)
        general_current = cast(Fernet, self._derive_fernet(general_material))
        model_old = derive_egress_token_key(str(old_master), purpose=EGRESS_TOKEN_KEY_PURPOSE_MODEL) if old_master else None
        general_old = derive_egress_token_key(str(old_master), purpose=EGRESS_TOKEN_KEY_PURPOSE_GENERAL) if old_master else None
        self._model_keys = (model_current, self._derive_fernet(model_old))
        self._general_keys = (general_current, self._derive_fernet(general_old))
        self._fernet_resolved = True

    def _keys_for(self, audience: str) -> tuple[Fernet, Fernet | None]:
        self._resolve_fernet_keys()
        keys = self._general_keys if audience == EGRESS_AUDIENCE_GENERAL else self._model_keys
        if keys is None or keys[0] is None:
            raise EgressBrokerUnavailableError(_SIGNING_KEY_NOT_CONFIGURED)
        return keys

    def _fernet(self) -> Fernet:
        return self._keys_for(EGRESS_AUDIENCE_MODEL)[0]

    def _fernet_candidates(self, audience: str) -> tuple[Fernet, ...]:
        current, old = self._keys_for(audience)
        return (current, old) if old is not None else (current,)

    def assert_signing_key_available(self, *, audience: str = EGRESS_AUDIENCE_GENERAL) -> None:
        self._keys_for(audience)

    def mint_token(
        self,
        *,
        run_id: str | uuid.UUID,
        audience: str = EGRESS_AUDIENCE_MODEL,
        org_id: str | uuid.UUID | None = None,
        ttl_seconds: int = DEFAULT_EGRESS_TOKEN_TTL_SECONDS,
        now: datetime | None = None,
        host_credentials: Mapping[str, str] | None = None,
        node_id: str | None = None,
        egress_policy: SealedEgressPolicy | None = None,
        endpoint_profile: Mapping[str, Any] | None = None,
    ) -> IssuedEgressToken:
        run_value = _required_text(run_id, "run_id")
        audience_value = _required_text(audience, "audience")
        if audience_value == EGRESS_AUDIENCE_GENERAL and host_credentials:
            raise ValueError("general egress tokens cannot carry host credentials")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or ttl_seconds <= 0 or ttl_seconds > MAX_EGRESS_TOKEN_TTL_SECONDS:
            raise ValueError(f"ttl_seconds must be an integer between 1 and {MAX_EGRESS_TOKEN_TTL_SECONDS}")
        issued_at = _as_utc(now or self._clock())
        expires_at = issued_at + timedelta(seconds=ttl_seconds)
        token_id = uuid.uuid4().hex
        org_value = str(org_id) if org_id is not None else None
        payload: dict[str, Any] = {
            "v": _PAYLOAD_VERSION,
            "jti": token_id,
            "rid": run_value,
            "aud": audience_value,
            "org": org_value,
            "hcr": bool(host_credentials),
            "iat": issued_at.timestamp(),
            "exp": expires_at.timestamp(),
        }
        if host_credentials:
            payload["hcred"] = {str(key): str(value) for key, value in host_credentials.items()}
        if node_id:
            payload["nid"] = node_id
        if egress_policy is not None:
            payload["egr"] = {"m": egress_policy.mode, "a": list(egress_policy.allowlist)}
        if endpoint_profile is not None:
            payload["epr"] = endpoint_profile_from_config(endpoint_profile)
        encrypted = self._keys_for(audience_value)[0].encrypt(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
        token = _TOKEN_PREFIX + encrypted.decode("ascii")
        return IssuedEgressToken(
            token=token,
            token_id=token_id,
            run_id=run_value,
            audience=audience_value,
            org_id=org_value,
            issued_at=issued_at,
            expires_at=expires_at,
        )

    def verify_token(
        self,
        token: str,
        *,
        run_id: str | uuid.UUID,
        audience: str,
        now: datetime | None = None,
    ) -> EgressTokenClaims:
        expected_run = _required_text(run_id, "run_id")
        expected_audience = _required_text(audience, "audience")
        current = _as_utc(now or self._clock())
        payload = self._decrypt_payload(token, expected_audience=expected_audience)
        if payload is None:
            self._deny(
                reason=DENIAL_INVALID_TOKEN,
                token=token,
                expected_run=expected_run,
                expected_audience=expected_audience,
                presented_run=None,
                presented_audience=None,
                org_id=None,
                occurred_at=current,
            )
        presented_run = payload.get("rid") if isinstance(payload.get("rid"), str) else None
        presented_audience = payload.get("aud") if isinstance(payload.get("aud"), str) else None
        org_raw = payload.get("org") if isinstance(payload.get("org"), str) else None
        token_id = payload.get("jti")
        issued_raw = payload.get("iat")
        expires_raw = payload.get("exp")
        if not _valid_token_claims(
            payload,
            token_id=token_id,
            presented_run=presented_run,
            presented_audience=presented_audience,
            issued_raw=issued_raw,
            expires_raw=expires_raw,
        ):
            self._deny(
                reason=DENIAL_INVALID_TOKEN,
                token=token,
                expected_run=expected_run,
                expected_audience=expected_audience,
                presented_run=presented_run,
                presented_audience=presented_audience,
                org_id=org_raw,
                occurred_at=current,
            )
        issued_at = datetime.fromtimestamp(float(cast("float", issued_raw)), tz=UTC)
        expires_at = datetime.fromtimestamp(float(cast("float", expires_raw)), tz=UTC)
        if current >= expires_at:
            self._deny(
                reason=DENIAL_EXPIRED,
                token=token,
                expected_run=expected_run,
                expected_audience=expected_audience,
                presented_run=presented_run,
                presented_audience=presented_audience,
                org_id=org_raw,
                occurred_at=current,
            )
        if presented_run != expected_run:
            self._deny(
                reason=DENIAL_WRONG_RUN,
                token=token,
                expected_run=expected_run,
                expected_audience=expected_audience,
                presented_run=presented_run,
                presented_audience=presented_audience,
                org_id=org_raw,
                occurred_at=current,
            )
        if presented_audience != expected_audience:
            self._deny(
                reason=DENIAL_WRONG_AUDIENCE,
                token=token,
                expected_run=expected_run,
                expected_audience=expected_audience,
                presented_run=presented_run,
                presented_audience=presented_audience,
                org_id=org_raw,
                occurred_at=current,
            )
        host_credentials_expected = payload.get("hcr", False)
        raw_host_credentials = payload.get("hcred")
        sealed_credentials: dict[str, str] = {}
        if host_credentials_expected is True and isinstance(raw_host_credentials, Mapping):
            sealed_credentials = {str(key): str(value) for key, value in raw_host_credentials.items()}
        return EgressTokenClaims(
            token_id=cast("str", token_id),
            run_id=presented_run,
            audience=presented_audience,
            org_id=org_raw,
            issued_at=issued_at,
            expires_at=expires_at,
            host_credentials_expected=host_credentials_expected,
            host_credentials=sealed_credentials,
            node_id=payload.get("nid"),
            egress_policy=_sealed_policy_from_payload(payload.get("egr")),
            endpoint_profile=_sealed_endpoint_profile_from_payload(payload.get("epr")) or {},
        )

    def _deny(
        self,
        *,
        reason: str,
        token: Any,
        expected_run: str,
        expected_audience: str,
        presented_run: str | None,
        presented_audience: str | None,
        org_id: str | None,
        occurred_at: datetime,
    ) -> NoReturn:
        denial = self._record_denial(
            reason=reason,
            token=token if isinstance(token, str) else "",
            expected_run_id=expected_run,
            expected_audience=expected_audience,
            presented_run_id=presented_run,
            presented_audience=presented_audience,
            org_id=org_id,
            occurred_at=occurred_at,
        )
        raise EgressTokenDeniedError(denial)

    def resolve_host_credentials(
        self,
        token: str,
        *,
        run_id: str | uuid.UUID,
        audience: str,
        now: datetime | None = None,
    ) -> dict[str, str]:
        claims = self.verify_token(token, run_id=run_id, audience=audience, now=now)
        if not claims.host_credentials_expected:
            return {}
        return dict(claims.host_credentials)

    def prune_expired(self, now: datetime | None = None) -> int:
        """Age out denial-ledger entries; credentials live only inside tokens."""
        current = _as_utc(now or self._clock())
        with self._lock:
            return self._prune_expired_denials(current)

    def _prune_expired_denials(self, now: datetime) -> int:
        cutoff = now - timedelta(seconds=DENIAL_RETENTION_SECONDS)
        kept = deque((denial for denial in self._denials if denial.occurred_at >= cutoff), maxlen=MAX_RECORDED_DENIALS)
        removed = len(self._denials) - len(kept)
        self._denials = kept
        return removed

    def _decrypt_payload(self, token: str, *, expected_audience: str = EGRESS_AUDIENCE_MODEL) -> dict[str, Any] | None:
        if not isinstance(token, str) or not token.startswith(_TOKEN_PREFIX) or not _EGRESS_TOKEN_CHARSET.match(token):
            return None
        ciphertext = token[len(_TOKEN_PREFIX) :].encode("ascii")
        raw: bytes | None = None
        for fernet in self._fernet_candidates(expected_audience):
            try:
                raw = fernet.decrypt(ciphertext)
                break
            except (InvalidToken, ValueError):
                continue
        if raw is None:
            return None
        try:
            decoded = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(decoded, dict):
            return None
        return decoded

    def _record_denial(
        self,
        *,
        reason: str,
        token: str,
        expected_run_id: str,
        expected_audience: str,
        presented_run_id: str | None,
        presented_audience: str | None,
        org_id: str | None,
        occurred_at: datetime,
    ) -> EgressTokenDenial:
        denial = EgressTokenDenial(
            reason=reason,
            token_hash=_hash_token(token),
            expected_run_id=expected_run_id,
            expected_audience=expected_audience,
            presented_run_id=presented_run_id,
            presented_audience=presented_audience,
            org_id=org_id,
            occurred_at=occurred_at,
        )
        with self._lock:
            self._prune_expired_denials(occurred_at)
            self._denials.append(denial)
        _log.warning(
            "egress_broker.token_denied",
            extra={
                "reason": reason,
                "token_hash": denial.token_hash,
                "expected_run_id": expected_run_id,
                "expected_audience": expected_audience,
                "presented_run_id": presented_run_id,
                "presented_audience": presented_audience,
                "org_id": org_id,
            },
        )
        record_broker_token_denied(reason)
        if self._denial_sink is not None:
            try:
                self._denial_sink(denial)
            except Exception:
                _log.exception("egress_broker.denial_sink_failed", extra={"reason": reason})
        return denial


_default_broker: EgressTokenBroker | None = None
_default_broker_lock = threading.Lock()


def default_egress_broker() -> EgressTokenBroker:
    """Return the process-wide control-plane egress broker."""
    global _default_broker
    with _default_broker_lock:
        if _default_broker is None:
            _default_broker = EgressTokenBroker()
        return _default_broker


def reset_default_egress_broker() -> None:
    """Drop the process-wide broker so tests can isolate broker state."""
    global _default_broker
    with _default_broker_lock:
        _default_broker = None


def build_container_egress_env(
    *,
    run_id: str | uuid.UUID,
    org_id: str | uuid.UUID | None = None,
    audience: str = EGRESS_AUDIENCE_MODEL,
    ttl_seconds: int = DEFAULT_EGRESS_TOKEN_TTL_SECONDS,
    provider_credentials: Mapping[str, str] | None = None,
    broker: EgressTokenBroker | None = None,
    now: datetime | None = None,
    node_id: str | None = None,
    endpoint_profile: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Mint a per-run broker token and return the env vars the container receives."""
    resolved_broker = broker if broker is not None else default_egress_broker()
    resolved_broker.prune_expired(now=now)
    issued = resolved_broker.mint_token(
        run_id=run_id,
        audience=audience,
        org_id=org_id,
        ttl_seconds=ttl_seconds,
        now=now,
        host_credentials=provider_credentials,
        node_id=node_id,
        endpoint_profile=endpoint_profile,
    )
    if provider_credentials:
        expected = {str(key): str(value) for key, value in provider_credentials.items()}
        bound = resolved_broker.resolve_host_credentials(
            issued.token,
            run_id=issued.run_id,
            audience=issued.audience,
            now=issued.issued_at,
        )
        if bound != expected:
            raise EgressBrokerUnavailableError("egress broker host credential binding is unavailable")
    return {
        EGRESS_BROKER_TOKEN_ENV: issued.token,
        EGRESS_BROKER_AUDIENCE_ENV: issued.audience,
    }


def _explicit_or_public_egress_urls() -> tuple[str, str]:
    try:
        from farna.core.runtime_config.key_bridge import get_public_url
        from farna.settings import get_settings

        settings = get_settings()
        explicit = str(getattr(settings, "egress_broker_url", "") or "").strip()
        resolved = explicit or str(get_public_url(settings) or "")
    except Exception:
        return "", ""
    return explicit, resolved


def _rewrite_loopback_egress_url(resolved: str, provider: str) -> str:
    parsed = urlsplit(resolved)
    host = (parsed.hostname or "").lower()
    if host not in {"localhost", "127.0.0.1", "::1"}:
        return resolved
    if provider in DOCKER_PROVIDER_TYPES:
        netloc = f"host.docker.internal:{parsed.port}" if parsed.port else "host.docker.internal"
        return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment)).rstrip("/")
    if provider in {"e2b", "kubernetes"}:
        _log.warning(
            "egress_broker.unreachable_public_url",
            extra={"provider_type": provider, "public_url": resolved},
        )
    return resolved


def resolve_egress_broker_base_url(provider_type: str | None = None) -> str:
    """Resolve the control-plane base URL job containers use to reach the broker.

    For Docker providers ``FARNA_CONTROL_EGRESS_BROKER_URL_DOCKER`` is checked
    first (a compose/native Docker-reachable origin). Otherwise an explicit
    ``FARNA_CONTROL_EGRESS_BROKER_URL`` setting wins. If neither is set the
    public URL is used; for a local Docker workspace the loopback default is
    rewritten to ``host.docker.internal`` (the Docker provider maps that name to
    the host gateway) so the container reaches the control plane.
    """
    provider = (provider_type or "").strip().lower()
    docker_provider = docker_broker_url_applies(provider)
    if docker_provider:
        docker_explicit = os.environ.get(EGRESS_BROKER_URL_DOCKER_ENV, "").strip()
        if docker_explicit:
            return docker_explicit.rstrip("/")
    explicit, resolved = _explicit_or_public_egress_urls()
    if explicit:
        return resolved.rstrip("/")
    if not resolved:
        resolved = os.environ.get("FARNA_CONTROL_PUBLIC_URL", "") or "http://localhost:8000"
    resolved = resolved.rstrip("/")
    return _rewrite_loopback_egress_url(resolved, provider)


def build_egress_broker_proxy_base_url(run_id: str | uuid.UUID, base_url: str) -> str:
    """Return the run-scoped broker proxy base URL the job container calls."""
    run_value = _required_text(run_id, "run_id")
    base = _required_text(base_url, "base_url").rstrip("/")
    path = EGRESS_BROKER_PROXY_PATH_TEMPLATE.format(run_id=quote(run_value, safe=""))
    return f"{base}{path}"


def _parse_existing_opencode_config(existing_content: str | None) -> dict[str, Any]:
    if not existing_content:
        return {}
    try:
        parsed = json.loads(existing_content)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _iter_opencode_provider_api_keys(configuration: Mapping[str, Any]) -> Iterable[tuple[str, Any]]:
    """Yield ``(path, value)`` for every provider option ``apiKey`` in an OpenCode config."""
    providers = configuration.get("provider")
    if not isinstance(providers, Mapping):
        return
    for provider_id, entry in providers.items():
        if not isinstance(entry, Mapping):
            continue
        options = entry.get("options")
        if not isinstance(options, Mapping) or "apiKey" not in options:
            continue
        yield f"provider.{provider_id}.options.apiKey", options.get("apiKey")


def _is_allowed_opencode_api_key(value: Any, broker_token: str | None) -> bool:
    """Only the opaque broker token (or an empty value) may sit in an OpenCode apiKey."""
    if value is None:
        return True
    if not isinstance(value, str):
        return False
    if not value.strip():
        return True
    return bool(broker_token) and value == broker_token


def _provider_credential_env_map(credential_env_names: Iterable[str] | None) -> dict[str, str]:
    if credential_env_names is None:
        return {_OPENCODE_GO_PROVIDER_ID: "OPENCODE_API_KEY", "opencode": "OPENCODE_API_KEY"}
    names = {str(name) for name in credential_env_names}
    ordered_names = [name for name in _CREDENTIAL_PRIORITY if name in names]
    ordered_names.extend(sorted(name for name in names if name not in _CREDENTIAL_PRIORITY))
    mapping: dict[str, str] = {}
    for name in ordered_names:
        for provider_id in PROVIDER_OPENCODE_IDS.get(name, ()):
            mapping.setdefault(provider_id, name)
    return mapping


def build_opencode_egress_config(
    *,
    broker_proxy_base_url: str,
    token: str,
    existing_content: str | None = None,
    credential_env_names: Iterable[str] | None = None,
) -> str:
    """Build the OPENCODE_CONFIG_CONTENT routing OpenCode through the broker.

    The matched providers' ``baseURL`` points at the run-scoped control-plane
    broker proxy and their ``apiKey`` is the opaque per-run broker token (never
    a provider key). Any existing JSON config content is preserved and only the
    provider endpoint options are overlaid.
    """
    merged = _parse_existing_opencode_config(existing_content)
    foreign_api_keys = [
        CredentialLeakFinding(
            surface=SURFACE_CONFIGURATION,
            source=f"OPENCODE_CONFIG_CONTENT.{path}",
            kind="provider_api_key",
        )
        for path, value in _iter_opencode_provider_api_keys(merged)
        if not _is_allowed_opencode_api_key(value, token)
    ]
    if foreign_api_keys:
        raise ProviderCredentialLeakError(foreign_api_keys)
    providers = merged.get("provider")
    if not isinstance(providers, dict):
        providers = {}
        merged["provider"] = providers
    proxy_root = broker_proxy_base_url.rstrip("/")
    provider_to_credential = _provider_credential_env_map(credential_env_names)
    for provider_id, credential_env in provider_to_credential.items():
        entry = providers.get(provider_id)
        if not isinstance(entry, dict):
            entry = {}
            providers[provider_id] = entry
        options = entry.get("options")
        if not isinstance(options, dict):
            options = {}
            entry["options"] = options
        options["baseURL"] = f"{proxy_root}/{credential_env}/v1"
        options["apiKey"] = token
    return json.dumps(merged, separators=(",", ":"), sort_keys=True)


def is_provider_credential_env_name(name: str | None) -> bool:
    """Whether an environment variable name carries a model or provider credential."""
    if not isinstance(name, str):
        return False
    normalized = name.strip().upper()
    if not normalized:
        return False
    if normalized in _ALLOWED_PLATFORM_CREDENTIAL_ENV_VARS:
        return False
    if normalized in PROVIDER_CREDENTIAL_ENV_VARS:
        return True
    return normalized.endswith(("_API_KEY", "_APIKEY")) and normalized.startswith(_PROVIDER_ENV_PREFIXES)


def collect_provider_secret_values(
    provider_credentials: Mapping[str, str] | None = None,
    *,
    include_host_opencode: bool = True,
) -> tuple[str, ...]:
    """Return the plaintext provider secrets a dispatch must keep out of the container."""
    values = [str(value) for value in (provider_credentials or {}).values() if value]
    if include_host_opencode:
        host_key = os.environ.get("FARNA_CONTROL_OPENCODE_API_KEY", "")
        if host_key:
            values.append(host_key)
    return tuple(dict.fromkeys(values))


def _contains_secret(text: str, secret_values: Sequence[str]) -> bool:
    if not text or not secret_values:
        return False
    return any(secret in text for secret in secret_values)


def _scan_configuration(
    value: Any,
    path: str,
    secret_values: Sequence[str],
    findings: list[CredentialLeakFinding],
) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            key_text = str(key)
            child_path = f"{path}.{key_text}"
            if is_provider_credential_env_name(key_text):
                findings.append(CredentialLeakFinding(surface=SURFACE_CONFIGURATION, source=child_path, kind="env_name"))
            _scan_configuration(item, child_path, secret_values, findings)
        return
    if isinstance(value, (list, tuple, set)):
        for index, item in enumerate(value):
            _scan_configuration(item, f"{path}[{index}]", secret_values, findings)
        return
    text = "" if value is None else str(value)
    if _contains_secret(text, secret_values):
        findings.append(CredentialLeakFinding(surface=SURFACE_CONFIGURATION, source=path, kind="secret_value"))


def _inspect_environment_entry_for_credentials(
    name: str,
    text: str,
    broker_token: str | None,
    cleaned_secrets: Sequence[str],
    findings: list[CredentialLeakFinding],
) -> None:
    if is_provider_credential_env_name(name):
        findings.append(CredentialLeakFinding(surface=SURFACE_ENVIRONMENT, source=name, kind="env_name"))
    if _contains_secret(text, cleaned_secrets):
        findings.append(CredentialLeakFinding(surface=SURFACE_ENVIRONMENT, source=name, kind="secret_value"))
    if name.strip().upper() == "OPENCODE_CONFIG_CONTENT":
        parsed_config = _parse_existing_opencode_config(text)
        for key_path, api_key_value in _iter_opencode_provider_api_keys(parsed_config):
            if not _is_allowed_opencode_api_key(api_key_value, broker_token):
                findings.append(CredentialLeakFinding(surface=SURFACE_ENVIRONMENT, source=f"{name}.{key_path}", kind="provider_api_key"))


def _inspect_environment_for_credentials(
    environment: Mapping[str, Any] | None,
    cleaned_secrets: Sequence[str],
    findings: list[CredentialLeakFinding],
) -> None:
    broker_token_raw = (environment or {}).get(EGRESS_BROKER_TOKEN_ENV)
    broker_token = broker_token_raw if isinstance(broker_token_raw, str) and broker_token_raw else None
    for raw_name, raw_value in (environment or {}).items():
        name = str(raw_name)
        text = "" if raw_value is None else str(raw_value)
        _inspect_environment_entry_for_credentials(name, text, broker_token, cleaned_secrets, findings)


def inspect_container_for_provider_credentials(
    *,
    environment: Mapping[str, Any] | None = None,
    files: Mapping[str, Any] | None = None,
    configuration: Any = None,
    secret_values: Iterable[str] | None = None,
) -> list[CredentialLeakFinding]:
    """Inspect container-visible surfaces for provider credentials."""
    cleaned_secrets = tuple(sorted({value for value in (secret_values or ()) if isinstance(value, str) and value}))
    findings: list[CredentialLeakFinding] = []
    _inspect_environment_for_credentials(environment, cleaned_secrets, findings)
    for raw_path, raw_content in (files or {}).items():
        path = str(raw_path)
        text = "" if raw_content is None else str(raw_content)
        if _contains_secret(text, cleaned_secrets):
            findings.append(CredentialLeakFinding(surface=SURFACE_FILES, source=path, kind="secret_value"))
    if configuration is not None:
        _scan_configuration(configuration, SURFACE_CONFIGURATION, cleaned_secrets, findings)
    return findings


def inspect_container_snapshot_for_provider_credentials(
    snapshot: Mapping[str, Any],
    *,
    files: Mapping[str, Any] | None = None,
    secret_values: Iterable[str] | None = None,
) -> list[CredentialLeakFinding]:
    """Inspect a container inspect snapshot plus mounted files for provider credentials."""
    config = snapshot.get("Config")
    if not isinstance(config, Mapping):
        config = snapshot
    environment: dict[str, str] = {}
    raw_env = config.get("Env")
    if isinstance(raw_env, list):
        for entry in raw_env:
            if isinstance(entry, str) and "=" in entry:
                key, _, value = entry.partition("=")
                environment[key] = value
    configuration = {
        "Image": config.get("Image"),
        "Cmd": config.get("Cmd"),
        "Entrypoint": config.get("Entrypoint"),
        "WorkingDir": config.get("WorkingDir"),
        "User": config.get("User"),
        "Labels": config.get("Labels"),
        "Mounts": snapshot.get("Mounts"),
    }
    return inspect_container_for_provider_credentials(
        environment=environment,
        files=files,
        configuration=configuration,
        secret_values=secret_values,
    )


def decode_context_files_for_inspection(context_files: Mapping[str, Any] | None) -> dict[str, str]:
    """Decode node context files the same way the upload path does for inspection."""
    decoded: dict[str, str] = {}
    for raw_path, raw_content in (context_files or {}).items():
        path = str(raw_path)
        content = raw_content if isinstance(raw_content, str) else str(raw_content)
        if path.endswith(".b64"):
            path = path.removesuffix(".b64")
            try:
                content = base64.b64decode(content).decode()
            except Exception:
                content = raw_content if isinstance(raw_content, str) else str(raw_content)
        decoded[path] = content
    return decoded


def assert_no_provider_credentials_in_container(
    *,
    environment: Mapping[str, Any] | None = None,
    files: Mapping[str, Any] | None = None,
    configuration: Any = None,
    secret_values: Iterable[str] | None = None,
) -> None:
    """Fail closed when a provider credential is visible to the job container."""
    findings = inspect_container_for_provider_credentials(
        environment=environment,
        files=files,
        configuration=configuration,
        secret_values=secret_values,
    )
    if findings:
        raise ProviderCredentialLeakError(findings)
