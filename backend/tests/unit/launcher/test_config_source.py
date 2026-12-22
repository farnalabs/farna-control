"""Unit tests for the launcher config source (FAR-671 slice 2).

Locks: the env > state.json(+secrets) > defaults priority (both via the
pydantic-settings source class and via the pinned dotenv file), the import
hygiene rule (no ``farna.settings`` import at module import time), the
0600 pinned-config write with symlink rejection, and the un-bootstrapped
refusal.
"""

import ast
import json
import os
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from farna.launcher.config_source import (
    ANALYTICS_ENABLED_KEY,
    ANALYTICS_ENDPOINT_URL_KEY,
    ANALYTICS_INSTANCE_SECRET_KEY,
    CONFIG_ENV_FILENAME,
    LauncherConfigError,
    LauncherConfigSource,
    compose_config,
    compose_existing_config,
    export_analytics_env,
    load_launcher_config_inputs,
    render_env_file,
    resolve_pinned_runtime_keys,
    write_pinned_env_file,
)
from farna.launcher.evidence_key import (
    EVIDENCE_SIGNING_KEY_FILE_ENV,
    EVIDENCE_SIGNING_KEY_FILENAME,
)
from farna.launcher.secrets_file import LauncherSecrets
from farna.launcher.state import LauncherState, save_state
from farna.settings import get_settings
from tests.unit.launcher.test_launcher_shared import bypass_platform_seams, launcher_state_reset

FERNET_KEY = "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
SECRET_KEY = "a" * 32


@pytest.fixture(autouse=True)
def _reset_launcher_state() -> Iterator[None]:
    """The shared snapshot/restore body lives in the launcher-test module."""
    yield from launcher_state_reset()


@pytest.fixture(autouse=True)
def _bypass_platform_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    """Bypass the Windows-refusal seams this module's tests exercise."""
    bypass_platform_seams(monkeypatch, "farna.launcher.secrets_file")


def _secrets() -> LauncherSecrets:
    return LauncherSecrets(postgres_password="pg-pw", redis_password="redis-pw", state_hmac_key=bytes(range(32)))


def _state() -> LauncherState:
    return LauncherState(postgres_port=15432, redis_port=16379, api_port=18000)


# ---------------------------------------------------------------------------
# Import hygiene
# ---------------------------------------------------------------------------


