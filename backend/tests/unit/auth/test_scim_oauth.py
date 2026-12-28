"""Unit tests for the SCIM OAuth client-credentials primitives (FAR-3657)."""

from __future__ import annotations

import base64
import time
import uuid

import jwt
import pytest

from farna.auth import scim_oauth
from farna.auth.scim_oauth import (
    ACCESS_TOKEN_PREFIX,
    InvalidScimTokenError,
    TokenRequestError,
    client_secret_matches,
    decode_access_token,
    generate_client_id,
    generate_client_secret,
    hash_client_secret,
    mint_access_token,
    resolve_client_credentials,
    unique_form_fields,
)

_SECRET_KEY = "k" * 32
_ORG = uuid.UUID("00000000-0000-0000-0000-000000000001")


def _basic(client_id: str, secret: str) -> str:
    return "Basic " + base64.b64encode(f"{client_id}:{secret}".encode()).decode()


def _mint(**overrides: object) -> str:
    arguments: dict[str, object] = {"secret_key": _SECRET_KEY, "client_id": "scim_abc", "organisation_id": _ORG, "generation": 3}
    arguments.update(overrides)
    return mint_access_token(**arguments)  # type: ignore[arg-type]


def test_generated_credentials_are_prefixed_and_unique() -> None:
    assert generate_client_id().startswith("scim_")
    assert generate_client_secret().startswith("scims_")
    assert generate_client_secret() != generate_client_secret()


def test_secret_is_compared_against_its_hash() -> None:
    stored = hash_client_secret("s3cret")
    assert stored != "s3cret"
    assert client_secret_matches("s3cret", stored)
    assert not client_secret_matches("s3cre7", stored)


def test_token_round_trips_its_claims() -> None:
    claims = decode_access_token(_mint(), _SECRET_KEY)
    assert claims.client_id == "scim_abc"
    assert claims.organisation_id == _ORG
    assert claims.generation == 3


def test_token_is_not_verifiable_with_the_raw_secret_key() -> None:
    """Every other JWT surface uses SECRET_KEY directly; it must reject these."""
    encoded = _mint().removeprefix(ACCESS_TOKEN_PREFIX)
    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(encoded, _SECRET_KEY, algorithms=["HS256"], audience="farna:scim:v2")


def test_expired_token_is_refused() -> None:
    token = _mint(now=int(time.time()) - scim_oauth.ACCESS_TOKEN_TTL_SECONDS - 5)
    with pytest.raises(InvalidScimTokenError, match="ExpiredSignatureError"):
        decode_access_token(token, _SECRET_KEY)


def _forged(**claim_overrides: object) -> str:
    now = int(time.time())
    claims: dict[str, object] = {"iss": "farna:scim", "aud": "farna:scim:v2", "sub": "scim_abc", "org": str(_ORG), "gen": 1, "iat": now, "exp": now + 60}
    claims.update(claim_overrides)
    key = scim_oauth._signing_key(_SECRET_KEY)
    return ACCESS_TOKEN_PREFIX + jwt.encode({k: v for k, v in claims.items() if v is not None}, key, algorithm="HS256")


@pytest.mark.parametrize(
    "overrides",
    [
        {"aud": "farna:api"},
        {"iss": "farna:other"},
        {"exp": None},
        {"org": "not-a-uuid"},
        {"org": None},
        {"org": 7},
        {"gen": "x"},
    ],
)
def test_wrong_audience_issuer_or_shape_is_refused(overrides: dict[str, object]) -> None:
    with pytest.raises(InvalidScimTokenError):
        decode_access_token(_forged(**overrides), _SECRET_KEY)


@pytest.mark.parametrize("presented", ["", "mk_abc", "scimat_not-a-jwt"])
def test_other_credentials_are_not_scim_tokens(presented: str) -> None:
    with pytest.raises(InvalidScimTokenError):
        decode_access_token(presented, _SECRET_KEY)


def test_token_signed_with_another_key_is_refused() -> None:
    with pytest.raises(InvalidScimTokenError):
        decode_access_token(_mint(secret_key="z" * 32), _SECRET_KEY)


def test_basic_credentials_are_accepted_and_urldecoded() -> None:
    assert resolve_client_credentials(_basic("scim_a", "p%3Aq"), {}) == ("scim_a", "p:q")


def test_body_credentials_are_accepted() -> None:
    assert resolve_client_credentials(None, {"client_id": "scim_a", "client_secret": "s"}) == ("scim_a", "s")


@pytest.mark.parametrize("fields", [{"client_id": "scim_a", "client_secret": "s"}, {"client_id": "scim_a"}, {"client_secret": "s"}])
def test_matching_header_and_body_credentials_are_accepted(fields: dict[str, str]) -> None:
    assert resolve_client_credentials(_basic("scim_a", "s"), fields) == ("scim_a", "s")


@pytest.mark.parametrize("fields", [{"client_id": "scim_b"}, {"client_secret": "other"}, {"client_id": "scim_a", "client_secret": ""}])
def test_differing_header_and_body_credentials_are_refused(fields: dict[str, str]) -> None:
    with pytest.raises(TokenRequestError) as refused:
        resolve_client_credentials(_basic("scim_a", "s"), fields)
    assert refused.value.error == "invalid_request"
    assert refused.value.status_code == 400


@pytest.mark.parametrize(
    ("authorization", "fields"),
    [
        (None, {}),
        (None, {"client_id": "scim_a"}),
        (None, {"client_secret": "s"}),
        ("Bearer abc", {}),
        ("Basic !!!", {}),
        ("Basic " + base64.b64encode(b"no-colon").decode(), {}),
        ("Basic " + base64.b64encode(b"\xff\xfe:x").decode(), {}),
        ("Basic " + base64.b64encode(b"scim_a:").decode(), {}),
    ],
    ids=["nothing", "id_only", "secret_only", "bearer_scheme", "bad_base64", "no_colon", "not_utf8", "empty_secret"],
)
def test_missing_or_malformed_client_authentication_is_invalid_client(authorization: str | None, fields: dict[str, str]) -> None:
    with pytest.raises(TokenRequestError) as refused:
        resolve_client_credentials(authorization, fields)
    assert refused.value.error == "invalid_client"
    assert refused.value.status_code == 401


def test_repeated_form_parameter_is_refused() -> None:
    assert unique_form_fields([("a", "1"), ("b", "2")]) == {"a": "1", "b": "2"}
    with pytest.raises(TokenRequestError, match="repeated"):
        unique_form_fields([("client_secret", "1"), ("client_secret", "2")])


def test_client_id_shape() -> None:
    assert scim_oauth.is_well_formed_client_id(scim_oauth.generate_client_id())
    for bad in ("", "scim_x", "scim_" + "g" * 24, "scim_" + "0" * 24 + "\n", "scims_" + "0" * 24):
        assert not scim_oauth.is_well_formed_client_id(bad)


def test_refusal_throttle_allows_one_per_key_per_window_and_stays_bounded() -> None:
    now = [0.0]
    throttle = scim_oauth.RefusalAuditThrottle(window_seconds=10, clock=lambda: now[0])
    assert throttle.allow("a")
    assert not throttle.allow("a")
    assert throttle.allow("a", "other")
    now[0] = 10.0
    assert throttle.allow("a")
    for index in range(1100):
        assert throttle.allow("b", str(index))
    assert len(throttle._last) == 1000
    throttle.reset()
    assert throttle.allow("a")
