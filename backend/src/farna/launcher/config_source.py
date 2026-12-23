"""Launcher Settings source: env > state.json(+secrets) > defaults (FAR-671).

Two delivery mechanisms share ONE composition core:

* :func:`write_pinned_env_file` writes the composed config as a 0600 dotenv
  file inside the data dir; the entry pins it via ``farna.settings
  .pin_env_file`` so every ``get_settings()`` call (the API, the SAQ
  children's settings, the CLI) sees the bundled endpoints through the
  standard dotenv source — real environment variables outrank it and field
  defaults sit below it, which is exactly the env > state.json > defaults
  priority.
* :class:`LauncherConfigSource` is the pydantic-settings source-protocol
  implementation for DIRECT ``Settings(**source())`` construction: it
  returns only the composed keys whose environment variable is NOT already
  set, so the init-kwargs layer (which outranks the env source) can never
  shadow an explicit operator environment variable.

:func:`export_analytics_env` exports the RESOLVED product-analytics settings to
``os.environ`` because two of their consumers never read the pinned dotenv: the
ON-switch resolver reads the process environment, and the SAQ workers are
separate processes that inherit the launcher's environment.

IMPORT HYGIENE (locked by tests): this module must NOT import
``farna.settings`` at module import time — the source is installed ONLY by
the native launcher, after the environment scrub and the config pin.

The composed values contain credentials (the generated passwords embedded
in the URLs); the file lands in the data dir at 0600 via the promoted
exclusive-create writer (``farna.db.bootstrap._write_env_file``), which
also refuses a symlink squatting on the contract path.
"""

import base64
import contextlib
import hashlib
import hmac
import logging
import os
from pathlib import Path
from secrets import token_hex
from typing import Any
from urllib.parse import quote_plus

from farna.db.url_utils import APP_ROLE, OWNER_ROLE, derive_system_database_url
from farna.launcher.entry import APP_DB_NAME
from farna.launcher.env_contract import FIRST_RUN_SETUP_ENV, LOCAL_WORKSPACE_DIR_ENV, LOCAL_WORKSPACE_HOST_DIR_ENV
from farna.launcher.evidence_key import (
    EVIDENCE_SIGNING_KEY_FILE_ENV,
    EVIDENCE_SIGNING_KEY_FILENAME,
    load_or_create_evidence_signing_key,
)
from farna.launcher.platform import is_windows
from farna.launcher.secrets_file import LauncherSecrets
from farna.launcher.state import STATE_FILENAME, LauncherState, load_state

_log = logging.getLogger(__name__)

CONFIG_ENV_FILENAME = "config.env"
POSTGRES_HOST = "127.0.0.1"
# APP_DB_NAME is imported from farna.launcher.entry — THE single definition of the
# app database name (FAR-2561). Per the import-order contract entry imports only
# ``env_safety`` at module level, so this direction is the only cycle-free one:
# the alternative (defining it here) meant this module's copy could drift from
# the name ``_ensure_app_database`` creates, which it did ("modulo" vs
# "farna_control") and the API then connected to a database first boot never
# created. Never re-declare the literal here.
_REDIS_DB = "0"

# Composed env-name -> Settings field name (only real Settings fields).
_COMPOSED_FIELDS: dict[str, str] = {
    "DATABASE_URL": "database_url",
    "REDIS_URL": "redis_url",
    "FARNA_CONTROL_SYSTEM_DATABASE_URL": "system_database_url",
}

# The launcher-owned public surface (consumed by the entry; vulture's
# dead-code gate special-cases __all__).
__all__ = [
    "ANALYTICS_ENABLED_KEY",
    "ANALYTICS_ENDPOINT_URL_KEY",
    "ANALYTICS_INSTANCE_SECRET_KEY",
    "CONFIG_ENV_FILENAME",
    "LICENSE_KEY_ENV",
    "LICENSE_PUBLIC_KEY_ENV",
    "LauncherConfigError",
    "LauncherConfigSource",
    "compose_config",
    "compose_existing_config",
    "export_analytics_env",
    "export_local_workspace_env",
    "load_launcher_config_inputs",
    "render_env_file",
    "resolve_pinned_runtime_keys",
    "write_pinned_env_file",
]


class LauncherConfigError(RuntimeError):
    """Raised when the launcher config source cannot read its inputs."""


