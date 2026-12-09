"""Deterministic manifest and lockfile scanner for the dependency gate (FAR-2935).

The scanner parses dependency manifests and lockfiles locally and produces a
stable, sorted inventory. It never calls the network: licence metadata comes
from a lockfile that already carries it (``package-lock.json``) or from an
explicit licence inventory mapping supplied with the scan. A dependency with no
licence metadata is reported with an empty licence, which the policy treats as
``unknown`` and therefore fail-closed.

Determinism is a hard requirement: the same manifest set and inventory always
produce the same dependency list in the same order, so the verdict over it is
reproducible. Findings are sorted by ``(name, version, licence, manifest)`` and
duplicates are collapsed.

Supported inputs
----------------
* ``requirements*.txt`` — PEP 508-ish requirement lines.
* ``package.json`` — ``dependencies`` / ``devDependencies`` / ``optionalDependencies``.
* ``package-lock.json`` — npm v2/v3 ``packages`` licence metadata.
* ``pyproject.toml`` — PEP 621 dependencies and Poetry groups.
* ``Cargo.toml`` — ``[dependencies]`` / ``[dev-dependencies]`` / ``[build-dependencies]``.
* ``go.mod`` — ``require`` lines and blocks.
* ``composer.json`` — ``require`` / ``require-dev``.
* ``licence-inventory.json`` — ``{package: licence}`` explicit metadata.

Anything else is refused loudly (``ManifestParseError``) rather than silently
skipped: an unrecognised manifest is a gate that did not run.
"""

from __future__ import annotations

import hashlib
import json
import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

#: Possessive quantifiers keep this a single pass over each requirement line:
#: every quantified run here ends on a character its next token cannot consume
#: (whitespace before an alphanumeric name, a name before ``[``/whitespace, an
#: extra block before ``]``), so giving characters back is never needed and the
#: expression cannot backtrack super-linearly (python:S8786).
_REQUIREMENT_NAME = re.compile(r"^\s*+([A-Za-z0-9][A-Za-z0-9._-]*+)(?:\[[^\]]*+\])?\s*+(.*)$")

#: The canonical inventory filename and its US-spelling alias.
_LICENCE_INVENTORY_FILENAME = "licence-inventory.json"
_LICENCE_INVENTORY_FILENAMES = frozenset({_LICENCE_INVENTORY_FILENAME, "license-inventory.json"})


class ManifestParseError(ValueError):
    """A manifest could not be parsed; the gate refuses rather than guessing."""


@dataclass(frozen=True)
class Dependency:
    """One resolved dependency and the licence metadata known for it."""

    name: str
    version: str
    licence: str
    manifest: str


def _normalise_name(value: str) -> str:
    return value.strip().lower()


def _strip_requirement_marker(requirement: str) -> str:
    """Drop an environment marker and surrounding whitespace from a requirement."""
    return requirement.split(";", 1)[0].strip()


def _parse_requirement_line(line: str) -> tuple[str, str] | None:
    """Parse one requirements/PEP 508 line into ``(name, version_spec)``.

    Returns ``None`` for comments, flags, direct URLs and include directives.
    """
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    if stripped.startswith(("-", "git+", "http:")) or "://" in stripped:
        return None
    match = _REQUIREMENT_NAME.match(_strip_requirement_marker(stripped))
    if match is None:
        return None
    name = _normalise_name(match.group(1))
    version = match.group(2).strip()
    return name, version


def _dependencies_from_requirements(filename: str, text: str) -> list[Dependency]:
    found: list[Dependency] = []
    for line in text.splitlines():
        parsed = _parse_requirement_line(line)
        if parsed is not None:
            found.append(Dependency(name=parsed[0], version=parsed[1], licence="", manifest=filename))
    return found


