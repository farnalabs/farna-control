"""Architecture tests for the import-linter policy boundary.

Import-linter owns the module dependency graph. These tests only guard the
configuration's policy shape and exception ratchet, which are semantic rules
that import-linter does not enforce itself.
"""

from __future__ import annotations

import ast
import configparser
from pathlib import Path

CONFIG_PATH = Path(__file__).resolve().parents[2] / ".importlinter"


_EXPECTED_CONTRACTS = {
    "api-does-not-import-langgraph-directly",
    "lifecycle-is-a-neutral-leaf",
    "connectors-do-not-import-api",
    "core-does-not-import-modulo-cloud",
    "otel-bridge-is-standalone",
    "core-does-not-import-api",
    "db-does-not-import-core",
    "connectors-do-not-import-core",
    "no-concrete-runtime-provider-imports",
    "shared-utility-is-protected",
    "core-imports-no-adapters",
    "adapters-imported-only-by-composition-root",
}


def _config() -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(CONFIG_PATH)
    return parser


def test_import_linter_configuration_declares_only_known_contracts() -> None:
    parser = _config()
    contracts = {section.removeprefix("importlinter:contract:") for section in parser.sections() if section.startswith("importlinter:contract:")}
    assert contracts == _EXPECTED_CONTRACTS


def test_every_contract_exception_is_documented() -> None:
    parser = _config()
    raw_config = CONFIG_PATH.read_text()
    undocumented: list[str] = []
    sections = raw_config.split("\n[")
    raw_sections = {section.splitlines()[0].removeprefix("[").removesuffix("]"): section for section in sections if section.startswith("importlinter:contract:")}
    for section in parser.sections():
        if not section.startswith("importlinter:contract:"):
            continue
        ignored = parser.get(section, "ignore_imports", fallback="").splitlines()
        for raw_entry in ignored:
            entry = raw_entry.strip()
            if not entry or entry.startswith("#"):
                continue
            if " -> " not in entry:
                undocumented.append(f"{section}: malformed ignore entry {entry!r}")
        if ignored and "#" not in raw_sections[section]:
            undocumented.append(f"{section}: ignored imports require a nearby explanatory comment")
    assert not undocumented, "Every import-linter exception must be explicit and documented:\n" + "\n".join(undocumented)


_SRC_ROOT = Path(__file__).resolve().parents[2] / "src"


def _module_file(module: str) -> Path | None:
    direct = _SRC_ROOT / (module.replace(".", "/") + ".py")
    if direct.is_file():
        return direct
    package = _SRC_ROOT / module.replace(".", "/") / "__init__.py"
    return package if package.is_file() else None


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)
            imported.update(f"{node.module}.{alias.name}" for alias in node.names if alias.name != "*")
    return imported


def _matches_import(imported: str, target: str) -> bool:
    return imported == target or imported.startswith(target + ".") or target.startswith(imported + ".")


def test_every_ignored_import_matches_a_real_import() -> None:
    parser = _config()
    stale: list[str] = []
    for section in parser.sections():
        if not section.startswith("importlinter:contract:"):
            continue
        ignored = parser.get(section, "ignore_imports", fallback="").splitlines()
        for raw_entry in ignored:
            entry = raw_entry.strip()
            if not entry or entry.startswith("#") or " -> " not in entry:
                continue
            source, target = (part.strip() for part in entry.split(" -> ", 1))
            source_file = _module_file(source)
            if source_file is None:
                stale.append(f"{section}: {entry} (source module not found)")
                continue
            if not any(_matches_import(imported, target) for imported in _imported_modules(source_file)):
                stale.append(f"{section}: {entry} (no matching import)")
    assert not stale, "Every import-linter exception must match a real import edge:\n" + "\n".join(stale)
