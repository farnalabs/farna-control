"""Unit tests for the promoted zero-dependency URL helpers (FAR-671, FAR-1440).

``farna.db.url_utils`` is the SINGLE implementation of the boot URL contract
(container bootstrap, Settings validator, native launcher). These tests lock:

* ``fix_database_url`` semantics — the legacy ``postgres://`` prefix rewrite,
  with ``sslmode`` PRESERVED on Postgres-family URLs (an operator's TLS
  setting is honoured, FAR-1440);
* ``split_postgres_sslmode`` — the sslmode→asyncpg ``ssl`` translation with
  a fail-closed posture (require/verify-* kept, prefer/allow rejected,
  absent/disable → explicit plaintext ``False``);
* ``derive_system_database_url`` verbatim behaviour.
"""

from __future__ import annotations

import pytest

from farna.db.url_utils import (
    APP_ROLE,
    OWNER_ROLE,
    SYSTEM_ROLE,
    derive_database_url_with_role,
    derive_system_database_url,
    fix_database_url,
    normalise_libpq_url,
    pg_child_env,
    psycopg_connect_args,
    split_engine_sslmode,
    split_postgres_credentials,
    split_postgres_sslmode,
)


def test_role_names_are_the_least_privilege_set() -> None:
    """FAR-2570: the three role names are one definition, and they differ.

    ``initdb -U`` (the cluster owner) is always a SUPERUSER, so the application
    role and the owner role must never be the same name.
    """
    assert APP_ROLE == "farna_control_app"
    assert SYSTEM_ROLE == "farna_control_system"
    assert OWNER_ROLE == "farna_control"
    assert len({APP_ROLE, SYSTEM_ROLE, OWNER_ROLE}) == 3


# ---------------------------------------------------------------------------
# fix_database_url — prefix rewrites + per-family sslmode handling
# ---------------------------------------------------------------------------

POSTGRES_PRESERVE_CASES = [
    # plain legacy postgres:// is rewritten to the asyncpg prefix
    (
        "postgres://modulo:pw@db.internal:5432/modulo",
        "postgresql+asyncpg://modulo:pw@db.internal:5432/modulo",
    ),
    # an operator's sslmode is honoured: PRESERVED verbatim on every shape
    (
        "postgres://modulo:pw@db.internal:5432/modulo?sslmode=require",
        "postgresql+asyncpg://modulo:pw@db.internal:5432/modulo?sslmode=require",
    ),
    (
        "postgres://modulo:pw@db.internal:5432/modulo?sslmode=disable",
        "postgresql+asyncpg://modulo:pw@db.internal:5432/modulo?sslmode=disable",
    ),
    # sslmode not the first query param — untouched
    (
        "postgres://modulo:pw@db.internal:5432/modulo?connect_timeout=10&sslmode=require",
        "postgresql+asyncpg://modulo:pw@db.internal:5432/modulo?connect_timeout=10&sslmode=require",
    ),
    # mid-chain sslmode — untouched (the engine factory removes it later, cleanly)
    (
        "postgres://u:p@h:5432/db?application_name=mod&sslmode=verify-full&connect_timeout=2",
        "postgresql+asyncpg://u:p@h:5432/db?application_name=mod&sslmode=verify-full&connect_timeout=2",
    ),
    # already-driver URL with sslmode — untouched
    (
        "postgresql+asyncpg://modulo:pw@db.internal:5432/modulo?sslmode=verify-ca",
        "postgresql+asyncpg://modulo:pw@db.internal:5432/modulo?sslmode=verify-ca",
    ),
    # prefix-only rewriting: a credential containing 'postgres://' is not a URL prefix
    (
        "postgresql://u:postgres://pw@h:5432/db",
        "postgresql://u:postgres://pw@h:5432/db",
    ),
]


@pytest.mark.parametrize(("url", "expected"), POSTGRES_PRESERVE_CASES)
def test_fix_database_url_preserves_postgres_sslmode(url: str, expected: str) -> None:
    assert fix_database_url(url) == expected


# ---------------------------------------------------------------------------
# split_postgres_sslmode — the sslmode→asyncpg ssl translation (FAR-1440)
# ---------------------------------------------------------------------------