def _load_json(filename: str, text: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ManifestParseError(f"{filename}: invalid JSON: {exc.msg} (line {exc.lineno})") from exc


def _load_toml(filename: str, text: str) -> dict[str, Any]:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ManifestParseError(f"{filename}: invalid TOML: {exc}") from exc


def _dependencies_from_package_json(filename: str, text: str) -> list[Dependency]:
    data = _load_json(filename, text)
    if not isinstance(data, dict):
        raise ManifestParseError(f"{filename}: a package manifest must be a JSON object")
    found: list[Dependency] = []
    for section in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        block = data.get(section)
        if block is None:
            continue
        if not isinstance(block, dict):
            raise ManifestParseError(f"{filename}: '{section}' must be an object")
        for raw_name, raw_version in block.items():
            found.append(
                Dependency(
                    name=_normalise_name(str(raw_name)),
                    version=str(raw_version).strip(),
                    licence="",
                    manifest=filename,
                )
            )
    return found


def _licence_value(raw: Any) -> str:
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, dict):
        value = raw.get("type") or raw.get("name")
        if isinstance(value, str):
            return value.strip()
    return ""


def _dependencies_from_package_lock(filename: str, text: str) -> list[Dependency]:
    """Extract ``name -> licence`` from npm v2/v3 ``packages`` metadata."""
    data = _load_json(filename, text)
    if not isinstance(data, dict):
        raise ManifestParseError(f"{filename}: a lockfile must be a JSON object")
    packages = data.get("packages")
    found: list[Dependency] = []
    if isinstance(packages, dict):
        for key in sorted(packages):
            if not isinstance(key, str) or "node_modules/" not in key:
                continue
            entry = packages[key]
            if not isinstance(entry, dict):
                continue
            name = key.rsplit("node_modules/", 1)[-1]
            found.append(
                Dependency(
                    name=_normalise_name(name),
                    version=str(entry.get("version", "")).strip(),
                    licence=_licence_value(entry.get("license")),
                    manifest=filename,
                )
            )
    legacy = data.get("dependencies")
    if isinstance(legacy, dict):
        found.extend(_legacy_lock_dependencies(filename, legacy))
    return found


def _legacy_lock_dependencies(filename: str, block: Mapping[str, Any]) -> list[Dependency]:
    found: list[Dependency] = []
    for raw_name, raw_entry in block.items():
        if not isinstance(raw_entry, dict):
            continue
        found.append(
            Dependency(
                name=_normalise_name(str(raw_name)),
                version=str(raw_entry.get("version", "")).strip(),
                licence=_licence_value(raw_entry.get("license")),
                manifest=filename,
            )
        )
        nested = raw_entry.get("dependencies")
        if isinstance(nested, dict):
            found.extend(_legacy_lock_dependencies(filename, nested))
    return found


def _pyproject_project_dependencies(filename: str, project: Any) -> list[Dependency]:
    """PEP 621 ``[project]`` dependencies and optional groups."""
    if not isinstance(project, dict):
        return []
    found = list(_dependencies_from_requirement_list(filename, project.get("dependencies")))
    optional = project.get("optional-dependencies")
    if isinstance(optional, dict):
        for group in optional.values():
            found.extend(_dependencies_from_requirement_list(filename, group))
    return found


def _pyproject_poetry_dependencies(filename: str, poetry: Any) -> list[Dependency]:
    """Poetry's dependency block and its per-group dependencies."""
    if not isinstance(poetry, dict):
        return []
    found = list(_dependencies_from_mapping(filename, poetry.get("dependencies")))
    groups = poetry.get("group")
    if isinstance(groups, dict):
        for group in groups.values():
            if isinstance(group, dict):
                found.extend(_dependencies_from_mapping(filename, group.get("dependencies")))
    return found


def _dependencies_from_pyproject(filename: str, text: str) -> list[Dependency]:
    data = _load_toml(filename, text)
    tool = data.get("tool")
    poetry = tool.get("poetry") if isinstance(tool, dict) else None
    return [*_pyproject_project_dependencies(filename, data.get("project")), *_pyproject_poetry_dependencies(filename, poetry)]


