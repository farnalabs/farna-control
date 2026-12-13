"""``farna-control upgrade`` against the manifest shape releases actually publish.

The published ``RELEASE_MANIFEST.json`` lists the release's downloads side by
side and names no postgres component. The upgrade holds only the Linux tarball,
so it must not look for the other downloads inside it, while entries that do
name bundle members stay verified.

The gates are plain file checks and run on every platform; the end-to-end flow
needs POSIX symlinks.
"""

from __future__ import annotations

import hashlib
import json
import os
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from farna.launcher import manifest as manifest_module
from farna.launcher import upgrade as upgrade_module
from tests.unit.launcher.test_launcher_shared import (
    _UPGRADE_SIGNING_KEY_HEX,
    _upgrade_dump_seam,
    _upgrade_fetch_seam,
    _upgrade_release_fixture,
    _upgrade_seed_data_dir,
    _upgrade_seed_install_root,
)

_VERSION = "1.2.0"
_SIBLING_ASSETS = (
    f"FarnaControl-{_VERSION}-macos-arm64.dmg",
    f"FarnaControl-{_VERSION}-macos-x86_64.dmg",
    f"farna-control-{_VERSION}-compose.tar.gz",
    f"farna-control_{_VERSION}_amd64.deb",
    # FAR-3216: the standalone evidence verifier is a release asset with no
    # version in its name, so it must not be expected inside the bundle.
    "verify_evidence_pack.py",
)
_FAKE_PG_DUMP = b"#!/bin/sh\necho 'pg_dump (PostgreSQL) 16.15'\n"
#: Bytes of the standalone verifier when a fixture ships it inside the bundle.
_VERIFIER_BYTES = b"#!/usr/bin/env python3\nprint('standalone evidence verifier')\n"


def _published_release(
    staging: Path,
    *,
    extra_entries: dict[str, str] | None = None,
    include_verifier_in_bundle: bool = False,
) -> SimpleNamespace:
    """The shared staged release, re-published with the real multi-platform manifest.

    ``include_verifier_in_bundle`` ships ``verify_evidence_pack.py`` INSIDE the
    tarball, which is the shape a pre-FAR-3216 binary needs: it has no
    known-unversioned exemption, so it treats the name as a bundle member and
    hash-checks the member against the manifest.
    """
    release = _upgrade_release_fixture(staging, _VERSION)
    bundle_root = staging / f"farna-control-{_VERSION}-linux-amd64"
    pg_dump = bundle_root / "pg" / "bin" / "pg_dump"
    pg_dump.write_bytes(_FAKE_PG_DUMP)
    if include_verifier_in_bundle:
        (bundle_root / "verify_evidence_pack.py").write_bytes(_VERIFIER_BYTES)

    def _executable_pg_dump(member: tarfile.TarInfo) -> tarfile.TarInfo:
        if member.name.endswith("/pg_dump"):
            member.mode = 0o755
        return member

    with tarfile.open(release.tarball, "w:gz") as archive:
        archive.add(str(bundle_root), arcname=bundle_root.name, filter=_executable_pg_dump)

    checksums = {release.tarball.name: hashlib.sha256(release.tarball.read_bytes()).hexdigest()}
    checksums.update({name: hashlib.sha256(name.encode()).hexdigest() for name in _SIBLING_ASSETS})
    if include_verifier_in_bundle:
        # The manifest entry now describes the bundle member's real bytes.
        checksums["verify_evidence_pack.py"] = hashlib.sha256(_VERIFIER_BYTES).hexdigest()
    checksums.update(extra_entries or {})
    body = manifest_module.build_release_manifest(
        release=f"bundle-v{_VERSION}",
        platform="multi-platform",
        generated_at="0" * 40,
        components={"linux": "amd64", "macos": "native"},
        artifacts=[{"name": name, "sha256": digest, "version": _VERSION} for name, digest in checksums.items()],
    )
    payload = json.dumps(body, indent=2, sort_keys=True).encode("utf-8")
    release.manifest.write_bytes(payload)
    signature = manifest_module.sign_release_bytes(payload, key_id=manifest_module._KEY_ID_CURRENT, private_key_hex=_UPGRADE_SIGNING_KEY_HEX)
    release.signature.write_text(json.dumps(signature), encoding="utf-8")
    return release


