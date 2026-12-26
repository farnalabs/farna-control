"""FAR-2564: every env name a native shim SETS must be a name Python READS.

Third occurrence of one drift class. The rebrand moved the readers onto the
``FARNA_CONTROL_`` prefix but left the native launcher shims exporting a
pre-rebrand name, and a launcher export nothing reads is silent:
the value is dropped and the app falls back to its default.

* FAR-2554 — the pre-rebrand bin-dir name: the resolver never saw the bin dir,
  so first boot looked in ``<sys.prefix>/bundled/bin`` and failed.
* FAR-2561 — the app database name: the API connected to a database first
  boot never created.
* FAR-2564 — the pre-rebrand SPA-serving spelling: ``main.py`` read the
  canonical ``FARNA_CONTROL_SERVE_SPA`` / ``FARNA_CONTROL_FRONTEND_DIST``, kept
  the API mount at ``/``, and the installed app answered the SPA's root URL with API
  JSON (release recut 44261486386,
  ``spa_root_html=FAILED``). The macOS shim exported the pre-rebrand spelling;
  the Linux bundle launcher exported NEITHER name, so the shipped
  ``linux-amd64`` bundle had the same symptom with no drift to blame — a
  missing half of the contract is invisible to a "sets a name nobody reads"
  guard alone. That is why the Linux launcher's SPA exports are now asserted
  by name AND value below.

Each fix closed one pair. This guard closes the class: it derives the set of
names the real shims SET and the set the real Python code READS, then fails on
any name a shim exports that nothing consumes. Adding a new shim variable, or
deleting a Python read, breaks it.

Only names in the project namespace (``FARNA_CONTROL_``) are compared: OS names
such as ``PATH``/``PYTHONPATH``/``TEMP`` are infrastructure, not product
configuration.

One exempt class, explicit and required to state a reason: the **shell-only
installer surface** — a name ``install.sh`` exports for shell integrations with
no Python consumer (and none wanted). A name outside ``FARNA_CONTROL_*`` is
never exempt: there is one namespace, so a stale export is a violation by
definition.
"""

from __future__ import annotations

import ast
import os
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from farna.launcher import upgrade as upgrade_module
from tests.helpers.env_prefixes import retired_env_name

REPO_ROOT = Path(__file__).resolve().parents[4]

# The project namespace. The canonical side is listed first deliberately.
_NAMESPACED = r"(?:FARNA_CONTROL|MODULO)_[A-Z0-9_]+"

_MACOS_BUNDLE = "scripts/macos/build-native-bundle.sh"
_WINDOWS_LAUNCHER = "scripts/windows/modulo-launcher.c"
_LINUX_BUNDLE = ".github/workflows/bundle-release.yml"
_LINUX_INSTALLER = "scripts/install.sh"

PYTHON_SOURCE_DIR = "backend/src"
SETTINGS_MODULE = f"{PYTHON_SOURCE_DIR}/farna/settings.py"

#: Shim-set names that legitimately have no Python reader. EVERY entry states
#: why; the guard fails when an entry is no longer set anywhere (a stale entry
#: would hide the next drift).
_ALLOWED_UNREAD_SHIM_NAMES: dict[str, str] = {
    "FARNA_CONTROL_BIN_DIR": ("install.sh's shim-directory export, written into the generated activation file (env.sh) for shell integrations. It is a shell install-path input: no Python code consumes it and none should, so there is nothing to rename and no reader to add."),
}


def _text(relative_path: str) -> str:
    path = REPO_ROOT / relative_path
    assert path.is_file(), relative_path
    return path.read_text(encoding="utf-8")


def _macos_launcher_source(bundle_script: str) -> str:
    """The ``launcher.c`` heredoc body exactly as the bundle build compiles it."""
    lines = bundle_script.splitlines()
    opener = next(line for line in lines if "launcher.c" in line and "<<'EOF'" in line)
    start = bundle_script.index(opener) + len(opener) + 1
    end = bundle_script.index("\nEOF\n", start)
    return bundle_script[start:end] + "\n"


