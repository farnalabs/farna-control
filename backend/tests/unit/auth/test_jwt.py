"""JWT encode/decode unit tests."""

import base64
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt as pyjwt
import pytest
from jwt import InvalidTokenError as JWTError

from farna.auth.jwt import (
    _ALGORITHM,
    TenantPrincipal,
    create_access_token,
    create_claim_token,
    create_refresh_token,
    create_ws_token,
    decode_claim_token,
    decode_principal,
    decode_refresh_token_claims,
    refresh_access_token,
)

_KEY = "a_sufficiently_long_secret_key_32b"
_ORG = "00000000-0000-0000-0000-000000000001"
_ACCOUNT = "11111111-1111-1111-1111-111111111111"
_RUN = "22222222-2222-2222-2222-222222222222"
_GATE = "review-step"


def _make_access_token(subject: str = "alice") -> str:
    return create_access_token(subject, _KEY, organisation_id=_ORG, account_id=_ACCOUNT, org_role="admin", client_kind="browser")


def test_create_access_token_and_decode_principal_roundtrip() -> None:
    token = _make_access_token()
    principal = decode_principal(token, _KEY)
    assert principal.username == "alice"


def test_create_access_token_stamps_system_admin_claim() -> None:
    for is_system_admin in (True, False):
        token = create_access_token(
            "alice",
            _KEY,
            organisation_id=_ORG,
            account_id=_ACCOUNT,
            org_role="admin",
            is_system_admin=is_system_admin,
            client_kind="browser",
        )
        claims = pyjwt.decode(token, _KEY, algorithms=[_ALGORITHM])
        assert claims["is_system_admin"] is is_system_admin


def test_create_access_token_with_empty_account_id_preserves_empty_claim() -> None:
    token = create_access_token(
        "alice",
        _KEY,
        organisation_id=_ORG,
        org_role="admin",
        client_kind="browser",
    )
    claims = pyjwt.decode(token, _KEY, algorithms=[_ALGORITHM])
    assert not claims["account_id"]


def test_create_ws_token_with_empty_account_id_preserves_empty_claim() -> None:
    token = create_ws_token("alice", _KEY, organisation_id=_ORG, org_role="admin")
    claims = pyjwt.decode(token, _KEY, algorithms=[_ALGORITHM])
    assert not claims["account_id"]


def test_create_access_token_respects_custom_ttl() -> None:
    token = create_access_token(
        "alice",
        _KEY,
        organisation_id=_ORG,
        account_id=_ACCOUNT,
        org_role="admin",
        ttl_minutes=120,
        client_kind="browser",
    )
    claims = pyjwt.decode(token, _KEY, algorithms=[_ALGORITHM])
    now = datetime.now(UTC)
    exp = claims["exp"] if isinstance(claims["exp"], datetime) else datetime.fromtimestamp(claims["exp"], tz=UTC)
    # 120 minutes from now (allow 2 min slack for clock drift)
    assert timedelta(minutes=118) <= (exp - now) <= timedelta(minutes=122)


def test_decode_principal_user_id_proxies_account_id() -> None:
    token = _make_access_token()
    principal = decode_principal(token, _KEY)
    assert principal.user_id == principal.account_id


def test_decode_principal_coerces_non_bool_is_system_admin_to_false() -> None:
    future = int(time.time()) + 3600
    claims = {
        "sub": "alice",
        "org_id": _ORG,
        "account_id": _ACCOUNT,
        "org_role": "admin",
        "is_system_admin": "yes",
        "iat": future - 3600,
        "exp": future,
    }
    token = pyjwt.encode(claims, _KEY, algorithm=_ALGORITHM)
    principal = decode_principal(token, _KEY)
    assert principal.is_system_admin is False


def test_decode_principal_rejects_malformed_account_uuid() -> None:
    future = int(time.time()) + 3600
    claims = {
        "sub": "alice",
        "org_id": _ORG,
        "account_id": "not-a-uuid",
        "org_role": "admin",
        "iat": future - 3600,
        "exp": future,
    }
    token = pyjwt.encode(claims, _KEY, algorithm=_ALGORITHM)
    with pytest.raises(JWTError, match="malformed identity UUID"):
        decode_principal(token, _KEY)