def _run_artifact_gates(release: SimpleNamespace, tmp_path: Path) -> Path:
    verified = upgrade_module._verify_release_stage(release.manifest, release.signature, release.tarball, _VERSION)
    bundle_dir = upgrade_module.extract_and_verify_bundle(release.tarball, tmp_path / "extracted")
    upgrade_module._verify_extracted_bundle_artifacts(bundle_dir, verified, release.tarball.name)
    return bundle_dir


def _data_dir_with_pg_major(tmp_path: Path, major: str) -> Path:
    data_dir = tmp_path / "data"
    (data_dir / "pgdata").mkdir(parents=True)
    (data_dir / "pgdata" / "PG_VERSION").write_text(f"{major}\n", encoding="utf-8")
    return data_dir


def test_sibling_release_assets_are_not_expected_inside_the_bundle(tmp_path, patched_trust_store):
    release = _published_release(tmp_path)

    bundle_dir = _run_artifact_gates(release, tmp_path)

    assert bundle_dir.name == f"farna-control-{_VERSION}-linux-amd64"


def test_unversioned_verifier_asset_is_a_sibling_release_asset(tmp_path):
    """FAR-3216: the unversioned verifier must not be read as a bundle member.

    Its name embeds no version, so the version-delimited shape cannot recognise
    it. Without the known-unversioned-asset exemption every upgrade to a release
    whose manifest lists it fails with "missing from the bundle".
    """
    release = f"bundle-v{_VERSION}"

    assert upgrade_module._is_sibling_release_asset("verify_evidence_pack.py", release, tmp_path) is True
    # A same-named file inside the extracted bundle is a bundle member, so the
    # exemption must not swallow it.
    (tmp_path / "verify_evidence_pack.py").write_bytes(b"bundle member")
    assert upgrade_module._is_sibling_release_asset("verify_evidence_pack.py", release, tmp_path) is False


def test_pre_exemption_binary_verifies_the_verifier_inside_the_bundle(tmp_path, patched_trust_store):
    """FAR-3216: an install that predates the exemption can still upgrade.

    That binary only knows the version-delimited shape, so it reads the
    unversioned name as a BUNDLE MEMBER. Shipping the verifier inside the
    tarball lets it find and hash-check the member instead of failing with
    "missing from the bundle".
    """
    release = _published_release(tmp_path, include_verifier_in_bundle=True)

    bundle_dir = _run_artifact_gates(release, tmp_path)

    assert (bundle_dir / "verify_evidence_pack.py").read_bytes() == _VERIFIER_BYTES


def test_a_tampered_in_bundle_verifier_still_refuses(tmp_path, patched_trust_store):
    """The bundle member is hash-checked, never skipped as a sibling asset."""
    release = _published_release(
        tmp_path,
        include_verifier_in_bundle=True,
        extra_entries={"verify_evidence_pack.py": "0" * 64},
    )

    with pytest.raises(upgrade_module.UpgradeError, match="sha256 MISMATCH"):
        _run_artifact_gates(release, tmp_path)


@pytest.mark.parametrize(
    ("entry", "refusal"),
    [
        pytest.param("pg/bin/psql", "missing from the bundle", id="missing-nested-member"),
        pytest.param("pg/bin/postgres", "sha256 MISMATCH", id="mismatched-nested-member"),
        pytest.param(f"lib/farna-{_VERSION}-extra.so", "missing from the bundle", id="missing-versioned-nested-member"),
        pytest.param("uninstall", "missing from the bundle", id="missing-root-member"),
        pytest.param("launcher", "sha256 MISMATCH", id="mismatched-root-member"),
        pytest.param("farna-control-9.9.9-compose.tar.gz", "missing from the bundle", id="other-version-name"),
        pytest.param(f"../farna-control-{_VERSION}-compose.tar.gz", "escapes the bundle root", id="traversal"),
    ],
)
def test_bad_bundle_member_entry_still_refuses(tmp_path, patched_trust_store, entry, refusal):
    release = _published_release(tmp_path, extra_entries={entry: "0" * 64})

    with pytest.raises(upgrade_module.UpgradeError, match=refusal):
        _run_artifact_gates(release, tmp_path)