def _linux_launcher_source(workflow: str) -> str:
    """The ``launcher`` heredoc body exactly as the Linux bundle ships it.

    The heredoc lives inside a YAML block scalar, so every body line carries
    that scalar's indentation (and the terminator is indented too). Strip the
    common prefix the YAML block indicator removes before the shell runs, so
    the result is the file written to ``$BUNDLE/launcher``.
    """
    match = re.search(r"<<'LAUNCHER'\n(?P<body>.*?)\n[ \t]*LAUNCHER[ \t]*\n", workflow, re.DOTALL)
    assert match is not None, "launcher heredoc not found"
    lines = match.group("body").splitlines()
    indents = [len(line) - len(line.lstrip(" ")) for line in lines if line.strip()]
    assert indents, "launcher heredoc body is empty"
    strip = min(indents)
    return "\n".join(line[strip:] for line in lines) + "\n"


def _names_set_by_macos_launcher(text: str) -> set[str]:
    """``setenv("NAME", ...)`` inside the launcher the build compiles."""
    return set(re.findall(rf'setenv\("({_NAMESPACED})"', _macos_launcher_source(text)))


def _names_set_by_windows_launcher(text: str) -> set[str]:
    """Wide-string literals the launcher writes into the child environment.

    The inherited-allowlist entries are also ``L"..."`` literals, but they are
    OS names outside the project namespace, so the pattern's namespace filter
    keeps them out.
    """
    return set(re.findall(rf'L"({_NAMESPACED})"', text))


def _names_exported_by_linux_bundle(text: str) -> set[str]:
    """``export NAME=`` lines in the bundle launcher wrapper heredoc."""
    return set(re.findall(rf"^\s*export\s+({_NAMESPACED})=", text, re.MULTILINE))


def _names_set_by_linux_installer(text: str) -> set[str]:
    """Names install.sh puts into an environment.

    Two shapes: the ``export`` lines (including the ones it bakes into the
    generated activation file) and the command-scoped assignments it prefixes
    onto a helper invocation.
    """
    exported = set(re.findall(rf"^\s*export\s+({_NAMESPACED})=", text, re.MULTILINE))
    command_scoped = set(re.findall(rf"^\s+({_NAMESPACED})=", text, re.MULTILINE))
    return exported | command_scoped


_SHIM_EXTRACTORS: dict[str, Callable[[str], set[str]]] = {
    _MACOS_BUNDLE: _names_set_by_macos_launcher,
    _WINDOWS_LAUNCHER: _names_set_by_windows_launcher,
    _LINUX_BUNDLE: _names_exported_by_linux_bundle,
    _LINUX_INSTALLER: _names_set_by_linux_installer,
}

# Python read shapes: a literal passed to an env lookup, a module-level
# ``*_ENV`` constant whose value is a namespaced name AND which is consumed by
# an env lookup somewhere in the source tree, or a pydantic ``Field`` alias
# consumed by ``pydantic-settings``.
_LITERAL_READ_PATTERNS: tuple[str, ...] = (
    rf'os\.environ\.get\(\s*"({_NAMESPACED})"',
    rf'os\.environ\[\s*"({_NAMESPACED})"\s*\]',
    rf'os\.getenv\(\s*"({_NAMESPACED})"',
)


# A declaration alone is NOT a read: the constant must be consumed by a lookup
# (that is what a "read" means here, and it is what the drift removed).
_ENV_CONSTANT_PATTERN = rf'^\s*(?P<ident>[A-Za-z_][A-Za-z0-9_]*_ENV)\s*(?::[^=\n]+)?=\s*"(?P<name>{_NAMESPACED})"'


