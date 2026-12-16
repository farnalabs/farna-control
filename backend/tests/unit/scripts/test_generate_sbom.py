"""Unit tests for the new helper functions in backend/scripts/generate-sbom.py."""

from __future__ import annotations

from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path

import pytest

for parent in Path(__file__).resolve().parents:
    script_path = parent / "backend" / "scripts" / "generate-sbom.py"
    if script_path.exists():
        break
else:
    raise RuntimeError("Could not find backend/scripts/generate-sbom.py")

_loader = SourceFileLoader("generate_sbom", str(script_path))
mod = module_from_spec(spec_from_loader("generate_sbom", _loader))
_loader.exec_module(mod)


def test_package_name_and_version_node_modules_path():
    # For node_modules paths the version is not stripped from the name; the
    # version is taken from the info dict instead.
    name, version = mod._package_name_and_version("node_modules/foo/bar@1.2.3", {"version": "1.2.3"})
    assert name == "foo/bar@1.2.3"
    assert version == "1.2.3"


def test_package_name_and_version_node_modules_path_empty_info_version():
    name, version = mod._package_name_and_version("node_modules/@scope/pkg@2.0.0", {"version": ""})
    assert name == "@scope/pkg@2.0.0"
    assert version == ""


def test_package_name_and_version_plain_key_with_version():
    name, version = mod._package_name_and_version("@scope/pkg@3.1.4", {"version": ""})
    assert name == "@scope/pkg"
    assert version == "3.1.4"


def test_package_name_and_version_uses_info_version_when_key_has_none():
    name, version = mod._package_name_and_version("left-pad@1.0.0", {"version": "9.9.9"})
    assert name == "left-pad"
    assert version == "9.9.9"


def test_package_name_and_version_info_version_only():
    name, version = mod._package_name_and_version("left-pad", {"version": "4.5.6"})
    assert name == "left-pad"
    assert version == "4.5.6"


def test_package_name_and_version_key_with_peers_is_stripped():
    name, version = mod._package_name_and_version("left-pad@1.0.0(peer@2.0.0)", {"version": ""})
    assert name == "left-pad"
    assert version == "1.0.0"


def test_package_name_and_version_no_version_anywhere():
    name, version = mod._package_name_and_version("weird-pkg", {"version": ""})
    assert name == "weird-pkg"
    assert version == ""


def test_parse_uv_lock_returns_components(tmp_path):
    lock = tmp_path / "uv.lock"
    lock.write_text(
        "\n".join(
            [
                "version = 1",
                'requires-python = ">=3.12"',
                "[[package]]",
                'name = "requests"',
                'version = "2.31.0"',
                "[[package]]",
                'name = "modulo"',
                'version = "0.1.0"',
                "[[package]]",
                'name = "left-pad"',
                'version = "1.0.0"',
            ]
        )
    )
    components = mod.parse_uv_lock(lock)
    names = [c["name"] for c in components]
    assert "requests" in names
    assert "left-pad" in names
    # The project's own package is skipped and results are name-sorted.
    assert "modulo" not in names
    assert names == sorted(names, key=str.lower)
    for c in components:
        assert c["purl"].startswith("pkg:pypi/")


def test_parse_pnpm_lock_returns_components(tmp_path):
    lock = tmp_path / "pnpm-lock.yaml"
    lock.write_text(
        "\n".join(
            [
                "lockfileVersion: '9.0'",
                "packages:",
                "  left-pad@1.0.0:",
                "    version: 1.0.0",
                "  '@scope/pkg@2.0.0':",
                "    version: 2.0.0",
                "  '':",
                "    version: ignored",
            ]
        )
    )
    components = mod.parse_pnpm_lock(lock)
    names = {c["name"] for c in components}
    assert "left-pad" in names
    assert "@scope/pkg" in names
    for c in components:
        assert c["purl"].startswith("pkg:npm/")


def test_parse_pnpm_lock_handles_multi_document_lockfile(tmp_path):
    # pnpm 12 writes two YAML documents: a package-manager metadata document
    # (the pnpm binary's own packages) followed by the project lockfile. Only
    # the project document's packages belong in the SBOM.
    lock = tmp_path / "pnpm-lock.yaml"
    lock.write_text(
        "\n".join(
            [
                "---",
                "lockfileVersion: '9.0'",
                "importers:",
                "  .:",
                "    packageManagerDependencies:",
                "      pnpm:",
                "        specifier: 12.23.0",
                "        version: 12.23.0",
                "packages:",
                "  '@pnpm/exe.linux-x64@12.23.0':",
                "    version: 12.23.0",
                "---",
                "lockfileVersion: '9.0'",
                "importers:",
                "  .:",
                "    dependencies:",
                "      left-pad:",
                "        specifier: ^1.0.0",
                "        version: 1.0.0",
                "packages:",
                "  left-pad@1.0.0:",
                "    version: 1.0.0",
                "  '@scope/pkg@2.0.0':",
                "    version: 2.0.0",
            ]
        )
    )
    components = mod.parse_pnpm_lock(lock)
    names = {c["name"] for c in components}
    assert names == {"left-pad", "@scope/pkg"}
    # The pnpm binary metadata document must not leak into the app SBOM.
    assert not any(name.startswith("@pnpm/exe") for name in names)


