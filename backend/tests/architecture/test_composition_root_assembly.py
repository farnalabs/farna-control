"""Architecture tests: adapter assembly is confined to the composition root (ARCH-04)."""

from __future__ import annotations

import ast
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "farna"
ADAPTERS_ROOT = SRC_ROOT / "adapters"
COMPOSITION_ROOT = "composition_root"


def _relative_source_paths() -> list[Path]:
    return sorted(SRC_ROOT.rglob("*.py"))


def _relative_path(path: Path) -> str:
    return path.relative_to(SRC_ROOT).as_posix()


def _is_composition_root(rel_path: str) -> bool:
    return rel_path == COMPOSITION_ROOT or rel_path.startswith(f"{COMPOSITION_ROOT}/")


def _adapter_class_names() -> frozenset[str]:
    names: set[str] = set()
    for path in sorted(ADAPTERS_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                names.add(node.name)
    return frozenset(names)


def _imports_concrete_adapter(source: str) -> list[str]:
    tree = ast.parse(source)
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "farna.adapters" or alias.name.startswith("farna.adapters."):
                    offenders.append(f"line {node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom) and node.module is not None and (node.module == "farna.adapters" or node.module.startswith("farna.adapters.")):
            offenders.append(f"line {node.lineno}: from {node.module} import ...")
    return offenders


def _adapter_assembly_calls(source: str, adapter_names: frozenset[str]) -> list[str]:
    tree = ast.parse(source)
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id in adapter_names:
            offenders.append(f"line {node.lineno}: {func.id}(...)")
        elif isinstance(func, ast.Attribute) and func.attr in adapter_names:
            offenders.append(f"line {node.lineno}: .{func.attr}(...)")
    return offenders


def _is_runtime_provider_hub_expression(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return "hub" in node.id.lower()
    if isinstance(node, ast.Attribute):
        return "hub" in node.attr.lower() or _is_runtime_provider_hub_expression(node.value)
    if isinstance(node, ast.Call):
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        return name in {"build_hub", "create_default_hub", "_get_hub", "RuntimeProviderHub"} or "hub" in name.lower()
    if isinstance(node, ast.Subscript):
        return _is_runtime_provider_hub_expression(node.value)
    return False


def _binding_selection_violations(source: str) -> list[str]:
    """Return every hub binding selection (``.resolve`` or literal ``.get``) in *source*."""
    tree = ast.parse(source)
    offenders: list[str] = []
    seen: set[tuple[int, str]] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == "resolve" and _is_runtime_provider_hub_expression(node.value):
            key = (node.lineno, "resolve")
            if key not in seen:
                seen.add(key)
                offenders.append(f"line {node.lineno}: runtime-provider binding selection .resolve(...)")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "get" and _is_runtime_provider_hub_expression(node.func.value) and node.args and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            key = (node.lineno, "get")
            if key not in seen:
                seen.add(key)
                offenders.append(f"line {node.lineno}: runtime-provider binding selection .get({node.args[0].value!r})")
    return offenders


def test_only_composition_root_imports_concrete_adapters() -> None:
    offenders: list[str] = []
    for path in _relative_source_paths():
        rel_path = _relative_path(path)
        if _is_composition_root(rel_path):
            continue
        for finding in _imports_concrete_adapter(path.read_text(encoding="utf-8")):
            offenders.append(f"  {rel_path}:{finding}")
    assert not offenders, "Concrete adapters may be imported only inside farna.composition_root.\n" + "\n".join(offenders)


def test_only_composition_root_assembles_concrete_adapters() -> None:
    adapter_names = _adapter_class_names()
    assert adapter_names, "farna.adapters must define at least one concrete adapter class"
    offenders: list[str] = []
    assemblers: set[str] = set()
    for path in _relative_source_paths():
        rel_path = _relative_path(path)
        if rel_path.startswith("adapters/"):
            continue
        findings = _adapter_assembly_calls(path.read_text(encoding="utf-8"), adapter_names)
        if _is_composition_root(rel_path):
            if findings:
                assemblers.add(rel_path)
            continue
        for finding in findings:
            offenders.append(f"  {rel_path}:{finding}")
    assert not offenders, "Adapter assembly calls may occur only inside farna.composition_root.\n" + "\n".join(offenders)
    assert assemblers, "farna.composition_root must be the module that assembles concrete adapters"


def test_only_composition_root_selects_runtime_provider_bindings() -> None:
    offenders: list[str] = []
    selectors: set[str] = set()
    for path in _relative_source_paths():
        rel_path = _relative_path(path)
        findings = _binding_selection_violations(path.read_text(encoding="utf-8"))
        if _is_composition_root(rel_path):
            if findings:
                selectors.add(rel_path)
            continue
        for finding in findings:
            offenders.append(f"  {rel_path}:{finding}")
    assert not offenders, "Runtime-provider binding selection may occur only inside farna.composition_root.\n" + "\n".join(offenders)
    assert selectors, "farna.composition_root must be the module package that selects runtime-provider bindings"


def test_selection_scanner_flags_hub_resolve_and_ignores_non_hub_paths() -> None:
    assert _binding_selection_violations("def f(hub, profile):\n    return hub.resolve(profile)\n")
    assert _binding_selection_violations("def f(profile):\n    return build_hub().resolve(profile)\n")
    assert _binding_selection_violations("def f(profile):\n    return _get_hub().resolve(profile)\n")
    assert _binding_selection_violations("def f(self, profile):\n    return self._runtime_provider_hub.resolve(profile)\n")
    assert _binding_selection_violations("def f(profile):\n    return RuntimeProviderHub().resolve(profile)\n")
    assert _binding_selection_violations("def f(hub):\n    return hub.get('e2b')\n")
    assert _binding_selection_violations("def f(provider_hub):\n    return provider_hub.get('kubernetes')\n")
    assert not _binding_selection_violations("def f(connector_hub, row):\n    return connector_hub.get(row.id)\n")
    assert not _binding_selection_violations("def f(path):\n    return path.resolve()\n")
    assert not _binding_selection_violations("from farna.composition_root.selection import select_execution_environment_provider\n")


def test_assembly_scanner_flags_calls_and_adapter_imports() -> None:
    adapter_names = _adapter_class_names()
    source = "def assemble(provider):\n    return RuntimeProviderAdapter(provider)\n"
    assert _adapter_assembly_calls(source, adapter_names)
    assert _imports_concrete_adapter("from farna.adapters.execution_environment import RuntimeProviderAdapter\n")
    assert not _imports_concrete_adapter("from farna.composition_root.installation import mint_installation_bindings\n")
    assert _is_composition_root("composition_root/installation.py")
    assert not _is_composition_root("api/routes/environment_profiles.py")