def _has_consuming_reference(identifier: str, corpus: str) -> bool:
    ident = re.escape(identifier)
    patterns = (
        rf"\.get\(\s*{ident}\b",
        rf"\.pop\(\s*{ident}\b",
        rf"\.setdefault\(\s*{ident}\b",
        rf"os\.getenv\(\s*{ident}\b",
        rf"environ\[\s*{ident}\s*\]",
        # The shared registry's reader (FAR-2563): ``read_env(source, IDENT)``
        # takes the canonical name then each registered legacy alias, so a name
        # consumed this way is read exactly like an ``os.environ`` lookup.
        rf"read_env\(\s*[^,()]+,\s*{ident}\b",
    )
    return any(re.search(pattern, corpus) for pattern in patterns)


def _registry_bindings() -> dict[str, str]:
    """The registry's own constants, as ``identifier -> env name``."""
    from farna.launcher import env_contract

    return {name: value for name, value in vars(env_contract).items() if isinstance(value, str) and re.fullmatch(_NAMESPACED, value)}


def _registry_aliases(text: str, bindings: Mapping[str, str]) -> dict[str, str]:
    """Identifiers in ``text`` bound to a registry constant (directly or one hop).

    A reader may take the name from the registry (``from ...env_contract import
    SERVE_SPA_ENV``) and alias it locally (``_SERVE_SPA_ENV = SERVE_SPA_ENV``),
    which is how ``farna.api.main`` reads the SPA pair. Only a module that
    imports the registry is resolved, so an unrelated same-named identifier in
    another file cannot be mistaken for it.
    """
    if "env_contract" not in text:
        return {}
    resolved = {name: value for name, value in bindings.items() if re.search(rf"\b{re.escape(name)}\b", text)}
    for identifier, source in re.findall(
        r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*(?::[^=\n]+)?=\s*([A-Za-z_][A-Za-z0-9_]*)\s*$",
        text,
        re.MULTILINE,
    ):
        if source in resolved:
            resolved[identifier] = resolved[source]
    return resolved


def shim_set_names() -> dict[str, set[str]]:
    """Every namespaced env name each real shim file sets, per file."""
    return {relative_path: extractor(_text(relative_path)) for relative_path, extractor in _SHIM_EXTRACTORS.items()}


def _settings_alias_names() -> set[str]:
    """Env names ``farna.settings`` declares as a ``Field`` alias.

    ``Field(..., validation_alias="FARNA_CONTROL_...")`` IS a read: pydantic-
    settings resolves that alias from the environment when the settings object
    is constructed. The literal and registry extractors above model an
    ``os.environ`` lookup only, so without this a shim that sets a knob the
    settings class genuinely consumes - the FAR-3080 first-run setup flag - is
    reported as unread and fails the guard for the wrong reason.
    """
    tree = ast.parse(_text(SETTINGS_MODULE))
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_field = (isinstance(func, ast.Attribute) and func.attr == "Field") or (isinstance(func, ast.Name) and func.id == "Field")
        if not is_field:
            continue
        for keyword in node.keywords:
            if keyword.arg not in {"alias", "validation_alias"}:
                continue
            if not isinstance(keyword.value, ast.Constant) or not isinstance(keyword.value.value, str):
                continue
            if re.fullmatch(_NAMESPACED, keyword.value.value):
                names.add(keyword.value.value)
    return names


def python_read_names() -> set[str]:
    """Every namespaced env name the real Python sources read."""
    sources = [path.read_text(encoding="utf-8") for path in sorted((REPO_ROOT / PYTHON_SOURCE_DIR).rglob("*.py"))]
    assert sources, f"no Python sources found under {PYTHON_SOURCE_DIR}"
    corpus = "\n".join(sources)
    registry = _registry_bindings()
    reads: set[str] = set()
    for text in sources:
        for pattern in _LITERAL_READ_PATTERNS:
            reads |= set(re.findall(pattern, text))
        for identifier, name in re.findall(_ENV_CONSTANT_PATTERN, text, re.MULTILINE):
            if _has_consuming_reference(identifier, corpus):
                reads.add(name)
        for identifier, name in _registry_aliases(text, registry).items():
            if _has_consuming_reference(identifier, corpus):
                reads.add(name)
    reads |= _settings_alias_names()
    return reads


