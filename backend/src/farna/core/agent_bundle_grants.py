"""Dedicated per-attempt agent bundle-fetch grants: mint, validate, revoke, sweep.

A grant is a first-class credential bound to one node dispatch attempt:
organisation, run, live snapshot pin (node + agent version + exact bundle
digest), dispatch attempt key and audience.  Minting is fail-closed; the token
is stored only as a lookup prefix and SHA-256 hash; validation re-checks the
live snapshot pin and active attempt on every fetch; revocation is wired into
node completion, run teardown and the compensating sweep.  There is no refresh.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlsplit, urlunsplit

from sqlalchemy import or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from farna.core.egress_broker import DOCKER_PROVIDER_TYPES, docker_broker_url_applies
from farna.db.background import background_session
from farna.db.models.agent_bundle_grant import (
    AGENT_BUNDLE_GRANT_AUDIENCE,
    AGENT_BUNDLE_GRANT_REVOCATION_REASONS,
    AgentBundleGrant,
)
from farna.db.models.agent_version import AgentVersion
from farna.db.models.pipeline import Pipeline
from farna.db.models.run import TERMINAL_STATUSES, Run
from farna.db.models.snapshot_agent_pin import SnapshotAgentPin
from farna.util.uuid import coerce_uuid

_log = logging.getLogger(__name__)

BUNDLE_TOKEN_PREFIX = "abg_"
_BOOTSTRAP_CODE_PREFIX = "bootstrap."
BUNDLE_TOKEN_PREFIX_LEN = 8
BUNDLE_TOKEN_SECRET_LEN = 32
_BUNDLE_TOKEN_RE = re.compile(r"^abg_[A-Za-z0-9_-]{32}$")
CONTROL_URL_ENV = "FARNA_CONTROL_URL"
AGENT_BUNDLE_TOKEN_ENV = "FARNA_CONTROL_AGENT_BUNDLE_TOKEN"
AGENT_BUNDLE_VERSION_ENV = "FARNA_CONTROL_AGENT_BUNDLE_VERSION_ID"
AGENT_BUNDLE_DIGEST_ENV = "FARNA_CONTROL_AGENT_BUNDLE_DIGEST"
AGENT_BUNDLE_PATH_ENV = "FARNA_CONTROL_AGENT_BUNDLE_PATH"
AGENT_BUNDLE_ERROR_ENV = "FARNA_BOOTSTRAP_ERROR_PATH"
AGENT_BUNDLE_STAGED_PATH = "/home/user/.farna/agent-bundle.json"
AGENT_BUNDLE_ERROR_PATH = "/home/user/.farna/bootstrap-error.json"
AGENT_BUNDLE_MAX_BYTES = 2 * 1024 * 1024
AGENT_BUNDLE_GRANT_NODE_MARGIN_SECONDS = 60
AGENT_BUNDLE_GRANT_MAX_TTL_SECONDS = 86400
_ACTIVE_DISPATCH_STATES = frozenset({"dispatching", "script_executing"})
_LOOPBACK_HOSTS = frozenset({"localhost"})
_DOCKER_PROVIDERS = DOCKER_PROVIDER_TYPES
_CONTAINER_PROVIDERS = frozenset({"e2b", "kubernetes", ""})

BOOTSTRAP_FETCH_SCRIPT = """
import hashlib
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

MAX_BYTES = 2 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


bundle_path = os.environ.get("FARNA_CONTROL_AGENT_BUNDLE_PATH", "/home/user/.farna/agent-bundle.json")


def _error_path():
    return Path(
        os.environ.get("FARNA_BOOTSTRAP_ERROR_PATH")
        or str(Path(bundle_path).with_name("bootstrap-error.json"))
    )


def _fail(kind, detail="", error_code=None):
    payload = {
        "schema_version": 1,
        "stage": "fetch",
        "error_code": error_code or ("bootstrap." + kind),
        "detail": detail,
    }
    error_path = _error_path()
    try:
        error_path.parent.mkdir(parents=True, exist_ok=True)
        error_path.write_text(json.dumps(payload, sort_keys=True) + "\\n", encoding="utf-8")
    except OSError as exc:
        sys.stderr.write("agent_bundle_bootstrap: error file write failed: " + type(exc).__name__ + "\\n")
    sys.stderr.write("agent_bundle_bootstrap: " + kind + "\\n")
    sys.exit(78)


try:
    _error_path().unlink()
except FileNotFoundError:
    pass
except OSError as exc:
    _fail("clear_failed", type(exc).__name__, "bootstrap.wrapper_failed")


base = os.environ.get("FARNA_CONTROL_URL", "").rstrip("/")
token = os.environ.get("FARNA_CONTROL_AGENT_BUNDLE_TOKEN", "")
version_id = os.environ.get("FARNA_CONTROL_AGENT_BUNDLE_VERSION_ID", "")
expected_digest = os.environ.get("FARNA_CONTROL_AGENT_BUNDLE_DIGEST", "")
if not base:
    _fail("missing_config", "control URL is missing", "bootstrap.control_url_missing")
if not token:
    _fail("missing_config", "bundle token is missing", "agent_bundle.auth_failed")
if not version_id or len(expected_digest) != 64:
    _fail("missing_config", "bundle version or digest is incomplete", "agent_bundle.invalid")
request = urllib.request.Request(
    base + "/api/v1/agent-versions/" + version_id + "/bundle",
    headers={"Authorization": "Bearer " + token},
    method="GET",
)
try:
    with urllib.request.build_opener(_NoRedirect()).open(request, timeout=30) as response:
        if response.status != 200:
            if response.status in (401, 403):
                _fail("http_status", str(response.status), "agent_bundle.auth_failed")
            _fail("http_status", str(response.status), "agent_bundle.unreachable")
        data = response.read(MAX_BYTES + 1)
