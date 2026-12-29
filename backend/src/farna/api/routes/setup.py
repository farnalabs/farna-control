"""First-run admin setup (FAR-3038).

A fresh install has no human account, so the login page can never let the
operator in and ``POST /api/v1/auth/login`` answers 401. The only bootstrap was
``farna-control users add <email> --admin``, which the operator has no way to
discover from the UI. These two public endpoints let a browser on the local
machine create the first admin.

Security posture (deliberately narrow):

* ``GET /status`` is public so the SPA can decide whether to route to the setup
  screen. It exposes only two booleans.
* Both endpoints require ``FARNA_CONTROL_FIRST_RUN_SETUP`` (``settings.first_run_setup``,
  default off) AND zero human accounts AND a direct local/private client AND a
  passing browser-origin check. The flag is an ADDITIONAL AND, never a
  replacement for the client gate.
* The client gate accepts a loopback or RFC1918 private address only. A native
  install connects directly over loopback. The bundled all-in-one image serves
  the SPA through its own nginx, so the TCP peer is loopback AND the request
  carries ``X-Forwarded-For``; exactly ONE forwarded hop is accepted. A
  multi-entry ``X-Forwarded-For`` chain (an upstream proxy, or a client-supplied
  earlier entry) fails CLOSED rather than trusting any entry. ``X-Real-IP`` is
  used only when it is the sole forwarded value, and when both headers are
  present they must name the same single address. A forwarded request is
  trusted from the bundled proxy in exactly two shapes. (1) The TCP peer is
  loopback (uvicorn without proxy headers: the bundled nginx connects from
  ``127.0.0.1``). (2) The bundled nginx sets its own ``X-Farna-Bundled-Proxy``
  marker header with ``proxy_set_header`` (so it OVERWRITES whatever a client
  sent) and uvicorn runs with proxy headers, which rewrites the peer to the
  single forwarded client - the marker is the proof the request passed the
  bundled nginx. In shape (2) the forwarded client must itself be a single
  private/loopback address; a public client is refused. Any forwarding header
  on a non-loopback peer WITHOUT the marker (a private-address upstream proxy,
  the Helm/Caddy paths) fails CLOSED, and a multi-entry chain or conflicting
  headers fail CLOSED in both shapes. A direct LAN client with NO forwarding
  header uses its peer address, held to the same private/loopback rule. A
  public, hostname or unresolved value is refused; the check fails CLOSED and
  turning the flag on never weakens it.
* Because the route is CSRF-exempt, a cross-site browser request is also
  refused: an ``Origin`` header must name an http loopback or RFC1918 origin
  (``localhost``, a loopback/private IP literal) and carry no userinfo, and when
  ``Origin`` is absent a ``Sec-Fetch-Site`` header must be
  ``same-origin``/``none``. https origins are refused (behind a TLS proxy the
  operator uses the env-seed/CLI path by design). A non-browser caller
  (curl/CLI) sends neither header and still needs the loopback/private peer.
* The endpoint reuses the ``farna-control users add`` creation path
  (``ensure_default_organisation`` + ``seed_modulo_user`` from ``db/seed.py``)
  so there is no second bootstrap semantics. Because zero human accounts exist
  here, the shared seeder makes the first human the org ``admin`` AND
  ``is_system_admin`` regardless of its email (FAR-348). The route keeps its
  org-role escalation for parity with the CLI, but it is redundant for the
  first human (the seeder already granted ``admin``) and never touches the
  system-admin flag — nothing here can clear it. The credential and grant
  audit events come from the shared helpers.
* Concurrent first-admin creations are serialised by a Postgres transaction
  advisory lock, then the human-account count is re-checked INSIDE the lock.
  The loser of the race sees the winner's account and answers 409.
* Rate limiting reuses the per-IP login budget. If its Redis is unreachable the
  gate fails CLOSED with a 503 ``service_unavailable`` problem (never a 500 and
  never a bypass); bookkeeping writes are best-effort and fail open with a log.

The route is CSRF-exempt the same way the login route is: the default
``csrf_exempt_paths`` includes a prefix for it (see ``Settings``), because a
pre-session browser cannot hold a CSRF cookie yet.
"""

from __future__ import annotations