def test_parse_pnpm_lock_selects_document_with_dev_dependencies(tmp_path):
    # A project document may carry only devDependencies; it is still the
    # project lockfile and must be selected over the metadata document.
    lock = tmp_path / "pnpm-lock.yaml"
    lock.write_text(
        "\n".join(
            [
                "---",
                "importers:",
                "  .:",
                "    packageManagerDependencies:",
                "      pnpm:",
                "        version: 12.23.0",
                "packages:",
                "  '@pnpm/exe.darwin-arm64@12.23.0':",
                "    version: 12.23.0",
                "---",
                "importers:",
                "  .:",
                "    devDependencies:",
                "      vitest:",
                "        version: 4.0.0",
                "packages:",
                "  vitest@4.0.0:",
                "    version: 4.0.0",
            ]
        )
    )
    components = mod.parse_pnpm_lock(lock)
    assert {c["name"] for c in components} == {"vitest"}


def test_parse_pnpm_lock_multi_document_falls_back_to_last_packages(tmp_path):
    # When no document advertises an importers table, the last document that
    # carries a packages table is used (and non-mapping documents are ignored).
    lock = tmp_path / "pnpm-lock.yaml"
    lock.write_text(
        "\n".join(
            [
                "---",
                "just-a-scalar",
                "---",
                "packages:",
                "  old-pkg@1.0.0:",
                "    version: 1.0.0",
                "---",
                "packages:",
                "  new-pkg@2.0.0:",
                "    version: 2.0.0",
            ]
        )
    )
    components = mod.parse_pnpm_lock(lock)
    assert {c["name"] for c in components} == {"new-pkg"}


def test_parse_pnpm_lock_without_packages_returns_no_components(tmp_path):
    lock = tmp_path / "pnpm-lock.yaml"
    lock.write_text("\n".join(["importers:", "  .:", "    configDependencies: {}"]))
    assert not mod.parse_pnpm_lock(lock)


def test_parse_pnpm_lock_without_any_mapping_returns_no_components(tmp_path):
    # A stream with no mapping documents at all selects nothing (empty result),
    # rather than raising or returning a stray scalar.
    lock = tmp_path / "pnpm-lock.yaml"
    lock.write_text("---\njust-a-scalar\n")
    assert not mod.parse_pnpm_lock(lock)


def test_parse_committed_pnpm_lock_does_not_crash():
    # Guard the real multi-document lockfile shipped in the repo, not just a
    # hand-built fixture: an unhandled multi-document lockfile breaks the
    # release SBOM job.
    repo_root = script_path.parent.parent.parent
    committed = repo_root / "frontend" / "pnpm-lock.yaml"
    if not committed.exists():
        return
    components = mod.parse_pnpm_lock(committed)
    assert components
    for c in components:
        assert c["purl"].startswith("pkg:npm/")
    assert not any(c["name"].startswith("@pnpm/exe") for c in components)


def test_generate_sbom_builds_cyclonedx_document():
    components = [{"name": "x", "version": "1.0"}]
    doc = mod.generate_sbom(components, "1.2.3", "2026-01-01T00:00:00Z", "Farnalabs", "modulo")
    assert doc["bomFormat"] == "CycloneDX"
    assert doc["specVersion"] == "1.5"
    assert doc["metadata"]["component"]["name"] == "modulo"
    assert doc["metadata"]["component"]["version"] == "1.2.3"
    assert doc["components"] == components
    assert doc["serialNumber"].startswith("urn:uuid:")


def test_native_windows_components_include_postgres_garnet_and_cpython():
    repo_root = script_path.parent.parent.parent
    components = mod.native_windows_components(repo_root)
    by_name = {c["name"]: c for c in components}
    assert set(by_name) == {"Garnet", "CPython", "PostgreSQL"}
    pins = {}
    for raw in (repo_root / "scripts" / "bundle-versions-windows.env").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        pins[key] = value

    garnet = by_name["Garnet"]
    assert garnet["version"] == "2.2.15"
    assert garnet["purl"] == "pkg:nuget/Garnet@2.2.15"
    props = {p["name"]: p["value"] for p in garnet["properties"]}
    assert props["farnalabs:provenance"] == "source-built"
    assert props["farnalabs:source-repository"] == pins["GARNET_SOURCE_REPO"]
    assert props["farnalabs:source-commit"] == pins["GARNET_SOURCE_COMMIT"]

    cpython = by_name["CPython"]
    assert cpython["version"] == pins["PBS_CPYTHON_VERSION"]
    cprops = {p["name"]: p["value"] for p in cpython["properties"]}
    assert cprops["farnalabs:provenance"] == "external-release-pinned"
    assert cprops["farnalabs:provenance-policy"] == "disclosure-only"
    assert cprops["farnalabs:archive-sha256"] == pins["PBS_WIN_X64_SHA256"]

    postgres = by_name["PostgreSQL"]
    assert postgres["version"] == pins["PG_VERSION"]
    pprops = {p["name"]: p["value"] for p in postgres["properties"]}
    assert pprops["farnalabs:provenance"] == "external-release-pinned"
    assert pprops["farnalabs:provenance-policy"] == "disclosure-only"
    assert pprops["farnalabs:archive-sha256"] == pins["PG_WIN_X64_ZIP_SHA256"]