except urllib.error.HTTPError as exc:
    if exc.code in (401, 403):
        _fail("http_status", str(exc.code), "agent_bundle.auth_failed")
    _fail("http_status", str(exc.code), "agent_bundle.unreachable")
except Exception as exc:
    _fail("fetch_failed", type(exc).__name__, "agent_bundle.unreachable")
if len(data) > MAX_BYTES:
    _fail("too_large", str(len(data)), "agent_bundle.too_large")
if hashlib.sha256(data).hexdigest() != expected_digest:
    _fail("digest_mismatch", "raw bundle bytes did not match expected digest", "agent_bundle.digest_mismatch")
target = Path(bundle_path)
target.parent.mkdir(parents=True, exist_ok=True)
tmp = target.with_suffix(target.suffix + ".tmp")
tmp.write_bytes(data)
os.replace(tmp, target)
"""


class AgentBundleGrantError(RuntimeError):
    """Fail-closed bundle grant lifecycle error."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        super().__init__(f"{code}: {detail}" if detail else code)


class AgentBundleGrantDeniedError(AgentBundleGrantError):
    """A fetch failed a claim, snapshot pin, attempt or integrity check."""

    def __init__(self, reason: str, *, http_status: int = 403, payload: dict[str, Any] | None = None) -> None:
        self.reason = reason
        self.http_status = http_status
        self.payload = payload or {}
        super().__init__(f"agent_bundle_grant_denied:{reason}")


@dataclass(frozen=True)
class IssuedAgentBundleGrant:
    """One minted bundle-fetch grant; the raw token is never repr'd."""

    grant_id: uuid.UUID
    run_id: uuid.UUID
    snapshot_id: uuid.UUID
    node_id: uuid.UUID
    attempt_id: str
    agent_version_id: uuid.UUID
    bundle_digest: str
    audience: str
    expires_at: datetime
    secret: str = field(repr=False, compare=False)
    agent_harness: str = ""
    agent_persona: str = ""
    model_id: str = ""


@dataclass(frozen=True)
class AgentBundleBootstrap:
    """Fetch-only channel env plus the non-secret staged bundle path.

    The token-bearing env is handed ONLY to the isolated bootstrap fetch
    subprocess; it is never added to the harness environment.
    """

    grant: IssuedAgentBundleGrant
    fetch_env: dict[str, str] = field(repr=False)
    bundle_path: str = AGENT_BUNDLE_STAGED_PATH


@dataclass(frozen=True)
class AgentBundleFetchResult:
    """Validated bundle bytes plus the grant identity for audit evidence."""

    bundle_bytes: bytes
    bundle_digest: str
    grant_id: uuid.UUID
    run_id: uuid.UUID
    snapshot_id: uuid.UUID
    node_id: uuid.UUID
    attempt_id: str
    agent_version_id: uuid.UUID


def generate_bundle_token() -> tuple[str, str, str]:
    """Return ``(full_token, lookup_prefix, hashed_secret)``."""
    random_part = secrets.token_urlsafe(BUNDLE_TOKEN_SECRET_LEN)[:BUNDLE_TOKEN_SECRET_LEN]
    full_token = f"{BUNDLE_TOKEN_PREFIX}{random_part}"
    return full_token, random_part[:BUNDLE_TOKEN_PREFIX_LEN], hashlib.sha256(full_token.encode()).hexdigest()


def bundle_token_prefix(token: str) -> str | None:
    """Return the lookup prefix for a well-formed bundle token, else None."""
    if not isinstance(token, str) or not _BUNDLE_TOKEN_RE.fullmatch(token):
        return None
    return token[len(BUNDLE_TOKEN_PREFIX) : len(BUNDLE_TOKEN_PREFIX) + BUNDLE_TOKEN_PREFIX_LEN]


def hash_bundle_token(token: str) -> str:
    """Return the SHA-256 hex digest of the full token."""
    return hashlib.sha256(token.encode()).hexdigest()


def _sha256_hex(value: str | bytes) -> str:
    data = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(data).hexdigest()


def _rowcount(result: Any) -> int:
    value = getattr(result, "rowcount", 0)
    return value if isinstance(value, int) else 0


def active_dispatch_attempt_key(marker: Any) -> str | None:
    """Return the active attempt key when the dispatch marker names one."""
    if not isinstance(marker, str) or not marker.strip():
        return None
    try:
        parsed = json.loads(marker)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict):
        return None
    if parsed.get("state") not in _ACTIVE_DISPATCH_STATES:
        return None
    attempt_key = parsed.get("attempt_key")
    if not isinstance(attempt_key, str) or not attempt_key:
        return None
    return attempt_key


def _parse_legacy_ipv4_host(host: str) -> ipaddress.IPv4Address | None:  # NOSONAR S3776 - one legacy IPv4 literal parse over documented validation arms
    """Parse legacy numeric IPv4 forms (``127.1``, decimal, hex, octal)."""
    if not host or ":" in host:
        return None
    parts = host.split(".")
    if len(parts) > 4:
        return None
    values: list[int] = []
    for part in parts:
        if not part:
            return None
        lowered = part.lower()
        try:
            if lowered.startswith("0x"):
                value = int(lowered, 16)
            elif len(lowered) > 1 and lowered.startswith("0"):
                value = int(lowered, 8)
            else:
                value = int(lowered, 10)
        except ValueError:
            return None
        if value < 0:
            return None
        values.append(value)
    if len(values) == 1:
        if values[0] > 0xFFFFFFFF:
            return None
        return ipaddress.IPv4Address(values[0])
    if any(value > 255 for value in values[:-1]):
        return None
    final_bytes = 5 - len(values)
    if values[-1] >= 256**final_bytes:
        return None
    packed = 0
    for value in values[:-1]:
        packed = (packed << 8) | value
    packed = (packed << (8 * final_bytes)) | values[-1]
    return ipaddress.IPv4Address(packed)


