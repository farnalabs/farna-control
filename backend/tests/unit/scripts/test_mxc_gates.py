"""Prove ``scripts/mxc_gates.py`` fails when the MXC telemetry posture changes.

The gates are the only thing standing between an MXC bump and a silently
telemetry-routed executor inside every native bundle, so each case here is
chosen so that DELETING the gate (or inverting its comparison) fails the test:

* a routed ``provider_def.rs`` must fail, and the non-routed form must pass;
* a keyword or privacy tag other than the provider-local values must fail;
* a missing ``provider_def.rs`` must fail (nothing checked is not a pass);
* a telemetry-named output component must fail;
* a telemetry endpoint string must fail whether it is stored as UTF-8 or UTF-16,
  which is the encoding a Latin1-only scan would miss;
* a missing expected asset must fail, and a staged artefact must verify;
* a single flipped byte in a downloaded artefact must fail verification.

The CLI is executed as the shipped file (not imported) so the exit-code
vocabulary the workflow depends on - 0 pass, 1 gate failure, 2 cannot run - is
what these tests actually assert.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest


def _repo_root() -> Path:
    for parent in Path(__file__).resolve().parents:
        if (parent / "scripts" / "mxc_gates.py").is_file():
            return parent
    raise RuntimeError("Could not find repo root (scripts/mxc_gates.py)")


REPO_ROOT = _repo_root()
SCRIPT = REPO_ROOT / "scripts" / "mxc_gates.py"
SHIPPED_PIN = REPO_ROOT / "deploy" / "mxc" / "PIN.json"

_COMMIT = "7bf210247986cb73b1b314df60c2f1109c479c0b"

#: The real non-routed output of ``build_mxc_telemetry.rs`` for an OSS build.
_PROVIDER_DEF_OK = 'tracelogging::define_provider!(MXC_PROVIDER, "Microsoft.MXC");\npub const IS_UTC_ROUTED: bool = false;\npub(crate) const MXC_EVENT_KEYWORD: u64 = 0x1; // provider-local, no UTC meaning\npub(crate) const MXC_PRIVACY_TAG: u64 = 0x0; // not telemetry-classified (local ETW only)\n'


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv: this interpreter and a repository-owned script
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def _pin_payload() -> dict[str, Any]:
    return {
        "schema": 1,
        "tag": "v1.0.0",
        "commit": _COMMIT,
        "source_url": "https://github.com/microsoft/mxc",
        "licence": "MIT",
        "rust_channel": "1.93",
        "telemetry_posture": {
            "switch": "MXC_TELEMETRY_PROVIDER_GROUP_GUID",
            "switch_must_be": "unset",
            "provider_def_must_contain": [
                "IS_UTC_ROUTED: bool = false",
                "MXC_EVENT_KEYWORD: u64 = 0x1;",
                "MXC_PRIVACY_TAG: u64 = 0x0;",
            ],
            "provider_def_must_not_contain": ["group_id("],
            "forbidden_endpoint_strings": [
                "vortex",
                "events.data.microsoft.com",
                "self.events.data.microsoft.com",
                "settings-win.data.microsoft.com",
                "watson.telemetry",
            ],
            "forbidden_component_substrings": ["telemetry"],
        },
        "platforms": [
            {
                "id": "linux-x64",
                "runner": "ubuntu-22.04",
                "target": "x86_64-unknown-linux-gnu",
                "cargo_packages": ["lxc"],
                "executor": "lxc-exec",
                "assets": ["lxc-exec", "unix-test-proxy"],
                "smoke": "linux-lxc",
            }
        ],
    }


def _write_pin(tmp_path: Path, payload: dict[str, Any] | None = None) -> Path:
    path = tmp_path / "PIN.json"
    path.write_text(json.dumps(payload or _pin_payload()), encoding="utf-8")
    return path


def _provider_def(target_root: Path, text: str) -> Path:
    out = target_root / "x86_64-unknown-linux-gnu" / "release" / "build" / "mxc-sdk-abc" / "out"
    out.mkdir(parents=True, exist_ok=True)
    path = out / "provider_def.rs"
    path.write_text(text, encoding="utf-8")
    return path


def _build_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "release"
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("lxc-exec", "unix-test-proxy"):
        (directory / name).write_bytes(b"\x7fELF fake executor " + name.encode())
    return directory


# ---------------------------------------------------------------------------
# provider_def.rs posture
# ---------------------------------------------------------------------------


def test_a_non_routed_provider_def_passes(tmp_path: Path) -> None:
    _provider_def(tmp_path / "target", _PROVIDER_DEF_OK)
    result = _run(
        "check-provider-def",
        "--pin",
        str(_write_pin(tmp_path)),
        "--target-root",
        str(tmp_path / "target"),
    )
    assert result.returncode == 0, result.stderr
    assert "non-routed" in result.stdout


def test_a_routed_provider_def_fails_on_group_id(tmp_path: Path) -> None:
    routed = 'tracelogging::define_provider!(MXC_PROVIDER, "Microsoft.MXC", group_id("00000000-0000-0000-0000-000000000001"));\npub const IS_UTC_ROUTED: bool = true;\n'
    _provider_def(tmp_path / "target", routed)
    result = _run(
        "check-provider-def",
        "--pin",
        str(_write_pin(tmp_path)),
        "--target-root",
        str(tmp_path / "target"),
    )
    assert result.returncode == 1
    assert "group_id(" in result.stderr
    assert "IS_UTC_ROUTED: bool = false" in result.stderr


def test_a_measure_keyword_fails(tmp_path: Path) -> None:
    text = _PROVIDER_DEF_OK.replace("MXC_EVENT_KEYWORD: u64 = 0x1;", "MXC_EVENT_KEYWORD: u64 = 0x0000_4000_0000_0000;")
    _provider_def(tmp_path / "target", text)
    result = _run(
        "check-provider-def",
        "--pin",
        str(_write_pin(tmp_path)),
        "--target-root",
        str(tmp_path / "target"),
    )
    assert result.returncode == 1
    assert "MXC_EVENT_KEYWORD" in result.stderr


def test_a_product_and_service_usage_privacy_tag_fails(tmp_path: Path) -> None:
    text = _PROVIDER_DEF_OK.replace("MXC_PRIVACY_TAG: u64 = 0x0;", "MXC_PRIVACY_TAG: u64 = 0x0000_0000_0200_0000;")
    _provider_def(tmp_path / "target", text)
    result = _run(
        "check-provider-def",
        "--pin",
        str(_write_pin(tmp_path)),
        "--target-root",
        str(tmp_path / "target"),
    )
    assert result.returncode == 1
    assert "MXC_PRIVACY_TAG" in result.stderr


def test_no_generated_provider_def_fails(tmp_path: Path) -> None:
    (tmp_path / "target").mkdir()
    result = _run(
        "check-provider-def",
        "--pin",
        str(_write_pin(tmp_path)),
        "--target-root",
        str(tmp_path / "target"),
    )
    assert result.returncode == 1
    assert "no generated provider_def.rs" in result.stderr


# ---------------------------------------------------------------------------
# staging gates
# ---------------------------------------------------------------------------


def _stage(tmp_path: Path, build_dir: Path, out_dir: Path | None = None) -> subprocess.CompletedProcess[str]:
    target = out_dir if out_dir is not None else tmp_path / "artefacts" / "linux-x64"
    return _run(
        "stage",
        "--pin",
        str(_write_pin(tmp_path)),
        "--platform",
        "linux-x64",
        "--from",
        str(build_dir),
        "--out",
        str(target),
    )


def _artefact_root(tmp_path: Path) -> str:
    return str(tmp_path / "artefacts")


def test_a_clean_build_stages_with_sha256sums(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    result = _stage(tmp_path, build_dir)
    assert result.returncode == 0, result.stderr

    out = tmp_path / "artefacts" / "linux-x64"
    manifest = json.loads((out / "build-info.json").read_text(encoding="utf-8"))
    assert manifest["mxc"]["commit"] == _COMMIT
    assert manifest["platform"] == "linux-x64"

    sums = (out / "SHA256SUMS").read_text(encoding="utf-8")
    expected = hashlib.sha256((build_dir / "lxc-exec").read_bytes()).hexdigest()
    assert f"{expected}  lxc-exec" in sums

    # The artefact records the scan it passed, not only that it did not fail.
    gates = manifest["gates"]
    assert gates["endpoint_scan_assets"] == 2
    assert gates["findings"] == 0
    assert "utf-16-le at byte offset 1" in gates["endpoint_scan_decodings"]
    assert "telemetry gates:" in result.stdout


def test_a_missing_executor_fails(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    (build_dir / "lxc-exec").unlink()
    result = _stage(tmp_path, build_dir)
    assert result.returncode == 1
    assert "'lxc-exec'" in result.stderr


def test_a_telemetry_named_component_fails(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    (build_dir / "mxc-telemetry-uploader").write_bytes(b"binary")
    result = _stage(tmp_path, build_dir)
    assert result.returncode == 1
    assert "telemetry" in result.stderr


def test_a_utf8_endpoint_string_fails(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    with (build_dir / "lxc-exec").open("ab") as handle:
        handle.write(b"\x00vortex\x00")
    result = _stage(tmp_path, build_dir)
    assert result.returncode == 1
    assert "vortex" in result.stderr
    assert "utf-8" in result.stderr


def test_a_utf16le_endpoint_string_fails(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    with (build_dir / "lxc-exec").open("ab") as handle:
        handle.write("events.data.microsoft.com".encode("utf-16-le"))
    result = _stage(tmp_path, build_dir)
    assert result.returncode == 1
    assert "events.data.microsoft.com" in result.stderr
    assert "utf-16-le" in result.stderr


def test_a_utf16be_endpoint_string_fails(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    with (build_dir / "lxc-exec").open("ab") as handle:
        handle.write("watson.telemetry".encode("utf-16-be"))
    result = _stage(tmp_path, build_dir)
    assert result.returncode == 1
    assert "watson.telemetry" in result.stderr
    assert "utf-16-be" in result.stderr


# ---------------------------------------------------------------------------
# artefact verification (what a downloaded artefact must still prove)
# ---------------------------------------------------------------------------


def test_a_staged_artefact_verifies(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    assert _stage(tmp_path, build_dir).returncode == 0
    result = _run(
        "verify-artefacts",
        "--pin",
        str(_write_pin(tmp_path)),
        "--root",
        _artefact_root(tmp_path),
    )
    assert result.returncode == 0, result.stderr
    assert "artefact contract ok" in result.stdout


def test_a_tampered_asset_fails_verification(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    assert _stage(tmp_path, build_dir).returncode == 0
    staged = tmp_path / "artefacts" / "linux-x64" / "lxc-exec"
    staged.write_bytes(staged.read_bytes() + b"tampered")
    result = _run(
        "verify-artefacts",
        "--pin",
        str(_write_pin(tmp_path)),
        "--root",
        _artefact_root(tmp_path),
    )
    assert result.returncode == 1
    assert "sha256" in result.stderr.lower()


def test_a_missing_platform_artefact_fails_verification(tmp_path: Path) -> None:
    (tmp_path / "empty").mkdir()
    result = _run(
        "verify-artefacts",
        "--pin",
        str(_write_pin(tmp_path)),
        "--root",
        str(tmp_path / "empty"),
    )
    assert result.returncode == 1
    assert "no downloaded artefact directory" in result.stderr


# ---------------------------------------------------------------------------
# pin handling
# ---------------------------------------------------------------------------


def test_the_shipped_pin_matches_the_shipped_workflow() -> None:
    """The checked-in pin must be usable by the workflow as-is."""
    assert SHIPPED_PIN.is_file(), "deploy/mxc/PIN.json is missing"
    result = _run("matrix", "--pin", str(SHIPPED_PIN))
    assert result.returncode == 0, result.stderr
    outputs = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    matrix = json.loads(outputs["matrix"])
    ids = [entry["id"] for entry in matrix["include"]]
    expected = {"windows-x64", "linux-x64", "linux-arm64", "macos-arm64", "macos-x64"}
    assert set(ids) == expected
    assert outputs["commit"] == _COMMIT


def test_a_bad_commit_is_a_cannot_run_not_a_pass(tmp_path: Path) -> None:
    payload = _pin_payload()
    payload["commit"] = "not-a-sha"
    result = _run("validate-pin", "--pin", str(_write_pin(tmp_path, payload)))
    assert result.returncode == 2
    assert "cannot run" in result.stderr or "could not run" in result.stderr


@pytest.mark.parametrize("missing", ["commit", "telemetry_posture", "platforms"])
def test_a_pin_missing_a_required_key_is_a_cannot_run(tmp_path: Path, missing: str) -> None:
    payload = _pin_payload()
    del payload[missing]
    result = _run("validate-pin", "--pin", str(_write_pin(tmp_path, payload)))
    assert result.returncode == 2