def test_native_windows_components_refuse_a_non_disclosure_external_policy(tmp_path):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    pins = (script_path.parent.parent.parent / "scripts" / "bundle-versions-windows.env").read_text(encoding="utf-8")
    (repo / "scripts" / "bundle-versions-windows.env").write_text(
        pins.replace("EXTERNAL_ARCHIVE_PROVENANCE_POLICY=disclosure-only", "EXTERNAL_ARCHIVE_PROVENANCE_POLICY=provenance-control"),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="disclosure-only"):
        mod.native_windows_components(repo)


def test_native_windows_components_refuse_drifted_garnet_policy(tmp_path):
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    pins = (script_path.parent.parent.parent / "scripts" / "bundle-versions-windows.env").read_text(encoding="utf-8")
    (repo / "scripts" / "bundle-versions-windows.env").write_text(
        pins.replace("GARNET_PROVENANCE_POLICY=source-built", "GARNET_PROVENANCE_POLICY=external-release-pinned"),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="source-built"):
        mod.native_windows_components(repo)


def test_generate_sbom_remains_valid_cyclonedx_with_native_components():
    repo_root = script_path.parent.parent.parent
    components = mod.native_windows_components(repo_root)
    doc = mod.generate_sbom(components, "1.2.3", "2026-01-01T00:00:00Z", "Farnalabs", "farna-control")
    assert doc["bomFormat"] == "CycloneDX"
    assert doc["specVersion"] == "1.5"
    assert len(doc["components"]) == 3
    for component in doc["components"]:
        assert component["properties"]


def test_native_windows_components_include_payload_manifest_garnet_digests():
    repo_root = script_path.parent.parent.parent
    pins = {}
    for raw in (repo_root / "scripts" / "bundle-versions-windows.env").read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        pins[key] = value
    payload_manifest = {
        "garnet": {
            "server_sha256": "a" * 64,
            "publish_sha256": "b" * 64,
            "dotnet_sdk": "10.0.405",
        },
        "python": {"archive_sha256": pins["PBS_WIN_X64_SHA256"]},
        "postgres": {"archive_sha256": pins["PG_WIN_X64_ZIP_SHA256"]},
    }
    components = mod.native_windows_components(repo_root, payload_manifest)
    garnet = next(c for c in components if c["name"] == "Garnet")
    props = {p["name"]: p["value"] for p in garnet["properties"]}
    assert props["farnalabs:server-sha256"] == "a" * 64
    assert props["farnalabs:publish-sha256"] == "b" * 64
    assert props["farnalabs:dotnet-sdk"] == "10.0.405"


def test_native_windows_components_reject_payload_manifest_archive_drift():
    repo_root = script_path.parent.parent.parent
    payload_manifest = {
        "garnet": {"server_sha256": "a" * 64, "publish_sha256": "b" * 64},
        "python": {"archive_sha256": "c" * 64},
        "postgres": {"archive_sha256": "d" * 64},
    }
    with pytest.raises(ValueError, match="does not match"):
        mod.native_windows_components(repo_root, payload_manifest)


def test_release_native_windows_components_are_gated_on_include_windows():
    repo_root = script_path.parent.parent.parent
    assert mod.release_native_windows_components(repo_root, include_windows=False) == []
    enabled = mod.release_native_windows_components(repo_root, include_windows=True)
    assert {c["name"] for c in enabled} == {"Garnet", "CPython", "PostgreSQL"}


def test_release_native_windows_components_refuse_manifest_without_windows():
    repo_root = script_path.parent.parent.parent
    with pytest.raises(ValueError, match="requires include_windows"):
        mod.release_native_windows_components(repo_root, include_windows=False, payload_manifest={"garnet": {}})


def test_payload_manifest_path_rejects_parent_traversal(tmp_path):
    with pytest.raises(ValueError, match=r"must not contain '\.\.'"):
        mod.load_payload_manifest("../manifest.json", tmp_path)


def test_payload_manifest_path_rejects_symlink_escape(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    link = root / "manifest.json"
    link.symlink_to(outside)
    with pytest.raises(ValueError, match="resolves outside"):
        mod.load_payload_manifest(str(link), root)


def test_payload_manifest_path_loads_a_manifest_inside_the_root(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    manifest = root / "manifest.json"
    manifest.write_text('{"garnet": {"server_sha256": "a"}}', encoding="utf-8")
    assert mod.load_payload_manifest("manifest.json", root) == {"garnet": {"server_sha256": "a"}}


def test_payload_manifest_path_rejects_an_absolute_path_outside_the_root(tmp_path):
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(ValueError, match="resolves outside"):
        mod.load_payload_manifest(str(outside), root)