def _is_loopback_or_unspecified_address(value: str) -> bool:
    try:
        address: ipaddress.IPv4Address | ipaddress.IPv6Address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return bool(address.is_loopback or address.is_unspecified)


def _is_local_or_unspecified_host(host: str) -> bool:
    """Classify loopback/unspecified hosts across literal and DNS forms."""
    normalized = host.strip().lower().rstrip(".")
    if not normalized:
        return False
    if normalized in _LOOPBACK_HOSTS:
        return True
    legacy = _parse_legacy_ipv4_host(normalized)
    if legacy is not None:
        return bool(legacy.is_loopback or legacy.is_unspecified)
    if _is_loopback_or_unspecified_address(normalized):
        return True
    try:
        infos = socket.getaddrinfo(normalized, 0, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except (OSError, ValueError):
        return False
    for info in infos:
        sockaddr = info[4]
        if sockaddr and _is_loopback_or_unspecified_address(str(sockaddr[0])):
            return True
    return False


def _docker_broker_control_url(provider: str) -> str:
    if not docker_broker_url_applies(provider):
        return ""
    from farna.core.egress_broker import EGRESS_BROKER_URL_DOCKER_ENV

    return os.environ.get(EGRESS_BROKER_URL_DOCKER_ENV, "").strip()


def _rewrite_local_control_url(raw: str, provider: str) -> str:
    parsed = urlsplit(raw)
    if not _is_local_or_unspecified_host((parsed.hostname or "").lower()):
        return raw
    if provider in _DOCKER_PROVIDERS:
        netloc = f"host.docker.internal:{parsed.port}" if parsed.port else "host.docker.internal"
        return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))
    if provider == "local":
        return raw
    raise AgentBundleGrantError(
        "agent_bundle_control_url_unreachable",
        f"loopback or unspecified control URL is unreachable from provider {provider or 'e2b'}; set FARNA_CONTROL_AGENT_BUNDLE_CONTROL_URL to a container-reachable URL",
    )


def resolve_agent_bundle_control_url(provider_type: str | None = None) -> str:  # NOSONAR S3776 - ordered control URL resolution across provider and environment arms
    """Resolve the runner-reachable control URL for bundle fetches."""
    from farna.core.runtime_config.key_bridge import get_public_url
    from farna.settings import get_settings

    settings = get_settings()
    explicit = str(getattr(settings, "agent_bundle_control_url", "") or "").strip()
    egress = str(getattr(settings, "egress_broker_url", "") or "").strip()
    provider = (provider_type or "").strip().lower()
    raw = explicit or _docker_broker_control_url(provider) or egress or str(get_public_url(settings) or "").strip()
    if not raw:
        raise AgentBundleGrantError("agent_bundle_control_url_missing", "FARNA_CONTROL_AGENT_BUNDLE_CONTROL_URL or FARNA_CONTROL_PUBLIC_URL is not configured")
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise AgentBundleGrantError("agent_bundle_control_url_invalid", "control URL must be http or https with a host")
    if parsed.username is not None or parsed.password is not None:
        raise AgentBundleGrantError("agent_bundle_control_url_invalid", "control URL must not carry credentials")
    return _rewrite_local_control_url(raw, provider).rstrip("/")


def _bootstrap_error_path(bootstrap: AgentBundleBootstrap) -> str:
    return str(bootstrap.fetch_env.get(AGENT_BUNDLE_ERROR_ENV) or Path(bootstrap.bundle_path).with_name("bootstrap-error.json"))


async def _read_bootstrap_error(provider: Any, provider_ref: str, path: str) -> dict[str, Any] | None:
    try:
        result = await provider.exec_command(provider_ref, ["sh", "-c", f"cat {path!r}"], cmd_timeout=10)
        raw = str(getattr(result, "stdout", "") or "")
        payload = json.loads(raw)
        return payload if isinstance(payload, dict) else None
    except asyncio.CancelledError:
        raise
    except Exception:
        return None


def _typed_bootstrap_error(payload: dict[str, Any] | None, tail: str) -> AgentBundleGrantError:
    raw_error_code = payload.get("error_code") if payload else None
    raw_code = raw_error_code.strip() if isinstance(raw_error_code, str) else ""
    raw_detail = payload.get("detail") if payload else None
    detail = raw_detail if isinstance(raw_detail, str) else str(tail)
    if not raw_code:
        return AgentBundleGrantError("agent_bundle_bootstrap_failed", detail)
    code = raw_code
    if code == "digest_mismatch":
        code = "agent_bundle.digest_mismatch"
    elif code == "missing_config":
        code = "bootstrap.control_url_missing"
    elif code.startswith(_BOOTSTRAP_CODE_PREFIX) and "." not in code.removeprefix(_BOOTSTRAP_CODE_PREFIX):
        code = _BOOTSTRAP_CODE_PREFIX + code.removeprefix(_BOOTSTRAP_CODE_PREFIX)
    return AgentBundleGrantError(code, detail)


