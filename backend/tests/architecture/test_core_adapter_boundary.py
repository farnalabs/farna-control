"""Architecture tests for the core/adapter boundary (ARCH-01, ARCH-02).

ARCH-01: an import-linter contract forbids core modules from importing concrete
adapters and restricts adapter imports to the composition root. The negative
control builds a throwaway package against the real contract sections and proves
a forbidden import fails the contract.

ARCH-02: core binding decisions read only capability manifests and probe
results. The scanner keeps identity tokens out of the core controller and the
conformance suite compares independently named adapters.
"""

from __future__ import annotations

import ast
import configparser
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2]
CONFIG_PATH = BACKEND_ROOT / ".importlinter"
SRC_ROOT = BACKEND_ROOT / "src" / "farna"
CONTROLLER_ROOT = SRC_ROOT / "core" / "controller"

_CORE_CONTRACT = "core-imports-no-adapters"
_ADAPTER_CONTRACT = "adapters-imported-only-by-composition-root"
_BOUNDARY_CONTRACTS = (_CORE_CONTRACT, _ADAPTER_CONTRACT)

_IDENTITY_IDENTIFIER = re.compile(r"adapter|provider|identity|alias(?:es)?|digest", re.IGNORECASE)
_IDENTITY_TEXT = re.compile(r"adapter|provider|identity|alias(?:es)?|digest", re.IGNORECASE)
_ADAPTER_IDENTITY_FIELD = re.compile(
    r"adapter_identity|adapter_identifier|adapter_alias(?:es)?|adapter_digest|adapter_version|adapter_id|manifest_digest",
    re.IGNORECASE,
)


def _config() -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(CONFIG_PATH)
    return parser


def _entries(value: str) -> list[str]:
    return [line.strip() for line in value.splitlines() if line.strip() and not line.strip().startswith("#")]


def _contract_section_text(contract_name: str) -> str:
    raw = CONFIG_PATH.read_text(encoding="utf-8")
    marker = f"[importlinter:contract:{contract_name}]"
    sections = raw.split("\n[")
    for section in sections:
        section_text = section if section.startswith("[") else f"[{section}"
        if section_text.startswith(marker):
            return section_text.rstrip()
    raise AssertionError(f"missing contract section {contract_name!r}")


def _docstring_node_ids(tree: ast.Module) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                ids.add(id(first.value))
    return ids


def _identity_violations(source: str, rel_path: str) -> list[str]:
    tree = ast.parse(source)
    docstrings = _docstring_node_ids(tree)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and _IDENTITY_IDENTIFIER.search(node.id):
            violations.append(f"  {rel_path}:{node.lineno} identifier {node.id!r}")
        elif isinstance(node, ast.Attribute) and _IDENTITY_IDENTIFIER.search(node.attr):
            violations.append(f"  {rel_path}:{node.lineno} attribute .{node.attr}")
        elif isinstance(node, ast.arg) and _IDENTITY_IDENTIFIER.search(node.arg):
            violations.append(f"  {rel_path}:{node.lineno} parameter {node.arg!r}")
        elif isinstance(node, ast.keyword) and node.arg and _IDENTITY_IDENTIFIER.search(node.arg):
            violations.append(f"  {rel_path}:{node.lineno} keyword argument {node.arg!r}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings and _IDENTITY_TEXT.search(node.value):
            violations.append(f"  {rel_path}:{node.lineno} string {node.value!r}")
    return violations


def _explicit_adapter_identity_violations(source: str, rel_path: str) -> list[str]:
    tree = ast.parse(source)
    docstrings = _docstring_node_ids(tree)
    violations: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and _ADAPTER_IDENTITY_FIELD.search(node.id):
            violations.append(f"  {rel_path}:{node.lineno} identifier {node.id!r}")
        elif isinstance(node, ast.Attribute) and _ADAPTER_IDENTITY_FIELD.search(node.attr):
            violations.append(f"  {rel_path}:{node.lineno} attribute .{node.attr}")
        elif isinstance(node, ast.arg) and _ADAPTER_IDENTITY_FIELD.search(node.arg):
            violations.append(f"  {rel_path}:{node.lineno} parameter {node.arg!r}")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings and _ADAPTER_IDENTITY_FIELD.search(node.value):
            violations.append(f"  {rel_path}:{node.lineno} string {node.value!r}")
    return violations


def _build_probe_package(root: Path, *, core_source: str, entry_source: str | None = None) -> str:
    package_name = "farna_boundary_probe"
    package = root / package_name
    for directory in (package, package / "core", package / "ports", package / "adapters", package / "composition_root"):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "__init__.py").write_text("", encoding="utf-8")
    (package / "ports" / "contract.py").write_text("PORT = 'execution_environment'\n", encoding="utf-8")
    (package / "adapters" / "concrete.py").write_text("from farna_boundary_probe.ports.contract import PORT\n\nVALUE = PORT\n", encoding="utf-8")
    (package / "composition_root" / "assemble.py").write_text("from farna_boundary_probe.adapters.concrete import VALUE\n", encoding="utf-8")
    (package / "core" / "decision.py").write_text(core_source, encoding="utf-8")
    if entry_source is not None:
        (package / "entry.py").write_text(entry_source, encoding="utf-8")
    sections = "\n\n".join(_contract_section_text(name).replace("farna", package_name) for name in _BOUNDARY_CONTRACTS)
    config_path = root / ".importlinter"
    config_path.write_text(f"[importlinter]\nroot_package = {package_name}\n\n{sections}\n", encoding="utf-8")
    return package_name