SPLIT_PASS_CASES = [
    pytest.param(
        "postgresql+asyncpg://u:p@h/db",
        "postgresql+asyncpg://u:p@h/db",
        False,
        id="no_sslmode_explicit_plaintext",
    ),
    pytest.param(
        "postgres://u:p@h/db",
        "postgres://u:p@h/db",
        False,
        id="plain_postgres_refused_default",
    ),
    pytest.param(
        "postgresql+asyncpg://u:p@h/db?sslmode=disable",
        "postgresql+asyncpg://u:p@h/db",
        False,
        id="disable_removed_plaintext",
    ),
    pytest.param(
        "postgresql+asyncpg://u:p@h/db?sslmode=require",
        "postgresql+asyncpg://u:p@h/db",
        "require",
        id="require_only_param",
    ),
    pytest.param(
        "postgresql+asyncpg://u:p@h/db?connect_timeout=10&sslmode=verify-ca",
        "postgresql+asyncpg://u:p@h/db?connect_timeout=10",
        "verify-ca",
        id="verify_ca_last_param",
    ),
    # sslmode FIRST: the following param is re-anchored with '?' (no wart)
    pytest.param(
        "postgresql+asyncpg://u:p@h/db?sslmode=verify-full&connect_timeout=10",
        "postgresql+asyncpg://u:p@h/db?connect_timeout=10",
        "verify-full",
        id="sslmode_first_param_neighbours_kept",
    ),
    pytest.param(
        "postgresql+asyncpg://u:p@h/db?application_name=mod&sslmode=require&connect_timeout=2",
        "postgresql+asyncpg://u:p@h/db?application_name=mod&connect_timeout=2",
        "require",
        id="sslmode_mid_param_neighbours_kept",
    ),
    pytest.param(
        "postgresql+asyncpg://u:p%40ss@h/db?sslmode=require",
        "postgresql+asyncpg://u:p%40ss@h/db",
        "require",
        id="encoded_password_preserved",
    ),
    pytest.param(
        "postgresql+asyncpg://u:ab+cd@h/db?sslmode=require",
        "postgresql+asyncpg://u:ab+cd@h/db",
        "require",
        id="plus_encoding_preserved",
    ),
    pytest.param(
        "postgresql+psycopg://u:p@h/db?sslmode=require",
        "postgresql+psycopg://u:p@h/db",
        "require",
        id="psycopg_scheme_translated",
    ),
]


@pytest.mark.parametrize(("url", "expected_url", "expected_ssl"), SPLIT_PASS_CASES)
def test_split_postgres_sslmode_pass(url: str, expected_url: str, expected_ssl: str | bool) -> None:
    assert split_postgres_sslmode(url) == (expected_url, expected_ssl)


@pytest.mark.parametrize(
    ("url", "bad_mode"),
    [
        pytest.param("postgresql+asyncpg://u:p@h/db?sslmode=prefer", "prefer", id="prefer_rejected"),
        pytest.param("postgresql+asyncpg://u:p@h/db?sslmode=allow", "allow", id="allow_rejected"),
        pytest.param("postgresql+asyncpg://u:p@h/db?sslmode=bogus", "bogus", id="unknown_mode_rejected"),
    ],
)
def test_split_postgres_sslmode_rejects_unsafe_or_unknown(url: str, bad_mode: str) -> None:
    # prefer/allow are silent downgrades in asyncpg (CERT_NONE SSLContext);
    # unknown modes cannot guarantee a posture — refuse the boot instead.
    with pytest.raises(ValueError, match="sslmode"):
        split_postgres_sslmode(url)


def test_split_postgres_sslmode_refuses_non_postgres_scheme() -> None:
    # SQLite is the only non-PostgreSQL backend left (test-only, ADR 068).
    with pytest.raises(ValueError, match="scheme"):
        split_postgres_sslmode("sqlite+aiosqlite:///./test.db?sslmode=require")


# ---------------------------------------------------------------------------
# split_engine_sslmode — the shared engine-factory gate (FAR-1440)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected_url", "expected_ssl"),
    [
        pytest.param(
            "postgresql+asyncpg://u:p@h/db?sslmode=require",
            "postgresql+asyncpg://u:p@h/db",
            "require",
            id="postgres_require_translated",
        ),
        pytest.param(
            "postgresql+asyncpg://u:p@h/db",
            "postgresql+asyncpg://u:p@h/db",
            False,
            id="postgres_absent_defaults_plaintext",
        ),
        pytest.param(
            "postgresql+psycopg://u:p@h/db?sslmode=verify-full",
            "postgresql+psycopg://u:p@h/db",
            "verify-full",
            id="psycopg_scheme_translated",
        ),
        pytest.param(
            "sqlite+aiosqlite:///./test.db?sslmode=require",
            "sqlite+aiosqlite:///./test.db?sslmode=require",
            None,
            id="sqlite_passes_through_untouched",
        ),
    ],
)
def test_split_engine_sslmode_gates_on_driver_scheme(url: str, expected_url: str, expected_ssl: str | bool | None) -> None:
    assert split_engine_sslmode(url) == (expected_url, expected_ssl)


