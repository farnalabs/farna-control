"""Prove ``scripts/mxc_gates.py`` fails when the MXC build contract changes.

Every assertion is driven from the checked-in ``deploy/mxc/PIN.json``: tests
load the real pin and mutate a deep copy rather than duplicating its payload or
hardcoding the commit, so a bump only edits ``PIN.json``.

Each case is chosen so that DELETING the gate (or inverting its comparison)
fails the test:

* a routed ``provider_def.rs`` must fail, wherever it lives under the cargo
  target directory, and the non-routed form must pass;
* a keyword or privacy tag other than the provider-local values must fail;
* a missing ``provider_def.rs`` must fail (nothing checked is not a pass);
* a telemetry-named output component must fail, including one nested in a
  subdirectory and a known telemetry component name from the pin;
* a telemetry endpoint string must fail whether it is stored as UTF-8, UTF-16
  (either endianness, either byte offset) or UTF-32 (either endianness, any
  byte offset);
* a missing or empty expected asset must fail;
* a missing licence, or a licence missing the MIT copyright / permission
  notice, must fail, and a declared NOTICE file must be staged;
* verify-artefacts must re-run the provider_def, component, endpoint and
  licence gates on the downloaded bytes: tampering a downloaded file and then
  rewriting the manifest and SHA256SUMS to match must STILL fail;
* the toolchain gate must compare both the pinned toolchain file and the
  observed rustc/cargo/active toolchain against the pin's ``rust_channel``;
* the matrix emits the pin's switch name/value, channel, toolchain file,
  containment and executor;
* a pin bump that breaks pin shape is a cannot-run (exit 2), never a pass.

The CLI is executed as the shipped file (not imported) so the exit-code
vocabulary the workflow depends on - 0 pass, 1 gate failure, 2 cannot run - is
what these tests actually assert.
"""

from __future__ import annotations

import copy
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
SHIPPED_PIN_PATH = REPO_ROOT / "deploy" / "mxc" / "PIN.json"
SHIPPED_PIN: dict[str, Any] = json.loads(SHIPPED_PIN_PATH.read_text(encoding="utf-8"))
_COMMIT = SHIPPED_PIN["commit"]
_PLATFORM_ID = "linux-x64"
_PLATFORM = next(platform for platform in SHIPPED_PIN["platforms"] if platform["id"] == _PLATFORM_ID)
_NEEDLES = SHIPPED_PIN["telemetry_posture"]["forbidden_endpoint_strings"]


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv: this interpreter and a repository-owned script
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )


def _write_pin(tmp_path: Path, payload: dict[str, Any] | None = None) -> Path:
    path = tmp_path / "PIN.json"
    path.write_text(json.dumps(payload if payload is not None else SHIPPED_PIN), encoding="utf-8")
    return path


def _provider_def_text(pin: dict[str, Any] | None = None, *, routed: bool = False) -> str:
    pin = pin or SHIPPED_PIN
    posture = pin["telemetry_posture"]
    if not routed:
        return "\n".join(posture["provider_def_must_contain"]) + "\n"
    forbidden = posture["provider_def_must_not_contain"][0]
    lines = [f'{forbidden}"00000000-0000-0000-0000-000000000001")']
    lines.extend(line for line in posture["provider_def_must_contain"] if "IS_UTC_ROUTED" not in line)
    lines.append("IS_UTC_ROUTED: bool = true;")
    return "\n".join(lines) + "\n"


def _provider_def(target_root: Path, text: str, *, crate: str = "mxc-sdk-abc") -> Path:
    out = target_root / "x86_64-unknown-linux-gnu" / "release" / "build" / crate / "out"
    out.mkdir(parents=True, exist_ok=True)
    path = out / "provider_def.rs"
    path.write_text(text, encoding="utf-8")
    return path


def _licence_text(pin: dict[str, Any] | None = None) -> str:
    pin = pin or SHIPPED_PIN
    return "\n".join(pin["licence_text_must_contain"]) + "\n"