def _run_lint(root: Path, contract_names: tuple[str, ...]) -> int:
    script = "import sys;from importlinter.cli import lint_imports;sys.exit(lint_imports(config_filename=sys.argv[1], limit_to_contracts=tuple(sys.argv[2:]), no_cache=True, no_logo=True))"
    environment = dict(os.environ)
    paths = [str(root)]
    if root == BACKEND_ROOT:
        paths.append(str(BACKEND_ROOT / "src"))
    existing_path = environment.get("PYTHONPATH", "")
    if existing_path:
        paths.append(existing_path)
    environment["PYTHONPATH"] = os.pathsep.join(paths)
    completed = subprocess.run(  # noqa: S603 - test-invoked interpreter with a fixed script and paths
        [sys.executable, "-c", script, str(root / ".importlinter"), *contract_names],
        cwd=str(root),
        env=environment,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    return completed.returncode


def test_import_linter_configuration_declares_only_known_contracts() -> None:
    parser = _config()
    contracts = {section.removeprefix("importlinter:contract:") for section in parser.sections() if section.startswith("importlinter:contract:")}
    assert contracts == {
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
        _CORE_CONTRACT,
        _ADAPTER_CONTRACT,
    }


def test_core_boundary_contract_shape() -> None:
    parser = _config()
    core_section = f"importlinter:contract:{_CORE_CONTRACT}"
    adapter_section = f"importlinter:contract:{_ADAPTER_CONTRACT}"
    assert parser.get(core_section, "type") == "forbidden"
    assert "farna.core" in _entries(parser.get(core_section, "source_modules"))
    assert "farna.adapters" in _entries(parser.get(core_section, "forbidden_modules"))
    assert parser.get(core_section, "allow_indirect_imports", fallback="false").lower() == "false"
    assert parser.get(adapter_section, "type") == "protected"
    assert "farna.adapters" in _entries(parser.get(adapter_section, "protected_modules"))
    assert _entries(parser.get(adapter_section, "allowed_importers")) == ["farna.composition_root"]


def test_boundary_contracts_carry_no_exceptions() -> None:
    parser = _config()
    offenders: list[str] = []
    for contract_name in _BOUNDARY_CONTRACTS:
        section = f"importlinter:contract:{contract_name}"
        ignored = parser.get(section, "ignore_imports", fallback="").strip()
        if ignored:
            offenders.append(f"{contract_name}: {ignored}")
    assert not offenders, "ARCH-01 boundary contracts are a zero-exception ratchet: route the dependency through farna.ports/farna.composition_root instead of adding an ignore_imports exception.\n" + "\n".join(offenders)


def test_boundary_contract_passes_on_repository_tree() -> None:
    assert _run_lint(BACKEND_ROOT, _BOUNDARY_CONTRACTS) == 0


def test_negative_control_core_importing_adapter_fails_contract(tmp_path: Path) -> None:
    _build_probe_package(
        tmp_path,
        core_source="from farna_boundary_probe.adapters.concrete import VALUE\n",
    )
    assert _run_lint(tmp_path, (_CORE_CONTRACT,)) == 1


def test_negative_control_adapter_imported_outside_composition_root_fails(tmp_path: Path) -> None:
    _build_probe_package(
        tmp_path,
        core_source="from farna_boundary_probe.ports.contract import PORT\n",
        entry_source="from farna_boundary_probe.adapters.concrete import VALUE\n",
    )
    assert _run_lint(tmp_path, (_ADAPTER_CONTRACT,)) == 1


def test_clean_probe_package_passes_both_contracts(tmp_path: Path) -> None:
    _build_probe_package(
        tmp_path,
        core_source="from farna_boundary_probe.ports.contract import PORT\n",
    )
    assert _run_lint(tmp_path, _BOUNDARY_CONTRACTS) == 0


def test_negative_control_indirect_core_adapter_import_fails_contract(tmp_path: Path) -> None:
    package = tmp_path / "farna_boundary_probe"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "core").mkdir()
    (package / "core" / "__init__.py").write_text("", encoding="utf-8")
    (package / "adapters").mkdir()
    (package / "adapters" / "__init__.py").write_text("", encoding="utf-8")
    (package / "adapters" / "concrete.py").write_text("VALUE = 1\n", encoding="utf-8")
    (package / "core" / "helper.py").write_text("from farna_boundary_probe.adapters.concrete import VALUE\n", encoding="utf-8")
    (package / "core" / "decision.py").write_text("from farna_boundary_probe.core.helper import VALUE\n", encoding="utf-8")
    (package / "ports").mkdir()
    (package / "ports" / "__init__.py").write_text("", encoding="utf-8")
    (package / "ports" / "contract.py").write_text("PORT = 'execution_environment'\n", encoding="utf-8")
    (package / "composition_root").mkdir()
    (package / "composition_root" / "__init__.py").write_text("", encoding="utf-8")
    sections = "\n\n".join(_contract_section_text(name).replace("farna", "farna_boundary_probe") for name in _BOUNDARY_CONTRACTS)
    (tmp_path / ".importlinter").write_text(f"[importlinter]\nroot_package = farna_boundary_probe\n\n{sections}\n", encoding="utf-8")
    assert _run_lint(tmp_path, (_CORE_CONTRACT,)) == 1