import ipaddress
import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.api.constants import RETRY_AFTER_HEADER
from farna.api.db_error_handling import handle_db_errors
from farna.api.dependencies import get_db_session
from farna.api.middleware.rate_limiter import get_auth_rate_limiter
from farna.api.models.problem import ProblemException, ProblemType
from farna.auth.passwords import validate_password_strength
from farna.core.audit_coverage import audited_system, bind_audit_org
from farna.core.rate_limiter import AUTH_RATELIMIT_UNAVAILABLE_RETRY_AFTER, AuthRateLimiter
from farna.db.models.account import KIND_HUMAN, Account
from farna.db.models.org_membership import OrgMembership
from farna.db.rls import set_rls_org
from farna.db.seed import (
    append_user_grant_audit,
    ensure_default_organisation,
    seed_modulo_user,
)
from farna.settings import Settings, get_settings

router = APIRouter(prefix="/api/v1/setup", tags=["setup"])

_log = logging.getLogger(__name__)

#: Transaction-scoped Postgres advisory lock key. Arbitrary but stable: it
#: serialises first-admin creation across every API worker for the deployment.
_FIRST_ADMIN_LOCK_KEY = 3038_0001
#: The CLI refuses a ``$2``-prefixed password because the seeder stores it
#: verbatim as a pre-computed bcrypt hash (an account that could never log in).
_BCRYPT_PREFIX = "$2"
#: Deliberately simple shape check. Full RFC-5322 validation belongs in an
#: email library; this only rejects obviously unusable input with the
#: contract's 400 instead of a 422 from Pydantic's EmailStr.
_LABEL_AT = "@"

_MSG_NOT_SETUP = "Setup is not available from this client"  # nosec B105 — error message, not a credential
_MSG_ALREADY_SET_UP = "An account already exists; setup is complete"  # nosec B105 — error message, not a credential
_MSG_RATE_LIMITED = "Too many setup attempts. Try again later."


class SetupStatusResponse(BaseModel):
    requires_setup: bool
    setup_allowed: bool


class SetupAdminRequest(BaseModel):
    email: str = Field(min_length=1)
    password: str = Field(min_length=1)
    display_name: str | None = None


class SetupAdminResponse(BaseModel):
    account_id: uuid.UUID
    email: str
    organisation_id: uuid.UUID