def compute_agent_bundle_grant_ttl_seconds(
    *,
    node_timeout_seconds: int,
    run_started_at: datetime | None,
    run_created_at: datetime | None,
    max_duration_seconds: int | None,
    now: datetime | None = None,
) -> int:
    """Bound the grant TTL by node timeout and remaining run budget."""
    current = now if now is not None else datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    start = run_started_at or run_created_at
    if start is None:
        raise AgentBundleGrantError("agent_bundle_run_start_missing", "run has no start timestamp")
    if start.tzinfo is None:
        start = start.replace(tzinfo=UTC)
    if max_duration_seconds is None or int(max_duration_seconds) <= 0:
        raise AgentBundleGrantError("agent_bundle_run_budget_missing", "run has no positive max duration")
    remaining = int((start + timedelta(seconds=int(max_duration_seconds)) - current).total_seconds())
    if remaining <= 0:
        raise AgentBundleGrantError("agent_bundle_run_budget_exhausted", "run budget is exhausted")
    node_bound = max(1, int(node_timeout_seconds)) + AGENT_BUNDLE_GRANT_NODE_MARGIN_SECONDS
    return min(node_bound, remaining, AGENT_BUNDLE_GRANT_MAX_TTL_SECONDS)


def _require_uuid(value: Any, code: str) -> uuid.UUID:
    parsed = coerce_uuid(value)
    if parsed is None:
        raise AgentBundleGrantError(code, "identifier is not a UUID")
    return parsed


def _require_active_attempt(run: Run, attempt_id: str) -> None:
    if str(run.status) in TERMINAL_STATUSES:
        raise AgentBundleGrantError("agent_bundle_run_terminal", "run is terminal")
    active = active_dispatch_attempt_key(run.sandbox_dispatch_state)
    if active is None or active != attempt_id:
        raise AgentBundleGrantError("agent_bundle_attempt_inactive", "dispatch attempt is not active")


async def _load_snapshot_pin(session: AsyncSession, *, org_id: uuid.UUID, snapshot_id: uuid.UUID, node_id: uuid.UUID) -> SnapshotAgentPin | None:
    return (await session.execute(select(SnapshotAgentPin).where(SnapshotAgentPin.organisation_id == org_id, SnapshotAgentPin.snapshot_id == snapshot_id, SnapshotAgentPin.node_id == node_id))).scalar_one_or_none()


async def _load_published_version(session: AsyncSession, *, org_id: uuid.UUID, agent_version_id: uuid.UUID) -> AgentVersion | None:
    return (await session.execute(select(AgentVersion).where(AgentVersion.organisation_id == org_id, AgentVersion.id == agent_version_id))).scalar_one_or_none()


async def _load_pipeline_max_duration(session: AsyncSession, *, org_id: uuid.UUID, pipeline_id: uuid.UUID) -> int | None:
    return (await session.execute(select(Pipeline.max_duration_seconds).where(Pipeline.organisation_id == org_id, Pipeline.id == pipeline_id))).scalar_one_or_none()


async def _load_run(session: AsyncSession, *, org_id: uuid.UUID, run_id: uuid.UUID) -> Run | None:
    return (await session.execute(select(Run).where(Run.organisation_id == org_id, Run.id == run_id))).scalar_one_or_none()


async def _revoke_live_grants_in_session(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    node_id: uuid.UUID,
    reason: str,
) -> int:
    if reason not in AGENT_BUNDLE_GRANT_REVOCATION_REASONS:
        raise ValueError(f"unknown agent bundle grant revocation reason {reason!r}")
    result = await session.execute(
        update(AgentBundleGrant)
        .where(
            AgentBundleGrant.organisation_id == org_id,
            AgentBundleGrant.run_id == run_id,
            AgentBundleGrant.node_id == node_id,
            AgentBundleGrant.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now(UTC), revoked_reason=reason)
    )
    return _rowcount(result)