# The SAQ system worker's web-UI login name on a native install. The system
# worker FAIL-CLOSES without both SAQ_AUTH_USERNAME and SAQ_AUTH_PASSWORD
# (``farna.core.saq_worker._assert_system_auth_configured``), exactly as it does
# in every container posture (compose/helm/fly) — the native launcher must
# supply them or the saq-system child crash-loops and the supervisor's crash
# cap tears the whole stack down (FAR-2581).
NATIVE_SAQ_AUTH_USERNAME = "admin"

# Product-analytics opt-in settings (FAR-2741), written into config.env by the
# installers. They are ordinary operator-owned settings, so they ride the same
# precedence chain as the application keys. The one launcher-derived value is
# the instance secret (FAR-2747): when an endpoint is configured and nothing
# supplied a secret, the launcher mints one here, because no installer has a
# cryptographic RNG and a predictable signing secret would be guessable.
ANALYTICS_ENDPOINT_URL_KEY = "FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL"
ANALYTICS_INSTANCE_SECRET_KEY = "FARNA_CONTROL_PRODUCT_ANALYTICS_INSTANCE_SECRET"
ANALYTICS_ENABLED_KEY = "FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED"

# Offline-verifiable evidence (FAR-2903). A default install must sign one run's
# evidence pack with no manual step, so the launcher mints an Ed25519 key on first
# boot (see ``farna.launcher.evidence_key``) and points Settings at the 0600 file.
# This is a PATH, not the key, so it fits the single-line ``config.env`` format;
# an operator-supplied inline ``FARNA_CONTROL_EVIDENCE_SIGNING_KEY`` (Settings
# alias) wins over it and is never persisted here.
EVIDENCE_SIGNING_KEY_INLINE_ENV = "FARNA_CONTROL_EVIDENCE_SIGNING_KEY"

# The licence and the public key that verifies it. config.env is rewritten on
# every boot, so without carrying them through, an operator who added them to
# that file would lose them and a service-managed install could not activate.
LICENSE_KEY_ENV = "FARNA_CONTROL_LICENSE_KEY"
LICENSE_PUBLIC_KEY_ENV = "FARNA_CONTROL_LICENSE_PUBLIC_KEY"

# The application-level keys config.env persists. Each one resolves with the
# installer's precedence: operator environment > the value already persisted
# in config.env > the launcher-derived value. Never logged.
_RUNTIME_KEY_NAMES: tuple[str, ...] = (
    "SECRET_KEY",
    "FERNET_KEY",
    "SAQ_AUTH_USERNAME",
    "SAQ_AUTH_PASSWORD",
    "SAQ_RUNS_WORKER_COUNT",
    "SAQ_WORKER_DB_POOL_SIZE",
    ANALYTICS_ENDPOINT_URL_KEY,
    ANALYTICS_INSTANCE_SECRET_KEY,
    ANALYTICS_ENABLED_KEY,
    EVIDENCE_SIGNING_KEY_FILE_ENV,
    LICENSE_KEY_ENV,
    LICENSE_PUBLIC_KEY_ENV,
    LOCAL_WORKSPACE_DIR_ENV,
    LOCAL_WORKSPACE_HOST_DIR_ENV,
    # The native bundle is the single-user install, so it turns the browser
    # first-run setup route ON (FAR-3080/FAR-3082). The default install boots
    # with no human account and the installer leads the operator to the browser,
    # so the flag must be set by the launcher, never left off. It is a runtime
    # key, so an operator environment value or a persisted config.env value
    # still wins over the derived default.
    FIRST_RUN_SETUP_ENV,
)