def contract_violations(
    shim_names: Mapping[str, set[str]],
    python_reads: set[str],
    allowed: Mapping[str, str] = _ALLOWED_UNREAD_SHIM_NAMES,
) -> list[str]:
    """Every name a shim sets that Python does not read, unless exempted."""
    violations: list[str] = []
    set_anywhere = set().union(*shim_names.values()) if shim_names else set()
    for relative_path, names in shim_names.items():
        for name in sorted(names):
            if not name.startswith("FARNA_CONTROL_"):
                violations.append(f"{relative_path} sets {name!r}: the only service-contract namespace is FARNA_CONTROL_")
                continue
            if name not in python_reads and name not in allowed:
                violations.append(f"{relative_path} sets {name!r} but no Python code reads it")
    for name in sorted(allowed):
        if name not in set_anywhere:
            violations.append(f"allowlist entry {name!r} is stale: no shim sets it any more")
    return violations


# ---------------------------------------------------------------------------
# The guard itself
# ---------------------------------------------------------------------------


def test_every_shim_env_name_is_read_by_python() -> None:
    """No shim may set a name the application never reads."""
    violations = contract_violations(shim_set_names(), python_read_names())

    assert not violations, "\n".join(violations)


def test_shim_extractors_find_the_shipped_names() -> None:
    """Anti-vacuity: each extractor parses its real file, and the SPA pair is fixed.

    Without this, an extractor that silently matched nothing would let the
    guard pass while proving nothing.
    """
    sets = shim_set_names()

    assert sets[_MACOS_BUNDLE] == {
        "FARNA_CONTROL_BUNDLED_BIN_DIR",
        "FARNA_CONTROL_FRONTEND_DIST",
        "FARNA_CONTROL_INSTALL_ROOT",
        "FARNA_CONTROL_SERVE_SPA",
    }
    # FAR-2563: the Windows launcher sets the SPA pair too (a new capability -
    # before it, Windows exported no SPA name at all and never mounted the SPA).
    # FAR-3085: the first-run setup flag is deliberately NOT set by any shim -
    # it is composed into config.env by config_source so an operator's value
    # wins (see test_bundle_launchers_do_not_hard_lock_first_run_setup below).
    # FAR-3537: the launcher also forwards the explicit operator-safe
    # FARNA_CONTROL_* settings from the launching process (never arbitrary env).
    assert sets[_WINDOWS_LAUNCHER] == {
        "FARNA_CONTROL_BUNDLED_BIN_DIR",
        "FARNA_CONTROL_FRONTEND_DIST",
        "FARNA_CONTROL_INSTALL_ROOT",
        "FARNA_CONTROL_SERVE_SPA",
        "FARNA_CONTROL_LOG_LEVEL",
        "FARNA_CONTROL_SLOW_CALLBACK_WARN_MS",
        "FARNA_CONTROL_ENV",
        "FARNA_CONTROL_HEALTH_TIMEOUT_SECONDS",
        "FARNA_CONTROL_HEALTH_DB_TIMEOUT_SECONDS",
        "FARNA_CONTROL_HEALTH_REDIS_TIMEOUT_SECONDS",
        "FARNA_CONTROL_HEALTH_CHECKPOINTER_TIMEOUT_SECONDS",
        "FARNA_CONTROL_HEALTH_MIGRATIONS_TIMEOUT_SECONDS",
        "FARNA_CONTROL_HEALTH_DB_HYGIENE_TIMEOUT_SECONDS",
        "FARNA_CONTROL_HEALTH_DB_HYGIENE_MIN_DEAD_TUPLES",
        "FARNA_CONTROL_HEALTH_DB_HYGIENE_DEAD_RATIO",
        "FARNA_CONTROL_WS_TOKEN_TTL_SECONDS",
        "FARNA_CONTROL_ACCESS_TOKEN_MINUTES",
        "FARNA_CONTROL_REFRESH_TOKEN_TTL_HOURS",
        "FARNA_CONTROL_SSE_ZOMBIE_TIMEOUT_SECONDS",
        "FARNA_CONTROL_AUTH_RATE_LIMIT_ENABLED",
        "FARNA_CONTROL_AUTH_MAX_ATTEMPTS",
        "FARNA_CONTROL_AUTH_WINDOW_SECONDS",
        "FARNA_CONTROL_TELEMETRY_ENABLED",
        "FARNA_CONTROL_OTLP_TRACES_ENDPOINT",
        "FARNA_CONTROL_OTEL_SERVICE_NAME",
    }
    # FAR-3085: the Linux bundle launcher serves the SPA and states its install
    # root. It must NOT export the first-run setup flag: the launcher opts the
    # bundle in via config.env, and a process export would outrank a persisted
    # or operator-supplied value.
    assert sets[_LINUX_BUNDLE] == {
        "FARNA_CONTROL_BUNDLED_BIN_DIR",
        "FARNA_CONTROL_FRONTEND_DIST",
        "FARNA_CONTROL_INSTALL_ROOT",
        "FARNA_CONTROL_SERVE_SPA",
    }
    assert sets[_LINUX_INSTALLER] == {
        "FARNA_CONTROL_BIN_DIR",
        "FARNA_CONTROL_BUNDLED_BIN_DIR",
        "FARNA_CONTROL_INSTALL_ROOT",
        "FARNA_CONTROL_LOCAL_WORKSPACE_DIR",
    }