def test_split_engine_sslmode_still_rejects_unsafe_postgres_mode() -> None:
    # The shared gate must not weaken the fail-closed posture.
    with pytest.raises(ValueError, match="sslmode"):
        split_engine_sslmode("postgresql+asyncpg://u:p@h/db?sslmode=prefer")


# ---------------------------------------------------------------------------
# derive_system_database_url — username swap (unchanged by FAR-1440)
# ---------------------------------------------------------------------------

DERIVE_CASES = [
    # password containing @ — rpartition must split on the LAST @
    (
        "postgresql+asyncpg://modulo:p@ss:word@db.internal:5432/modulo",
        "postgresql+asyncpg://farna_control_system:p@ss:word@db.internal:5432/modulo",
    ),
    # password with %40 escape
    (
        "postgresql+asyncpg://modulo:p%40ss@db.internal:5432/modulo",
        "postgresql+asyncpg://farna_control_system:p%40ss@db.internal:5432/modulo",
    ),
    # no password — cannot derive a matching farna_control_system credential
    ("postgresql+asyncpg://modulo@db.internal:5432/modulo", ""),
    # explicit empty password (user:@host) — same as no password
    ("postgresql+asyncpg://modulo:@db.internal:5432/modulo", ""),
    # query-string preserved unchanged (incl. the operator's sslmode)
    (
        "postgresql+asyncpg://modulo:pw@db.internal:5432/modulo?connect_timeout=10&sslmode=require",
        "postgresql+asyncpg://farna_control_system:pw@db.internal:5432/modulo?connect_timeout=10&sslmode=require",
    ),
    # no userinfo@ separator — nothing to swap, returns empty (caller skips)
    ("postgresql+asyncpg://db.internal:5432/modulo", ""),
]


@pytest.mark.parametrize(("runtime_url", "expected"), DERIVE_CASES)
def test_derive_system_database_url_swaps_username(runtime_url: str, expected: str) -> None:
    assert derive_system_database_url(runtime_url) == expected


# ---------------------------------------------------------------------------
# derive_database_url_with_role — THE shared role swap (FAR-3088)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("role", [APP_ROLE, SYSTEM_ROLE, OWNER_ROLE])
def test_derive_database_url_with_role_swaps_only_the_username(role: str) -> None:
    """The one helper both derivations use, for every role it is asked for."""
    derived = derive_database_url_with_role("postgresql+asyncpg://someone:p@ss:word@db.internal:5432/example_db?sslmode=require", role)
    assert derived == f"postgresql+asyncpg://{role}:p@ss:word@db.internal:5432/example_db?sslmode=require"


@pytest.mark.parametrize(
    "runtime_url",
    [
        "postgresql+asyncpg://db.internal:5432/example_db",  # no userinfo at all
        "postgresql+asyncpg://example_db@db.internal:5432/example_db",  # no password
        "postgresql+asyncpg://example_db:@db.internal:5432/example_db",  # explicitly empty password
    ],
)
def test_derive_database_url_with_role_returns_none_without_a_password(runtime_url: str) -> None:
    assert derive_database_url_with_role(runtime_url, OWNER_ROLE) is None


def test_derivation_runs_on_the_fixed_database_url() -> None:
    # Real boot flow: DATABASE_URL is fixed first, then the system URL is
    # derived from the fixed value (password, host/port AND sslmode preserved).
    fixed = fix_database_url("postgres://modulo:pw@db.internal:5432/modulo?sslmode=require")
    assert fixed == "postgresql+asyncpg://modulo:pw@db.internal:5432/modulo?sslmode=require"
    derived = derive_system_database_url(fixed)
    assert derived == "postgresql+asyncpg://farna_control_system:pw@db.internal:5432/modulo?sslmode=require"


# ---------------------------------------------------------------------------
# FAR-2667 C1: libpq normalisation (the snapshot/dump producers' one entry)
# ---------------------------------------------------------------------------

LIbpq_CASES = [
    ("postgresql+asyncpg://u:p@db:5432/x", "postgresql://u:p@db:5432/x"),
    ("postgresql+psycopg://u:p@db:5432/x", "postgresql://u:p@db:5432/x"),
    ("postgres://u:p@db:5432/x", "postgresql://u:p@db:5432/x"),
    ("postgresql://u:p@db:5432/x", "postgresql://u:p@db:5432/x"),
    (
        "postgresql+asyncpg://u:p%40ss@db:5432/x?sslmode=require",
        "postgresql://u:p%40ss@db:5432/x?sslmode=require",
    ),
]