def _derive(secrets: LauncherSecrets, label: bytes) -> str:
    raw = hmac.new(secrets.state_hmac_key, label, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(raw).decode("ascii")


def _native_settings_keys(secrets: LauncherSecrets) -> tuple[str, str]:
    """Derive stable native Settings keys without adding another secret file.

    The state HMAC key is already owner-only and stable for the data directory.
    Domain-separated HMAC derivations keep these values out of plists/logs while
    making existing installs upgrade in place without rotating database keys.
    """
    return _derive(secrets, b"modulo/native/secret-key"), _derive(secrets, b"modulo/native/fernet-key")


def _native_saq_auth_password(secrets: LauncherSecrets) -> str:
    """Derive the SAQ web-UI password (domain-separated from the app keys).

    Stable for the data directory, so it is generated once in effect and
    persisted (config.env) on first boot; an existing install that predates
    FAR-2581 gains it on its next start without any manual step.
    """
    return _derive(secrets, b"farna-control/native/saq-auth-password")


def _unquote(value: str) -> str:
    """Trim whitespace and one matching pair of surrounding quotes."""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        return value[1:-1]
    return value


def _existing_runtime_keys(path: Path) -> dict[str, str]:
    """Read persisted runtime keys from config.env without logging them.

    A hand-edited line is read the way the dotenv source reads it (indentation
    and surrounding quotes removed). Otherwise the next boot would drop an
    indented line, and the SAQ workers would receive the quotes as part of the
    value.
    """
    try:
        values: dict[str, str] = {}
        for line in path.read_text(encoding="utf-8").splitlines():
            key, separator, raw_value = line.partition("=")
            key, value = key.strip(), _unquote(raw_value)
            if separator and key in _RUNTIME_KEY_NAMES and value and key not in values:
                values[key] = value
        return values
    except OSError:
        return {}


def compose_config(state: LauncherState, secrets: LauncherSecrets) -> dict[str, str]:
    """Derive the bundled-service config values (credentials INCLUDED).

    Pure mapping from the credential-free state.json (ports) + the 0600
    secrets file (generated passwords) to the Settings env names. The
    ``postgresql+asyncpg://`` scheme is pinned explicitly (the async driver
    the engine requires); every asyncpg-level consumer downgrades it the way
    the container path does.

    ROLE SEPARATION (FAR-2570). Each URL names the role that is allowed to do
    its job, never "whatever role happens to own the cluster":

    * ``DATABASE_URL`` (the application) → :data:`APP_ROLE`
      (``farna_control_app``: NOSUPERUSER, NOBYPASSRLS, DML-only). Tenant
      isolation depends on RLS policies, and a superuser bypasses them.
    * ``DATABASE_ADMIN_URL`` (DDL / migrations / role bootstrap) →
      :data:`OWNER_ROLE` (``farna_control``: the cluster owner ``initdb``
      creates). Migrations must run as the owner, not the app role.
    * ``FARNA_CONTROL_SYSTEM_DATABASE_URL`` (cross-org system crons) →
      derived from the app URL by :func:`derive_system_database_url`, which
      swaps only the username to :data:`SYSTEM_ROLE`
      (``farna_control_system``: LOGIN, BYPASSRLS).

    The regression this closes: the app URL used the ``initdb`` bootstrap
    role, so the application ran as a Postgres SUPERUSER — it bypassed RLS
    and every boot failed the role-posture assertion.
    """
    # quote_plus hardening (FAR-680): a MANUAL secrets rotation can put
    # URL-special characters in the password; unquoted, they malformed the
    # URL (an '@' or '/' inside the password changed the host/userinfo split
    # and could leak the password into the path). Generated token_urlsafe
    # secrets are unaffected. One password is shared by all three bundled
    # roles (the same value initdb set on the owner), exactly like the
    # container compose contract.
    password = quote_plus(secrets.postgres_password)
    endpoint = f"{POSTGRES_HOST}:{state.postgres_port}/{APP_DB_NAME}"
    database_url = f"postgresql+asyncpg://{APP_ROLE}:{password}@{endpoint}"
    admin_url = f"postgresql+asyncpg://{OWNER_ROLE}:{password}@{endpoint}"
    system_url = derive_system_database_url(database_url)
    secret_key, fernet_key = _native_settings_keys(secrets)
    return {
        "SAQ_AUTH_USERNAME": NATIVE_SAQ_AUTH_USERNAME,
        "SAQ_AUTH_PASSWORD": _native_saq_auth_password(secrets),
        "DATABASE_URL": database_url,
        "DATABASE_ADMIN_URL": admin_url,
        "REDIS_URL": f"redis://:{secrets.redis_password}@{POSTGRES_HOST}:{state.redis_port}/{_REDIS_DB}",
        "FARNA_CONTROL_SYSTEM_DATABASE_URL": system_url or "",
        "SECRET_KEY": secret_key,
        "FERNET_KEY": fernet_key,
        # FAR-3080/FAR-3082: a native single-user install boots with no human
        # account, and the macOS installer opens the browser to finish setup, so
        # the launcher opts the browser setup route IN (the route keeps its own
        # loopback/RFC1918 + allowed-browser gates). The container/Kubernetes
        # postures default it off and set it explicitly.
        FIRST_RUN_SETUP_ENV: "1",
    }


def load_launcher_config_inputs(data_dir: Path) -> tuple[LauncherState, LauncherSecrets]:
    """Load (state.json, secrets.json) for the composed config — fail fast."""
    from farna.launcher.secrets_file import load_or_create

    secrets = load_or_create(data_dir / "secrets.json")
    state_path = data_dir / STATE_FILENAME
    if not state_path.exists():
        raise LauncherConfigError(f"no state.json at {state_path} — the data dir is not bootstrapped")
    return load_state(state_path, secrets.state_hmac_key), secrets


def compose_existing_config(data_dir: Path) -> dict[str, str]:
    """Compose the bundled endpoints from a data dir WITHOUT creating anything.

    :func:`compose_existing_config` is the read-only sibling of
    :func:`load_launcher_config_inputs` for callers that must never have the
    side effects a boot has — notably ``farna-control backup``/``restore``,
    which run against an installation that may be stopped or already removed
    from its original host. ``load_or_create`` (used by the boot path) would
    GENERATE a ``secrets.json`` on a missing file; here that would mint
    credentials the installation never had and then fail state.json
    verification, leaving an orphan secrets file behind. So every input must
    already exist and verify, and a missing one is a refusal, never a default.

    Returns the same mapping :func:`compose_config` produces (both roles,
    derived keys), so the composed URL a caller reads here cannot drift from
    the one the launcher boots with. Raises :class:`LauncherConfigError` with
    an actionable reason when the data dir is not bootstrapped or cannot be
    read/verified — the caller turns that into its own operator message.
    """
    from farna.launcher.secrets_file import SecretsFileError, _load_existing

    state_path = data_dir / STATE_FILENAME
    secrets_path = data_dir / "secrets.json"
    if not state_path.exists():
        raise LauncherConfigError(f"no state.json at {state_path} — the data dir is not bootstrapped")
    if not secrets_path.exists():
        raise LauncherConfigError(f"no secrets.json at {secrets_path} — the data dir holds no bundled credentials")
    try:
        secrets = _load_existing(secrets_path)
    except SecretsFileError as exc:
        raise LauncherConfigError(f"secrets.json at {secrets_path} cannot be read: {exc}") from exc
    try:
        state = load_state(state_path, secrets.state_hmac_key)
    except Exception as exc:
        raise LauncherConfigError(f"state.json at {state_path} cannot be verified: {exc}") from exc
    return compose_config(state, secrets)


def render_env_file(composed: dict[str, str]) -> str:
    """Render the composed values as dotenv lines (sorted, stable)."""
    return "".join(f"{key}={composed[key]}\n" for key in sorted(composed))


def resolve_pinned_runtime_keys(composed: dict[str, str], path: Path) -> dict[str, str]:
    """Apply the installer's runtime-key precedence to launcher config.

    operator environment > persisted (config.env) > launcher-derived, per key.

    The product-analytics keys (FAR-2741/2747) are carried through unchanged;
    the only launcher-derived one is the instance secret: an endpoint with no
    secret gets a freshly generated 32-byte hex secret, which the caller
    persists to config.env, so it is stable on every later boot. An explicitly
    supplied secret (environment or config.env) always wins and is never
    regenerated. No endpoint means no secret — nothing is minted for an install
    that did not opt in.
    """
    persisted = _existing_runtime_keys(path)
    for key in _RUNTIME_KEY_NAMES:
        if persisted.get(key):
            composed[key] = persisted[key]
        if os.environ.get(key):
            composed[key] = os.environ[key]
    if composed.get(ANALYTICS_ENDPOINT_URL_KEY) and not composed.get(ANALYTICS_INSTANCE_SECRET_KEY):
        composed[ANALYTICS_INSTANCE_SECRET_KEY] = token_hex(32)
        _log.info("launcher.product_analytics_instance_secret_generated path=%s", path)
    _resolve_evidence_signing_key(composed, path.parent)
    return composed


def _resolve_evidence_signing_key(composed: dict[str, str], data_dir: Path) -> None:
    """Point the composed config at the instance's evidence signing key.

    Three cases, in the same precedence order as every other runtime key:

    * an operator-supplied inline ``FARNA_CONTROL_EVIDENCE_SIGNING_KEY`` wins and
      is never persisted - the key file is dropped from the composed config so a
      stale path cannot shadow the operator's value in an older install;
    * an operator-supplied ``FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE`` wins (a
      process environment value already sits in ``composed``);
    * an existing persisted key-file path wins over launcher derivation;
    * otherwise the launcher mints the Ed25519 key on first boot (and reuses it
      forever after) and points Settings at the 0600 file.

    A mint failure raises out of the boot: an install must not start silently
    unable to sign evidence. Never logs key material - only completion.
    """
    if os.environ.get(EVIDENCE_SIGNING_KEY_INLINE_ENV):
        composed.pop(EVIDENCE_SIGNING_KEY_FILE_ENV, None)
        return
    if os.environ.get(EVIDENCE_SIGNING_KEY_FILE_ENV):
        composed[EVIDENCE_SIGNING_KEY_FILE_ENV] = os.environ[EVIDENCE_SIGNING_KEY_FILE_ENV]
        return
    minted_default = str(data_dir / EVIDENCE_SIGNING_KEY_FILENAME)
    persisted_or_env = composed.get(EVIDENCE_SIGNING_KEY_FILE_ENV)
    if persisted_or_env and persisted_or_env != minted_default:
        # A path the operator supplied (process env or persisted config.env)
        # always wins over the launcher-derived key. Only the launcher's own
        # default path falls through to mint/reuse (and re-create if deleted).
        return
    composed[EVIDENCE_SIGNING_KEY_FILE_ENV] = str(load_or_create_evidence_signing_key(data_dir))


def export_local_workspace_env(composed: dict[str, str]) -> None:
    """Export the RESOLVED default-workspace settings to ``os.environ``.

    The installers persist ``FARNA_CONTROL_LOCAL_WORKSPACE_DIR`` into
    ``config.env`` (so the service and installer agree), and the launcher
    carries it through ``resolve_pinned_runtime_keys``. But the path resolver
    reads ``os.environ`` directly and the SAQ children are separate processes
    that inherit the launcher's environment, so the resolved value must be
    exported before children spawn — otherwise the API and workers would fall
    back to the per-user default while the installer created a custom folder.
    Absent/blank values are never exported.
    """
    for key in (LOCAL_WORKSPACE_DIR_ENV, LOCAL_WORKSPACE_HOST_DIR_ENV):
        value = composed.get(key)
        if value:
            os.environ[key] = value


def write_pinned_env_file(
    data_dir: Path,
    state: LauncherState,
    secrets: LauncherSecrets,
    *,
    path: Path | None = None,
) -> Path:
    """Write ``<datadir>/config.env`` (0600) and return its path.

    The writer is the promoted exclusive-create implementation (random temp
    sibling + fsync + atomic rename + symlink rejection), so a concurrent
    boot or a symlink squatting on the contract path can never leak or
    hijack the credential-bearing config. When an EXISTING file's content
    differs from the freshly composed one, a warning is logged first — a
    silent clobber would hide a port/credential rotation or a manual edit.
    """
    from farna.db.bootstrap import _write_env_file

    path = path if path is not None else data_dir / CONFIG_ENV_FILENAME
    composed = resolve_pinned_runtime_keys(compose_config(state, secrets), path)
    rendered = render_env_file(composed)
    try:
        if path.exists() and path.read_text(encoding="utf-8") != rendered:
            _log.warning(
                "launcher.config_env_overwritten path=%s (existing content differs — likely a port/credential rotation or a manual edit)",
                path,
            )
    except OSError:
        pass  # unreadable existing file: the overwrite proceeds and is logged by the writer
    _write_env_file(str(path), rendered)
    export_local_workspace_env(composed)
    if is_windows():
        try:
            _harden_windows_config_acl(path)
        except LauncherConfigError:
            # Fail closed: a hardening failure must never leave the freshly
            # written credential-bearing config on disk with its inherited
            # DACL. Mirror secrets_file/evidence_key and unlink the file.
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
            raise
    return path


def _harden_windows_config_acl(path: Path) -> None:
    """Replace config.env's inherited Windows DACL with an owner-only one.

    0600 mode bits are a no-op on Windows; config.env embeds the bundled
    Postgres/Redis credentials in its URLs, so an inherited DACL would expose
    them to any local principal that can read the data dir. Fails closed.
    """
    from farna.launcher import win_acl

    try:
        win_acl.harden_owner_only(path)
    except win_acl.WindowsAclError as exc:
        raise LauncherConfigError(f"could not enforce an owner-only Windows ACL on {path}: {exc}") from exc


def export_analytics_env(composed: dict[str, str]) -> None:
    """Export the RESOLVED product-analytics settings to ``os.environ`` (FAR-2747).

    config.env reaches ``Settings`` through the pinned dotenv, but two consumers
    never read it that way: ``core.product_analytics.consent`` resolves the ON
    switch from ``os.environ`` only, and the SAQ workers are separate processes
    that receive a copy of the launcher's environment (they never pin the
    dotenv, and the at-head boot path skips the migration whose env-file load
    would incidentally populate it). Exporting the values this module already
    resolved keeps the API and the dump worker on one answer on every boot, not
    only the first. Absent or blank settings are never exported - absence is the
    off state.
    """
    for key in (ANALYTICS_ENDPOINT_URL_KEY, ANALYTICS_INSTANCE_SECRET_KEY, ANALYTICS_ENABLED_KEY):
        value = composed.get(key)
        if value:
            os.environ[key] = value


class LauncherConfigSource:
    """pydantic-settings source: env > state.json(+secrets) > defaults.

    ``__call__`` returns ONLY the composed keys whose environment variable
    is not already set (the env wins; the init-kwargs layer this dict feeds
    outranks the env source, so the filtering is what preserves the
    priority). The app/system URL pair is treated as a SET: when the
    operator overrides ``DATABASE_URL``, the system URL is derived FROM THE
    OPERATOR'S URL instead of injecting the bundled one — deriving or
    overriding both together is the only way the pair can never split
    across two different Postgres instances (app on the operator's DB,
    system still pointing at bundled Postgres).
    """

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir

    def __call__(self) -> dict[str, Any]:
        state, secrets = load_launcher_config_inputs(self.data_dir)
        composed = compose_config(state, secrets)
        operator_database_url = os.environ.get("DATABASE_URL")
        operator_system_url = os.environ.get("FARNA_CONTROL_SYSTEM_DATABASE_URL")
        derived_system = _derive_operator_system_url(operator_database_url, operator_system_url)
        resolved: dict[str, Any] = {}
        for env_name, field_name in _COMPOSED_FIELDS.items():
            value = _resolve_composed_field(
                env_name,
                composed,
                operator_database_url=operator_database_url,
                derived_system=derived_system,
            )
            if value:  # falsy-omission: a blank derived/composed value is never injected
                resolved[field_name] = value
        return resolved


def _derive_operator_system_url(
    operator_database_url: str | None,
    operator_system_url: str | None,
) -> str | None:
    """Derive the system URL from the operator's app URL when only that is set."""
    if operator_database_url is not None and not operator_system_url:
        # derive_system_database_url returns '' for a password-free URL —
        # that must be OMITTED (the caller falls back to farna_control_app), never
        # written through as a blank system URL.
        return derive_system_database_url(operator_database_url) or None
    return None


def _resolve_composed_field(
    env_name: str,
    composed: dict[str, str],
    *,
    operator_database_url: str | None,
    derived_system: str | None,
) -> str | None:
    """Return the composed value for one field, or None when it must not be set.

    Handles the operator-override cases: the operator's app URL wins, and the
    system URL is derived from the operator's URL so the pair stays on one
    Postgres instance.
    """
    if env_name == "DATABASE_URL" and operator_database_url:
        # The operator's URL wins for the app; the system URL is handled by
        # the branch below (derived from the operator's URL so the pair stays
        # on one Postgres instance).
        return None
    if env_name == "FARNA_CONTROL_SYSTEM_DATABASE_URL" and operator_database_url:
        return derived_system
    value = composed.get(env_name, "")
    if not value:
        return None
    if os.environ.get(env_name):
        return None  # the operator's environment variable wins
    return value
