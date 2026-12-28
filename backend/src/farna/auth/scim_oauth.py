"""OAuth 2.0 client credentials (RFC 6749 section 4.4) primitives for SCIM.

Pure functions: no database and no FastAPI objects, so the rate limiter, the
token endpoint and the ``/scim/v2`` bearer check share one definition of what a
SCIM access token and a SCIM client credential look like.

Why the access token cannot be used anywhere else
-------------------------------------------------
It is signed with a key DERIVED from ``SECRET_KEY`` (never ``SECRET_KEY``
itself), so no other JWT decoder in the application can verify it, and it is
carried with the ``scimat_`` prefix, so no other credential resolver recognises
it. Conversely ``/scim/v2`` accepts only this shape or the static SCIM token.

Revocation is not encoded in the token: every ``/scim/v2`` request re-reads the
client row and compares ``generation`` and ``revoked_at``.
"""

import base64
import binascii
import hashlib
import hmac
import re
import secrets
import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final
from urllib.parse import unquote_plus

import jwt

ACCESS_TOKEN_PREFIX: Final = "scimat_"
CLIENT_ID_PREFIX: Final = "scim_"
CLIENT_SECRET_PREFIX: Final = "scims_"
ACCESS_TOKEN_TTL_SECONDS: Final = 3600
#: The single scope this grant confers, reported in every token response.
ACCESS_TOKEN_SCOPE: Final = "scim"

#: The request.state attribute naming the OAuth client behind a request, so the
#: rate limiter and the audit trail can attribute it.
CLIENT_STATE_ATTRIBUTE: Final = "scim_client_id"
#: The request.state attribute carrying the rate limiter's per-client budget to
#: the token route: ``(client_id) -> retry-after seconds, or None``.
CLIENT_BUDGET_ATTRIBUTE: Final = "scim_client_budget"
TOKEN_PATH: Final = "/scim/oauth/token"
#: Audit ``resource_type`` of a client.
RESOURCE_TYPE: Final = "scim_oauth_client"

_CLIENT_ID_SHAPE: Final = re.compile(rf"{CLIENT_ID_PREFIX}[0-9a-f]{{24}}")
_AUDIT_WINDOW_SECONDS: Final = 300
_AUDIT_MAX_KEYS: Final = 1000
_SCIM_JWT_ALGORITHM: Final = "HS256"
_ISSUER: Final = "farna:scim"
_AUDIENCE: Final = "farna:scim:v2"
_KEY_CONTEXT: Final = b"farna:scim-access-token:v1"


class InvalidScimTokenError(Exception):
    """A presented SCIM access token failed verification (any reason)."""


class TokenRequestError(Exception):
    """A refused token request, carrying its RFC 6749 section 5.2 error code."""

    def __init__(self, error: str, description: str, status_code: int = 400) -> None:
        super().__init__(description)
        self.error = error
        self.description = description
        self.status_code = status_code


@dataclass(frozen=True)
class ScimTokenClaims:
    client_id: str
    organisation_id: uuid.UUID
    generation: int


def is_well_formed_client_id(client_id: str) -> bool:
    """Whether *client_id* has the shape this application issues.

    Anything else is never looked up and never recorded: it may be a secret
    typed into the wrong field, or bytes the database cannot store.
    """
    return _CLIENT_ID_SHAPE.fullmatch(client_id) is not None


class RefusalAuditThrottle:
    """Let one audit event through per key per window.

    Refusals are reachable without a valid credential, so an unthrottled append
    would let anyone grow the audit chain without limit. Per process; every
    refusal is still logged.
    """

    def __init__(self, window_seconds: int = _AUDIT_WINDOW_SECONDS, clock: Callable[[], float] = time.monotonic) -> None:
        self._window = window_seconds
        self._clock = clock
        self._last: dict[tuple[str, str], float] = {}

    def allow(self, reason: str, subject: str = "") -> bool:
        key = (reason, subject)
        now = self._clock()
        last = self._last.get(key)
        if last is not None and now - last < self._window:
            return False
        if last is None and len(self._last) >= _AUDIT_MAX_KEYS:
            del self._last[next(iter(self._last))]
        self._last[key] = now
        return True

    def reset(self) -> None:
        self._last.clear()


refusal_audit_throttle = RefusalAuditThrottle()


def hash_client_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def generate_client_id() -> str:
    return f"{CLIENT_ID_PREFIX}{secrets.token_hex(12)}"


