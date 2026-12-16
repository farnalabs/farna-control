"""CycloneDX SBOM generator for Modulo releases.

Parses Python (uv.lock) and JavaScript (pnpm-lock.yaml) dependency files
and produces a CycloneDX v1.5 JSON SBOM.

Usage:
    python backend/scripts/generate-sbom.py
    python backend/scripts/generate-sbom.py --output sbom.json
"""

import argparse
import json
import os
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

try:
    import tomllib
except ImportError:
    import tomli as tomllib  # type: ignore[no-redef]


def _safe_output_path(path: Path) -> Path:
    """Resolve *path* and require it to stay within the working directory."""
    resolved = os.path.realpath(str(path))
    base = os.path.realpath(Path.cwd())
    if resolved != base and not resolved.startswith(base + os.sep):
        raise ValueError(f"output path {str(path)!r} resolves outside the working directory")
    return Path(resolved)


def _safe_input_path(path: Path, root: Path | None = None) -> Path:
    """Resolve *path*, reject traversal, and require it to stay within *root*."""
    raw = str(path)
    if any(part == ".." for part in Path(raw).parts):
        raise ValueError(f"input path {raw!r} must not contain '..' components")
    base = os.path.realpath(str(root if root is not None else Path.cwd()))
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = Path(base) / candidate
    resolved = os.path.realpath(str(candidate))
    if resolved == base or not resolved.startswith(base + os.sep):
        raise ValueError(f"input path {raw!r} resolves outside {base!r}")
    return Path(resolved)


def load_payload_manifest(raw_path: str, root: Path | None = None) -> dict[str, Any]:
    """Load a Windows payload manifest from a validated path inside *root*.

    The manifest must be an existing regular file inside the root, contain valid
    JSON and decode to a JSON object; every failure raises ``ValueError`` so a
    malformed manifest fails closed instead of producing a partial SBOM.
    """
    manifest_path = _safe_input_path(Path(raw_path), root)
    if not manifest_path.is_file():
        raise ValueError(f"Windows payload manifest does not exist: {raw_path}")
    try:
        with manifest_path.open(encoding="utf-8") as manifest_handle:
            loaded = json.load(manifest_handle)
    except json.JSONDecodeError as exc:
        raise ValueError(f"Windows payload manifest is not valid JSON: {exc}") from exc
    except OSError as exc:
        raise ValueError(f"Could not read Windows payload manifest: {exc}") from exc
    if not isinstance(loaded, dict):
        raise ValueError("Windows payload manifest must be a JSON object")
    return loaded


def parse_uv_lock(lock_path: Path) -> list[dict[str, Any]]:
    with lock_path.open("rb") as f:
        data = tomllib.load(f)

    components: list[dict[str, Any]] = []
    for pkg in data.get("package", []):
        name = pkg.get("name", "")
        version = pkg.get("version", "")
        if not name or not version:
            continue
        if name == "modulo":
            continue

        purl = f"pkg:pypi/{name}@{version}"
        components.append(
            {
                "type": "library",
                "bom-ref": purl,
                "name": name,
                "version": version,
                "purl": purl,
                "evidence": {
                    "identity": {
                        "field": "purl",
                        "confidence": 1.0,
                        "methods": [{"technique": "manifest-analysis", "confidence": 1.0, "value": "uv.lock"}],
                    }
                },
            }
        )

    return sorted(components, key=lambda c: c["name"].lower())


def _package_name_and_version(key: str, info: dict[str, Any]) -> tuple[str, str]:
    """Derive ``(name, version)`` for one pnpm-lock package entry."""
    version = info.get("version", "")
    key_without_peers = key.split("(", 1)[0].strip()

    if "node_modules/" in key_without_peers:
        name = key_without_peers.split("node_modules/")[-1]
    else:
        match = re.match(r"^(.*?)@([^@]+)$", key_without_peers)
        if match:
            name, version_from_key = match.group(1), match.group(2)
            name, version = name.strip(), version or version_from_key
        else:
            name = key_without_peers

    return name, version