async def mint_agent_bundle_grant(  # NOSONAR S3776 - one fail-closed mint orchestration over pin, attempt and expiry checks
    session_factory: Callable[..., Any],
    *,
    org_id: str | uuid.UUID,
    run_id: str | uuid.UUID,
    node_id: str | uuid.UUID,
    attempt_id: str,
    agent_version_id: str | uuid.UUID,
    sandbox_timeout: int,
    audience: str = AGENT_BUNDLE_GRANT_AUDIENCE,
) -> IssuedAgentBundleGrant:
    """Mint one fail-closed per-attempt bundle-fetch grant.

    Returns ``None``-equivalent behaviour is not permitted: every missing
    prerequisite raises :class:`AgentBundleGrantError`, so a pinned node never
    dispatches without its dedicated credential.
    """
    from farna.core.audit_logger import append_audit_event

    org_uuid = _require_uuid(org_id, "agent_bundle_org_invalid")
    run_uuid = _require_uuid(run_id, "agent_bundle_run_invalid")
    node_uuid = _require_uuid(node_id, "agent_bundle_node_invalid")
    version_uuid = _require_uuid(agent_version_id, "agent_bundle_version_invalid")
    if not isinstance(attempt_id, str) or not attempt_id:
        raise AgentBundleGrantError("agent_bundle_attempt_invalid", "attempt id is required")

    async with background_session(org_uuid, session_factory=cast("Any", session_factory)) as session:
        run = await _load_run(session, org_id=org_uuid, run_id=run_uuid)
        if run is None:
            raise AgentBundleGrantError("agent_bundle_run_missing", "run does not exist in organisation")
        _require_active_attempt(run, attempt_id)
        pin = await _load_snapshot_pin(session, org_id=org_uuid, snapshot_id=run.snapshot_id, node_id=node_uuid)
        if pin is None:
            raise AgentBundleGrantError("agent_bundle_pin_missing", "run snapshot has no agent pin for this node")
        if str(pin.agent_version_id) != str(version_uuid):
            raise AgentBundleGrantError("agent_bundle_pin_mismatch", "pinned agent version does not match the node")
        version = await _load_published_version(session, org_id=org_uuid, agent_version_id=version_uuid)
        if version is None or version.status != "published":
            raise AgentBundleGrantError("agent_bundle_version_not_published", "agent version is not published")
        if not isinstance(version.bundle_text, str) or not version.bundle_text:
            raise AgentBundleGrantError("agent_bundle_text_missing", "published version has no bundle bytes")
        if version.bundle_digest is None or version.bundle_digest != pin.bundle_digest:
            raise AgentBundleGrantError("agent_bundle_digest_mismatch", "published version digest does not match the snapshot pin")
        if _sha256_hex(version.bundle_text) != version.bundle_digest:
            raise AgentBundleGrantError("agent_bundle_digest_mismatch", "stored bundle bytes do not match the pinned digest")
        max_duration = await _load_pipeline_max_duration(session, org_id=org_uuid, pipeline_id=run.pipeline_id)
        ttl_seconds = compute_agent_bundle_grant_ttl_seconds(
            node_timeout_seconds=sandbox_timeout,
            run_started_at=run.started_at,
            run_created_at=getattr(run, "created_at", None),
            max_duration_seconds=max_duration,
        )
        await _revoke_live_grants_in_session(
            session,
            org_id=org_uuid,
            run_id=run_uuid,
            node_id=node_uuid,
            reason="superseded",
        )
        now = datetime.now(UTC)
        full_token, prefix, hashed = generate_bundle_token()
        expires_at = now + timedelta(seconds=ttl_seconds)
        grant = AgentBundleGrant(
            organisation_id=org_uuid,
            run_id=run_uuid,
            snapshot_id=run.snapshot_id,
            node_id=node_uuid,
            attempt_id=attempt_id,
            agent_version_id=version_uuid,
            bundle_digest=str(version.bundle_digest),
            audience=audience,
            lookup_prefix=prefix,
            hashed_secret=hashed,
            expires_at=expires_at,
        )
        session.add(grant)
        await session.flush()
        await append_audit_event(
            session,
            org_id=org_uuid,
            event_type="agent_bundle_grant_minted",
            resource_type="agent_version",
            resource_id=version_uuid,
            payload_json={
                "grant_id": str(grant.id),
                "run_id": str(run_uuid),
                "snapshot_id": str(run.snapshot_id),
                "node_id": str(node_uuid),
                "attempt_id": attempt_id,
                "agent_version_id": str(version_uuid),
                "bundle_digest": str(version.bundle_digest),
                "audience": audience,
                "expires_at": expires_at.isoformat(),
            },
        )
        raw_resolved = getattr(version, "resolved_json", None)
        resolved: dict[str, Any] = raw_resolved if isinstance(raw_resolved, dict) else {}
        raw_agent = resolved.get("agent")
        resolved_agent: dict[str, Any] = raw_agent if isinstance(raw_agent, dict) else {}
        raw_model = resolved.get("model")
        resolved_model: dict[str, Any] = raw_model if isinstance(raw_model, dict) else {}
        return IssuedAgentBundleGrant(
            grant_id=grant.id,
            run_id=run_uuid,
            snapshot_id=run.snapshot_id,
            node_id=node_uuid,
            attempt_id=attempt_id,
            agent_version_id=version_uuid,
            bundle_digest=str(version.bundle_digest),
            audience=audience,
            expires_at=expires_at,
            secret=full_token,
            agent_harness=str(getattr(version, "harness", None) or ""),
            agent_persona=str(resolved_agent.get("personaId") or ""),
            model_id=str(resolved_model.get("modelId") or ""),
        )


async def _audit_denial(
    session_factory: Callable[..., Any],
    *,
    org_id: uuid.UUID,
    version_id: uuid.UUID | None,
    payload: dict[str, Any],
) -> None:
    from farna.core.audit_logger import append_audit_event

    try:
        async with background_session(org_id, session_factory=cast("Any", session_factory)) as session:
            await append_audit_event(
                session,
                org_id=org_id,
                event_type="agent_bundle_grant_denied",
                resource_type="agent_version",
                resource_id=version_id,
                payload_json=payload,
            )
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning("agent_bundle_grant.denial_audit_failed", extra={"org_id": str(org_id)})