def _normalise_address(host: str | None) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse ``host`` as an IP literal, unwrapping an IPv4-mapped IPv6 address.

    Returns ``None`` for anything that is not a bare IP address (a hostname, an
    empty string, ``None``, or a forwarded-for chain), so every caller fails
    closed on an unresolved value.
    """
    if not host:
        return None
    try:
        address = ipaddress.ip_address(host.strip())
    except ValueError:
        return None
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return address.ipv4_mapped
    return address


def is_loopback_host(host: str | None) -> bool:
    """Whether ``host`` is a loopback address, failing closed on anything else.

    ``ipaddress`` is the single source of truth. IPv4-mapped IPv6 addresses
    (``::ffff:127.0.0.1``) are unwrapped first: a dual-stack bind reports the
    genuine local browser that way. A hostname, a forwarded-for chain, an empty
    string or ``None`` is not a loopback client: every one answers ``False`` so
    a misconfigured proxy can never expose first-run account creation.
    """
    address = _normalise_address(host)
    return address is not None and address.is_loopback


#: RFC1918 private IPv4 networks. Deliberately NOT ``ipaddress.is_private``:
#: that also accepts link-local, CGNAT and other special ranges, while the
#: first-run client contract is loopback or RFC1918 only.
_RFC1918_NETWORKS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)


def is_rfc1918_host(host: str | None) -> bool:
    """Whether ``host`` is an RFC1918 private IPv4 address, unwrapping mapped IPv6.

    A loopback address is not RFC1918 (the caller checks loopback separately),
    so the two predicates compose to "loopback or private". Fails closed on a
    public address, an IPv6 non-loopback address, a hostname or ``None``.
    """
    address = _normalise_address(host)
    return isinstance(address, ipaddress.IPv4Address) and any(address in network for network in _RFC1918_NETWORKS)


def is_private_or_loopback_host(host: str | None) -> bool:
    """Whether ``host`` is loopback or an RFC1918 IPv4 address.

    Fails closed on a public address, an IPv6 non-loopback address, a hostname,
    an empty string or ``None``. IPv4-mapped IPv6 addresses are unwrapped first,
    so ``::ffff:192.168.1.10`` is recognised as the private IPv4 it maps.
    """
    return is_loopback_host(host) or is_rfc1918_host(host)


def _client_ip(request: Request) -> str:
    """The TCP peer address, never a forwarded header.

    ``request.client.host`` is the address the ASGI server accepted the
    connection from.
    """
    return request.client.host if request.client is not None else ""


#: Headers a reverse proxy adds. ``X-Forwarded-For`` carries the single hop the
#: bundled nginx appended; ``X-Real-IP`` carries the same value.
_FORWARDING_HEADERS = ("x-forwarded-for", "x-real-ip", "forwarded")

#: Marker header the bundled all-in-one nginx sets with ``proxy_set_header``,
#: which OVERWRITES any value a client supplied. It proves a request traversed
#: the bundled proxy even after uvicorn has rewritten ``request.client`` to the
#: forwarded client (uvicorn runs with proxy headers in that image), which is
#: what lets a host browser's private docker-bridge address be resolved instead
#: of being mistaken for a non-loopback upstream proxy (FAR-3166). A client
#: cannot smuggle a different value through the bundled nginx because nginx
#: replaces it, and nothing else on the bundled image sets it.
_BUNDLED_PROXY_HEADER = "x-farna-bundled-proxy"
_BUNDLED_PROXY_VALUE = "1"


def _single_forwarded_address(value: str | None) -> str | None:
    """Return the one address in ``value``, or ``None`` for a chain/empty value.

    A single forwarded hop is accepted; a comma-separated chain (more than one
    entry) is a multi-hop request and answers ``None`` so the caller fails
    closed. An empty or whitespace-only value is also ``None``.
    """
    if not value:
        return None
    entries = [entry.strip() for entry in value.split(",")]
    if len(entries) != 1 or not entries[0]:
        return None
    return entries[0]


def _forwarded_client_ip(request: Request) -> str | None:
    """The single forwarded client address, or ``None`` when it cannot be trusted.

    Only ONE forwarded hop is accepted. The bundled nginx appends exactly one
    address; a multi-entry ``X-Forwarded-For`` chain means something else is in
    front of it (or the client prepended its own entry), so the chain fails
    closed instead of trusting any entry. ``X-Real-IP`` is used only when it is
    the sole forwarded value, and when both headers are present they must name
    the same single address; a mismatch answers ``None``.
    """
    forwarded_for = request.headers.get("x-forwarded-for")
    real_ip = request.headers.get("x-real-ip")
    if forwarded_for is not None:
        candidate = _single_forwarded_address(forwarded_for)
        if candidate is None:
            return None
        if real_ip is not None and _single_forwarded_address(real_ip) != candidate:
            return None
        return candidate
    if real_ip:
        return _single_forwarded_address(real_ip)
    return None


def resolve_client_ip(request: Request) -> str | None:
    """Resolve the effective client address, or ``None`` when it is untrustworthy.

    * Loopback peer behind the bundled proxy: exactly ONE forwarded hop is
      accepted (a single ``X-Forwarded-For`` entry, or ``X-Real-IP``).
    * Non-loopback peer WITHOUT the bundled-proxy marker: any forwarding header
      answers ``None``. A private-address upstream proxy (Helm frontend nginx ->
      backend pod, a Caddy with ``BACKEND_HOST=backend:8000``, or an exposed
      Compose frontend) must not launder a public client into the first-admin
      bootstrap.
    * Non-loopback peer WITH the bundled-proxy marker (the all-in-one image,
      where uvicorn's proxy headers have already rewritten the peer to the
      forwarded client): exactly ONE forwarded hop is accepted, and it must
      itself resolve to a private or loopback address. The marker is set (and
      therefore overwritten) by the bundled nginx, so a client cannot forge it,
      and a genuinely public client still resolves to a public address and is
      refused.
    * No forwarding header: the peer IS the client (native loopback, or a direct
      LAN client), held to the same private/loopback rule by the caller.
    * A multi-hop chain, conflicting headers, a marker with no forwarding header,
      or no resolvable address: ``None`` (fail closed).
    """
    peer = _client_ip(request)
    marker = request.headers.get(_BUNDLED_PROXY_HEADER) == _BUNDLED_PROXY_VALUE
    if any(request.headers.get(header) for header in _FORWARDING_HEADERS):
        if is_loopback_host(peer):
            return _forwarded_client_ip(request)
        if marker:
            forwarded = _forwarded_client_ip(request)
            if forwarded is not None and is_private_or_loopback_host(forwarded):
                return forwarded
            return None
        return None
    if marker:
        # The bundled proxy always forwards X-Forwarded-For and X-Real-IP, so a
        # marker with no forwarding header is not a genuine bundled-proxy
        # request. Fail closed rather than trusting the peer.
        return None
    return peer


_FIRST_PARTY_FETCH_SITES = frozenset({"same-origin", "none"})
_LOCAL_ORIGIN_HOSTNAME = "localhost"


def _is_allowed_origin_host(hostname: str | None) -> bool:
    """Whether ``hostname`` is an http first-run origin the setup screen uses.

    ``localhost`` plus a loopback or RFC1918 IP literal. A public host is
    refused; so is any missing/unparseable host.
    """
    if hostname is None:
        return False
    if hostname.lower() == _LOCAL_ORIGIN_HOSTNAME:
        return True
    return is_private_or_loopback_host(hostname)


def _is_allowed_browser_request(request: Request) -> bool:
    """Reject a cross-site browser request to the CSRF-exempt setup endpoints.

    A malicious page on the local machine can reach the API and would look like
    a loopback client. Browser provenance is the discriminator: an ``Origin``
    header must name an http loopback/private origin (no userinfo), and when
    there is no ``Origin`` a ``Sec-Fetch-Site`` header must be first-party. A
    non-browser client sends neither header and is allowed through to the peer
    check. https is refused: behind a TLS proxy the operator uses the env
    seed/CLI path by design.
    """
    origin = request.headers.get("origin")
    if origin:
        parsed = urlsplit(origin)
        return parsed.scheme == "http" and _is_allowed_origin_host(parsed.hostname) and parsed.username is None and parsed.password is None
    fetch_site = request.headers.get("sec-fetch-site")
    if fetch_site:
        return fetch_site.strip().lower() in _FIRST_PARTY_FETCH_SITES
    return True


def _client_may_setup(request: Request, settings: Settings, client_ip: str) -> bool:
    """Whether a resolved client may use the first-run setup endpoints.

    The single definition of the enforced gate: the operator opt-in is on, the
    client is loopback or RFC1918, and the browser-origin check passes. Both the
    create route and ``GET /status`` (which reports this same gate as
    ``setup_allowed``) call it so the advertised and enforced policies cannot
    drift. ``client_ip`` is the already-resolved address and is never ``None``
    here; an untrusted forwarded request is rejected before this is called.
    """
    return settings.first_run_setup and is_private_or_loopback_host(client_ip) and _is_allowed_browser_request(request)


async def _human_account_count(session: AsyncSession) -> int:
    """Count human principals only — service accounts never suppress setup."""
    result = await session.execute(select(func.count()).select_from(Account).where(Account.kind == KIND_HUMAN))
    return int(result.scalar_one())


def _is_valid_email(email: str) -> bool:
    """A linear, backtracking-free email shape check.

    Exactly one ``@``, a non-empty local part with no whitespace or colon, and
    a non-empty domain that contains a dot but does not start or end with one.
    This is deliberately not RFC-5322: it only rejects unusable input with the
    endpoint's 400 contract, without a super-linear regex. A colon is refused
    because the shared seeder splits ``email:password`` on the first colon.
    """
    if email.count(_LABEL_AT) != 1 or any(character.isspace() for character in email):
        return False
    if ":" in email:
        return False
    local_part, _, domain = email.partition(_LABEL_AT)
    if not local_part or not domain or "." not in domain:
        return False
    return not domain.startswith(".") and not domain.endswith(".")


def _validate_admin_request(req: SetupAdminRequest) -> tuple[str, str | None]:
    """Return ``(normalised_email, display_name_or_None)`` or raise 400.

    Reuses the same password policy the login/change-password/invite paths and
    the ``users add`` CLI enforce, and the CLI's ``$2`` refusal.
    """
    email = req.email.strip()
    if not _is_valid_email(email):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="A valid email address is required")
    if req.password.startswith(_BCRYPT_PREFIX):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="password must not start with '$2' — it would be stored as a pre-computed bcrypt hash and could never log in",
        )
    try:
        validate_password_strength(req.password)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from None
    display_name = (req.display_name or "").strip() or None
    return email, display_name


@asynccontextmanager
async def _first_admin_lock(session: AsyncSession) -> AsyncIterator[None]:
    """Own the transaction that serialises first-admin creation.

    Postgres takes a transaction-scoped advisory lock inside the same
    transaction as the count re-check and the inserts, so two concurrent first
    requests cannot both see "zero human accounts": the loser blocks until the
    winner commits, then its own re-check answers 409. SQLite is test-only and
    has no advisory lock; tests replace this context manager with an
    ``asyncio.Lock`` around the same transaction to prove the guarded re-check.
    """
    async with session.begin():
        bind = session.get_bind()
        dialect = getattr(getattr(bind, "dialect", None), "name", "")
        if dialect == "postgresql":
            await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _FIRST_ADMIN_LOCK_KEY})
        yield


async def _create_first_admin(
    session: AsyncSession,
    *,
    email: str,
    password: str,
    display_name: str | None,
) -> tuple[Account, uuid.UUID]:
    """Create the first admin through the shared default-org + seeder path.

    Mirrors ``farna-control users add <email> --admin``: the tenant org is
    resolved/created by ``ensure_default_organisation`` and the credential and
    initial membership come from the shared seeder. This runs with zero human
    accounts, so the seeder makes the account the org ``admin`` AND
    ``is_system_admin`` regardless of its email (FAR-348); the escalation below
    is therefore redundant for the first human but kept for CLI parity, and it
    only ever raises the org role — it never writes the system-admin flag. The
    caller owns the transaction and the advisory lock.
    """
    org, _created = await ensure_default_organisation(session)
    # Bind the seeding org before the membership insert/read. This endpoint runs
    # as the non-BYPASSRLS app role with no request auth context, and
    # ``org_memberships`` no longer carries a fail-open NULL arm (ADR 070 §2,
    # migration 0367), so without this the membership INSERT fails RLS WITH
    # CHECK. Mirrors ``cli/users.py::_add_user`` and the boot seeder.
    await set_rls_org(session, org.id)
    await seed_modulo_user(session, org, f"{email}:{password}")

    account = (await session.execute(select(Account).where(Account.email == email))).scalar_one()
    membership = (
        await session.execute(
            select(OrgMembership).where(
                OrgMembership.account_id == account.id,
                OrgMembership.organisation_id == org.id,
            )
        )
    ).scalar_one_or_none()
    if membership is None:
        raise RuntimeError(f"membership for {email} missing after first-admin creation")

    if display_name:
        account.display_name = display_name

    if membership.role != "admin":
        previous_role = membership.role
        membership.role = "admin"
        await append_user_grant_audit(
            session,
            org_id=org.id,
            event_type="user_admin_escalated",
            account_id=account.id,
            actor_source="first_run_setup",
            log_key="setup.first_admin_audit_failed",
            payload={
                "summary": f"User {email} escalated from {previous_role} to admin by the first-run setup screen",
                "email": email,
                "role": "admin",
                "previous_role": previous_role,
            },
        )
    return account, org.id


@router.get("/status")
@handle_db_errors("setup.status")
async def setup_status(
    request: Request,
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_db_session),
) -> SetupStatusResponse:
    """Public first-run flag: is an admin missing, and may this client create one?

    ``setup_allowed`` is exactly the create route's 403 gate (flag on, client
    loopback/private, browser-origin allowed) AND that an admin is still
    missing; it is what the SPA reads to decide whether to show the setup screen.
    """
    # The DI session is built ``autobegin=False`` (transaction management is
    # left to the caller), so the count MUST run inside an explicit transaction
    # or SQLAlchemy raises "Autobegin is disabled on this Session" — the 500 that
    # made a fresh install fall back to the login page instead of setup (FAR-3043).
    async with session.begin():
        requires_setup = await _human_account_count(session) == 0
    client_ip = resolve_client_ip(request)
    setup_allowed = requires_setup and client_ip is not None and _client_may_setup(request, settings, client_ip)
    return SetupStatusResponse(requires_setup=requires_setup, setup_allowed=setup_allowed)


@router.post(
    "/admin",
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(audited_system("setup_first_admin_created", "account", actor_source="pre_auth"))],
)
@handle_db_errors("setup.create_admin")
async def create_first_admin(
    req: SetupAdminRequest,
    request: Request,
    settings: Settings = Depends(get_settings),
    session: AsyncSession = Depends(get_db_session),
) -> SetupAdminResponse:
    """Create the first human admin. Opt-in, private-client-only, one-shot.

    All four gates must pass: ``FARNA_CONTROL_FIRST_RUN_SETUP`` on, a zero human
    account count (409 once one exists), a loopback/private client, and the
    browser-origin/CSRF check. The gate commits the successful response path
    only: no DB query runs before a refused caller is answered. Validation runs
    before the account count so a malformed request never consumes the one-shot
    slot.
    """
    client_ip = resolve_client_ip(request)
    if client_ip is None or not _client_may_setup(request, settings, client_ip):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_MSG_NOT_SETUP)
    ip = client_ip

    limiter = get_auth_rate_limiter(settings)
    await _check_rate_limit(limiter, ip)

    try:
        email, display_name = _validate_admin_request(req)
    except HTTPException:
        await _record_failure(limiter, ip)
        raise

    try:
        async with _first_admin_lock(session):
            if await _human_account_count(session) > 0:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_MSG_ALREADY_SET_UP)
            account, org_id = await _create_first_admin(
                session,
                email=email,
                password=req.password,
                display_name=display_name,
            )
            # The audited_system dependency runs at teardown; publish the org it
            # should attribute the first-admin event to before the transaction ends.
            bind_audit_org(request, org_id)
    except HTTPException:
        await _record_failure(limiter, ip)
        raise
    except IntegrityError:
        # A concurrent first-admin landed between our count and our insert.
        # The advisory lock makes this unreachable on Postgres, but the
        # email-unique constraint is the final backstop.
        _log.warning("setup.first_admin_integrity_error")
        await _record_failure(limiter, ip)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=_MSG_ALREADY_SET_UP) from None

    await _record_success(limiter, ip)
    _log.info(
        "setup.first_admin_created",
        extra={"account_id": str(account.id), "organisation_id": str(org_id)},
    )
    return SetupAdminResponse(account_id=account.id, email=account.email, organisation_id=org_id)


async def _check_rate_limit(limiter: AuthRateLimiter | None, ip: str) -> None:
    """Refuse setup once the per-IP limiter is exhausted.

    An unreachable Redis fails CLOSED with a 503 ``service_unavailable`` problem
    (and ``Retry-After``), never a 500 and never a bypass; the bookkeeping calls
    (``_record_failure`` / ``_record_success``) inherit the core fail-open.
    """
    if limiter is None:
        return
    try:
        allowed, retry_after = await limiter.check_login(ip)
    except RedisConnectionError:
        # Gate: fail CLOSED (503). Bookkeeping (record_failure/record_success)
        # is best-effort -> fail OPEN with a log (see AuthRateLimiter docstring).
        _log.error(
            "auth_ratelimit.unavailable",
            extra={"dependency": "redis", "operation": "check_login", "ip": ip},
        )
        raise ProblemException(
            ProblemType.SERVICE_UNAVAILABLE,
            detail="Setup is temporarily unavailable: the Redis rate-limit store is unreachable. Please try again.",
            headers={RETRY_AFTER_HEADER: str(AUTH_RATELIMIT_UNAVAILABLE_RETRY_AFTER)},
        ) from None
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=_MSG_RATE_LIMITED,
            headers={RETRY_AFTER_HEADER: str(retry_after)},
        )


async def _record_failure(limiter: AuthRateLimiter | None, ip: str) -> None:
    if limiter is not None:
        await limiter.record_failure(ip)


async def _record_success(limiter: AuthRateLimiter | None, ip: str) -> None:
    if limiter is not None:
        await limiter.record_success(ip)