def _select_pnpm_lock_document(documents: list[Any]) -> dict[str, Any]:
    """Select the project lockfile document from a (possibly multi-document) lockfile.

    pnpm 12 writes the lockfile as two YAML documents: a leading package-manager
    metadata document (``packageManagerDependencies`` plus the pnpm binary's own
    platform packages), followed by the project lockfile. The project document is
    the one whose ``importers['.']`` carries the app's dependencies /
    devDependencies, so that is the one the SBOM should describe. Single-document
    lockfiles (pnpm <= 11) and minimal fixtures carry a single mapping and are
    selected by the fallback below.
    """
    mappings = [doc for doc in documents if isinstance(doc, dict)]

    for doc in mappings:
        importer = (doc.get("importers") or {}).get(".")
        if isinstance(importer, dict) and (importer.get("dependencies") or importer.get("devDependencies")):
            return doc

    for doc in reversed(mappings):
        if doc.get("packages"):
            return doc

    return mappings[-1] if mappings else {}


def parse_pnpm_lock(lock_path: Path) -> list[dict[str, Any]]:
    with lock_path.open(encoding="utf-8") as f:
        documents = list(yaml.safe_load_all(f))

    data = _select_pnpm_lock_document(documents)

    components: list[dict[str, Any]] = []
    for key, info in (data.get("packages") or {}).items():
        if not key or not isinstance(info, dict):
            continue

        name, version = _package_name_and_version(key, info)
        if not name or not version:
            continue

        purl = f"pkg:npm/{name}@{version}"
        components.append(
            {
                "type": "library",
                "bom-ref": purl,
                "name": name,
                "version": version,
                "purl": purl,
                "evidence": {
                    "identity": {
                        "field": "purl",
                        "confidence": 1.0,
                        "methods": [{"technique": "manifest-analysis", "confidence": 1.0, "value": "pnpm-lock.yaml"}],
                    }
                },
            }
        )

    return sorted(components, key=lambda c: c["name"].lower())


_PROVENANCE_PROPERTY = "farnalabs:provenance"
_SHA256_RE = re.compile(r"[a-f0-9]{64}")
_REQUIRED_WINDOWS_PINS = (
    "EXTERNAL_ARCHIVE_PROVENANCE_POLICY",
    "GARNET_VERSION",
    "GARNET_PROVENANCE_POLICY",
    "GARNET_SOURCE_REPO",
    "GARNET_SOURCE_COMMIT",
    "PBS_CPYTHON_VERSION",
    "PBS_WIN_X64_SHA256",
    "PG_VERSION",
    "PG_WIN_X64_ZIP_SHA256",
)


def _read_windows_pins(pins_path: Path) -> dict[str, str]:
    pins: dict[str, str] = {}
    for raw in pins_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        pins[key] = value
    return pins


def _validate_windows_pins(pins: dict[str, str]) -> None:
    if any(not pins.get(key) for key in _REQUIRED_WINDOWS_PINS):
        raise ValueError("bundle-versions-windows.env is missing a native SBOM pin")
    if pins["EXTERNAL_ARCHIVE_PROVENANCE_POLICY"] != "disclosure-only":
        raise ValueError("external archive provenance policy must be disclosure-only")
    if pins["GARNET_PROVENANCE_POLICY"] != "source-built":
        raise ValueError("Garnet provenance policy must be source-built")


def _windows_component(
    pins_path: Path,
    name: str,
    version: str,
    purl: str,
    properties: list[dict[str, str]],
) -> dict[str, Any]:
    return {
        "type": "framework",
        "bom-ref": purl,
        "name": name,
        "version": version,
        "purl": purl,
        "properties": properties,
        "evidence": {
            "identity": {
                "field": "purl",
                "confidence": 1.0,
                "methods": [{"technique": "source-and-pin-analysis", "confidence": 1.0, "value": str(pins_path)}],
            }
        },
    }