def _dependencies_from_requirement_list(filename: str, block: Any) -> list[Dependency]:
    if not isinstance(block, list):
        return []
    found: list[Dependency] = []
    for requirement in block:
        if not isinstance(requirement, str):
            continue
        parsed = _parse_requirement_line(requirement)
        if parsed is not None:
            found.append(Dependency(name=parsed[0], version=parsed[1], licence="", manifest=filename))
    return found


def _dependencies_from_mapping(filename: str, block: Any, *, skip: frozenset[str] = frozenset({"python"})) -> list[Dependency]:
    if not isinstance(block, dict):
        return []
    found: list[Dependency] = []
    for raw_name, raw_value in block.items():
        name = _normalise_name(str(raw_name))
        if name in skip:
            continue
        if isinstance(raw_value, str):
            version = raw_value.strip()
        elif isinstance(raw_value, dict):
            version = str(raw_value.get("version", "")).strip()
        else:
            version = ""
        found.append(Dependency(name=name, version=version, licence="", manifest=filename))
    return found


def _dependencies_from_go_mod(filename: str, text: str) -> list[Dependency]:
    found: list[Dependency] = []
    in_block = False
    for raw_line in text.splitlines():
        line = raw_line.split("//", 1)[0].strip()
        if not line:
            continue
        if line.startswith("require ("):
            in_block = True
            continue
        if in_block and line == ")":
            in_block = False
            continue
        if line.startswith("require "):
            line = line[len("require ") :].strip()
        elif not in_block:
            continue
        parts = line.split()
        if len(parts) >= 2:
            found.append(Dependency(name=_normalise_name(parts[0]), version=parts[1], licence="", manifest=filename))
    return found


def _dependencies_from_composer_json(filename: str, text: str) -> list[Dependency]:
    data = _load_json(filename, text)
    if not isinstance(data, dict):
        raise ManifestParseError(f"{filename}: a Composer manifest must be a JSON object")
    found: list[Dependency] = []
    for section in ("require", "require-dev"):
        block = data.get(section)
        if block is None:
            continue
        if not isinstance(block, dict):
            raise ManifestParseError(f"{filename}: '{section}' must be an object")
        for raw_name, raw_version in block.items():
            found.append(
                Dependency(
                    name=_normalise_name(str(raw_name)),
                    version=str(raw_version).strip(),
                    licence="",
                    manifest=filename,
                )
            )
    return found


def _dependencies_from_cargo_toml(filename: str, text: str) -> list[Dependency]:
    data = _load_toml(filename, text)
    found: list[Dependency] = []
    for section in ("dependencies", "dev-dependencies", "build-dependencies"):
        found.extend(_dependencies_from_mapping(filename, data.get(section), skip=frozenset()))
    workspace = data.get("workspace")
    if isinstance(workspace, dict):
        found.extend(_dependencies_from_mapping(filename, workspace.get("dependencies"), skip=frozenset()))
    return found


def _basename(path: str) -> str:
    normalised = path.replace("\\", "/")
    return normalised.rsplit("/", 1)[-1]


def parse_manifest(filename: str, text: str) -> list[Dependency]:
    """Parse one manifest/lockfile into its dependencies.

    The parser is chosen by basename so a caller can pass repo-relative paths.
    """
    base = _basename(filename).lower()
    if base.startswith("requirements") and base.endswith(".txt"):
        return _dependencies_from_requirements(filename, text)
    if base == "package.json":
        return _dependencies_from_package_json(filename, text)
    if base in {"package-lock.json", "npm-shrinkwrap.json"}:
        return _dependencies_from_package_lock(filename, text)
    if base == "pyproject.toml":
        return _dependencies_from_pyproject(filename, text)
    if base == "cargo.toml":
        return _dependencies_from_cargo_toml(filename, text)
    if base == "go.mod":
        return _dependencies_from_go_mod(filename, text)
    if base == "composer.json":
        return _dependencies_from_composer_json(filename, text)
    if base in _LICENCE_INVENTORY_FILENAMES:
        # The inventory is consumed by ``collect_dependencies``; parsing it as a
        # manifest would double-count it.
        return []
    raise ManifestParseError(f"{filename}: unsupported manifest type; the gate will not silently skip it")