def test_linux_launcher_serves_the_bundled_spa() -> None:
    """The Linux bundle launcher must export the SPA contract, by name and value.

    FAR-2564 gap: the shipped ``linux-amd64`` launcher exported ``PATH`` /
    ``PYTHONPATH`` / ``FARNA_CONTROL_BUNDLED_BIN_DIR`` and NO SPA variables,
    even though the bundle ships ``frontend-dist``. ``farna.api.main`` then kept
    the API mount at ``/`` and the web UI never loaded. A set-membership check
    alone would still pass if the VALUE pointed at a directory nothing stages,
    so pin the exact export lines and prove they agree with the staging step.
    """
    workflow = _text(_LINUX_BUNDLE)
    launcher = _linux_launcher_source(workflow)

    assert "export FARNA_CONTROL_SERVE_SPA=1\n" in launcher
    assert 'export FARNA_CONTROL_FRONTEND_DIST="$BUNDLE_ROOT/frontend-dist"\n' in launcher

    # The comment must keep naming the Python reader and the symptom, so the
    # next reader can find the consumer without re-deriving it.
    assert "farna.api.main" in launcher
    assert "_SERVE_SPA_ENV" in launcher
    assert "_FRONTEND_DIST_ENV" in launcher

    # The exported path must be the directory the assembly step actually
    # stages, not merely a relative name that looks right.
    staged = re.search(r'mkdir -p "\$BUNDLE/(?P<dir>[^"]+)"\n\s*cp -a dist/\. "\$BUNDLE/(?P=dir)/"', workflow)
    assert staged is not None, "frontend dist staging step not found"
    exported = re.search(r'export FARNA_CONTROL_FRONTEND_DIST="\$BUNDLE_ROOT/(?P<dir>[^"]+)"', launcher)
    assert exported is not None, launcher

    assert exported.group("dir") == staged.group("dir")