def _append_garnet_payload_properties(properties: list[dict[str, str]], payload_garnet: dict[str, Any]) -> None:
    for key, property_name in (
        ("server_sha256", "farnalabs:server-sha256"),
        ("publish_sha256", "farnalabs:publish-sha256"),
    ):
        garnet_digest = payload_garnet.get(key)
        if not isinstance(garnet_digest, str) or not _SHA256_RE.fullmatch(garnet_digest):
            raise ValueError(f"Windows payload manifest garnet.{key} is not a SHA-256 digest")
        properties.append({"name": property_name, "value": garnet_digest})
    dotnet_sdk = payload_garnet.get("dotnet_sdk")
    if isinstance(dotnet_sdk, str) and dotnet_sdk:
        properties.append({"name": "farnalabs:dotnet-sdk", "value": dotnet_sdk})


def _verify_payload_archive_digests(pins: dict[str, str], payload_manifest: dict[str, Any]) -> None:
    payload_python = payload_manifest.get("python")
    payload_postgres = payload_manifest.get("postgres")
    if not isinstance(payload_python, dict) or payload_python.get("archive_sha256") != pins["PBS_WIN_X64_SHA256"]:
        raise ValueError("Windows payload manifest python.archive_sha256 does not match the CPython pin")
    if not isinstance(payload_postgres, dict) or payload_postgres.get("archive_sha256") != pins["PG_WIN_X64_ZIP_SHA256"]:
        raise ValueError("Windows payload manifest postgres.archive_sha256 does not match the PostgreSQL pin")


def _garnet_properties(pins: dict[str, str], payload_manifest: dict[str, Any] | None) -> list[dict[str, str]]:
    properties = [
        {"name": _PROVENANCE_PROPERTY, "value": pins["GARNET_PROVENANCE_POLICY"]},
        {"name": "farnalabs:source-repository", "value": pins["GARNET_SOURCE_REPO"]},
        {"name": "farnalabs:source-commit", "value": pins["GARNET_SOURCE_COMMIT"]},
        {"name": "farnalabs:runtime-identifier", "value": "win-x64"},
    ]
    if payload_manifest is None:
        return properties
    payload_garnet = payload_manifest.get("garnet")
    if not isinstance(payload_garnet, dict):
        raise ValueError("Windows payload manifest is missing the garnet block")
    _append_garnet_payload_properties(properties, payload_garnet)
    _verify_payload_archive_digests(pins, payload_manifest)
    return properties