def parse_licence_inventory(text: str, *, filename: str = _LICENCE_INVENTORY_FILENAME) -> dict[str, str]:
    """Parse an explicit ``{package: licence}`` inventory."""
    data = _load_json(filename, text)
    if not isinstance(data, dict):
        raise ManifestParseError(f"{filename}: a licence inventory must be a JSON object")
    inventory: dict[str, str] = {}
    for raw_name, raw_licence in data.items():
        if not isinstance(raw_licence, str):
            raise ManifestParseError(f"{filename}: licence for '{raw_name}' must be a string")
        inventory[_normalise_name(str(raw_name))] = raw_licence.strip()
    return inventory


def collect_dependencies(
    manifests: Mapping[str, str],
    *,
    licence_inventory: Mapping[str, str] | None = None,
) -> tuple[Dependency, ...]:
    """Parse every manifest and merge licence metadata deterministically.

    ``manifests`` maps a repo-relative path to that file's text. An inventory
    file inside the mapping is parsed into metadata rather than dependency rows.
    Explicit inventory values win over lockfile metadata, so an operator can
    correct a missing or wrong lockfile licence with a reviewed mapping.

    Returns a sorted tuple with no duplicate ``(name, version, licence)`` rows.
    """
    explicit: dict[str, str] = {}
    parsed: list[Dependency] = []
    for filename in sorted(manifests):
        text = manifests[filename]
        if _basename(filename).lower() in _LICENCE_INVENTORY_FILENAMES:
            explicit.update(parse_licence_inventory(text, filename=filename))
            continue
        parsed.extend(parse_manifest(filename, text))
    if licence_inventory:
        explicit.update({_normalise_name(key): value.strip() for key, value in licence_inventory.items()})

    # Collapse rows per package NAME, but never discard a distinct licence for a
    # package. A manifest and its lockfile describe the same package, so one
    # name plus one licence is one row, and a lockfile licence fills in a
    # manifest row that carries none. A package locked at two locations with
    # different licences (for example ``node_modules/foo`` MIT and a nested
    # ``node_modules/z/node_modules/foo`` AGPL-3.0) is NOT one package: merging
    # by name alone would silently keep the MIT row and let a forbidden AGPL
    # copy through the gate. Group by name and retain one representative per
    # distinct non-empty licence so the most restrictive obligation survives.
    # Manifest text is scanned in sorted filename order so lockfile metadata is
    # preferred over a bare manifest spec.
    by_name: dict[str, list[Dependency]] = {}
    for dependency in parsed:
        resolved = Dependency(
            name=dependency.name,
            version=dependency.version,
            licence=explicit.get(dependency.name, dependency.licence),
            manifest=dependency.manifest,
        )
        by_name.setdefault(resolved.name, []).append(resolved)

    merged: list[Dependency] = []
    for rows in by_name.values():
        licences = [row for row in rows if row.licence]
        if not licences:
            merged.append(rows[0])
            continue
        seen: set[str] = set()
        for row in licences:
            if row.licence not in seen:
                seen.add(row.licence)
                merged.append(row)

    return tuple(sorted(merged, key=lambda dep: (dep.name, dep.version, dep.licence, dep.manifest)))


def manifest_fingerprint(dependencies: Iterable[Dependency]) -> str:
    """Stable SHA-256 over the dependency inventory, independent of input order."""
    ordered = sorted(dependencies, key=lambda dep: (dep.name, dep.version, dep.licence, dep.manifest))
    payload = json.dumps(
        [{"name": dep.name, "version": dep.version, "licence": dep.licence, "manifest": dep.manifest} for dep in ordered],
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