@pytest.mark.parametrize(("sqlalchemy_url", "expected"), LIbpq_CASES)
def test_normalise_libpq_url_rewrites_every_producer_scheme(sqlalchemy_url: str, expected: str) -> None:
    assert normalise_libpq_url(sqlalchemy_url) == expected


def test_normalise_libpq_url_refuses_a_non_postgres_scheme() -> None:
    with pytest.raises(ValueError, match="PostgreSQL"):
        normalise_libpq_url("sqlite:///tmp.db")


@pytest.mark.parametrize("sqlalchemy_url", [case[0] for case in LIbpq_CASES])
def test_both_url_forms_reach_a_working_psycopg_connection_string(sqlalchemy_url: str) -> None:
    """C1's proof: libpq itself must ACCEPT the normalised URL.

    psycopg's conninfo parser is libpq's: an ``+asyncpg`` scheme is rejected
    with ``missing "=" after "postgresql+asyncpg://..."``. The normaliser is
    what makes the compose path's URL (``postgresql+asyncpg://``) digestible by
    pg_dump, psql and psycopg. Parsing the result proves it is a real libpq
    connection string; parsing the original proves the failure class exists.
    """
    import psycopg.conninfo

    normalised = normalise_libpq_url(sqlalchemy_url)
    parsed = psycopg.conninfo.conninfo_to_dict(normalised)
    assert parsed["dbname"] == "x"
    if "+" in sqlalchemy_url.split("://", 1)[0]:
        with pytest.raises(psycopg.ProgrammingError):
            psycopg.conninfo.conninfo_to_dict(sqlalchemy_url)


@pytest.mark.parametrize(
    ("url", "expected_dsn", "expected_password"),
    [
        ("postgresql://u:secret@db:5432/x", "postgresql://u@db:5432/x", "secret"),
        ("postgresql://u@db:5432/x", "postgresql://u@db:5432/x", None),
        # A password holding URL syntax characters must survive round-trip.
        ("postgresql://u:p%23a%3Fss@db:5432/x", "postgresql://u@db:5432/x", "p#a?ss"),
        # IPv6 literal keeps its brackets in the rebuilt netloc.
        ("postgresql://u:pw@[::1]:5432/x", "postgresql://u@[::1]:5432/x", "pw"),
        # An already percent-encoded username is preserved verbatim, not
        # double-encoded (``us%40er`` must not become ``us%2540er``).
        ("postgresql://us%40er:pw@db:5432/x", "postgresql://us%40er@db:5432/x", "pw"),
    ],
)
def test_split_postgres_credentials_removes_the_password_from_the_dsn(url: str, expected_dsn: str, expected_password: str | None) -> None:
    dsn, password = split_postgres_credentials(url)
    assert dsn == expected_dsn
    assert password == expected_password


def test_psycopg_connect_args_moves_the_password_out_of_the_dsn() -> None:
    """M10: a psycopg error quotes the DSN, so the password must not be in it."""
    dsn, password = psycopg_connect_args("postgresql+asyncpg://owner:sup3rs3cret@db:5432/x")
    assert dsn == "postgresql://owner@db:5432/x"
    assert password == "sup3rs3cret"
    assert "sup3rs3cret" not in dsn


def test_pg_child_env_drops_inherited_pgpassword_before_setting_the_intended_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """pg_dump/psql child env carries ONLY the intended password as PGPASSWORD.

    ``pg_child_env`` is the single place every dump/restore producer builds the
    child environment. The security invariant is that an unrelated ``PGPASSWORD``
    already present in the parent's environment is dropped first, so it can never
    leak into the child, and that the intended password (when one is supplied) is
    the only value the child sees. Every other inherited variable is preserved.
    """
    monkeypatch.setenv("PGPASSWORD", "inherited-must-not-leak")
    monkeypatch.setenv("PGCONNECT_TIMEOUT", "7")

    with_password = pg_child_env("intended-secret")
    assert with_password["PGPASSWORD"] == "intended-secret"
    assert with_password["PGCONNECT_TIMEOUT"] == "7"

    without_password = pg_child_env(None)
    assert "PGPASSWORD" not in without_password
    assert without_password["PGCONNECT_TIMEOUT"] == "7"