def test_decode_principal_rejects_wrong_key() -> None:
    token = _make_access_token()
    with pytest.raises(JWTError):
        decode_principal(token, "wrong_key_but_long_enough_to_pass_validator")


def test_expired_token_raises() -> None:
    past = int(time.time()) - 3600
    claims = {
        "sub": "alice",
        "org_id": _ORG,
        "account_id": _ACCOUNT,
        "org_role": "admin",
        "iat": past - 86400,
        "exp": past,
    }
    token = pyjwt.encode(claims, _KEY, algorithm=_ALGORITHM)
    with pytest.raises(JWTError):
        decode_principal(token, _KEY)


def test_none_algorithm_rejected() -> None:
    """Tokens with alg:none must be rejected at decode time.

    Manually constructs a JWT with alg: none (bypassing PyJWT encode-time
    validation) and verifies that decode_principal rejects it since HS256 is the
    only allowed algorithm.
    """
    claims = {
        "sub": "alice",
        "org_id": _ORG,
        "account_id": _ACCOUNT,
        "org_role": "admin",
        "exp": int(time.time()) + 3600,
    }
    header_b64 = base64.urlsafe_b64encode(json.dumps({"alg": "none", "typ": "JWT"}).encode()).rstrip(b"=").decode()
    payload_b64 = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    token = f"{header_b64}.{payload_b64}."
    with pytest.raises(JWTError):
        decode_principal(token, _KEY)


def test_missing_sub_raises() -> None:
    claims = {"org_id": _ORG, "account_id": _ACCOUNT, "org_role": "admin", "exp": int(time.time()) + 3600}
    token = pyjwt.encode(claims, _KEY, algorithm=_ALGORITHM)
    with pytest.raises(JWTError, match="sub"):
        decode_principal(token, _KEY)


def test_empty_sub_raises() -> None:
    claims = {"sub": "", "org_id": _ORG, "account_id": _ACCOUNT, "org_role": "admin", "exp": int(time.time()) + 3600}
    token = pyjwt.encode(claims, _KEY, algorithm=_ALGORITHM)
    with pytest.raises(JWTError, match="sub"):
        decode_principal(token, _KEY)


def test_token_is_valid_jwt_structure() -> None:
    token = _make_access_token("bob")
    assert isinstance(token, str)
    parts = token.split(".")
    assert len(parts) == 3, "JWT must have exactly 3 parts (header.payload.signature)"
    assert all(len(p) > 0 for p in parts), "all JWT parts must be non-empty"


def test_token_carries_org_context() -> None:
    token = _make_access_token("alice")
    claims = pyjwt.decode(token, _KEY, algorithms=[_ALGORITHM])
    assert claims["org_id"] == _ORG
    assert claims["org_role"] == "admin"


def test_decode_principal_validates_tenant_identity() -> None:
    org_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    account_id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    token = create_access_token("alice", _KEY, organisation_id=org_id, account_id=account_id, org_role="operator", client_kind="browser")
    principal = decode_principal(token, _KEY)
    assert principal.username == "alice"
    assert str(principal.organisation_id) == org_id
    assert str(principal.account_id) == account_id
    assert principal.org_role == "operator"


def test_decode_principal_accepts_malformed_org_id_as_none() -> None:
    token = create_access_token("alice", _KEY, organisation_id="not-a-uuid", account_id=_ACCOUNT, org_role="admin", client_kind="browser")
    principal = decode_principal(token, _KEY)
    assert principal.organisation_id is None
    assert principal.username == "alice"
    assert principal.org_role == "admin"


def test_decode_principal_rejects_token_without_account_id() -> None:
    claims = {
        "sub": "admin",
        "org_id": _ORG,
        "org_role": "admin",
        "exp": int(time.time()) + 3600,
    }
    token = pyjwt.encode(claims, _KEY, algorithm=_ALGORITHM)
    with pytest.raises(JWTError, match="account_id"):
        decode_principal(token, _KEY)