def test_no_settings_import_at_module_time_by_ast() -> None:
    from farna.launcher import config_source

    source = Path(config_source.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("farna.settings"):
            raise AssertionError("config_source must not import farna.settings at module level")
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("farna.settings")


def test_no_settings_module_loaded_after_import_by_subprocess() -> None:
    result = subprocess.run(
        [sys.executable, "-c", "import sys, farna.launcher.config_source; print('farna.settings' in sys.modules)"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "False"


# ---------------------------------------------------------------------------
# Composition
# ---------------------------------------------------------------------------


def test_compose_config_derives_all_bundled_endpoints() -> None:
    composed = compose_config(_state(), _secrets())
    assert composed["DATABASE_URL"] == "postgresql+asyncpg://farna_control_app:pg-pw@127.0.0.1:15432/farna_control"
    assert composed["SECRET_KEY"]
    assert composed["FERNET_KEY"]
    assert composed["REDIS_URL"] == "redis://:redis-pw@127.0.0.1:16379/0"
    system_url = composed["FARNA_CONTROL_SYSTEM_DATABASE_URL"]
    assert system_url.startswith("postgresql+asyncpg://farna_control_system:pg-pw@127.0.0.1:15432/farna_control")


def test_compose_config_enables_browser_first_run_setup_for_the_native_install() -> None:
    """FAR-3080/FAR-3082: the native single-user install opts the setup route IN.

    The launcher boots with no human account and the installer opens the browser
    to finish setup, so with the flag left at its default-off the screen would
    answer 403 and the operator would be locked out. The launcher must write the
    flag (not merely declare the constant), so this pins the composed value.
    """
    from farna.launcher.env_contract import FIRST_RUN_SETUP_ENV

    assert compose_config(_state(), _secrets())[FIRST_RUN_SETUP_ENV] == "1"


def test_first_run_setup_persists_and_an_operator_env_value_still_wins(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The launcher default is a default, not a lock: env/config.env outrank it."""
    from farna.launcher.env_contract import FIRST_RUN_SETUP_ENV

    monkeypatch.delenv(FIRST_RUN_SETUP_ENV, raising=False)
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    path = write_pinned_env_file(data_dir, _state(), _secrets())
    assert f"{FIRST_RUN_SETUP_ENV}=1\n" in path.read_text(encoding="utf-8")

    monkeypatch.setenv(FIRST_RUN_SETUP_ENV, "0")
    resolved = resolve_pinned_runtime_keys(dict(compose_config(_state(), _secrets())), path)
    assert resolved[FIRST_RUN_SETUP_ENV] == "0"


def test_a_persisted_config_env_opt_out_beats_the_derived_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A persisted ``config.env`` ``=0`` must win over the launcher-derived ``1``.

    Regression for the FAR-3084 review: when the native launchers exported the
    flag into the child process environment, that process value outranked this
    file (operator environment > persisted ``config.env`` > launcher-derived) and
    silently flipped a persisted opt-out back to ``1``. With no launcher injection
    the composed default sits below ``config.env``, so the persisted ``0`` wins.
    """
    from farna.launcher.env_contract import FIRST_RUN_SETUP_ENV

    monkeypatch.delenv(FIRST_RUN_SETUP_ENV, raising=False)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    config_path = data_dir / CONFIG_ENV_FILENAME
    config_path.write_text(f"{FIRST_RUN_SETUP_ENV}=0\n", encoding="utf-8")

    resolved = resolve_pinned_runtime_keys(dict(compose_config(_state(), _secrets())), config_path)

    assert resolved[FIRST_RUN_SETUP_ENV] == "0"


def test_compose_config_separates_application_from_owner_role() -> None:
    """FAR-2570: the app role is NOT the initdb superuser / owner role.

    ``initdb`` creates its ``-U`` role (``farna_control``) as a Postgres
    SUPERUSER. Wiring it into ``DATABASE_URL`` made the application run as a
    superuser: RLS was bypassed, the accounts UPDATE allow-list could not hold
    (``has_column_privilege`` answers true for every column for a superuser),
    and every boot failed the role-posture assertion.
    """
    from farna.db.url_utils import APP_ROLE, OWNER_ROLE

    composed = compose_config(_state(), _secrets())

    assert urlsplit(composed["DATABASE_URL"]).username == APP_ROLE
    assert urlsplit(composed["DATABASE_URL"]).username == "farna_control_app"
    # DDL / migrations / the role bootstrap need the owner role.
    assert urlsplit(composed["DATABASE_ADMIN_URL"]).username == OWNER_ROLE
    assert urlsplit(composed["DATABASE_ADMIN_URL"]).username == "farna_control"
    assert urlsplit(composed["DATABASE_URL"]).username != urlsplit(composed["DATABASE_ADMIN_URL"]).username
    # The system URL keeps the app password and swaps only the role.
    assert urlsplit(composed["FARNA_CONTROL_SYSTEM_DATABASE_URL"]).username == "farna_control_system"


def test_compose_config_admin_url_names_the_role_legacy_adoption_creates() -> None:
    """Upgrade path: on an existing native install the launcher renames the
    legacy ``modulo`` owner to ``OWNER_ROLE`` (see
    ``initdb.adopt_legacy_owner_role``) before composing, so the admin URL must
    name the adopted canonical role, never the legacy name."""
    from farna.db.url_utils import LEGACY_OWNER_ROLE, OWNER_ROLE
    from farna.launcher.initdb import BOOTSTRAP_USERNAME

    composed = compose_config(_state(), _secrets())
    admin_user = urlsplit(composed["DATABASE_ADMIN_URL"]).username

    assert admin_user == OWNER_ROLE
    assert admin_user == BOOTSTRAP_USERNAME
    assert admin_user != LEGACY_OWNER_ROLE


def test_pinned_config_preserves_existing_operator_keys(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("SECRET_KEY", raising=False)
    monkeypatch.delenv("FERNET_KEY", raising=False)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    path = data_dir / CONFIG_ENV_FILENAME
    path.write_text("SECRET_KEY=operator-secret\nFERNET_KEY=operator-fernet\n", encoding="utf-8")

    write_pinned_env_file(data_dir, _state(), _secrets())

    rendered = path.read_text(encoding="utf-8")
    assert "SECRET_KEY=operator-secret\n" in rendered
    assert "FERNET_KEY=operator-fernet\n" in rendered


def test_pinned_runtime_keys_match_installer_precedence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / CONFIG_ENV_FILENAME
    path.write_text("SECRET_KEY=file-secret\nFERNET_KEY=file-fernet\n", encoding="utf-8")
    monkeypatch.setenv("SECRET_KEY", "environment-secret")
    monkeypatch.setenv("FERNET_KEY", "environment-fernet")

    resolved = resolve_pinned_runtime_keys(
        {"SECRET_KEY": "generated-secret", "FERNET_KEY": "generated-fernet"},
        path,
    )

    assert resolved["SECRET_KEY"] == "environment-secret"
    assert resolved["FERNET_KEY"] == "environment-fernet"


def test_compose_config_supplies_saq_system_web_auth() -> None:
    """FAR-2581: saq-system fail-closes without SAQ_AUTH_USERNAME/PASSWORD."""
    composed = compose_config(_state(), _secrets())

    assert composed["SAQ_AUTH_USERNAME"] == "admin"
    assert len(composed["SAQ_AUTH_PASSWORD"]) >= 32
    # Domain-separated from the application keys and stable per data dir.
    assert composed["SAQ_AUTH_PASSWORD"] not in {composed["SECRET_KEY"], composed["FERNET_KEY"]}
    assert compose_config(_state(), _secrets())["SAQ_AUTH_PASSWORD"] == composed["SAQ_AUTH_PASSWORD"]


def test_saq_auth_password_precedence_env_over_file_over_derived(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    path = tmp_path / CONFIG_ENV_FILENAME
    derived = compose_config(_state(), _secrets())
    monkeypatch.delenv("SAQ_AUTH_PASSWORD", raising=False)
    monkeypatch.delenv("SAQ_AUTH_USERNAME", raising=False)

    assert resolve_pinned_runtime_keys(dict(derived), path)["SAQ_AUTH_PASSWORD"] == derived["SAQ_AUTH_PASSWORD"]

    path.write_text("SAQ_AUTH_PASSWORD=persisted-saq\nSAQ_AUTH_USERNAME=persisted-user\n", encoding="utf-8")
    from_file = resolve_pinned_runtime_keys(dict(derived), path)
    assert from_file["SAQ_AUTH_PASSWORD"] == "persisted-saq"
    assert from_file["SAQ_AUTH_USERNAME"] == "persisted-user"

    monkeypatch.setenv("SAQ_AUTH_PASSWORD", "operator-saq")
    assert resolve_pinned_runtime_keys(dict(derived), path)["SAQ_AUTH_PASSWORD"] == "operator-saq"


def test_pinned_config_persists_saq_auth_password(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("SAQ_AUTH_PASSWORD", raising=False)
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    path = write_pinned_env_file(data_dir, _state(), _secrets())

    rendered = path.read_text(encoding="utf-8")
    assert f"SAQ_AUTH_PASSWORD={compose_config(_state(), _secrets())['SAQ_AUTH_PASSWORD']}\n" in rendered
    assert "SAQ_AUTH_USERNAME=admin\n" in rendered


def test_runtime_keys_persist_saq_runs_worker_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-3543: an operator's worker topology/pool override survives config.env."""
    path = tmp_path / CONFIG_ENV_FILENAME
    derived = compose_config(_state(), _secrets())
    monkeypatch.delenv("SAQ_RUNS_WORKER_COUNT", raising=False)
    monkeypatch.delenv("SAQ_WORKER_DB_POOL_SIZE", raising=False)
    path.write_text(
        "SAQ_RUNS_WORKER_COUNT=3\nSAQ_WORKER_DB_POOL_SIZE=44\n",
        encoding="utf-8",
    )

    resolved = resolve_pinned_runtime_keys(dict(derived), path)
    assert resolved["SAQ_RUNS_WORKER_COUNT"] == "3"
    assert resolved["SAQ_WORKER_DB_POOL_SIZE"] == "44"

    monkeypatch.setenv("SAQ_RUNS_WORKER_COUNT", "4")
    monkeypatch.setenv("SAQ_WORKER_DB_POOL_SIZE", "55")
    env_resolved = resolve_pinned_runtime_keys(dict(derived), path)
    assert env_resolved["SAQ_RUNS_WORKER_COUNT"] == "4"
    assert env_resolved["SAQ_WORKER_DB_POOL_SIZE"] == "55"


def test_pinned_config_preserves_persisted_runs_worker_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("SAQ_RUNS_WORKER_COUNT", raising=False)
    monkeypatch.delenv("SAQ_WORKER_DB_POOL_SIZE", raising=False)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / CONFIG_ENV_FILENAME).write_text(
        "SAQ_RUNS_WORKER_COUNT=3\nSAQ_WORKER_DB_POOL_SIZE=44\n",
        encoding="utf-8",
    )

    rendered = write_pinned_env_file(data_dir, _state(), _secrets()).read_text(encoding="utf-8")

    assert "SAQ_RUNS_WORKER_COUNT=3\n" in rendered
    assert "SAQ_WORKER_DB_POOL_SIZE=44\n" in rendered


def test_compose_config_is_password_free_on_state_alone() -> None:
    payload = _state().to_payload()
    joined = repr(payload)
    assert "pg-pw" not in joined
    assert "redis-pw" not in joined


# ---------------------------------------------------------------------------
# Single source of truth for the app database name (FAR-2561)
# ---------------------------------------------------------------------------

_APP_DB_NAME_IDENTIFIERS = frozenset({"APP_DB_NAME", "_APP_DB_NAME"})


def _module_level_app_db_name_literals() -> dict[str, list[str]]:
    """Every module-level ``APP_DB_NAME`` / ``_APP_DB_NAME`` string literal in the package."""
    from farna.launcher import config_source as config_source_module

    package_dir = Path(config_source_module.__file__).resolve().parent
    defined: dict[str, list[str]] = {}
    for path in sorted(package_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Assign):
                targets, value = list(node.targets), node.value
            elif isinstance(node, ast.AnnAssign):
                targets, value = [node.target], node.value
            else:
                continue
            if not isinstance(value, ast.Constant):
                continue
            if not isinstance(value.value, str):
                continue
            named = [t for t in targets if isinstance(t, ast.Name) and t.id in _APP_DB_NAME_IDENTIFIERS]
            if named:
                defined.setdefault(path.name, []).append(value.value)
    return defined


def test_app_database_name_has_exactly_one_definition() -> None:
    """FAR-2561: exactly ONE module-level literal may define the app database name.

    Three independent literals existed (``config_source`` said ``modulo`` while
    ``entry`` created ``farna_control``), so the composed URL and the database
    first boot actually created could — and did — disagree. A re-declared
    literal anywhere in the package must fail this test, not drift silently.
    """
    defined = _module_level_app_db_name_literals()

    assert defined == {"entry.py": ["farna_control"]}


def test_app_database_name_consumers_resolve_to_the_same_object() -> None:
    """FAR-2561: composers IMPORT the one constant.

    An equal-but-separately-declared literal would pass an equality check while
    still being free to drift on the next edit, so this pins object identity.
    """
    import farna.launcher.config_source as config_source_module
    import farna.launcher.entry as entry_module
    import farna.launcher.upgrade as upgrade_module

    assert entry_module.APP_DB_NAME == "farna_control"
    assert config_source_module.APP_DB_NAME is entry_module.APP_DB_NAME
    assert upgrade_module.APP_DB_NAME is entry_module.APP_DB_NAME


def test_composed_database_urls_carry_the_single_app_database_name() -> None:
    """FAR-2561: every composed URL names the database the launcher creates.

    This is the release-blocking defect: first boot created ``farna_control``,
    the pinned ``DATABASE_URL`` said ``modulo``, and the API never became
    healthy (``database "modulo" does not exist``).
    """
    composed = compose_config(_state(), _secrets())

    assert urlsplit(composed["DATABASE_URL"]).path == "/farna_control"
    assert urlsplit(composed["DATABASE_ADMIN_URL"]).path == "/farna_control"
    # The system URL is DERIVED from DATABASE_URL (only the role is swapped), so
    # it shares the app database name — pinned here so "the system role gets its
    # own database" can only ever be a deliberate, tested decision.
    assert urlsplit(composed["FARNA_CONTROL_SYSTEM_DATABASE_URL"]).path == "/farna_control"


# ---------------------------------------------------------------------------
# Source class (direct Settings construction)
# ---------------------------------------------------------------------------


def test_source_omits_keys_the_environment_already_sets(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    save_state(_state(), data_dir / "state.json", _secrets().state_hmac_key)
    import farna.launcher.secrets_file as sf

    real_create = sf.load_or_create
    monkeypatch.setattr(sf, "load_or_create", lambda _path: _secrets())
    monkeypatch.setenv("DATABASE_URL", "postgres://operator-overridden/db")
    source = LauncherConfigSource(data_dir)
    resolved = source()
    assert "database_url" not in resolved  # env wins — the state value is dropped
    assert resolved["redis_url"] == "redis://:redis-pw@127.0.0.1:16379/0"
    real_create(data_dir / "secrets.json")  # keep the tmp dir realistic for later asserts


def test_source_redis_url_environment_wins_over_composed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An operator REDIS_URL env var must drop the composed redis value.

    The source returns init-kwargs (which outrank env), so any composed key
    whose environment variable is already set must be omitted — otherwise the
    bundled Redis password would shadow the operator's explicit choice.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    save_state(_state(), data_dir / "state.json", _secrets().state_hmac_key)
    import farna.launcher.secrets_file as sf

    monkeypatch.setattr(sf, "load_or_create", lambda _path: _secrets())
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("FARNA_CONTROL_SYSTEM_DATABASE_URL", raising=False)
    monkeypatch.setenv("REDIS_URL", "redis://operator:secret@cache.example.com:6379/7")
    resolved = LauncherConfigSource(data_dir)()
    assert "redis_url" not in resolved  # the operator's env wins
    assert resolved["database_url"] == "postgresql+asyncpg://farna_control_app:pg-pw@127.0.0.1:15432/farna_control"


def test_source_system_database_url_environment_wins_over_composed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FARNA_CONTROL_SYSTEM_DATABASE_URL set (without DATABASE_URL) drops the composed one."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    save_state(_state(), data_dir / "state.json", _secrets().state_hmac_key)
    import farna.launcher.secrets_file as sf

    monkeypatch.setattr(sf, "load_or_create", lambda _path: _secrets())
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("FARNA_CONTROL_SYSTEM_DATABASE_URL", "postgresql://user:pass@host:5432/modulo")
    resolved = LauncherConfigSource(data_dir)()
    assert "system_database_url" not in resolved  # the operator's env wins
    assert resolved["database_url"] == "postgresql+asyncpg://farna_control_app:pg-pw@127.0.0.1:15432/farna_control"
    assert resolved["redis_url"] == "redis://:redis-pw@127.0.0.1:16379/0"


def test_source_derives_system_url_from_the_operators_database_url(clean_launcher_env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The app/system URL pair is atomic: an operator DATABASE_URL must never
    end up paired with a system URL still pointing at the bundled Postgres."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    save_state(_state(), data_dir / "state.json", _secrets().state_hmac_key)
    import farna.launcher.secrets_file as sf

    monkeypatch.setattr(sf, "load_or_create", lambda _path: _secrets())
    monkeypatch.setenv("DATABASE_URL", "postgresql://user:op-pass@db.example.com:5432/modulo")
    monkeypatch.delenv("FARNA_CONTROL_SYSTEM_DATABASE_URL", raising=False)
    resolved = LauncherConfigSource(data_dir)()
    assert "database_url" not in resolved
    system = resolved.get("system_database_url", "")
    expected_prefixes = (
        "postgresql://farna_control_system:op-pass@db.example.com:5432/modulo",
        "postgresql+asyncpg://farna_control_system:op-pass@db.example.com:5432/modulo",
    )
    assert system.startswith(expected_prefixes)
    assert "127.0.0.1" not in system
    assert "pg-pw" not in system
    assert "system_database_url" in resolved
    assert "farna_control_system_database_url" not in resolved


def test_source_includes_everything_without_environment(clean_launcher_env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    save_state(_state(), data_dir / "state.json", _secrets().state_hmac_key)
    import farna.launcher.secrets_file as sf

    monkeypatch.setattr(sf, "load_or_create", lambda _path: _secrets())
    resolved = LauncherConfigSource(data_dir)()
    assert resolved["database_url"] == "postgresql+asyncpg://farna_control_app:pg-pw@127.0.0.1:15432/farna_control"
    assert resolved["redis_url"] == "redis://:redis-pw@127.0.0.1:16379/0"


def test_source_skips_empty_composed_values(clean_launcher_env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A present-but-blank composed key is omitted rather than injected blank.

    De-stubbed (review finding): the composition with a NO-PASSWORD URL is
    the case that caused the regression — ``compose_config`` returns a
    real dict whose ``FARNA_CONTROL_SYSTEM_DATABASE_URL`` is present-but-blank —
    and the source must omit it, never write ``system_database_url=''``.
    """
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    save_state(_state(), data_dir / "state.json", _secrets().state_hmac_key)
    import farna.launcher.secrets_file as sf

    password_free = LauncherSecrets(postgres_password="", redis_password="redis-pw", state_hmac_key=bytes(range(32)))
    monkeypatch.setattr(sf, "load_or_create", lambda _path: password_free)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("FARNA_CONTROL_SYSTEM_DATABASE_URL", raising=False)
    composed = compose_config(_state(), password_free)
    assert not composed["FARNA_CONTROL_SYSTEM_DATABASE_URL"]  # blank key IS present in the composition
    resolved = LauncherConfigSource(data_dir)()
    assert "system_database_url" not in resolved  # blank value omitted, not injected
    assert resolved  # the non-blank composed values are still injected
    assert all(resolved.values())


def test_source_settings_roundtrip_honours_priority(clean_launcher_env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from farna.settings import Settings

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    save_state(_state(), data_dir / "state.json", _secrets().state_hmac_key)
    import farna.launcher.secrets_file as sf

    monkeypatch.setattr(sf, "load_or_create", lambda _path: _secrets())
    resolved = LauncherConfigSource(data_dir)()
    settings = Settings(
        secret_key=SECRET_KEY,
        fernet_key=FERNET_KEY,
        _env_file=None,
        **resolved,  # type: ignore[arg-type]
    )
    assert settings.database_url == "postgresql+asyncpg://farna_control_app:pg-pw@127.0.0.1:15432/farna_control"
    assert settings.redis_url == "redis://:redis-pw@127.0.0.1:16379/0"


def test_source_refuses_unbootstrapped_data_dir(tmp_path: Path) -> None:
    with pytest.raises(LauncherConfigError, match="not bootstrapped"):
        LauncherConfigSource(tmp_path / "data")()


def test_load_inputs_refuses_missing_state(tmp_path: Path) -> None:
    with pytest.raises(LauncherConfigError, match="not bootstrapped"):
        load_launcher_config_inputs(tmp_path / "data")


# ---------------------------------------------------------------------------
# compose_existing_config — the READ-ONLY composition used by backup/restore
# ---------------------------------------------------------------------------


def _write_secrets_file(path: Path, secrets: LauncherSecrets) -> None:
    path.write_text(
        json.dumps(
            {
                "postgres_password": secrets.postgres_password,
                "redis_password": secrets.redis_password,
                "state_hmac_key": secrets.state_hmac_key.hex(),
            }
        ),
        encoding="utf-8",
    )


def test_compose_existing_config_matches_the_boot_composition(tmp_path: Path) -> None:
    """The read-only composition cannot drift from what the launcher boots with."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    save_state(_state(), data_dir / "state.json", _secrets().state_hmac_key)
    _write_secrets_file(data_dir / "secrets.json", _secrets())

    composed = compose_existing_config(data_dir)

    assert composed == compose_config(_state(), _secrets())
    assert composed["DATABASE_ADMIN_URL"] == "postgresql+asyncpg://farna_control:pg-pw@127.0.0.1:15432/farna_control"


def test_compose_existing_config_never_creates_a_secrets_file(tmp_path: Path) -> None:
    """A backup of a data dir must never mint credentials it did not have."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    save_state(_state(), data_dir / "state.json", _secrets().state_hmac_key)

    with pytest.raises(LauncherConfigError, match=r"no secrets\.json"):
        compose_existing_config(data_dir)

    assert not (data_dir / "secrets.json").exists()


def test_compose_existing_config_refuses_a_missing_state(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _write_secrets_file(data_dir / "secrets.json", _secrets())

    with pytest.raises(LauncherConfigError, match="not bootstrapped"):
        compose_existing_config(data_dir)


def test_compose_existing_config_refuses_a_tampered_state(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    save_state(_state(), data_dir / "state.json", _secrets().state_hmac_key)
    _write_secrets_file(data_dir / "secrets.json", _secrets())
    envelope = json.loads((data_dir / "state.json").read_text(encoding="utf-8"))
    envelope["payload"]["postgres_port"] = 25555
    (data_dir / "state.json").write_text(json.dumps(envelope), encoding="utf-8")

    with pytest.raises(LauncherConfigError, match="cannot be verified"):
        compose_existing_config(data_dir)


def test_compose_existing_config_refuses_an_unreadable_secrets_file(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    save_state(_state(), data_dir / "state.json", _secrets().state_hmac_key)
    (data_dir / "secrets.json").write_text("{}", encoding="utf-8")

    with pytest.raises(LauncherConfigError, match=r"secrets\.json"):
        compose_existing_config(data_dir)


# ---------------------------------------------------------------------------
# Pinned env file
# ---------------------------------------------------------------------------


def test_render_env_file_is_sorted_dotenv() -> None:
    composed = compose_config(_state(), _secrets())
    rendered = render_env_file(composed)
    lines = rendered.splitlines()
    keys = [line.partition("=")[0] for line in lines]
    assert keys == sorted(keys)


def test_write_pinned_env_file_content_and_mode(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    path = write_pinned_env_file(data_dir, _state(), _secrets())
    assert path.name == CONFIG_ENV_FILENAME
    content = path.read_text(encoding="utf-8")
    assert "DATABASE_URL=postgresql+asyncpg://farna_control_app:pg-pw@127.0.0.1:15432/farna_control" in content
    assert "REDIS_URL=redis://:redis-pw@127.0.0.1:16379/0" in content
    if os.name == "posix":
        mode = path.stat().st_mode & 0o777
        assert mode == 0o600


def test_write_pinned_env_file_warns_when_clobbering_different_content(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    import logging

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    first = write_pinned_env_file(data_dir, _state(), _secrets())
    first.write_text("MANUALLY EDITED=1\n", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="farna.launcher.config_source"):
        write_pinned_env_file(data_dir, _state(), _secrets())
    assert any("config_env_overwritten" in record.message for record in caplog.records)
    rewritten = first.read_text(encoding="utf-8")
    assert "DATABASE_URL=" in rewritten  # the composed content won


def test_write_pinned_env_file_no_warning_on_identical_rewrite(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    import logging

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    first = write_pinned_env_file(data_dir, _state(), _secrets())
    with caplog.at_level(logging.WARNING, logger="farna.launcher.config_source"):
        second = write_pinned_env_file(data_dir, _state(), _secrets())
    assert not any("config_env_overwritten" in record.message for record in caplog.records)
    assert second.read_text(encoding="utf-8") == first.read_text(encoding="utf-8")


def test_write_pinned_env_file_refuses_symlink_squat(tmp_path: Path) -> None:
    if os.name != "posix":
        pytest.skip("symlink semantics are POSIX-only")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("innocent")
    squat = data_dir / CONFIG_ENV_FILENAME
    squat.symlink_to(victim)
    with pytest.raises(RuntimeError, match="symlink"):
        write_pinned_env_file(data_dir, _state(), _secrets())
    assert victim.read_text(encoding="utf-8") == "innocent"


def test_pinned_env_file_feeds_get_settings(clean_launcher_env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from farna.settings import pin_env_file

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    path = write_pinned_env_file(data_dir, _state(), _secrets())
    monkeypatch.setenv("SECRET_KEY", SECRET_KEY)
    monkeypatch.setenv("FERNET_KEY", FERNET_KEY)
    pin_env_file(str(path))
    settings = get_settings()
    assert settings.database_url == "postgresql+asyncpg://farna_control_app:pg-pw@127.0.0.1:15432/farna_control"
    assert settings.redis_url == "redis://:redis-pw@127.0.0.1:16379/0"


def test_environment_overrides_the_pinned_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """env > state.json: an operator DATABASE_URL beats the composed one."""
    from farna.settings import pin_env_file

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    path = write_pinned_env_file(data_dir, _state(), _secrets())
    monkeypatch.setenv("DATABASE_URL", "postgres://operator-override/override")
    monkeypatch.setenv("SECRET_KEY", SECRET_KEY)
    monkeypatch.setenv("FERNET_KEY", FERNET_KEY)
    pin_env_file(str(path))
    settings = get_settings()
    assert settings.database_url == "postgresql+asyncpg://operator-override/override"


# ---------------------------------------------------------------------------
# Product-analytics opt-in settings (FAR-2741 / FAR-2747)
# ---------------------------------------------------------------------------

_ANALYTICS_ENV_NAMES = (
    ANALYTICS_ENDPOINT_URL_KEY,
    ANALYTICS_INSTANCE_SECRET_KEY,
    ANALYTICS_ENABLED_KEY,
)


def _clear_analytics_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop any ambient analytics setting so these assertions are deterministic."""
    for name in _ANALYTICS_ENV_NAMES:
        monkeypatch.delenv(name, raising=False)


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition("=")
        if separator:
            values[key] = value
    return values


def test_pinned_config_preserves_product_analytics_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-2747: write_pinned_env_file runs on every boot and must not erase them.

    The regression: only the composed dict was rendered, so the installer's
    opt-in (or a later admin change) vanished on the first launcher boot.
    """
    _clear_analytics_env(monkeypatch)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    path = data_dir / CONFIG_ENV_FILENAME
    secret = "c" * 64
    path.write_text(
        f"{ANALYTICS_ENDPOINT_URL_KEY}=https://analytics.example.test\n{ANALYTICS_INSTANCE_SECRET_KEY}={secret}\n{ANALYTICS_ENABLED_KEY}=true\n",
        encoding="utf-8",
    )

    write_pinned_env_file(data_dir, _state(), _secrets())

    persisted = _read_env_file(path)
    assert persisted[ANALYTICS_ENDPOINT_URL_KEY] == "https://analytics.example.test"
    assert persisted[ANALYTICS_INSTANCE_SECRET_KEY] == secret
    assert persisted[ANALYTICS_ENABLED_KEY] == "true"


def test_launcher_generates_stable_analytics_secret_when_endpoint_set(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An endpoint with no secret gets a generated 32-byte hex secret, kept stable."""
    _clear_analytics_env(monkeypatch)
    monkeypatch.setenv(ANALYTICS_ENDPOINT_URL_KEY, "https://analytics.example.test")
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    first = write_pinned_env_file(data_dir, _state(), _secrets())
    generated = _read_env_file(first)[ANALYTICS_INSTANCE_SECRET_KEY]
    assert len(generated) == 64
    assert all(character in "0123456789abcdef" for character in generated)

    second = write_pinned_env_file(data_dir, _state(), _secrets())
    assert _read_env_file(second)[ANALYTICS_INSTANCE_SECRET_KEY] == generated
    assert second.read_text(encoding="utf-8") == first.read_text(encoding="utf-8")


def test_persisted_endpoint_also_triggers_secret_generation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The endpoint may come from config.env (the installer) rather than the environment."""
    _clear_analytics_env(monkeypatch)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    path = data_dir / CONFIG_ENV_FILENAME
    path.write_text(f"{ANALYTICS_ENDPOINT_URL_KEY}=https://analytics.example.test\n", encoding="utf-8")

    write_pinned_env_file(data_dir, _state(), _secrets())

    generated = _read_env_file(path)[ANALYTICS_INSTANCE_SECRET_KEY]
    assert len(generated) == 64


def test_explicit_persisted_analytics_secret_is_preserved_verbatim(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A secret supplied in config.env is never replaced by a generated one."""
    _clear_analytics_env(monkeypatch)
    monkeypatch.setenv(ANALYTICS_ENDPOINT_URL_KEY, "https://analytics.example.test")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    path = data_dir / CONFIG_ENV_FILENAME
    path.write_text(f"{ANALYTICS_INSTANCE_SECRET_KEY}=installer-supplied-secret\n", encoding="utf-8")

    write_pinned_env_file(data_dir, _state(), _secrets())

    assert _read_env_file(path)[ANALYTICS_INSTANCE_SECRET_KEY] == "installer-supplied-secret"


def test_operator_analytics_secret_is_preserved_and_never_regenerated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An operator-exported secret wins and is never overwritten by generation."""
    monkeypatch.setenv(ANALYTICS_ENDPOINT_URL_KEY, "https://analytics.example.test")
    monkeypatch.setenv(ANALYTICS_INSTANCE_SECRET_KEY, "operator-supplied-secret")

    resolved = resolve_pinned_runtime_keys({ANALYTICS_ENDPOINT_URL_KEY: "https://analytics.example.test"}, tmp_path / CONFIG_ENV_FILENAME)

    assert resolved[ANALYTICS_INSTANCE_SECRET_KEY] == "operator-supplied-secret"


def test_no_endpoint_means_no_analytics_secret_is_generated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No endpoint (no opt-in) mints nothing: absence is the off state."""
    _clear_analytics_env(monkeypatch)
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    path = write_pinned_env_file(data_dir, _state(), _secrets())

    values = _read_env_file(path)
    assert ANALYTICS_ENDPOINT_URL_KEY not in values
    assert ANALYTICS_INSTANCE_SECRET_KEY not in values
    assert ANALYTICS_ENABLED_KEY not in values


def test_export_analytics_env_sets_the_resolved_values(monkeypatch: pytest.MonkeyPatch) -> None:
    """The API's ON-switch consumer and the SAQ children read os.environ (FAR-2747)."""
    _clear_analytics_env(monkeypatch)

    export_analytics_env(
        {
            ANALYTICS_ENDPOINT_URL_KEY: "https://analytics.example.test",
            ANALYTICS_INSTANCE_SECRET_KEY: "resolved-secret",
            ANALYTICS_ENABLED_KEY: "true",
        }
    )

    assert os.environ[ANALYTICS_ENDPOINT_URL_KEY] == "https://analytics.example.test"
    assert os.environ[ANALYTICS_INSTANCE_SECRET_KEY] == "resolved-secret"
    assert os.environ[ANALYTICS_ENABLED_KEY] == "true"


def test_export_analytics_env_never_invents_absent_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Absence is the off state: nothing is exported when the opt-in is absent or blank."""
    _clear_analytics_env(monkeypatch)

    export_analytics_env({ANALYTICS_ENDPOINT_URL_KEY: "", ANALYTICS_ENABLED_KEY: ""})

    assert ANALYTICS_ENDPOINT_URL_KEY not in os.environ
    assert ANALYTICS_INSTANCE_SECRET_KEY not in os.environ
    assert ANALYTICS_ENABLED_KEY not in os.environ


def _clear_evidence_key_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FARNA_CONTROL_EVIDENCE_SIGNING_KEY", raising=False)
    monkeypatch.delenv(EVIDENCE_SIGNING_KEY_FILE_ENV, raising=False)


def test_persisted_operator_evidence_key_path_survives_a_boot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """FAR-2903: a key-file path supplied in config.env must not be clobbered.

    The launcher-derived default may only replace its OWN path; an operator path
    persisted by an earlier boot (or the installer) wins on every later boot.
    """
    _clear_evidence_key_env(monkeypatch)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    path = data_dir / CONFIG_ENV_FILENAME
    path.write_text(f"{EVIDENCE_SIGNING_KEY_FILE_ENV}=/operator/managed/key.pem\n", encoding="utf-8")

    write_pinned_env_file(data_dir, _state(), _secrets())

    assert _read_env_file(path)[EVIDENCE_SIGNING_KEY_FILE_ENV] == "/operator/managed/key.pem"


def test_operator_env_evidence_key_path_beats_a_persisted_one(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Process env > persisted config.env > launcher-derived, per key."""
    _clear_evidence_key_env(monkeypatch)
    monkeypatch.setenv(EVIDENCE_SIGNING_KEY_FILE_ENV, "/operator/from-env/key.pem")
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    path = data_dir / CONFIG_ENV_FILENAME
    path.write_text(f"{EVIDENCE_SIGNING_KEY_FILE_ENV}=/operator/persisted/key.pem\n", encoding="utf-8")

    write_pinned_env_file(data_dir, _state(), _secrets())

    assert _read_env_file(path)[EVIDENCE_SIGNING_KEY_FILE_ENV] == "/operator/from-env/key.pem"


def test_absent_evidence_key_path_still_mints_the_launcher_default(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No operator path: the launcher mints/reuses its own 0600 key file."""
    _clear_evidence_key_env(monkeypatch)
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    path = write_pinned_env_file(data_dir, _state(), _secrets())

    assert _read_env_file(path)[EVIDENCE_SIGNING_KEY_FILE_ENV] == str(data_dir / EVIDENCE_SIGNING_KEY_FILENAME)


_LICENCE_ENV_NAMES = ("FARNA_CONTROL_LICENSE_KEY", "FARNA_CONTROL_LICENSE_PUBLIC_KEY")


@pytest.mark.parametrize("name", _LICENCE_ENV_NAMES)
def test_licence_setting_added_to_config_env_survives_a_boot(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str) -> None:
    """config.env is rewritten on every boot; the licence pair must be carried."""
    monkeypatch.delenv(name, raising=False)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    path = data_dir / CONFIG_ENV_FILENAME
    path.write_text(f"{name}=operator-value\n", encoding="utf-8")

    write_pinned_env_file(data_dir, _state(), _secrets())

    assert _read_env_file(path)[name] == "operator-value"


@pytest.mark.parametrize("name", _LICENCE_ENV_NAMES)
def test_licence_setting_from_the_environment_beats_the_persisted_one(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str) -> None:
    monkeypatch.setenv(name, "from-env")
    path = tmp_path / CONFIG_ENV_FILENAME
    path.write_text(f"{name}=persisted\n", encoding="utf-8")

    resolved = resolve_pinned_runtime_keys({}, path)

    assert resolved[name] == "from-env"


@pytest.mark.parametrize(
    "line",
    [
        "  {name}=operator-value",
        "\t{name} = operator-value  ",
        '{name}="operator-value"',
        "{name}='operator-value'",
        '  {name}= "operator-value" ',
    ],
    ids=["indented", "spaced", "double-quoted", "single-quoted", "indented-quoted"],
)
def test_hand_edited_licence_line_is_carried_over_clean(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, line: str) -> None:
    """A pasted line must survive the rewrite, without indentation or quotes."""
    name = "FARNA_CONTROL_LICENSE_PUBLIC_KEY"
    monkeypatch.delenv(name, raising=False)
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    path = data_dir / CONFIG_ENV_FILENAME
    path.write_text(line.format(name=name) + "\n", encoding="utf-8")

    write_pinned_env_file(data_dir, _state(), _secrets())

    assert _read_env_file(path)[name] == "operator-value"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("\"mismatched'", "\"mismatched'"), ('""twice""', '"twice"'), ('in"side', 'in"side'), ('"', '"')],
)
def test_only_one_matching_pair_of_quotes_is_removed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw: str, expected: str) -> None:
    name = "FARNA_CONTROL_LICENSE_KEY"
    monkeypatch.delenv(name, raising=False)
    path = tmp_path / CONFIG_ENV_FILENAME
    path.write_text(f"{name}={raw}\n", encoding="utf-8")

    assert resolve_pinned_runtime_keys({}, path)[name] == expected


def test_quoted_empty_licence_value_is_not_carried(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    name = "FARNA_CONTROL_LICENSE_KEY"
    monkeypatch.delenv(name, raising=False)
    path = tmp_path / CONFIG_ENV_FILENAME
    path.write_text(f'{name}=""\n', encoding="utf-8")

    assert name not in resolve_pinned_runtime_keys({}, path)