def generate_client_secret() -> str:
    return f"{CLIENT_SECRET_PREFIX}{secrets.token_urlsafe(32)}"


def client_secret_matches(presented: str, stored_hash: str) -> bool:
    """Constant-time comparison of a presented secret against its stored hash."""
    return hmac.compare_digest(hash_client_secret(presented).encode("ascii"), stored_hash.encode("ascii"))


def _signing_key(secret_key: str) -> bytes:
    return hmac.new(secret_key.encode("utf-8"), _KEY_CONTEXT, hashlib.sha256).digest()


def mint_access_token(*, secret_key: str, client_id: str, organisation_id: uuid.UUID, generation: int, now: int | None = None) -> str:
    issued_at = int(time.time()) if now is None else now
    claims = {
        "iss": _ISSUER,
        "aud": _AUDIENCE,
        "sub": client_id,
        "org": str(organisation_id),
        "gen": generation,
        "iat": issued_at,
        "exp": issued_at + ACCESS_TOKEN_TTL_SECONDS,
        "jti": uuid.uuid4().hex,
    }
    return ACCESS_TOKEN_PREFIX + jwt.encode(claims, _signing_key(secret_key), algorithm=_SCIM_JWT_ALGORITHM)


def is_scim_access_token(presented: str) -> bool:
    """Whether *presented* claims to be a SCIM access token (not yet verified)."""
    return presented.startswith(ACCESS_TOKEN_PREFIX)


def decode_access_token(presented: str, secret_key: str) -> ScimTokenClaims:
    """Verify signature, expiry, issuer and audience; raise on any failure."""
    if not is_scim_access_token(presented):
        raise InvalidScimTokenError("not a SCIM access token")
    try:
        claims = jwt.decode(
            presented.removeprefix(ACCESS_TOKEN_PREFIX),
            _signing_key(secret_key),
            algorithms=[_SCIM_JWT_ALGORITHM],
            audience=_AUDIENCE,
            issuer=_ISSUER,
            options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
        return ScimTokenClaims(client_id=str(claims["sub"]), organisation_id=uuid.UUID(claims["org"]), generation=int(claims["gen"]))
    except (jwt.PyJWTError, KeyError, TypeError, ValueError, AttributeError) as exc:
        raise InvalidScimTokenError(type(exc).__name__) from exc


def _invalid_client(description: str) -> TokenRequestError:
    return TokenRequestError("invalid_client", description, 401)


def _parse_basic(authorization: str) -> tuple[str, str]:
    scheme, _, encoded = authorization.strip().partition(" ")
    if scheme.lower() != "basic":
        raise _invalid_client("Unsupported Authorization scheme; use HTTP Basic or request body credentials")
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
    except (binascii.Error, ValueError):
        raise _invalid_client("Malformed HTTP Basic credentials") from None
    client_id, separator, client_secret = decoded.partition(":")
    if not separator:
        raise _invalid_client("Malformed HTTP Basic credentials")
    # RFC 6749 section 2.3.1: both halves are form-urlencoded before base64.
    return unquote_plus(client_id), unquote_plus(client_secret)


def unique_form_fields(pairs: Sequence[tuple[str, str]]) -> dict[str, str]:
    """Collapse form pairs, refusing a repeated parameter (RFC 6749 section 3.2)."""
    fields: dict[str, str] = {}
    for name, value in pairs:
        if name in fields:
            raise TokenRequestError("invalid_request", "A request parameter is repeated")
        fields[name] = value
    return fields


def resolve_client_credentials(authorization: str | None, fields: dict[str, str]) -> tuple[str, str]:
    """Return ``(client_id, client_secret)`` from HTTP Basic and/or the body.

    Microsoft Entra ID has a "Both" setting that sends the same credential in
    the header and the body. That is accepted only when every body field that is
    present equals the header's; a disagreement is refused outright rather than
    resolved by precedence.
    """
    body_id = fields.get("client_id")
    body_secret = fields.get("client_secret")
    if authorization:
        client_id, client_secret = _parse_basic(authorization)
        for body_value, header_value in ((body_id, client_id), (body_secret, client_secret)):
            if body_value is not None and not hmac.compare_digest(body_value.encode("utf-8"), header_value.encode("utf-8")):
                raise TokenRequestError("invalid_request", "Client credentials in the header and the body differ")
    else:
        client_id, client_secret = body_id or "", body_secret or ""
    if not client_id or not client_secret:
        raise _invalid_client("Client authentication is required")
    return client_id, client_secret