def _source_root(tmp_path: Path, pin: dict[str, Any] | None = None) -> Path:
    pin = pin or SHIPPED_PIN
    root = tmp_path / "mxc-src"
    root.mkdir(parents=True, exist_ok=True)
    licence_path = root / pin["licence_file"]
    licence_path.parent.mkdir(parents=True, exist_ok=True)
    licence_path.write_text(_licence_text(pin), encoding="utf-8")
    for notice in pin["notice_files"]:
        notice_path = root / notice
        notice_path.parent.mkdir(parents=True, exist_ok=True)
        notice_path.write_text("notice text\n", encoding="utf-8")
    return root


def _build_dir(tmp_path: Path, pin: dict[str, Any] | None = None, platform: dict[str, Any] | None = None) -> Path:
    pin = pin or SHIPPED_PIN
    platform = platform or _PLATFORM
    directory = tmp_path / "release"
    directory.mkdir(parents=True, exist_ok=True)
    for name in platform["assets"]:
        (directory / name).write_bytes(b"\x7fELF fake executor " + name.encode())
    return directory


def _stage(
    tmp_path: Path,
    build_dir: Path,
    *,
    pin: dict[str, Any] | None = None,
    platform_id: str = _PLATFORM_ID,
    source_root: Path | None = None,
    provider_def_root: Path | None = None,
    out_dir: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    pin = pin or SHIPPED_PIN
    if provider_def_root is None:
        provider_def_root = tmp_path / "target"
        if not (provider_def_root / "x86_64-unknown-linux-gnu" / "release" / "build" / "mxc-sdk-abc" / "out" / "provider_def.rs").is_file():
            _provider_def(provider_def_root, _provider_def_text(pin))
    if source_root is None:
        source_root = _source_root(tmp_path, pin)
    target = out_dir if out_dir is not None else tmp_path / "artefacts" / platform_id
    return _run(
        "stage",
        "--pin",
        str(_write_pin(tmp_path, pin)),
        "--platform",
        platform_id,
        "--from",
        str(build_dir),
        "--source-root",
        str(source_root),
        "--provider-def-root",
        str(provider_def_root),
        "--out",
        str(target),
    )


def _artefact_root(tmp_path: Path) -> Path:
    return tmp_path / "artefacts"


def _stage_all(tmp_path: Path, pin: dict[str, Any] | None = None) -> Path:
    """Stage one fake artefact for every platform declared in the pin."""
    pin = pin or SHIPPED_PIN
    source_root = _source_root(tmp_path, pin)
    provider_def_root = tmp_path / "target"
    _provider_def(provider_def_root, _provider_def_text(pin))
    pin_path = _write_pin(tmp_path, pin)
    for platform in pin["platforms"]:
        build_dir = tmp_path / f"release-{platform['id']}"
        build_dir.mkdir(parents=True, exist_ok=True)
        for name in platform["assets"]:
            (build_dir / name).write_bytes(b"\x7fELF fake executor " + name.encode())
        out_dir = _artefact_root(tmp_path) / platform["id"]
        result = _run(
            "stage",
            "--pin",
            str(pin_path),
            "--platform",
            platform["id"],
            "--from",
            str(build_dir),
            "--source-root",
            str(source_root),
            "--provider-def-root",
            str(provider_def_root),
            "--out",
            str(out_dir),
        )
        assert result.returncode == 0, result.stderr
    return _artefact_root(tmp_path)


def _rewrite_downloaded_file(out_dir: Path, relative: str, new_bytes: bytes) -> None:
    """Rewrite one downloaded file AND make the manifest/SHA256SUMS agree with it.

    Used to prove the substantive gates are re-run on the downloaded bytes
    rather than the verifier trusting a self-consistent manifest.
    """
    path = out_dir / relative
    path.write_bytes(new_bytes)
    digest = hashlib.sha256(new_bytes).hexdigest()
    size = len(new_bytes)

    manifest_path = out_dir / "build-info.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for record in manifest.get("assets") or []:
        if isinstance(record, dict) and record.get("name") == relative:
            record["sha256"] = digest
            record["size"] = size
    licence = manifest.get("licence")
    if isinstance(licence, dict) and licence.get("file") == relative:
        licence["sha256"] = digest
        licence["size"] = size
    for key in ("notices", "provider_defs"):
        for record in manifest.get(key) or []:
            if isinstance(record, dict) and record.get("file") == relative:
                record["sha256"] = digest
                record["size"] = size
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")

    sums_path = out_dir / "SHA256SUMS"
    lines = sums_path.read_text(encoding="utf-8").splitlines()
    updated = []
    for line in lines:
        _, _, name = line.partition("  ")
        updated.append(f"{digest}  {name}" if name == relative else line)
    sums_path.write_text("\n".join(updated) + "\n", encoding="utf-8", newline="\n")


# ---------------------------------------------------------------------------
# provider_def.rs posture
# ---------------------------------------------------------------------------


def test_a_non_routed_provider_def_passes(tmp_path: Path) -> None:
    _provider_def(tmp_path / "target", _provider_def_text())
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
    _provider_def(tmp_path / "target", _provider_def_text(routed=True))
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


def test_a_provider_def_outside_an_mxc_sdk_path_is_still_checked(tmp_path: Path) -> None:
    valid = _provider_def(tmp_path / "target", _provider_def_text(), crate="mxc-sdk-abc")
    other = _provider_def(tmp_path / "target", _provider_def_text(routed=True), crate="renamed-crate-xyz")
    result = _run(
        "check-provider-def",
        "--pin",
        str(_write_pin(tmp_path)),
        "--target-root",
        str(tmp_path / "target"),
    )
    assert result.returncode == 1
    assert valid.name == "provider_def.rs"
    assert str(other) in result.stderr
    assert "group_id(" in result.stderr


def test_a_measure_keyword_fails(tmp_path: Path) -> None:
    keyword_line = next(line for line in SHIPPED_PIN["telemetry_posture"]["provider_def_must_contain"] if "MXC_EVENT_KEYWORD" in line)
    text = _provider_def_text().replace(keyword_line, "MXC_EVENT_KEYWORD: u64 = 0x0000_4000_0000_0000;")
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
    tag_line = next(line for line in SHIPPED_PIN["telemetry_posture"]["provider_def_must_contain"] if "MXC_PRIVACY_TAG" in line)
    text = _provider_def_text().replace(tag_line, "MXC_PRIVACY_TAG: u64 = 0x0000_0000_0200_0000;")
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
# toolchain gate
# ---------------------------------------------------------------------------


def _toolchain_source(tmp_path: Path, channel: str) -> Path:
    root = tmp_path / "mxc-src"
    path = root / SHIPPED_PIN["toolchain_file"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'[toolchain]\nchannel = "{channel}"\n', encoding="utf-8")
    return root


def _observed_toolchain(tmp_path: Path, channel: str, *, active: str | None = None, rustc: str | None = None, cargo: str | None = None) -> Path:
    path = tmp_path / "toolchain.txt"
    path.write_text(
        "\n".join(
            [
                f"{active or channel + '-x86_64-unknown-linux-gnu'} (overridden by 'src/rust-toolchain.toml')",
                f"rustc {rustc or channel + '.1'} (01f6ddf75 2026-02-11)",
                f"cargo {cargo or channel + '.1'} (083ac5135 2025-12-15)",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return path


def test_a_matching_toolchain_passes(tmp_path: Path) -> None:
    channel = SHIPPED_PIN["rust_channel"]
    result = _run(
        "check-toolchain",
        "--pin",
        str(_write_pin(tmp_path)),
        "--source-root",
        str(_toolchain_source(tmp_path, channel)),
        "--observed",
        str(_observed_toolchain(tmp_path, channel)),
    )
    assert result.returncode == 0, result.stderr
    assert "toolchain ok" in result.stdout


def test_an_observed_rustc_version_mismatch_fails(tmp_path: Path) -> None:
    channel = SHIPPED_PIN["rust_channel"]
    result = _run(
        "check-toolchain",
        "--pin",
        str(_write_pin(tmp_path)),
        "--source-root",
        str(_toolchain_source(tmp_path, channel)),
        "--observed",
        str(_observed_toolchain(tmp_path, channel, rustc="9.99.0")),
    )
    assert result.returncode == 1
    assert "rustc version" in result.stderr
    assert channel in result.stderr


def test_an_observed_active_toolchain_mismatch_fails(tmp_path: Path) -> None:
    channel = SHIPPED_PIN["rust_channel"]
    result = _run(
        "check-toolchain",
        "--pin",
        str(_write_pin(tmp_path)),
        "--source-root",
        str(_toolchain_source(tmp_path, channel)),
        "--observed",
        str(_observed_toolchain(tmp_path, channel, active="9.99-x86_64-unknown-linux-gnu")),
    )
    assert result.returncode == 1
    assert "active toolchain" in result.stderr


def test_a_toolchain_file_channel_mismatch_fails(tmp_path: Path) -> None:
    channel = SHIPPED_PIN["rust_channel"]
    result = _run(
        "check-toolchain",
        "--pin",
        str(_write_pin(tmp_path)),
        "--source-root",
        str(_toolchain_source(tmp_path, "9.99")),
        "--observed",
        str(_observed_toolchain(tmp_path, channel)),
    )
    assert result.returncode == 1
    assert "channel is '9.99'" in result.stderr


def test_a_missing_toolchain_file_fails(tmp_path: Path) -> None:
    channel = SHIPPED_PIN["rust_channel"]
    source = tmp_path / "empty-source"
    source.mkdir()
    result = _run(
        "check-toolchain",
        "--pin",
        str(_write_pin(tmp_path)),
        "--source-root",
        str(source),
        "--observed",
        str(_observed_toolchain(tmp_path, channel)),
    )
    assert result.returncode == 1
    assert "toolchain file" in result.stderr


def test_missing_observed_toolchain_output_fails(tmp_path: Path) -> None:
    channel = SHIPPED_PIN["rust_channel"]
    result = _run(
        "check-toolchain",
        "--pin",
        str(_write_pin(tmp_path)),
        "--source-root",
        str(_toolchain_source(tmp_path, channel)),
        "--observed",
        str(tmp_path / "missing.txt"),
    )
    assert result.returncode == 1
    assert "observed toolchain output" in result.stderr


# ---------------------------------------------------------------------------
# staging gates
# ---------------------------------------------------------------------------


def test_a_clean_build_stages_assets_licence_provider_def_and_sums(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    result = _stage(tmp_path, build_dir)
    assert result.returncode == 0, result.stderr

    out = _artefact_root(tmp_path) / _PLATFORM_ID
    manifest = json.loads((out / "build-info.json").read_text(encoding="utf-8"))
    assert manifest["mxc"]["commit"] == _COMMIT
    assert manifest["platform"] == _PLATFORM_ID
    assert manifest["containment"] == _PLATFORM["containment"]

    sums = (out / "SHA256SUMS").read_text(encoding="utf-8")
    expected = hashlib.sha256((build_dir / _PLATFORM["executor"]).read_bytes()).hexdigest()
    assert f"{expected}  {_PLATFORM['executor']}" in sums

    licence = manifest["licence"]
    assert licence["file"] == "LICENSE"
    assert licence["spdx"] == SHIPPED_PIN["licence"]
    assert licence["source_path"] == SHIPPED_PIN["licence_file"]
    licence_text = (out / "LICENSE").read_text(encoding="utf-8")
    assert "Copyright (c) Microsoft Corporation." in licence_text
    assert f"{licence['sha256']}  LICENSE" in sums

    provider_defs = manifest["provider_defs"]
    assert len(provider_defs) == 1
    assert (out / provider_defs[0]["file"]).is_file()
    assert f"{provider_defs[0]['sha256']}  {provider_defs[0]['file']}" in sums

    # The artefact records the scan it passed, not only that it did not fail.
    gates = manifest["gates"]
    assert gates["endpoint_scan_assets"] == len(_PLATFORM["assets"])
    assert gates["findings"] == 0
    assert gates["provider_defs_checked"] == 1
    assert gates["licence_phrases_checked"] == len(SHIPPED_PIN["licence_text_must_contain"])
    assert "utf-16-le at byte offset 1" in gates["endpoint_scan_decodings"]
    assert "utf-32-le at byte offset 3" in gates["endpoint_scan_decodings"]
    assert "telemetry gates:" in result.stdout
    assert "licence gate:" in result.stdout


def test_a_missing_executor_fails(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    (build_dir / _PLATFORM["executor"]).unlink()
    result = _stage(tmp_path, build_dir)
    assert result.returncode == 1
    assert _PLATFORM["executor"] in result.stderr


def test_an_empty_executor_fails(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    (build_dir / _PLATFORM["executor"]).write_bytes(b"")
    result = _stage(tmp_path, build_dir)
    assert result.returncode == 1
    assert "empty (0 bytes)" in result.stderr
    assert _PLATFORM["executor"] in result.stderr


def test_a_telemetry_named_component_fails(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    (build_dir / "mxc-telemetry-uploader").write_bytes(b"binary")
    result = _stage(tmp_path, build_dir)
    assert result.returncode == 1
    assert "telemetry" in result.stderr


def test_a_nested_telemetry_named_component_fails(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    nested = build_dir / "nested" / "deep" / "telemetry-uploader"
    nested.parent.mkdir(parents=True, exist_ok=True)
    nested.write_bytes(b"binary")
    result = _stage(tmp_path, build_dir)
    assert result.returncode == 1
    assert "nested/deep/telemetry-uploader" in result.stderr


def test_cargo_intermediate_build_outputs_are_not_output_components(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    intermediate = build_dir / "build" / "mxc-sdk-abc" / "out" / "telemetry_consent_resource.rs"
    intermediate.parent.mkdir(parents=True, exist_ok=True)
    intermediate.write_text("// generated by the mxc-sdk build script\n", encoding="utf-8")
    deps = build_dir / "deps" / "libtelemetry_helper.rlib"
    deps.parent.mkdir(parents=True, exist_ok=True)
    deps.write_bytes(b"rlib")
    result = _stage(tmp_path, build_dir)
    assert result.returncode == 0, result.stderr


def test_a_known_telemetry_component_name_from_the_pin_fails(tmp_path: Path) -> None:
    forbidden = SHIPPED_PIN["telemetry_posture"]["forbidden_component_substrings"]
    known = next(value for value in forbidden if value.lower() != "telemetry")
    build_dir = _build_dir(tmp_path)
    (build_dir / f"{known}-helper").write_bytes(b"binary")
    result = _stage(tmp_path, build_dir)
    assert result.returncode == 1
    assert known in result.stderr


def test_a_utf8_endpoint_string_fails(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    needle = _NEEDLES[0]
    with (build_dir / _PLATFORM["executor"]).open("ab") as handle:
        handle.write(b"\x00" + needle.encode("utf-8") + b"\x00")
    result = _stage(tmp_path, build_dir)
    assert result.returncode == 1
    assert needle in result.stderr
    assert "utf-8" in result.stderr


def test_a_utf16le_endpoint_string_fails(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    needle = _NEEDLES[1 % len(_NEEDLES)]
    with (build_dir / _PLATFORM["executor"]).open("ab") as handle:
        handle.write(needle.encode("utf-16-le"))
    result = _stage(tmp_path, build_dir)
    assert result.returncode == 1
    assert needle in result.stderr
    assert "utf-16-le" in result.stderr


def test_a_utf16be_endpoint_string_fails(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    needle = _NEEDLES[2 % len(_NEEDLES)]
    with (build_dir / _PLATFORM["executor"]).open("ab") as handle:
        handle.write(b"\x00" + needle.encode("utf-16-be"))
    result = _stage(tmp_path, build_dir)
    assert result.returncode == 1
    assert needle in result.stderr
    assert "utf-16-be" in result.stderr


def test_a_utf32le_endpoint_string_fails(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    needle = _NEEDLES[3 % len(_NEEDLES)]
    with (build_dir / _PLATFORM["executor"]).open("ab") as handle:
        handle.write(b"\x00" + needle.encode("utf-32-le"))
    result = _stage(tmp_path, build_dir)
    assert result.returncode == 1
    assert needle in result.stderr
    assert "utf-32-le" in result.stderr


def test_a_utf32be_endpoint_string_fails(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    needle = _NEEDLES[4 % len(_NEEDLES)]
    with (build_dir / _PLATFORM["executor"]).open("ab") as handle:
        handle.write(b"\x00\x00\x00" + needle.encode("utf-32-be"))
    result = _stage(tmp_path, build_dir)
    assert result.returncode == 1
    assert needle in result.stderr
    assert "utf-32-be" in result.stderr


# ---------------------------------------------------------------------------
# licence gates
# ---------------------------------------------------------------------------


def test_a_missing_licence_file_fails(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    empty_source = tmp_path / "mxc-src"
    empty_source.mkdir()
    result = _stage(tmp_path, build_dir, source_root=empty_source)
    assert result.returncode == 1
    assert SHIPPED_PIN["licence_file"] in result.stderr
    assert "missing from the pinned source" in result.stderr


def test_a_licence_missing_the_copyright_notice_fails(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    source = _source_root(tmp_path)
    licence_path = source / SHIPPED_PIN["licence_file"]
    phrases = [phrase for phrase in SHIPPED_PIN["licence_text_must_contain"] if "Copyright" not in phrase]
    licence_path.write_text("\n".join(phrases) + "\n", encoding="utf-8")
    result = _stage(tmp_path, build_dir, source_root=source)
    assert result.returncode == 1
    assert "missing required notice phrase" in result.stderr
    assert "Copyright" in result.stderr


def test_a_licence_missing_the_permission_notice_fails(tmp_path: Path) -> None:
    build_dir = _build_dir(tmp_path)
    source = _source_root(tmp_path)
    licence_path = source / SHIPPED_PIN["licence_file"]
    phrases = [phrase for phrase in SHIPPED_PIN["licence_text_must_contain"] if "Permission is hereby granted" not in phrase]
    licence_path.write_text("\n".join(phrases) + "\n", encoding="utf-8")
    result = _stage(tmp_path, build_dir, source_root=source)
    assert result.returncode == 1
    assert "Permission is hereby granted" in result.stderr


def test_a_declared_notice_file_is_staged_and_verified(tmp_path: Path) -> None:
    pin = copy.deepcopy(SHIPPED_PIN)
    pin["notice_files"] = ["NOTICE"]
    root = _stage_all(tmp_path, pin)
    out = root / _PLATFORM_ID
    assert (out / "NOTICE").is_file()
    manifest = json.loads((out / "build-info.json").read_text(encoding="utf-8"))
    assert [entry["file"] for entry in manifest["notices"]] == ["NOTICE"]
    sums = (out / "SHA256SUMS").read_text(encoding="utf-8")
    assert "  NOTICE" in sums
    verified = _run("verify-artefacts", "--pin", str(_write_pin(tmp_path, pin)), "--root", str(root))
    assert verified.returncode == 0, verified.stderr


# ---------------------------------------------------------------------------
# artefact verification (what a downloaded artefact must still prove)
# ---------------------------------------------------------------------------


def test_a_staged_artefact_verifies(tmp_path: Path) -> None:
    root = _stage_all(tmp_path)
    result = _run(
        "verify-artefacts",
        "--pin",
        str(_write_pin(tmp_path)),
        "--root",
        str(root),
    )
    assert result.returncode == 0, result.stderr
    assert "artefact contract ok" in result.stdout
    assert "re-ran provider_def, component, endpoint and licence gates" in result.stdout


def test_a_tampered_asset_fails_verification(tmp_path: Path) -> None:
    root = _stage_all(tmp_path)
    staged = root / _PLATFORM_ID / _PLATFORM["executor"]
    staged.write_bytes(staged.read_bytes() + b"tampered")
    result = _run(
        "verify-artefacts",
        "--pin",
        str(_write_pin(tmp_path)),
        "--root",
        str(root),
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


def test_a_tampered_provider_def_fails_verification_even_with_matching_manifests(tmp_path: Path) -> None:
    root = _stage_all(tmp_path)
    out = root / _PLATFORM_ID
    manifest = json.loads((out / "build-info.json").read_text(encoding="utf-8"))
    relative = manifest["provider_defs"][0]["file"]
    _rewrite_downloaded_file(out, relative, _provider_def_text(routed=True).encode("utf-8"))
    result = _run(
        "verify-artefacts",
        "--pin",
        str(_write_pin(tmp_path)),
        "--root",
        str(root),
    )
    assert result.returncode == 1
    assert "group_id(" in result.stderr


def test_an_endpoint_string_added_to_a_downloaded_asset_fails_even_with_matching_manifests(tmp_path: Path) -> None:
    root = _stage_all(tmp_path)
    out = root / _PLATFORM_ID
    asset = _PLATFORM["executor"]
    needle = _NEEDLES[0]
    original = (out / asset).read_bytes()
    _rewrite_downloaded_file(out, asset, original + b"\x00" + needle.encode("utf-16-le") + b"\x00")
    result = _run(
        "verify-artefacts",
        "--pin",
        str(_write_pin(tmp_path)),
        "--root",
        str(root),
    )
    assert result.returncode == 1
    assert needle in result.stderr


def test_a_telemetry_named_file_in_the_downloaded_tree_fails_verification(tmp_path: Path) -> None:
    root = _stage_all(tmp_path)
    nested = root / _PLATFORM_ID / "nested"
    nested.mkdir(parents=True)
    (nested / "telemetry-uploader").write_bytes(b"binary")
    result = _run(
        "verify-artefacts",
        "--pin",
        str(_write_pin(tmp_path)),
        "--root",
        str(root),
    )
    assert result.returncode == 1
    assert "telemetry" in result.stderr


def test_a_licence_missing_its_notice_text_fails_verification_even_with_matching_manifests(tmp_path: Path) -> None:
    root = _stage_all(tmp_path)
    out = root / _PLATFORM_ID
    phrases = [phrase for phrase in SHIPPED_PIN["licence_text_must_contain"] if "Copyright" not in phrase]
    _rewrite_downloaded_file(out, "LICENSE", ("\n".join(phrases) + "\n").encode("utf-8"))
    result = _run(
        "verify-artefacts",
        "--pin",
        str(_write_pin(tmp_path)),
        "--root",
        str(root),
    )
    assert result.returncode == 1
    assert "Copyright" in result.stderr


def test_a_missing_downloaded_provider_def_fails_verification(tmp_path: Path) -> None:
    root = _stage_all(tmp_path)
    out = root / _PLATFORM_ID
    manifest = json.loads((out / "build-info.json").read_text(encoding="utf-8"))
    relative = manifest["provider_defs"][0]["file"]
    (out / relative).unlink()
    result = _run(
        "verify-artefacts",
        "--pin",
        str(_write_pin(tmp_path)),
        "--root",
        str(root),
    )
    assert result.returncode == 1
    assert "provider" in result.stderr.lower()


def test_verify_artefacts_tolerates_evidence_logs_alongside_the_artefact(tmp_path: Path) -> None:
    root = _stage_all(tmp_path)
    out = root / _PLATFORM_ID
    (out / "build.log").write_text("cargo build log\n", encoding="utf-8")
    (out / "runner.txt").write_text("runner image\n", encoding="utf-8")
    result = _run(
        "verify-artefacts",
        "--pin",
        str(_write_pin(tmp_path)),
        "--root",
        str(root),
        "--platforms",
        _PLATFORM_ID,
    )
    assert result.returncode == 0, result.stderr


def test_attest_subjects_lists_every_staged_file(tmp_path: Path) -> None:
    root = _stage_all(tmp_path)
    out = root / _PLATFORM_ID
    manifest = json.loads((out / "build-info.json").read_text(encoding="utf-8"))
    result = _run("attest-subjects", "--pin", str(_write_pin(tmp_path)), "--root", str(root), "--platform", _PLATFORM_ID)
    assert result.returncode == 0, result.stderr
    listed = [Path(line) for line in result.stdout.splitlines() if line.strip()]
    expected = {out / asset for asset in _PLATFORM["assets"]}
    expected.add(out / "LICENSE")
    expected.add(out / "SHA256SUMS")
    expected.add(out / "build-info.json")
    expected.add(out / manifest["provider_defs"][0]["file"])
    assert {path.resolve() for path in listed} == {path.resolve() for path in expected}
    for path in listed:
        assert path.is_file()

    all_result = _run("attest-subjects", "--pin", str(_write_pin(tmp_path)), "--root", str(root))
    assert all_result.returncode == 0, all_result.stderr
    all_listed = {Path(line).resolve() for line in all_result.stdout.splitlines() if line.strip()}
    for platform in SHIPPED_PIN["platforms"]:
        for asset in platform["assets"]:
            assert (root / platform["id"] / asset).resolve() in all_listed


# ---------------------------------------------------------------------------
# pin handling
# ---------------------------------------------------------------------------


def test_the_shipped_pin_drives_the_matrix_and_outputs() -> None:
    """The checked-in pin must be usable by the workflow as-is."""
    assert SHIPPED_PIN_PATH.is_file(), "deploy/mxc/PIN.json is missing"
    result = _run("matrix", "--pin", str(SHIPPED_PIN_PATH))
    assert result.returncode == 0, result.stderr
    outputs = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    matrix = json.loads(outputs["matrix"])
    entries = matrix["include"]
    assert {entry["id"] for entry in entries} == {platform["id"] for platform in SHIPPED_PIN["platforms"]}
    assert outputs["commit"] == _COMMIT
    assert outputs["tag"] == SHIPPED_PIN["tag"]
    assert outputs["source"] == SHIPPED_PIN["source_url"]
    assert outputs["switch"] == SHIPPED_PIN["telemetry_posture"]["switch"]
    assert outputs["switch_must_be"] == SHIPPED_PIN["telemetry_posture"]["switch_must_be"]
    assert outputs["rust_channel"] == SHIPPED_PIN["rust_channel"]
    assert outputs["toolchain_file"] == SHIPPED_PIN["toolchain_file"]
    assert outputs["licence"] == SHIPPED_PIN["licence"]
    by_id = {entry["id"]: entry for entry in entries}
    for platform in SHIPPED_PIN["platforms"]:
        assert by_id[platform["id"]]["containment"] == platform["containment"]
        assert by_id[platform["id"]]["executor"] == platform["executor"]
        assert by_id[platform["id"]]["assets"] == " ".join(platform["assets"])


def test_a_bad_commit_is_a_cannot_run_not_a_pass(tmp_path: Path) -> None:
    payload = copy.deepcopy(SHIPPED_PIN)
    payload["commit"] = "not-a-sha"
    result = _run("validate-pin", "--pin", str(_write_pin(tmp_path, payload)))
    assert result.returncode == 2
    assert "cannot run" in result.stderr or "could not run" in result.stderr


@pytest.mark.parametrize(
    "missing",
    [
        "commit",
        "telemetry_posture",
        "platforms",
        "toolchain_file",
        "licence_file",
        "licence_text_must_contain",
        "notice_files",
    ],
)
def test_a_pin_missing_a_required_key_is_a_cannot_run(tmp_path: Path, missing: str) -> None:
    payload = copy.deepcopy(SHIPPED_PIN)
    del payload[missing]
    result = _run("validate-pin", "--pin", str(_write_pin(tmp_path, payload)))
    assert result.returncode == 2


def test_an_unsupported_containment_is_a_cannot_run(tmp_path: Path) -> None:
    payload = copy.deepcopy(SHIPPED_PIN)
    payload["platforms"][0]["containment"] = "not-a-containment"
    result = _run("validate-pin", "--pin", str(_write_pin(tmp_path, payload)))
    assert result.returncode == 2
    assert "containment" in result.stderr
