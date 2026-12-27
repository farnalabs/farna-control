"""Parity tests for the standalone ``farna-verifier`` distribution (FAR-3264).

The distribution is only trustworthy while it ships the canonical verifier
unchanged and while its version tracks the verifier's own ``TOOL_VERSION``, so
these tests pin both, plus the dependency and entry-point contract.
"""

from __future__ import annotations

import ast
import hashlib
import importlib
import re
import sys
import tomllib
from collections.abc import Callable, Iterator
from pathlib import Path
from types import ModuleType

import pytest


def _find_repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / "packaging" / "farna-verifier" / "pyproject.toml").exists():
            return parent
    raise RuntimeError("Could not find repo root (packaging/farna-verifier/pyproject.toml)")


REPO_ROOT = _find_repo_root()
PACKAGE_ROOT = REPO_ROOT / "packaging" / "farna-verifier"
PACKAGE_PYPROJECT = PACKAGE_ROOT / "pyproject.toml"
SYNC_SCRIPT = PACKAGE_ROOT / "sync_verify_script.py"
CANONICAL_SCRIPT = REPO_ROOT / "scripts" / "verify_evidence_pack.py"
SHIPPED_MODULE = PACKAGE_ROOT / "src" / "farna_verifier" / "_verify.py"


def _load_toml(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _requirement_name(dependency: str) -> str:
    name = re.split(r"[<>=!~;\[\] ]", dependency.strip(), maxsplit=1)[0]
    return name.lower().replace("_", "-")


def _clear_package_modules() -> None:
    for name in [module for module in sys.modules if module == "farna_verifier" or module.startswith("farna_verifier.")]:
        del sys.modules[name]


@pytest.fixture
def package_import() -> Iterator[Callable[[str], ModuleType]]:
    """Import the package from ``packaging/farna-verifier/src`` (it is not installed)."""
    source_root = str(PACKAGE_ROOT / "src")
    sys.path.insert(0, source_root)
    _clear_package_modules()
    try:
        yield importlib.import_module
    finally:
        sys.path.remove(source_root)
        _clear_package_modules()


def test_shipped_verifier_is_byte_identical_to_the_canonical_script() -> None:
    canonical = CANONICAL_SCRIPT.read_bytes()
    shipped = SHIPPED_MODULE.read_bytes()
    sync_script = SYNC_SCRIPT.relative_to(REPO_ROOT).as_posix()
    assert shipped == canonical, f"packaging/farna-verifier/src/farna_verifier/_verify.py is not byte-identical to scripts/verify_evidence_pack.py (shipped sha256={_sha256(shipped)}, canonical sha256={_sha256(canonical)}). Fix: run `python {sync_script}` and commit the regenerated copy."


def _canonical_tool_version() -> str:
    tree = ast.parse(CANONICAL_SCRIPT.read_text(encoding="utf-8"), filename=str(CANONICAL_SCRIPT))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            targets = [target.id for target in node.targets if isinstance(target, ast.Name)]
            if "TOOL_VERSION" in targets:
                value = ast.literal_eval(node.value)
                if not isinstance(value, str):
                    raise AssertionError(f"scripts/verify_evidence_pack.py TOOL_VERSION must be a string, got {type(value).__name__}")
                return value
    raise AssertionError("scripts/verify_evidence_pack.py defines no top-level TOOL_VERSION literal")


def test_package_version_tracks_the_verifier_tool_version(package_import: Callable[[str], ModuleType]) -> None:
    tool_version = _canonical_tool_version()
    package_version = _load_toml(PACKAGE_PYPROJECT)["project"]["version"]
    assert package_version == tool_version, f"packaging/farna-verifier/pyproject.toml declares version {package_version!r} but the verifier's TOOL_VERSION is {tool_version!r}; update packaging/farna-verifier/pyproject.toml"
    module = package_import("farna_verifier")
    assert module.__version__ == tool_version, f"packaging/farna-verifier/src/farna_verifier/__init__.py declares __version__ {module.__version__!r} but the verifier's TOOL_VERSION is {tool_version!r}"


def test_only_runtime_dependency_is_cryptography() -> None:
    project = _load_toml(PACKAGE_PYPROJECT)["project"]
    dependencies = project["dependencies"]
    assert len(dependencies) == 1, f"the distribution must declare exactly one runtime dependency (cryptography); it declares {dependencies!r}"
    assert _requirement_name(dependencies[0]) == "cryptography"
    assert not project.get("optional-dependencies"), f"the distribution must not declare optional dependencies; it declares {project.get('optional-dependencies')!r}"


def test_package_sources_never_import_the_product() -> None:
    offenders: list[str] = []
    for source in sorted((PACKAGE_ROOT / "src" / "farna_verifier").glob("*.py")):
        tree = ast.parse(source.read_text(encoding="utf-8"), filename=str(source))
        for node in ast.walk(tree):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module is not None:
                names = [node.module]
            offenders.extend(f"{source.relative_to(REPO_ROOT)}:{node.lineno} imports {name}" for name in names if name == "farna" or name.startswith("farna."))
    assert not offenders, "the verifier package must not import the product: " + "; ".join(offenders)


def test_console_script_entry_point_resolves_to_a_callable(package_import: Callable[[str], ModuleType]) -> None:
    scripts = _load_toml(PACKAGE_PYPROJECT)["project"]["scripts"]
    target = scripts["farna-verifier"]
    module_name, _, attribute = target.partition(":")
    assert module_name, f"the console script target {target!r} names no module"
    assert attribute, f"the console script target {target!r} names no attribute"
    module = package_import(module_name)
    entry_point = getattr(module, attribute)
    assert callable(entry_point)


def test_console_script_delegates_and_returns_the_contract_exit_code(package_import: Callable[[str], ModuleType], tmp_path: Path) -> None:
    cli = package_import("farna_verifier.cli")
    missing_pack = tmp_path / "does-not-exist.json"
    missing_key = tmp_path / "does-not-exist.pem"
    exit_code = cli.main([str(missing_pack), "--public-key", str(missing_key)])
    assert exit_code == 2, "an unreadable pack must return the unchecked exit code (2)"


def test_package_exclusion_manifest_validation_never_raises_on_non_string_items(package_import: Callable[[str], ModuleType]) -> None:
    """FAR-3424: object/array items in the exclusion lists are shape errors, not crashes.

    The shipped module carries the same ``_exclusion_manifest_errors`` as the
    canonical script; a non-string list item must be reported as a manifest
    error (the pack reads ``unchecked``) instead of raising ``TypeError`` on an
    unhashable dict/list during the overlap check.
    """
    verify = package_import("farna_verifier._verify")
    exclusion = {
        "version": "1",
        "redacted_fields": [{"field": "raw_output"}],
        "excluded_fields": [["input_payload"]],
        "redacted_event_count": 0,
        "note": verify.EXCLUSION_MANIFEST_NOTE,
    }

    errors = verify._exclusion_manifest_errors(exclusion)

    assert "manifest 'exclusion_manifest.redacted_fields' must be a list of strings" in errors
    assert "manifest 'exclusion_manifest.excluded_fields' must be a list of strings" in errors


def test_package_excluded_inventory_matches_the_platform_vocabulary(package_import: Callable[[str], ModuleType]) -> None:
    from farna.core.redaction_vocabulary import PACK_EXCLUDED_FIELDS, PACK_NEVER_EXPORTED_FIELDS

    verify = package_import("farna_verifier._verify")

    assert verify.PACK_EXCLUDED_FIELDS == PACK_EXCLUDED_FIELDS
    assert verify.PACK_NEVER_EXPORTED_FIELDS == PACK_NEVER_EXPORTED_FIELDS