async def _validate_and_load_bundle(  # NOSONAR S3776 - one bundle validation pass over schema, identity and digest arms
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    token: str,
    version_id: uuid.UUID,
    now: datetime,
) -> AgentBundleFetchResult:
    prefix = bundle_token_prefix(token)
    if prefix is None:
        raise AgentBundleGrantDeniedError("grant_invalid", http_status=401)
    grant = (await session.execute(select(AgentBundleGrant).where(AgentBundleGrant.organisation_id == org_id, AgentBundleGrant.lookup_prefix == prefix))).scalar_one_or_none()
    if grant is None:
        raise AgentBundleGrantDeniedError("grant_invalid", http_status=401)
    if not hmac.compare_digest(grant.hashed_secret, hash_bundle_token(token)):
        raise AgentBundleGrantDeniedError("grant_invalid", http_status=401)
    if grant.revoked_at is not None:
        raise AgentBundleGrantDeniedError(
            "grant_revoked",
            http_status=401,
            payload={"grant_id": str(grant.id), "run_id": str(grant.run_id), "node_id": str(grant.node_id), "agent_version_id": str(grant.agent_version_id), "bundle_digest": grant.bundle_digest},
        )
    if grant.expires_at <= now:
        raise AgentBundleGrantDeniedError(
            "grant_expired",
            http_status=401,
            payload={"grant_id": str(grant.id), "run_id": str(grant.run_id), "node_id": str(grant.node_id), "agent_version_id": str(grant.agent_version_id), "bundle_digest": grant.bundle_digest},
        )
    if grant.audience != AGENT_BUNDLE_GRANT_AUDIENCE:
        raise AgentBundleGrantDeniedError(
            "audience_mismatch",
            payload={"grant_id": str(grant.id), "run_id": str(grant.run_id), "node_id": str(grant.node_id), "agent_version_id": str(grant.agent_version_id), "bundle_digest": grant.bundle_digest},
        )
    if grant.agent_version_id != version_id:
        raise AgentBundleGrantDeniedError(
            "version_mismatch",
            payload={"grant_id": str(grant.id), "run_id": str(grant.run_id), "node_id": str(grant.node_id), "agent_version_id": str(grant.agent_version_id), "bundle_digest": grant.bundle_digest},
        )
    run = await _load_run(session, org_id=org_id, run_id=grant.run_id)
    if run is None or str(run.status) in TERMINAL_STATUSES:
        raise AgentBundleGrantDeniedError(
            "run_inactive",
            payload={"grant_id": str(grant.id), "run_id": str(grant.run_id), "node_id": str(grant.node_id), "agent_version_id": str(grant.agent_version_id), "bundle_digest": grant.bundle_digest},
        )
    if active_dispatch_attempt_key(run.sandbox_dispatch_state) != grant.attempt_id:
        raise AgentBundleGrantDeniedError(
            "attempt_inactive",
            payload={"grant_id": str(grant.id), "run_id": str(grant.run_id), "node_id": str(grant.node_id), "attempt_id": grant.attempt_id, "agent_version_id": str(grant.agent_version_id), "bundle_digest": grant.bundle_digest},
        )
    pin = await _load_snapshot_pin(session, org_id=org_id, snapshot_id=run.snapshot_id, node_id=grant.node_id)
    if pin is None or pin.agent_version_id != grant.agent_version_id or pin.bundle_digest != grant.bundle_digest:
        raise AgentBundleGrantDeniedError(
            "snapshot_pin_mismatch",
            payload={"grant_id": str(grant.id), "run_id": str(grant.run_id), "snapshot_id": str(run.snapshot_id), "node_id": str(grant.node_id), "agent_version_id": str(grant.agent_version_id), "bundle_digest": grant.bundle_digest},
        )
    version = await _load_published_version(session, org_id=org_id, agent_version_id=version_id)
    if version is None or version.status != "published":
        raise AgentBundleGrantDeniedError(
            "version_not_published",
            payload={"grant_id": str(grant.id), "run_id": str(grant.run_id), "node_id": str(grant.node_id), "agent_version_id": str(version_id), "bundle_digest": grant.bundle_digest},
        )
    if not isinstance(version.bundle_text, str) or not version.bundle_text:
        raise AgentBundleGrantDeniedError(
            "bundle_missing",
            payload={"grant_id": str(grant.id), "run_id": str(grant.run_id), "node_id": str(grant.node_id), "agent_version_id": str(version_id), "bundle_digest": grant.bundle_digest},
        )
    bundle_bytes = version.bundle_text.encode("utf-8")
    if version.bundle_digest != grant.bundle_digest:
        raise AgentBundleGrantDeniedError(
            "bundle_digest_mismatch",
            payload={"grant_id": str(grant.id), "run_id": str(grant.run_id), "node_id": str(grant.node_id), "agent_version_id": str(version_id), "bundle_digest": grant.bundle_digest},
        )
    if _sha256_hex(bundle_bytes) != version.bundle_digest:
        raise AgentBundleGrantDeniedError(
            "bundle_digest_mismatch",
            payload={"grant_id": str(grant.id), "run_id": str(grant.run_id), "node_id": str(grant.node_id), "agent_version_id": str(version_id), "bundle_digest": grant.bundle_digest},
        )
    from farna.core.agent_bundle import AgentBundleError, verify_bundle_bytes

    try:
        verify_bundle_bytes(
            bundle_bytes,
            expect_digest=str(pin.bundle_digest),
            agent_version_id=str(version_id),
        )
    except AgentBundleError:
        raise AgentBundleGrantDeniedError(
            "bundle_invalid",
            payload={"grant_id": str(grant.id), "run_id": str(grant.run_id), "node_id": str(grant.node_id), "agent_version_id": str(version_id), "bundle_digest": grant.bundle_digest},
        ) from None
    grant.last_used_at = now
    await session.flush()
    return AgentBundleFetchResult(
        bundle_bytes=bundle_bytes,
        bundle_digest=str(version.bundle_digest),
        grant_id=grant.id,
        run_id=grant.run_id,
        snapshot_id=run.snapshot_id,
        node_id=grant.node_id,
        attempt_id=grant.attempt_id,
        agent_version_id=version_id,
    )


async def fetch_agent_bundle_with_grant(
    session_factory: Callable[..., Any],
    *,
    org_id: uuid.UUID,
    token: str,
    version_id: uuid.UUID,
) -> AgentBundleFetchResult:
    """Validate every claim, serve exact stored bundle bytes incl. digest check."""
    from farna.core.audit_logger import append_audit_event

    now = datetime.now(UTC)
    try:
        async with background_session(org_id, session_factory=cast("Any", session_factory)) as session:
            result = await _validate_and_load_bundle(session, org_id=org_id, token=token, version_id=version_id, now=now)
            await append_audit_event(
                session,
                org_id=org_id,
                event_type="agent_bundle_fetched",
                resource_type="agent_version",
                resource_id=version_id,
                payload_json={
                    "grant_id": str(result.grant_id),
                    "run_id": str(result.run_id),
                    "snapshot_id": str(result.snapshot_id),
                    "node_id": str(result.node_id),
                    "attempt_id": result.attempt_id,
                    "agent_version_id": str(result.agent_version_id),
                    "bundle_digest": result.bundle_digest,
                },
            )
            return result
    except AgentBundleGrantDeniedError as exc:
        payload = {"reason": exc.reason, "agent_version_id": str(version_id), **exc.payload}
        await _audit_denial(session_factory, org_id=org_id, version_id=version_id, payload=payload)
        raise