def test_decode_principal_reads_user_id_fallback() -> None:
    """A legacy token carrying only ``user_id`` resolves its account from it."""
    future = int(time.time()) + 3600
    claims = {
        "sub": "alice",
        "org_id": _ORG,
        "user_id": _ACCOUNT,
        "org_role": "admin",
        "iat": future - 3600,
        "exp": future,
    }
    token = pyjwt.encode(claims, _KEY, algorithm=_ALGORITHM)
    principal = decode_principal(token, _KEY)
    assert str(principal.account_id) == _ACCOUNT


def test_decode_principal_prefers_account_id_over_user_id() -> None:
    """When both claims exist, ``account_id`` wins over ``user_id``."""
    other = "99999999-9999-9999-9999-999999999999"
    future = int(time.time()) + 3600
    claims = {
        "sub": "alice",
        "org_id": _ORG,
        "account_id": _ACCOUNT,
        "user_id": other,
        "org_role": "admin",
        "iat": future - 3600,
        "exp": future,
    }
    token = pyjwt.encode(claims, _KEY, algorithm=_ALGORITHM)
    principal = decode_principal(token, _KEY)
    assert str(principal.account_id) == _ACCOUNT


def test_decode_principal_rejects_empty_account_id() -> None:
    future = int(time.time()) + 3600
    claims = {
        "sub": "alice",
        "org_id": _ORG,
        "account_id": "",
        "org_role": "admin",
        "iat": future - 3600,
        "exp": future,
    }
    token = pyjwt.encode(claims, _KEY, algorithm=_ALGORITHM)
    with pytest.raises(JWTError, match="account_id"):
        decode_principal(token, _KEY)


def test_decode_principal_rejects_missing_user_id_and_account_id() -> None:
    future = int(time.time()) + 3600
    claims = {
        "sub": "alice",
        "org_id": _ORG,
        "org_role": "admin",
        "iat": future - 3600,
        "exp": future,
    }
    token = pyjwt.encode(claims, _KEY, algorithm=_ALGORITHM)
    with pytest.raises(JWTError, match="account_id"):
        decode_principal(token, _KEY)


@pytest.mark.parametrize(
    "org_id_value",
    ["", 123, "not-a-uuid"],
)
def test_parse_org_id_unparseable_values_return_none_and_warn(org_id_value: object, caplog: pytest.LogCaptureFixture) -> None:
    """Empty, non-string and malformed org_id values parse to None and warn."""
    from farna.auth.jwt import _parse_org_id

    with caplog.at_level("WARNING", logger="farna.auth.jwt"):
        assert _parse_org_id(org_id_value) is None
    assert "jwt.malformed_org_id" in caplog.messages


def test_parse_org_id_none_returns_none_without_warning(caplog: pytest.LogCaptureFixture) -> None:
    from farna.auth.jwt import _parse_org_id

    with caplog.at_level("WARNING", logger="farna.auth.jwt"):
        assert _parse_org_id(None) is None
    assert "jwt.malformed_org_id" not in caplog.messages