def test_bundle_launchers_do_not_hard_lock_first_run_setup() -> None:
    """The first-run setup flag is a default, not a lock - no shim may force it.

    FAR-3085 originally had every bundle launcher export
    ``FARNA_CONTROL_FIRST_RUN_SETUP=1``. That is a hard lock, not a default:
    ``farna.launcher.config_source.resolve_pinned_runtime_keys`` applies the
    process environment ABOVE the persisted ``config.env`` value, so the export
    re-enabled /setup on the next boot even after an operator set it to 0 - and
    ``write_pinned_env_file`` then rewrote ``config.env`` back to 1. The launcher
    opts the bundle in by composing the value into ``config.env`` instead
    (``compose_config``), which leaves an operator's persisted or exported value
    winning. Assert the flag appears in no shim, and that the composed default
    still exists so a fresh install keeps its in-browser bootstrap.
    """
    from farna.launcher.config_source import compose_config
    from farna.launcher.env_contract import FIRST_RUN_SETUP_ENV
    from farna.launcher.secrets_file import LauncherSecrets
    from farna.launcher.state import LauncherState

    sets = shim_set_names()
    hard_locked = {relative_path: names for relative_path, names in sets.items() if FIRST_RUN_SETUP_ENV in names}

    assert not hard_locked, f"bundle launchers hard-lock {FIRST_RUN_SETUP_ENV}: {sorted(hard_locked)}"

    # The default must still come from the launcher - via config.env, not a
    # process export - or a fresh native install loses its documented /setup.
    composed = compose_config(
        LauncherState(postgres_port=15432, redis_port=16379, api_port=18000),
        LauncherSecrets(postgres_password="pg-pw", redis_password="redis-pw", state_hmac_key=bytes(range(32))),
    )
    assert composed[FIRST_RUN_SETUP_ENV] == "1"


#: install.sh's own default install root: the per-user ``${HOME}/...`` tail of
#: its INSTALL_ROOT line (after the FARNA_CONTROL_ env override), so
#: ``~/.local/opt/farna-control`` stays the single answer. FAR-2589 wrapped the
#: assignment in ``absolute_from_invocation`` (the installer anchors a relative
#: path at the invocation directory before ``cd /``), so the pin expects that
#: wrapper too: an unwrapped default would silently reintroduce the
#: cwd-relative root the fix removed.
_INSTALLER_ROOT_DEFAULT_RE = re.compile(
    r'^INSTALL_ROOT="\$\(absolute_from_invocation "'
    r'.*:-\$\{HOME\}/(?P<root>[^}"]+)\}"\)"$',
    re.MULTILINE,
)


def test_default_install_root_is_the_installer_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """FAR-2571: the resolver's default MUST be install.sh's default.

    ``farna-control upgrade`` with no ``--install-root`` resolves
    ``default_install_root()``. It was left on the pre-rebrand
    ``~/.local/opt/modulo`` while the installer wrote
    ``~/.local/opt/farna-control``, so an upgrade on a current install died with
    "no native install to upgrade". The shims now export the root explicitly,
    but any invocation that reaches the resolver without that export still has
    to land on the same path - so pin the two defaults together instead of
    trusting them to stay in step by convention.
    """
    monkeypatch.delenv("FARNA_CONTROL_INSTALL_ROOT", raising=False)

    match = _INSTALLER_ROOT_DEFAULT_RE.search(_text(_LINUX_INSTALLER))
    assert match is not None, "install.sh's INSTALL_ROOT default line changed shape; re-derive this pin"

    expected = Path.home().joinpath(*match.group("root").split("/"))

    assert upgrade_module.default_install_root() == expected


def _posix_shell() -> str | None:
    if os.name == "nt":
        for candidate in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files\Git\usr\bin\sh.exe"):
            if Path(candidate).is_file():
                return candidate
    found = shutil.which("sh") or shutil.which("bash")
    if found and "system32" in found.lower():
        return None
    return found