async def resolve_agent_bundle_grant_org(
    session_factory: Callable[..., Any],
    token: str,
) -> uuid.UUID | None:
    """Resolve the grant's organisation from its prefix without an RLS context."""
    prefix = bundle_token_prefix(token)
    if prefix is None:
        return None
    from farna.db.crud.run import get_dialect_name

    async with session_factory() as session, session.begin():
        dialect = await get_dialect_name(session)
        if dialect == "postgresql":
            resolved = (await session.execute(text("SELECT public.lookup_agent_bundle_grant_org(:prefix)"), {"prefix": prefix})).scalar_one_or_none()
            return coerce_uuid(resolved)
        row = (await session.execute(select(AgentBundleGrant.organisation_id).where(AgentBundleGrant.lookup_prefix == prefix))).first()
        return row[0] if row is not None else None


async def resolve_generic_api_key_org(
    session_factory: Callable[..., Any],
    token: str,
) -> uuid.UUID | None:
    """Resolve an ``mk_`` key's organisation so its refusal can be audited."""
    if not isinstance(token, str) or not token.startswith("mk_"):
        return None
    prefix = token[3:11]
    if len(prefix) != 8:
        return None
    from farna.db.crud.run import get_dialect_name
    from farna.db.models.api_key import OrgApiKey

    async with session_factory() as session, session.begin():
        dialect = await get_dialect_name(session)
        if dialect == "postgresql":
            resolved = (await session.execute(text("SELECT public.lookup_api_key_org(:prefix)"), {"prefix": prefix})).scalar_one_or_none()
            return coerce_uuid(resolved)
        row = (await session.execute(select(OrgApiKey.organisation_id).where(OrgApiKey.lookup_prefix == prefix, OrgApiKey.revoked_at.is_(None)))).first()
        return row[0] if row is not None else None


async def audit_agent_bundle_refusal(
    session_factory: Callable[..., Any],
    *,
    org_id: uuid.UUID,
    version_id: uuid.UUID,
    reason: str,
) -> None:
    """Audit a refusal that never reached a validated grant (ids only)."""
    await _audit_denial(session_factory, org_id=org_id, version_id=version_id, payload={"reason": reason, "agent_version_id": str(version_id)})


async def revoke_agent_bundle_grants_for_attempt(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    attempt_id: str,
    reason: str = "node_completed",
) -> int:
    if reason not in AGENT_BUNDLE_GRANT_REVOCATION_REASONS:
        raise ValueError(f"unknown agent bundle grant revocation reason {reason!r}")
    result = await session.execute(update(AgentBundleGrant).where(AgentBundleGrant.organisation_id == org_id, AgentBundleGrant.run_id == run_id, AgentBundleGrant.attempt_id == attempt_id, AgentBundleGrant.revoked_at.is_(None)).values(revoked_at=datetime.now(UTC), revoked_reason=reason))
    return _rowcount(result)


async def revoke_agent_bundle_grants_for_run(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    run_id: uuid.UUID,
    reason: str = "run_teardown",
) -> int:
    if reason not in AGENT_BUNDLE_GRANT_REVOCATION_REASONS:
        raise ValueError(f"unknown agent bundle grant revocation reason {reason!r}")
    result = await session.execute(update(AgentBundleGrant).where(AgentBundleGrant.organisation_id == org_id, AgentBundleGrant.run_id == run_id, AgentBundleGrant.revoked_at.is_(None)).values(revoked_at=datetime.now(UTC), revoked_reason=reason))
    return _rowcount(result)


async def revoke_agent_bundle_grants_for_attempt_with_factory(
    session_factory: Callable[..., Any] | None,
    *,
    org_id: str | uuid.UUID,
    run_id: str | uuid.UUID,
    attempt_id: str | None,
    reason: str = "node_completed",
) -> int:
    if session_factory is None or not attempt_id:
        return 0
    org_uuid = coerce_uuid(org_id)
    run_uuid = coerce_uuid(run_id)
    if org_uuid is None or run_uuid is None:
        return 0
    async with background_session(org_uuid, session_factory=cast("Any", session_factory)) as session:
        return await revoke_agent_bundle_grants_for_attempt(session, org_id=org_uuid, run_id=run_uuid, attempt_id=attempt_id, reason=reason)