def test_parse_org_id_string_warns_when_uuid_is_none(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty string bypasses parsing (parsed stays None) but still warns."""
    from farna.auth.jwt import _parse_org_id

    def _fake_uuid(value: str) -> None:
        return None

    monkeypatch.setattr("farna.auth.jwt.uuid.UUID", _fake_uuid)
    with caplog.at_level("WARNING", logger="farna.auth.jwt"):
        assert _parse_org_id("") is None
    assert "jwt.malformed_org_id" in caplog.messages


def test_parse_org_id_valid_uuid_returns_uuid_without_warning(caplog: pytest.LogCaptureFixture) -> None:
    import uuid

    from farna.auth.jwt import _parse_org_id

    with caplog.at_level("WARNING", logger="farna.auth.jwt"):
        assert _parse_org_id(_ORG) == uuid.UUID(_ORG)
    assert "jwt.malformed_org_id" not in caplog.messages


# ---------------------------------------------------------------------------
# allowed_purposes
# ---------------------------------------------------------------------------


def test_decode_principal_accepts_ws_token_with_allowed_purpose() -> None:
    token = create_ws_token("alice", _KEY, organisation_id=_ORG, account_id=_ACCOUNT, org_role="admin")
    principal = decode_principal(token, _KEY, allowed_purposes=["ws"])
    assert principal.username == "alice"


def test_decode_principal_rejects_access_token_for_ws_purpose() -> None:
    token = _make_access_token("alice")
    with pytest.raises(JWTError, match="purpose"):
        decode_principal(token, _KEY, allowed_purposes=["ws"])


def test_decode_principal_rejects_refresh_token_for_ws_purpose() -> None:
    token = create_refresh_token(
        "alice",
        _KEY,
        organisation_id=_ORG,
        account_id=_ACCOUNT,
        org_role="admin",
        token_family="f",
        token_sequence=1,
        client_kind="browser",
    )
    with pytest.raises(JWTError, match="purpose"):
        decode_principal(token, _KEY, allowed_purposes=["ws"])


def test_decode_principal_multiple_allowed_purposes() -> None:
    ws = create_ws_token("alice", _KEY, organisation_id=_ORG, account_id=_ACCOUNT, org_role="admin")
    refresh = create_refresh_token(
        "bob",
        _KEY,
        organisation_id=_ORG,
        account_id=_ACCOUNT,
        org_role="admin",
        token_family="f",
        token_sequence=1,
        client_kind="browser",
    )
    principal_ws = decode_principal(ws, _KEY, allowed_purposes=["ws", "refresh"])
    assert principal_ws.username == "alice"

    principal_refresh = decode_principal(refresh, _KEY, allowed_purposes=["ws", "refresh"])
    assert principal_refresh.username == "bob"


def test_decode_principal_rejects_refresh_token_on_default_access_path() -> None:
    """A refresh token must NOT be redeemable as a bearer access token.

    ``decode_principal`` without ``allowed_purposes`` is the access-token
    verifier (``get_current_user`` and friends). A refresh token carries a
    ``purpose`` claim and a longer TTL; accepting it here would let a stolen
    refresh credential drive the whole API for its full lifetime without ever
    triggering the token-family rotation/theft detection it is supposed to.
    """
    token = create_refresh_token(
        "alice",
        _KEY,
        organisation_id=_ORG,
        account_id=_ACCOUNT,
        org_role="admin",
        token_family="f",
        token_sequence=1,
        client_kind="browser",
    )
    with pytest.raises(JWTError, match="purpose"):
        decode_principal(token, _KEY)


def test_decode_principal_rejects_ws_token_on_default_access_path() -> None:
    """A WS-purpose token must not be accepted as a bearer access token either."""
    token = create_ws_token("alice", _KEY, organisation_id=_ORG, account_id=_ACCOUNT, org_role="admin")
    with pytest.raises(JWTError, match="purpose"):
        decode_principal(token, _KEY)


# ---------------------------------------------------------------------------
# create_refresh_token / refresh_access_token
# ---------------------------------------------------------------------------


def test_create_refresh_token_roundtrip() -> None:
    token = create_refresh_token(
        "alice",
        _KEY,
        organisation_id=_ORG,
        account_id=_ACCOUNT,
        org_role="admin",
        token_family="f",
        token_sequence=1,
        client_kind="browser",
    )
    principal = decode_principal(token, _KEY, allowed_purposes=["refresh"])
    assert principal.username == "alice"


def test_refresh_token_has_refresh_purpose() -> None:
    token = create_refresh_token(
        "alice",
        _KEY,
        organisation_id=_ORG,
        account_id=_ACCOUNT,
        org_role="admin",
        token_family="f",
        token_sequence=1,
        client_kind="browser",
    )
    payload = pyjwt.decode(token, _KEY, algorithms=[_ALGORITHM])
    assert payload.get("purpose") == "refresh"
    assert payload.get("token_family") == "f"
    assert payload.get("token_sequence") == 1
    exp_ts: float = payload["exp"]
    iat_ts: float = payload["iat"]
    exp = datetime.fromtimestamp(exp_ts, tz=UTC)
    iat = datetime.fromtimestamp(iat_ts, tz=UTC)
    # Default lifetime is 24h (FAR-1170; was 168h before the setting existed).
    assert 23 <= (exp - iat).total_seconds() / 3600 <= 24


def test_create_refresh_token_honours_configured_ttl() -> None:
    """ttl_hours overrides the default: exp - iat equals the configured TTL."""
    token = create_refresh_token(
        "alice",
        _KEY,
        organisation_id=_ORG,
        account_id=_ACCOUNT,
        org_role="admin",
        token_family="f",
        token_sequence=1,
        ttl_hours=6,
        client_kind="browser",
    )
    payload = pyjwt.decode(token, _KEY, algorithms=[_ALGORITHM])
    lifetime_seconds = float(payload["exp"]) - float(payload["iat"])
    assert abs(lifetime_seconds - 6 * 3600) <= 1


def test_default_refresh_ttl_matches_settings_default() -> None:
    """FAR-1170 drift guard: the jwt module fallback must equal the
    Settings.refresh_token_ttl_hours production default (single source
    of truth), so the two cannot silently diverge."""
    from farna.settings import Settings

    settings = Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_KEY,
        fernet_key=_KEY,
        redis_url="",
    )
    token = create_refresh_token(
        "alice",
        _KEY,
        organisation_id=_ORG,
        account_id=_ACCOUNT,
        org_role="admin",
        token_family="f",
        token_sequence=1,
        client_kind="browser",
    )
    payload = pyjwt.decode(token, _KEY, algorithms=[_ALGORITHM])
    lifetime_seconds = float(payload["exp"]) - float(payload["iat"])
    assert abs(lifetime_seconds - settings.refresh_token_ttl_hours * 3600) <= 1


def test_decode_refresh_token_claims_roundtrip() -> None:
    token = create_refresh_token(
        "alice",
        _KEY,
        organisation_id=_ORG,
        account_id=_ACCOUNT,
        org_role="admin",
        token_family="f",
        token_sequence=1,
        client_kind="browser",
    )
    payload = decode_refresh_token_claims(token, _KEY)
    assert payload["purpose"] == "refresh"
    assert payload["token_family"] == "f"
    assert payload["token_sequence"] == 1


def test_decode_refresh_token_claims_rejects_access_token() -> None:
    with pytest.raises(JWTError, match="not a refresh token"):
        decode_refresh_token_claims(_make_access_token(), _KEY)


def test_refresh_access_token_returns_valid_access_token() -> None:
    refresh = create_refresh_token(
        "alice",
        _KEY,
        organisation_id=_ORG,
        account_id=_ACCOUNT,
        org_role="admin",
        token_family="f",
        token_sequence=1,
        client_kind="browser",
    )
    new_token = refresh_access_token(refresh, _KEY)
    principal = decode_principal(new_token, _KEY)
    assert principal.username == "alice"


def test_refresh_access_token_rejects_access_token() -> None:
    access = _make_access_token("alice")
    with pytest.raises(JWTError):
        refresh_access_token(access, _KEY)


def test_refresh_access_token_rejects_ws_token() -> None:
    ws = create_ws_token("alice", _KEY, organisation_id=_ORG, account_id=_ACCOUNT, org_role="admin")
    with pytest.raises(JWTError):
        refresh_access_token(ws, _KEY)


def test_refresh_access_token_carries_context() -> None:
    org_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    account_id = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    refresh = create_refresh_token(
        "alice",
        _KEY,
        organisation_id=org_id,
        account_id=account_id,
        org_role="operator",
        token_family="f",
        token_sequence=1,
        client_kind="browser",
    )
    new_token = refresh_access_token(refresh, _KEY)
    principal = decode_principal(new_token, _KEY)
    assert principal.username == "alice"
    assert str(principal.organisation_id) == org_id
    assert str(principal.account_id) == account_id
    assert principal.org_role == "operator"


def test_create_refresh_token_omits_is_system_admin_claim() -> None:
    """FAR-3097: a refresh token carries NO system-admin privilege.

    The claim is deliberately absent (not merely False), so nothing downstream
    can read a privilege out of a refresh credential.
    """
    token = create_refresh_token(
        "alice",
        _KEY,
        organisation_id=_ORG,
        account_id=_ACCOUNT,
        org_role="admin",
        token_family="f",
        token_sequence=1,
        client_kind="browser",
    )
    payload = decode_refresh_token_claims(token, _KEY)
    assert "is_system_admin" not in payload


def test_refresh_access_token_never_grants_system_admin() -> None:
    """FAR-3097: a hand-crafted refresh token asserting ``is_system_admin=true``
    is rejected outright.

    A legitimate refresh token never carries the claim (``create_refresh_token``
    omits it and the live account row is the only privilege source), so the
    guarded rotation helper treats its presence as a forged/tampered credential
    and refuses to rotate it at all.
    """
    now = datetime.now(UTC)
    claims = {
        "sub": "alice",
        "org_id": _ORG,
        "account_id": _ACCOUNT,
        "org_role": "admin",
        "is_system_admin": True,
        "purpose": "refresh",
        "token_family": "f",
        "token_sequence": 1,
        "client_kind": "browser",
        "iat": now,
        "exp": now + timedelta(hours=1),
    }
    forged = str(pyjwt.encode(claims, _KEY, algorithm=_ALGORITHM))
    with pytest.raises(JWTError):
        refresh_access_token(forged, _KEY)


# ---------------------------------------------------------------------------
# client_kind credential class (FAR-634)
# ---------------------------------------------------------------------------


def test_access_token_defaults_to_browser_client_kind() -> None:
    token = _make_access_token("alice")
    principal = decode_principal(token, _KEY)
    assert principal.client_kind == "browser"


def test_mint_requires_client_kind_kwarg() -> None:
    """FAR-634 review: ``client_kind`` is a REQUIRED parameter on both mint
    functions — a future programmatic mint path that forgets it must fail at
    the call (TypeError), never silently inherit the browser class and pass
    the human_only HITL gate."""
    with pytest.raises(TypeError):
        create_access_token("alice", _KEY, organisation_id=_ORG, account_id=_ACCOUNT, org_role="admin")
    with pytest.raises(TypeError):
        create_refresh_token(
            "alice",
            _KEY,
            organisation_id=_ORG,
            account_id=_ACCOUNT,
            org_role="admin",
            token_family="f",
            token_sequence=1,
        )


def test_access_token_stamps_programmatic_client_kind() -> None:
    token = create_access_token(
        "alice",
        _KEY,
        organisation_id=_ORG,
        account_id=_ACCOUNT,
        org_role="admin",
        client_kind="programmatic",
    )
    principal = decode_principal(token, _KEY)
    assert principal.client_kind == "programmatic"


def test_access_token_stamps_browser_client_kind_explicitly() -> None:
    token = create_access_token(
        "alice",
        _KEY,
        organisation_id=_ORG,
        account_id=_ACCOUNT,
        org_role="admin",
        client_kind="browser",
    )
    principal = decode_principal(token, _KEY)
    assert principal.client_kind == "browser"


def test_legacy_token_without_client_kind_claim_decodes_browser() -> None:
    """A token minted BEFORE the claim existed (no client_kind) decodes as
    browser — the backward-compat default keeps existing JWTs valid."""
    claims = {
        "sub": "alice",
        "org_id": _ORG,
        "account_id": _ACCOUNT,
        "org_role": "admin",
        "iat": int(time.time()),
        "exp": int(time.time()) + 3600,
    }
    token = pyjwt.encode(claims, _KEY, algorithm=_ALGORITHM)
    principal = decode_principal(token, _KEY)
    assert principal.client_kind == "browser"


def test_unknown_client_kind_value_is_carried_not_coerced() -> None:
    """A present-but-unknown claim value is carried as-is so enforcement sees
    a value that is not exactly 'browser' (fail closed) instead of silently
    re-classifying it."""
    claims = {
        "sub": "alice",
        "org_id": _ORG,
        "account_id": _ACCOUNT,
        "org_role": "admin",
        "client_kind": "hologram",
        "iat": int(time.time()),
        "exp": int(time.time()) + 3600,
    }
    token = pyjwt.encode(claims, _KEY, algorithm=_ALGORITHM)
    principal = decode_principal(token, _KEY)
    assert principal.client_kind == "hologram"


def test_non_string_client_kind_coerced_for_fail_closed_enforcement() -> None:
    claims = {
        "sub": "alice",
        "org_id": _ORG,
        "account_id": _ACCOUNT,
        "org_role": "admin",
        "client_kind": 123,
        "iat": int(time.time()),
        "exp": int(time.time()) + 3600,
    }
    token = pyjwt.encode(claims, _KEY, algorithm=_ALGORITHM)
    principal = decode_principal(token, _KEY)
    assert principal.client_kind == "123"


def test_refresh_token_carries_client_kind() -> None:
    token = create_refresh_token(
        "alice",
        _KEY,
        organisation_id=_ORG,
        account_id=_ACCOUNT,
        org_role="admin",
        token_family="f",
        token_sequence=1,
        client_kind="programmatic",
    )
    payload = decode_refresh_token_claims(token, _KEY)
    assert payload["client_kind"] == "programmatic"


def test_refresh_access_token_propagates_client_kind() -> None:
    """Rotation propagates the ORIGINAL credential class: a programmatic
    family mints a programmatic access token, never a browser one."""
    refresh = create_refresh_token(
        "alice",
        _KEY,
        organisation_id=_ORG,
        account_id=_ACCOUNT,
        org_role="admin",
        token_family="f",
        token_sequence=1,
        client_kind="programmatic",
    )
    new_access = refresh_access_token(refresh, _KEY)
    principal = decode_principal(new_access, _KEY)
    assert principal.client_kind == "programmatic"


def test_refresh_access_token_propagates_browser_client_kind() -> None:
    refresh = create_refresh_token(
        "alice",
        _KEY,
        organisation_id=_ORG,
        account_id=_ACCOUNT,
        org_role="admin",
        token_family="f",
        token_sequence=1,
        client_kind="browser",
    )
    new_access = refresh_access_token(refresh, _KEY)
    principal = decode_principal(new_access, _KEY)
    assert principal.client_kind == "browser"


# ---------------------------------------------------------------------------
# create_claim_token / decode_claim_token
# ---------------------------------------------------------------------------


def test_create_claim_token_roundtrip() -> None:
    token = create_claim_token(
        str(_ACCOUNT),
        _KEY,
        run_id=_RUN,
        review_id=_GATE,
        client_id=str(_ACCOUNT),
    )
    payload = decode_claim_token(token, _KEY, run_id=_RUN, review_id=_GATE)
    assert payload["sub"] == _ACCOUNT
    assert payload["purpose"] == "claim_token"
    assert payload["run_id"] == _RUN
    assert payload["review_id"] == _GATE
    assert payload["client_id"] == _ACCOUNT


def test_create_claim_token_default_15_min_expiry() -> None:
    token = create_claim_token(
        str(_ACCOUNT),
        _KEY,
        run_id=_RUN,
        review_id=_GATE,
        client_id=str(_ACCOUNT),
    )
    payload = decode_claim_token(token, _KEY, run_id=_RUN, review_id=_GATE)
    exp_ts: float = payload["exp"]  # type: ignore[assignment]
    iat_ts: float = payload["iat"]  # type: ignore[assignment]
    exp = datetime.fromtimestamp(exp_ts, tz=UTC)
    iat = datetime.fromtimestamp(iat_ts, tz=UTC)
    assert 14 <= (exp - iat).seconds // 60 <= 15


def test_create_claim_token_custom_expiry() -> None:
    token = create_claim_token(
        str(_ACCOUNT),
        _KEY,
        run_id=_RUN,
        review_id=_GATE,
        client_id=str(_ACCOUNT),
        expiry_minutes=60,
    )
    payload = decode_claim_token(token, _KEY, run_id=_RUN, review_id=_GATE)
    exp_ts: float = payload["exp"]  # type: ignore[assignment]
    iat_ts: float = payload["iat"]  # type: ignore[assignment]
    exp = datetime.fromtimestamp(exp_ts, tz=UTC)
    iat = datetime.fromtimestamp(iat_ts, tz=UTC)
    assert 59 <= (exp - iat).seconds // 60 <= 60


def test_decode_claim_token_wrong_key_raises() -> None:
    token = create_claim_token(
        str(_ACCOUNT),
        _KEY,
        run_id=_RUN,
        review_id=_GATE,
        client_id=str(_ACCOUNT),
    )
    with pytest.raises(JWTError):
        decode_claim_token(token, "wrong_key_32_bytes_minimum_______", run_id=_RUN, review_id=_GATE)


def test_decode_claim_token_wrong_run_id_raises() -> None:
    token = create_claim_token(
        str(_ACCOUNT),
        _KEY,
        run_id=_RUN,
        review_id=_GATE,
        client_id=str(_ACCOUNT),
    )
    with pytest.raises(JWTError, match="run_id"):
        decode_claim_token(token, _KEY, run_id=_RUN + "x", review_id=_GATE)


def test_decode_claim_token_wrong_review_id_raises() -> None:
    token = create_claim_token(
        str(_ACCOUNT),
        _KEY,
        run_id=_RUN,
        review_id=_GATE,
        client_id=str(_ACCOUNT),
    )
    with pytest.raises(JWTError, match="review_id"):
        decode_claim_token(token, _KEY, run_id=_RUN, review_id="wrong-step")


def test_decode_claim_token_client_id_mismatch_raises() -> None:
    token = create_claim_token(
        str(_ACCOUNT),
        _KEY,
        run_id=_RUN,
        review_id=_GATE,
        client_id=str(_ACCOUNT),
    )
    other = "99999999-9999-9999-9999-999999999999"
    with pytest.raises(JWTError, match="client_id"):
        decode_claim_token(token, _KEY, run_id=_RUN, review_id=_GATE, expected_client_id=other)


def test_decode_claim_token_accepts_matching_client_id() -> None:
    token = create_claim_token(
        str(_ACCOUNT),
        _KEY,
        run_id=_RUN,
        review_id=_GATE,
        client_id=str(_ACCOUNT),
    )
    payload = decode_claim_token(token, _KEY, run_id=_RUN, review_id=_GATE, expected_client_id=str(_ACCOUNT))
    assert payload["client_id"] == _ACCOUNT


def test_decode_claim_token_expired_raises() -> None:
    past = int(time.time()) - 60
    claims = {
        "sub": str(_ACCOUNT),
        "purpose": "claim_token",
        "run_id": _RUN,
        "review_id": _GATE,
        "client_id": str(_ACCOUNT),
        "iat": past - 900,
        "exp": past,
    }
    token = pyjwt.encode(claims, _KEY, algorithm=_ALGORITHM)
    with pytest.raises(JWTError):
        decode_claim_token(token, _KEY, run_id=_RUN, review_id=_GATE)


def test_decode_claim_token_missing_purpose_raises() -> None:
    future = int(time.time()) + 3600
    claims = {
        "sub": str(_ACCOUNT),
        "run_id": _RUN,
        "review_id": _GATE,
        "client_id": str(_ACCOUNT),
        "iat": future - 3600,
        "exp": future,
    }
    token = pyjwt.encode(claims, _KEY, algorithm=_ALGORITHM)
    with pytest.raises(JWTError, match="purpose"):
        decode_claim_token(token, _KEY, run_id=_RUN, review_id=_GATE)


def test_decode_claim_token_wrong_purpose_raises() -> None:
    future = int(time.time()) + 3600
    claims = {
        "sub": str(_ACCOUNT),
        "purpose": "access",
        "run_id": _RUN,
        "review_id": _GATE,
        "client_id": str(_ACCOUNT),
        "iat": future - 3600,
        "exp": future,
    }
    token = pyjwt.encode(claims, _KEY, algorithm=_ALGORITHM)
    with pytest.raises(JWTError, match="purpose"):
        decode_claim_token(token, _KEY, run_id=_RUN, review_id=_GATE)


def _tenant_principal(**overrides: Any) -> TenantPrincipal:
    values: dict[str, Any] = {
        "username": "run:key",
        "organisation_id": uuid.UUID(_ORG),
        "account_id": uuid.UUID(_ACCOUNT),
        "org_role": "runner",
        "via_api_key": True,
        "api_key_run_id": uuid.UUID(_RUN),
        "api_key_role": "runner",
    }
    values.update(overrides)
    return TenantPrincipal(**values)


def test_authenticated_principal_is_run_scoped_runner_requires_every_condition() -> None:
    assert _tenant_principal().is_run_scoped_runner() is True
    assert _tenant_principal(via_api_key=False).is_run_scoped_runner() is False
    assert _tenant_principal(api_key_role="operator").is_run_scoped_runner() is False
    assert _tenant_principal(org_role="viewer").is_run_scoped_runner() is False
    assert _tenant_principal(api_key_run_id=None).is_run_scoped_runner() is False