def test_core_controller_consults_no_identity_token() -> None:
    sources = sorted(path for path in CONTROLLER_ROOT.rglob("*.py"))
    assert sources, "the core controller package must contain the binding decision module"
    assert CONTROLLER_ROOT / "binding_decision.py" in sources
    violations: list[str] = []
    for path in sources:
        rel = path.relative_to(SRC_ROOT).as_posix()
        violations.extend(_identity_violations(path.read_text(encoding="utf-8"), rel))
    assert not violations, "Core controller decisions must use capability manifests and probe results only; no adapter identity token may be consulted.\n" + "\n".join(violations)


def test_identity_scanner_catches_identity_reads() -> None:
    bad_source = textwrap.dedent(
        """
        def decide(manifest):
            if manifest.adapter_identity == "alias":
                return None
            return manifest.port
        """
    )
    violations = _identity_violations(bad_source, "core/controller/bad.py")
    assert violations


def test_core_controller_imports_no_adapter_package() -> None:
    offenders: list[str] = []
    for path in CONTROLLER_ROOT.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "farna.adapters" or alias.name.startswith("farna.adapters."):
                        offenders.append(f"  {path.relative_to(SRC_ROOT).as_posix()}:{node.lineno} {alias.name}")
            elif isinstance(node, ast.ImportFrom) and node.module and (node.module == "farna.adapters" or node.module.startswith("farna.adapters.")):
                offenders.append(f"  {path.relative_to(SRC_ROOT).as_posix()}:{node.lineno} {node.module}")
    assert not offenders, "Core controller modules must not import concrete adapters.\n" + "\n".join(offenders)