def test_a_versioned_name_present_in_the_bundle_is_still_verified(tmp_path):
    name = f"farna-control-{_VERSION}-notes.txt"
    (tmp_path / name).write_bytes(b"tampered")
    release_manifest = manifest_module.ReleaseManifest(
        release=f"bundle-v{_VERSION}",
        platform="multi-platform",
        generated_at="0" * 40,
        components={},
        artifact_checksums={name: ("0" * 64, _VERSION)},
    )

    with pytest.raises(upgrade_module.UpgradeError, match="sha256 MISMATCH"):
        upgrade_module._verify_extracted_bundle_artifacts(tmp_path, release_manifest, "unrelated.tar.gz")


def test_pg_major_comes_from_the_bundle_when_the_manifest_names_none(tmp_path, monkeypatch):
    probed: list[str] = []

    def _probe(executable: str) -> int:
        probed.append(executable)
        return 16

    monkeypatch.setattr(upgrade_module, "pg_dump_client_major", _probe)
    bundle_dir = tmp_path / "bundle"

    upgrade_module._check_pg_major({"linux": "amd64"}, _data_dir_with_pg_major(tmp_path, "16"), bundle_dir)

    assert probed == [str(bundle_dir / "pg" / "bin" / upgrade_module.binary_name("pg_dump"))]


@pytest.mark.parametrize(
    ("bundle_major", "refusal"),
    [
        pytest.param(17, "major mismatch", id="different-major"),
        pytest.param(None, "no USABLE postgres version", id="unreadable-pg-dump"),
    ],
)
def test_pg_major_from_the_bundle_still_refuses(tmp_path, monkeypatch, bundle_major, refusal):
    monkeypatch.setattr(upgrade_module, "pg_dump_client_major", lambda _executable: bundle_major)
    data_dir = _data_dir_with_pg_major(tmp_path, "16")

    with pytest.raises(upgrade_module.UpgradeError, match=refusal):
        upgrade_module._check_pg_major({"linux": "amd64"}, data_dir, tmp_path / "bundle")


def test_a_garbled_manifest_pg_version_is_not_replaced_by_the_bundle_probe(tmp_path, monkeypatch):
    monkeypatch.setattr(upgrade_module, "pg_dump_client_major", lambda _executable: 16)
    data_dir = _data_dir_with_pg_major(tmp_path, "16")

    with pytest.raises(upgrade_module.UpgradeError, match="no USABLE postgres version"):
        upgrade_module._check_pg_major({"postgres": "unknown"}, data_dir, tmp_path / "bundle")


@pytest.mark.skipif(os.name != "posix", reason="posix symlinks only (TODO(P3) windows seam)")
def test_perform_upgrade_with_the_published_manifest_shape(tmp_path, monkeypatch, patched_trust_store):
    data_dir = tmp_path / "data"
    _upgrade_seed_data_dir(data_dir)
    install_root = tmp_path / "install-root"
    _upgrade_seed_install_root(install_root)
    staging = tmp_path / "releases"
    staging.mkdir()
    release = _published_release(staging)
    monkeypatch.setattr(upgrade_module, "assert_upgrade_platform", lambda: None)
    monkeypatch.setattr(upgrade_module, "stop_running_stack", lambda data_dir, **kwargs: None)
    monkeypatch.setattr(upgrade_module, "no_live_process_inside", lambda root: None)
    monkeypatch.setattr(upgrade_module, "pre_upgrade_dump", _upgrade_dump_seam(data_dir))
    monkeypatch.setattr(upgrade_module, "_bundle_alembic_revisions", lambda _bundle: {"3ab2c1d"})

    result = upgrade_module.perform_upgrade(
        data_dir,
        install_root=install_root,
        target_version=f"bundle-v{_VERSION}",
        fetch=_upgrade_fetch_seam(release),
        boot=lambda boot_argv, *, api_port: 0,
    )

    assert result.version == _VERSION
    assert (install_root / "current").resolve(strict=True) == (install_root / "versions" / _VERSION).resolve(strict=True)