async def revoke_agent_bundle_grant_sweep(
    session_factory: Callable[..., Any],
    *,
    org_ids: list[uuid.UUID] | None = None,
    budget_seconds: float = 30.0,
) -> dict[str, int]:
    """Compensating sweep: revoke terminal-run and expired bundle grants."""
    from farna.core.cron_helpers import _bound_org
    from farna.db.models.organisation import Organisation

    deadline = time.monotonic() + budget_seconds
    scanned = 0
    revoked = 0
    errors = 0
    try:
        if org_ids is None:
            async with session_factory() as session, session.begin():
                org_ids = list((await session.execute(select(Organisation.id))).scalars())
        for org_id in org_ids:
            if time.monotonic() > deadline:
                break
            try:
                async with _bound_org(org_id), background_session(org_id, session_factory=cast("Any", session_factory)) as session:
                    now = datetime.now(UTC)
                    terminal_runs = select(Run.id).where(Run.organisation_id == org_id, Run.status.in_(sorted(TERMINAL_STATUSES)))
                    result = await session.execute(
                        update(AgentBundleGrant)
                        .where(
                            AgentBundleGrant.organisation_id == org_id,
                            AgentBundleGrant.revoked_at.is_(None),
                            or_(AgentBundleGrant.expires_at <= now, AgentBundleGrant.run_id.in_(terminal_runs)),
                        )
                        .values(revoked_at=now, revoked_reason="sweep")
                    )
                    count = _rowcount(result)
                    scanned += count
                    revoked += count
            except asyncio.CancelledError:
                raise
            except Exception:
                errors += 1
                _log.exception("agent_bundle_grant.sweep_org_failed", extra={"org_id": str(org_id)})
    except asyncio.CancelledError:
        raise
    except Exception:
        errors += 1
        _log.exception("agent_bundle_grant.sweep_failed")
    return {"scanned": scanned, "revoked": revoked, "errors": errors}


async def prepare_agent_bundle_bootstrap(
    *,
    session_factory: Callable[..., Any] | None,
    org_id: str,
    run_id: str,
    node_id: str,
    attempt_id: str | None,
    agent_version_id: str | None,
    sandbox_timeout: int,
    provider_type: str | None,
) -> AgentBundleBootstrap | None:
    """Mint the grant and return the isolated fetch channel for a pinned node.

    Returns ``None`` for legacy (unpinned) nodes. A pinned node mints
    fail-closed and never puts the fetch token or URL into the harness env.
    """
    if not agent_version_id:
        return None
    if session_factory is None or not attempt_id:
        raise AgentBundleGrantError("agent_bundle_grant_context_missing", "pinned node dispatch lacks session factory or attempt id")
    control_url = resolve_agent_bundle_control_url(provider_type)
    from farna.core.credential_issuer import default_credential_issuer

    issuer = default_credential_issuer()
    issue_result = await issuer.issue_agent_bundle_grant(
        session_factory=session_factory,
        org_id=org_id,
        run_id=run_id,
        node_id=node_id,
        attempt_id=attempt_id,
        agent_version_id=agent_version_id,
        sandbox_timeout=sandbox_timeout,
    )
    issued = cast("IssuedAgentBundleGrant", issue_result)
    fetch_env = {
        CONTROL_URL_ENV: control_url,
        AGENT_BUNDLE_TOKEN_ENV: issued.secret,
        AGENT_BUNDLE_VERSION_ENV: str(issued.agent_version_id),
        AGENT_BUNDLE_DIGEST_ENV: issued.bundle_digest,
        AGENT_BUNDLE_PATH_ENV: AGENT_BUNDLE_STAGED_PATH,
        AGENT_BUNDLE_ERROR_ENV: AGENT_BUNDLE_ERROR_PATH,
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": "/home/user",
    }
    return AgentBundleBootstrap(grant=issued, fetch_env=fetch_env, bundle_path=AGENT_BUNDLE_STAGED_PATH)


async def _kill_bootstrap_process(process: Any) -> None:
    kill = getattr(process, "kill", None)
    if not callable(kill):
        return
    try:
        await kill()
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning("agent_bundle_grant.bootstrap_kill_failed", exc_info=True)


async def run_agent_bundle_bootstrap_fetch(
    provider: Any,
    provider_ref: str,
    bootstrap: AgentBundleBootstrap,
    *,
    timeout_seconds: float = 120.0,
) -> None:
    """Run the isolated bundle fetch subprocess with the fetch-only env.

    The harness command runs separately with the sanitised env that excludes
    the token, URL and fetch-only variables.
    """
    fetch_env = dict(bootstrap.fetch_env)
    mapper = getattr(provider, "map_sandbox_env", None)
    if callable(mapper):
        fetch_env = mapper(provider_ref, fetch_env)
        bootstrap.fetch_env.clear()
        bootstrap.fetch_env.update(fetch_env)
    try:
        process = await provider.exec_command_stream(
            provider_ref,
            ["python3", "-c", BOOTSTRAP_FETCH_SCRIPT],
            environment=fetch_env,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        raise AgentBundleGrantError("agent_bundle_bootstrap_failed", type(exc).__name__) from exc
    chunks: list[str] = []

    async def _drain() -> None:
        async for chunk in process.chunks:
            data = getattr(chunk, "data", "") or ""
            if data:
                chunks.append(str(data))

    try:
        await asyncio.wait_for(_drain(), timeout=timeout_seconds)
    except TimeoutError:
        await _kill_bootstrap_process(process)
        raise AgentBundleGrantError("agent_bundle_bootstrap_timeout", "bootstrap fetch timed out") from None
    except asyncio.CancelledError:
        await _kill_bootstrap_process(process)
        raise
    if getattr(process, "error", None):
        payload = await _read_bootstrap_error(provider, provider_ref, _bootstrap_error_path(bootstrap))
        raise _typed_bootstrap_error(payload, str(process.error)[:200])
    exit_code = getattr(process, "exit_code", None)
    if exit_code != 0:
        tail = "".join(chunks)[-200:]
        token = bootstrap.fetch_env.get(AGENT_BUNDLE_TOKEN_ENV, "")
        if token:
            tail = tail.replace(token, "[redacted]")
        payload = await _read_bootstrap_error(provider, provider_ref, _bootstrap_error_path(bootstrap))
        raise _typed_bootstrap_error(payload, f"exit {exit_code}: {tail}")
