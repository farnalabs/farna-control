"""The staged Windows bundle must satisfy the launcher's own resolver contract.

FAR-2556: the artifact workflow staged PostgreSQL as ``pg\\bin`` and Valkey as
``redis\\valkey-*.exe``, while the launcher resolves all five bundled
executables from ONE directory and PostgreSQL reads ``share``/``lib`` beside its
own executable's bin directory. The produced bundle looked complete to a
file-existence checklist and could not boot: the resolver found no binaries where
it looks, and ``initdb`` had no ``postgres.bki``.

FAR-2323: the Windows bundle ships GarnetServer (native Windows/.NET) as its
Redis-compatible server, so the Windows resolver tuple is ``initdb``,
``postgres``, ``pg_isready`` and ``GarnetServer`` - no ``redis-server`` /
``redis-cli``. POSIX keeps the existing Redis/Valkey tuple unchanged.

``scripts/windows/check_windows_bundle_payload.py`` is the build-time gate that
asserts the produced tree against the launcher's own Windows requirement tuple.
These tests drive that gate against the broken layout and the staged one, so the
regression cannot return silently, and pin the gate's inputs (the executable
names and the Windows ``.exe`` suffix) to the resolver.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

from farna.launcher import platform as launcher_platform
from farna.launcher.entry import (
    POSIX_REQUIRED_BUNDLED_BINARIES,
    WINDOWS_REQUIRED_BUNDLED_BINARIES,
)

_REPO_ROOT = Path(__file__).resolve().parents[4]
_GATE_PATH = _REPO_ROOT / "scripts" / "windows" / "check_windows_bundle_payload.py"

# The delivered Windows executables. PostgreSQL plus the Garnet server; POSIX
# keeps redis-server/redis-cli.
_POSTGRES_EXECUTABLES = ("initdb.exe", "postgres.exe", "pg_isready.exe")
_GARNET_EXECUTABLES = ("GarnetServer.exe",)
_SHARE_FILES = ("postgres.bki", "postgresql.conf.sample", "extension/plpgsql.control")


def _load_gate() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_windows_bundle_payload", _GATE_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def gate() -> ModuleType:
    return _load_gate()


def _write(path: Path, text: str = "fixture") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _stage_delivered_layout(root: Path) -> None:
    """The layout Invoke-WindowsBundleStaging produces: one bin dir plus share/lib."""
    for executable in _POSTGRES_EXECUTABLES + _GARNET_EXECUTABLES:
        _write(root / "bin" / executable)
    _write(root / "bin" / "modulo.exe")
    _write(root / "bin" / "GarnetServer.dll")
    for relative in _SHARE_FILES:
        _write(root / "share" / relative)
    _write(root / "share" / "timezone" / "UTC")
    _write(root / "lib" / "plpgsql.dll")
    _stage_mxc_layout(root / "mxc")


def _stage_mxc_layout(mxc: Path) -> None:
    """The pinned MXC Windows executor tree staged at <bundle>/mxc (FAR-3318)."""
    pin = json.loads((_REPO_ROOT / "deploy" / "mxc" / "PIN.json").read_text(encoding="utf-8"))
    platform = next(entry for entry in pin["platforms"] if entry["id"] == "windows-x64")
    assets = list(platform["assets"])
    for name in assets:
        _write(mxc / name, f"fixture {name}")
    _write(mxc / "LICENSE", "\n".join(pin["licence_text_must_contain"]) + "\n")
    provider_relative = "provider-def/00/provider_def.rs"
    _write(mxc / provider_relative, "\n".join(pin["telemetry_posture"]["provider_def_must_contain"]) + "\n")
    asset_records = [
        {
            "name": name,
            "size": (mxc / name).stat().st_size,
            "sha256": hashlib.sha256((mxc / name).read_bytes()).hexdigest(),
        }
        for name in assets
    ]
    licence_bytes = (mxc / "LICENSE").read_bytes()
    provider_bytes = (mxc / provider_relative).read_bytes()
    manifest = {
        "schema": 1,
        "platform": "windows-x64",
        "executor": platform["executor"],
        "containment": platform["containment"],
        "runner": platform["runner"],
        "target": platform["target"],
        "mxc": {
            "tag": pin["tag"],
            "commit": pin["commit"],
            "source_url": pin["source_url"],
            "licence": pin["licence"],
            "rust_channel": pin["rust_channel"],
        },
        "assets": asset_records,
        "licence": {
            "spdx": pin["licence"],
            "file": "LICENSE",
            "source_path": pin["licence_file"],
            "size": len(licence_bytes),
            "sha256": hashlib.sha256(licence_bytes).hexdigest(),
        },
        "notices": [],
        "provider_defs": [
            {
                "file": provider_relative,
                "source_path": provider_relative,
                "size": len(provider_bytes),
                "sha256": hashlib.sha256(provider_bytes).hexdigest(),
            }
        ],
        "gates": {"findings": 0},
    }
    _write(mxc / "build-info.json", json.dumps(manifest))
    covered = [*assets, "LICENSE", provider_relative]
    sums = "".join(f"{hashlib.sha256((mxc / name).read_bytes()).hexdigest()}  {name}\n" for name in covered)
    _write(mxc / "SHA256SUMS", sums)


def _stage_bin_only_layout(root: Path) -> None:
    """The pre-FAR-2556 layout: pg\\bin and a separate server tree, no share/lib."""
    for executable in _POSTGRES_EXECUTABLES:
        _write(root / "pg" / "bin" / executable)
    _write(root / "garnet" / "GarnetServer.exe")
    _write(root / "bin" / "modulo.exe")


def test_gate_reads_its_executable_names_from_the_windows_resolver(gate: ModuleType) -> None:
    assert gate.required_executables() == tuple(f"{name}.exe" for name in WINDOWS_REQUIRED_BUNDLED_BINARIES)


def test_windows_resolver_tuple_requires_garnet_and_drops_redis() -> None:
    assert WINDOWS_REQUIRED_BUNDLED_BINARIES == ("initdb", "postgres", "pg_isready", "GarnetServer")
    assert "redis-server" not in WINDOWS_REQUIRED_BUNDLED_BINARIES
    assert "redis-cli" not in WINDOWS_REQUIRED_BUNDLED_BINARIES


def test_posix_resolver_tuple_is_unchanged() -> None:
    assert POSIX_REQUIRED_BUNDLED_BINARIES == ("initdb", "postgres", "pg_isready", "redis-server", "redis-cli")


def test_gate_executable_suffix_matches_the_resolver_on_windows(gate: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    # binary_name() appends the platform suffix, so the gate's literal ".exe" is
    # correct only while that holds. Pin the two against each other.
    monkeypatch.setattr(launcher_platform, "is_windows", lambda: True)
    for name, staged in zip(WINDOWS_REQUIRED_BUNDLED_BINARIES, gate.required_executables(), strict=True):
        assert launcher_platform.binary_name(name) == staged


def test_gate_accepts_the_delivered_layout(gate: ModuleType, tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    _stage_delivered_layout(bundle)

    assert not gate.check_bundle(bundle)
    assert gate.main(["--bundle", str(bundle)]) == 0


def test_gate_rejects_the_bin_only_layout_that_shipped(gate: ModuleType, tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    _stage_bin_only_layout(bundle)

    problems = gate.check_bundle(bundle)
    assert problems
    # Every required executable is missing from <bundle>/bin, which is the one
    # directory the launcher resolves, and so are the PostgreSQL support trees.
    for executable in gate.required_executables():
        assert any(f"bin/{executable}" in problem for problem in problems), executable
    assert any("share/postgres.bki" in problem for problem in problems)
    assert any("/lib" in problem for problem in problems)
    assert gate.main(["--bundle", str(bundle)]) == 1


def test_gate_rejects_a_bundle_without_the_postgres_catalogue(gate: ModuleType, tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    _stage_delivered_layout(bundle)
    (bundle / "share" / "postgres.bki").unlink()

    problems = gate.check_bundle(bundle)
    assert any("share/postgres.bki" in problem for problem in problems)


def test_gate_rejects_a_bundle_without_timezone_rules(gate: ModuleType, tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    _stage_delivered_layout(bundle)
    (bundle / "share" / "timezone" / "UTC").unlink()
    (bundle / "share" / "timezone").rmdir()

    problems = gate.check_bundle(bundle)
    assert any("share/timezone" in problem for problem in problems)


def test_gate_rejects_an_empty_module_directory(gate: ModuleType, tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    _stage_delivered_layout(bundle)
    (bundle / "lib" / "plpgsql.dll").unlink()

    problems = gate.check_bundle(bundle)
    assert any("*.dll" in problem for problem in problems)


def test_gate_rejects_a_missing_module_directory(gate: ModuleType, tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    _stage_delivered_layout(bundle)
    (bundle / "lib" / "plpgsql.dll").unlink()
    (bundle / "lib").rmdir()

    problems = gate.check_bundle(bundle)
    assert any(problem.startswith("lib/ is missing") for problem in problems)


def test_gate_rejects_a_bundle_that_still_ships_redis_instead_of_garnet(gate: ModuleType, tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    _stage_delivered_layout(bundle)
    (bundle / "bin" / "GarnetServer.exe").unlink()
    _write(bundle / "bin" / "redis-server.exe")
    _write(bundle / "bin" / "redis-cli.exe")

    problems = gate.check_bundle(bundle)
    assert any("bin/GarnetServer.exe" in problem for problem in problems)


def test_gate_rejects_a_bundle_missing_the_mxc_executor(gate: ModuleType, tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    _stage_delivered_layout(bundle)
    (bundle / "mxc" / "wxc-exec.exe").unlink()

    problems = gate.check_bundle(bundle)
    assert any("wxc-exec.exe" in problem and "missing" in problem for problem in problems)
    assert gate.main(["--bundle", str(bundle)]) == 1


def test_gate_rejects_a_tampered_mxc_executor_digest(gate: ModuleType, tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    _stage_delivered_layout(bundle)
    (bundle / "mxc" / "wxc-exec.exe").write_text("tampered", encoding="utf-8")

    problems = gate.check_bundle(bundle)
    assert any("does not match the manifest" in problem for problem in problems)


def test_gate_rejects_a_bundle_missing_the_mxc_licence(gate: ModuleType, tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    _stage_delivered_layout(bundle)
    (bundle / "mxc" / "LICENSE").unlink()

    problems = gate.check_bundle(bundle)
    assert any("LICENSE is missing" in problem for problem in problems)


def test_gate_rejects_unlisted_files_in_the_mxc_tree(gate: ModuleType, tmp_path: Path) -> None:
    bundle = tmp_path / "bundle"
    _stage_delivered_layout(bundle)
    (bundle / "mxc" / "unlisted.bin").write_bytes(b"extra")

    problems = gate.check_bundle(bundle)
    assert any("unexpected file 'unlisted.bin' is not covered by SHA256SUMS" in problem for problem in problems)
    assert gate.main(["--bundle", str(bundle)]) == 1


def test_gate_fails_when_the_bundle_root_is_missing(gate: ModuleType, tmp_path: Path) -> None:
    assert gate.main(["--bundle", str(tmp_path / "absent")]) == 1