def native_windows_components(repo_root: Path, payload_manifest: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Return the pinned native Windows runtime components for the release SBOM.

    PostgreSQL and CPython are downloaded external release archives. Their
    digests are disclosed as identity properties only, not treated as build
    provenance or an attestation. Garnet is source-built from its pinned commit;
    when the Windows payload manifest is supplied its built-binary digests are
    recorded on the component too.
    """
    pins_path = repo_root / "scripts" / "bundle-versions-windows.env"
    if not pins_path.exists():
        return []
    pins = _read_windows_pins(pins_path)
    _validate_windows_pins(pins)

    return [
        _windows_component(
            pins_path,
            "Garnet",
            pins["GARNET_VERSION"].removeprefix("v"),
            f"pkg:nuget/Garnet@{pins['GARNET_VERSION'].removeprefix('v')}",
            _garnet_properties(pins, payload_manifest),
        ),
        _windows_component(
            pins_path,
            "CPython",
            pins["PBS_CPYTHON_VERSION"],
            f"pkg:generic/CPython@{pins['PBS_CPYTHON_VERSION']}?platform=windows-x64",
            [
                {"name": _PROVENANCE_PROPERTY, "value": "external-release-pinned"},
                {"name": "farnalabs:provenance-policy", "value": pins["EXTERNAL_ARCHIVE_PROVENANCE_POLICY"]},
                {"name": "farnalabs:archive-sha256", "value": pins["PBS_WIN_X64_SHA256"]},
            ],
        ),
        _windows_component(
            pins_path,
            "PostgreSQL",
            pins["PG_VERSION"],
            f"pkg:generic/PostgreSQL@{pins['PG_VERSION']}?platform=windows-x64",
            [
                {"name": _PROVENANCE_PROPERTY, "value": "external-release-pinned"},
                {"name": "farnalabs:provenance-policy", "value": pins["EXTERNAL_ARCHIVE_PROVENANCE_POLICY"]},
                {"name": "farnalabs:archive-sha256", "value": pins["PG_WIN_X64_ZIP_SHA256"]},
            ],
        ),
    ]


def release_native_windows_components(
    repo_root: Path,
    include_windows: bool,
    payload_manifest: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Return native Windows components only when the release includes Windows."""
    if not include_windows:
        if payload_manifest is not None:
            raise ValueError("a Windows payload manifest requires include_windows")
        return []
    return native_windows_components(repo_root, payload_manifest)


def generate_sbom(components: list[dict[str, Any]], version: str, timestamp: str, supplier: str, product: str) -> dict[str, Any]:
    serial = str(uuid.uuid4())

    return {
        "$schema": "https://cyclonedx.org/schema/bom-1.5.schema.json",
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{serial}",
        "version": 1,
        "metadata": {
            "timestamp": timestamp,
            "tools": [
                {
                    "vendor": supplier,
                    "name": "modulo-release-script",
                    "version": version,
                }
            ],
            "component": {
                "type": "application",
                "name": product,
                "version": version,
                "supplier": {"name": supplier},
            },
        },
        "components": components,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate CycloneDX SBOM for Modulo")
    parser.add_argument("--output", "-o", help="Output file path (default: stdout)")
    parser.add_argument(
        "--payload-manifest",
        default=os.environ.get("WINDOWS_PAYLOAD_MANIFEST", ""),
        help="Optional Windows payload manifest.json whose Garnet build digests are recorded",
    )
    parser.add_argument(
        "--include-windows",
        action="store_true",
        default=os.environ.get("INCLUDE_WINDOWS", "").strip().lower() == "true",
        help="Include the native Windows payload components (Garnet, CPython, PostgreSQL); defaults to $INCLUDE_WINDOWS == true",
    )
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parent.parent.parent

    # Read version from pyproject.toml
    pyproject_path = repo_root / "backend" / "pyproject.toml"
    with pyproject_path.open("rb") as f:
        pyproject = tomllib.load(f)
    version = pyproject.get("project", {}).get("version", "0.0.0")

    # Read SBOM config (supplier, product name)
    config_path = repo_root / "backend" / "scripts" / "sbom-config.json"
    with config_path.open(encoding="utf-8") as f:
        config = json.load(f)
    supplier = config.get("supplier", "Farnalabs")
    product = config.get("product", "Modulo")

    # Parse Python dependencies
    uv_lock_path = repo_root / "backend" / "uv.lock"
    python_components = []
    if uv_lock_path.exists():
        python_components = parse_uv_lock(uv_lock_path)

    # Parse JavaScript dependencies
    pnpm_lock_path = repo_root / "frontend" / "pnpm-lock.yaml"
    js_components = []
    if pnpm_lock_path.exists():
        js_components = parse_pnpm_lock(pnpm_lock_path)

    payload_manifest = None
    if args.payload_manifest:
        if not args.include_windows:
            raise ValueError("--payload-manifest requires --include-windows")
        payload_manifest = load_payload_manifest(args.payload_manifest)
    all_components = python_components + js_components + release_native_windows_components(repo_root, args.include_windows, payload_manifest)
    timestamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    bom = generate_sbom(all_components, version, timestamp, supplier, product)

    output = json.dumps(bom, indent=2, ensure_ascii=False)

    if args.output:
        output_path = _safe_output_path(Path(args.output))
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(output + "\n", encoding="utf-8")
    else:
        print(output)


if __name__ == "__main__":
    main()