def test_linux_launcher_invoked_through_the_current_symlink_resolves_the_install_root(tmp_path: Path) -> None:
    """FAR-3318 Critical 2: `<root>/current/launcher` resolves the right root."""
    shell = _posix_shell()
    if shell is None:
        pytest.skip("a POSIX shell is required to execute the generated launcher")
    launcher = _linux_launcher_source(_text(_LINUX_BUNDLE))
    prefix: list[str] = []
    for line in launcher.splitlines():
        prefix.append(line)
        if line.startswith("export FARNA_CONTROL_INSTALL_ROOT="):
            break
    assert prefix[-1].startswith("export FARNA_CONTROL_INSTALL_ROOT=")

    install_root = tmp_path / "install-root"
    version_dir = install_root / "versions" / "1.2.0"
    version_dir.mkdir(parents=True)
    script_path = version_dir / "launcher"
    script_path.write_text(
        "\n".join(prefix)
        + "\n# Compare inside the shell so the assertion is in the shell's own path"
        + "\n# namespace (Git bash on Windows reports pwd -P in its own mount form)."
        + '\nexpected_bundle="$(CDPATH= cd -P -- "$1" && pwd -P)"'
        + '\nexpected_root="$(CDPATH= cd -P -- "$2" && pwd -P)"'
        + '\nif [ "$BUNDLE_ROOT" != "$expected_bundle" ]; then echo "BUNDLE_ROOT=$BUNDLE_ROOT expected=$expected_bundle" >&2; exit 1; fi'
        + '\nif [ "$FARNA_CONTROL_INSTALL_ROOT" != "$expected_root" ]; then echo "INSTALL_ROOT=$FARNA_CONTROL_INSTALL_ROOT expected=$expected_root" >&2; exit 1; fi'
        + '\necho "launcher-root-ok"'
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    current = install_root / "current"
    try:
        current.symlink_to(Path("versions/1.2.0"), target_is_directory=True)
    except OSError:
        pytest.skip("this host cannot create directory symlinks")
    invoked = current / "launcher"
    assert invoked.as_posix().startswith(install_root.as_posix() + "/current/launcher")
    env = {key: value for key, value in os.environ.items() if key != "FARNA_CONTROL_INSTALL_ROOT"}
    result = subprocess.run(  # noqa: S603 - fixed shell executable and a test-controlled script path
        [shell, invoked.as_posix(), version_dir.as_posix(), install_root.as_posix()],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
        env=env,
    )
    assert result.returncode == 0, result.stderr
    assert "launcher-root-ok" in result.stdout


def test_both_native_entrypoints_export_the_install_root() -> None:
    """FAR-2571: the PATH shim AND the bundle launcher state the root.

    The shim knows the root it was generated for and exports it verbatim; the
    bundle launcher derives it from its own location (it sits at
    ``<root>/versions/<version>/launcher``, so the root is two levels up) and
    must not clobber an explicit value. Set membership alone would pass for a
    launcher that computed the wrong directory, so the derivation and its
    ``:-`` fallback are pinned as well.
    """
    launcher = _linux_launcher_source(_text(_LINUX_BUNDLE))

    # Physical symlink resolution (`cd -P` / `pwd -P`): invoked as
    # `<root>/current/launcher`, $0 is the `current` symlink, so a logical
    # `pwd` would derive <root>/current and take `../..` to the PARENT of
    # <root>. -P resolves to <root>/versions/<version>, so ../.. is <root>.
    assert 'BUNDLE_ROOT=$(CDPATH= cd -P -- "$launcher_dir" && pwd -P)\n' in launcher
    assert 'export FARNA_CONTROL_INSTALL_ROOT="${FARNA_CONTROL_INSTALL_ROOT:-$(CDPATH= cd -P -- "$BUNDLE_ROOT/../.." && pwd -P)}"\n' in launcher

    installer = _text(_LINUX_INSTALLER)
    _, _, after_shim = installer.partition('shim="${BIN_DIR}/farna-control"')
    assert after_shim, "install.sh no longer generates the farna-control shim where this test expects"
    shim_source = after_shim.partition('chmod 755 "${shim}"')[0]

    assert 'export FARNA_CONTROL_INSTALL_ROOT="${INSTALL_ROOT}"' in shim_source
    # The shim still forwards argv: an install-time-expanded $@ silently drops
    # every argument, so the literal form is part of the same contract.
    assert 'exec "${INSTALL_ROOT}/current/launcher" "\\$@"' in shim_source


def test_python_read_extractor_sees_the_spa_seam() -> None:
    """The SPA seam is a consumed constant, so pin that read shape.

    ``main.py`` takes its two env names from the shared registry
    (``farna.launcher.env_contract``) and consumes them through ``read_env``
    rather than an inline ``os.environ`` literal; an extractor that understood
    only literals (or only a ``.get`` on a local literal constant) would report
    the seam as unread. FAR-2563 moved the names into the registry precisely so
    the legacy spelling is read too.
    """
    reads = python_read_names()

    assert "FARNA_CONTROL_SERVE_SPA" in reads
    assert "FARNA_CONTROL_FRONTEND_DIST" in reads
    assert "FARNA_CONTROL_BUNDLED_BIN_DIR" in reads
    assert "FARNA_CONTROL_INSTALL_ROOT" in reads


# ---------------------------------------------------------------------------
# Mutation tests: prove the guard fails on the shapes it exists to catch.
# These feed the pure guard EXPLICIT inputs, so they pin the rule itself and do
# not depend on the shipped tree.
# ---------------------------------------------------------------------------

_SPA_NAMES = {"FARNA_CONTROL_FRONTEND_DIST", "FARNA_CONTROL_SERVE_SPA"}


def test_guard_rejects_a_pre_rebrand_spa_export() -> None:
    """The exact FAR-2564 defect: the launcher exports a pre-rebrand name."""
    stale = retired_env_name("SERVE_SPA")
    shim_sets = {_MACOS_BUNDLE: {stale, "FARNA_CONTROL_FRONTEND_DIST"}}

    violations = contract_violations(shim_sets, _SPA_NAMES)

    assert any(stale in violation for violation in violations)


def test_guard_rejects_a_new_shim_variable_python_does_not_read() -> None:
    """A brand-new export with no reader must not ship silently."""
    shim_sets = {_WINDOWS_LAUNCHER: {"FARNA_CONTROL_UNREAD_EXPERIMENT"}}

    violations = contract_violations(shim_sets, _SPA_NAMES)

    assert any("FARNA_CONTROL_UNREAD_EXPERIMENT" in violation for violation in violations)


def test_guard_rejects_a_removed_python_read() -> None:
    """Deleting the read side re-creates the drift for the remaining export."""
    reads = _SPA_NAMES - {"FARNA_CONTROL_FRONTEND_DIST"}
    shim_sets = {_MACOS_BUNDLE: set(_SPA_NAMES)}

    violations = contract_violations(shim_sets, reads)

    assert any("FARNA_CONTROL_FRONTEND_DIST" in violation for violation in violations)


def test_guard_rejects_a_stale_allowlist_entry() -> None:
    """An exemption that no longer matches anything hides the next drift."""
    allowed = dict(_ALLOWED_UNREAD_SHIM_NAMES)
    allowed["FARNA_CONTROL_GONE_AWAY"] = "a stale exemption"

    violations = contract_violations({_MACOS_BUNDLE: set(_SPA_NAMES)}, _SPA_NAMES, allowed)

    assert any("FARNA_CONTROL_GONE_AWAY" in violation for violation in violations)


def test_guard_rejects_a_pre_rebrand_name_even_when_allowlisted() -> None:
    """The allowlist is for unread shell-only names, never for a stale prefix."""
    stale = retired_env_name("BIN_DIR")
    allowed = {stale: "attempted exemption"}
    shim_sets = {_LINUX_INSTALLER: {stale}}

    violations = contract_violations(shim_sets, set(), allowed)

    assert any(stale in violation for violation in violations)
