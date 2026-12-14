#!/usr/bin/env python3
"""Build and telemetry gates for the pinned MXC executor build (FAR-3318).

MXC ships an optional Windows telemetry provider (ETW) whose routing is decided
at BUILD time by one environment variable,
``MXC_TELEMETRY_PROVIDER_GROUP_GUID``. With the variable unset the generated
``provider_def.rs`` carries ``IS_UTC_ROUTED: bool = false``, no ``group_id(...)``,
the provider-local event keyword ``0x1`` and privacy tag ``0x0``; with it set the
provider joins Microsoft's telemetry pipeline. The native bundles must ship the
non-routed form, and an MXC bump must never be able to change that silently, so
these gates fail the build instead of reporting a diff for a human to notice.

Everything the gates assert lives in ``deploy/mxc/PIN.json`` -- the pinned commit,
the expected ``provider_def.rs`` lines, the forbidden endpoint strings and the
per-platform asset list. This module holds the checks, never the values, so an
MXC bump edits one file.

Gate vocabulary (see also ``--help`` and ``deploy/mxc/README.md``):

* ``validate-pin``         - the pin file parses and is internally consistent.
* ``matrix``               - emit the GitHub Actions matrix from the pin.
* ``check-provider-def``   - every generated ``provider_def.rs`` is non-routed.
* ``stage``                - expected assets exist, no telemetry-named component,
                             no telemetry endpoint string (UTF-8 and UTF-16), then
                             copy the assets, SHA256SUMS and build-info.json out.
* ``verify-artefacts``     - a downloaded artefact tree still matches its own
                             manifest (sizes, digests, pinned commit).

Exit codes are one vocabulary and never borrowed from a verdict:
``0`` every gate passed, ``1`` a gate failed, ``2`` the check could not run (an
unreadable pin, a missing directory). ``2`` is never a pass.

Usage:
    python3 scripts/mxc_gates.py validate-pin [--pin PATH]
    python3 scripts/mxc_gates.py matrix [--pin PATH]
    python3 scripts/mxc_gates.py check-provider-def --target-root DIR [--pin PATH]
    python3 scripts/mxc_gates.py stage --platform ID --from DIR --out DIR [--pin PATH]
    python3 scripts/mxc_gates.py verify-artefacts --root DIR [--pin PATH]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_GATE_FAILED = 1
EXIT_CANNOT_RUN = 2

DEFAULT_PIN = Path("deploy/mxc/PIN.json")

COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")

_REQUIRED_TOP_LEVEL = (
    "tag",
    "commit",
    "source_url",
    "licence",
    "rust_channel",
    "telemetry_posture",
    "platforms",
)

_REQUIRED_PLATFORM_KEYS = (
    "id",
    "runner",
    "target",
    "cargo_packages",
    "executor",
    "assets",
    "smoke",
)

_REQUIRED_POSTURE_KEYS = (
    "switch",
    "switch_must_be",
    "provider_def_must_contain",
    "provider_def_must_not_contain",
    "forbidden_endpoint_strings",
    "forbidden_component_substrings",
)


class PinError(Exception):
    """The pin file cannot be used. Never a gate verdict - a cannot-run."""


class GateFailedError(Exception):
    """One or more gates failed. Carries every failure, not just the first."""

    def __init__(self, failures: list[str]) -> None:
        super().__init__("; ".join(failures))
        self.failures = failures


# --------------------------------------------------------------------------
# pin handling
# --------------------------------------------------------------------------


def _require_list(mapping: dict[str, Any], key: str, where: str) -> list[Any]:
    value = mapping.get(key)
    if not isinstance(value, list):
        raise PinError(f"{where}: '{key}' must be a list, got {type(value).__name__}")
    if not value:
        raise PinError(f"{where}: '{key}' must not be empty")
    return value


def _require_str(mapping: dict[str, Any], key: str, where: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str):
        raise PinError(f"{where}: '{key}' must be a string, got {type(value).__name__}")
    if not value.strip():
        raise PinError(f"{where}: '{key}' must not be empty")
    return value


def load_pin(path: Path) -> dict[str, Any]:
    """Parse and sanity-check the pin file. Raises :class:`PinError`."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as error:
        raise PinError(f"cannot read pin file {path}: {error}") from error
    try:
        pin = json.loads(raw)
    except json.JSONDecodeError as error:
        raise PinError(f"pin file {path} is not valid JSON: {error}") from error
    if not isinstance(pin, dict):
        raise PinError(f"pin file {path} must hold a JSON object")

    for key in _REQUIRED_TOP_LEVEL:
        if key not in pin:
            raise PinError(f"{path}: missing required key '{key}'")

    commit = _require_str(pin, "commit", str(path))
    if not COMMIT_RE.match(commit):
        raise PinError(f"{path}: 'commit' must be a 40-character lowercase hex SHA, got {commit!r}")
    _require_str(pin, "tag", str(path))
    _require_str(pin, "source_url", str(path))
    _require_str(pin, "licence", str(path))
    _require_str(pin, "rust_channel", str(path))

    posture = pin["telemetry_posture"]
    if not isinstance(posture, dict):
        raise PinError(f"{path}: 'telemetry_posture' must be an object")
    for key in _REQUIRED_POSTURE_KEYS:
        if key not in posture:
            raise PinError(f"{path}: 'telemetry_posture' is missing '{key}'")
    _require_str(posture, "switch", f"{path}: telemetry_posture")
    _require_str(posture, "switch_must_be", f"{path}: telemetry_posture")
    _require_list(posture, "provider_def_must_contain", f"{path}: telemetry_posture")
    _require_list(posture, "provider_def_must_not_contain", f"{path}: telemetry_posture")
    _require_list(posture, "forbidden_endpoint_strings", f"{path}: telemetry_posture")
    _require_list(posture, "forbidden_component_substrings", f"{path}: telemetry_posture")

    platforms = pin["platforms"]
    if not isinstance(platforms, list):
        raise PinError(f"{path}: 'platforms' must be a list")
    if not platforms:
        raise PinError(f"{path}: 'platforms' must not be empty")

    seen_ids: set[str] = set()
    for index, platform in enumerate(platforms):
        where = f"{path}: platforms[{index}]"
        if not isinstance(platform, dict):
            raise PinError(f"{where} must be an object")
        for key in _REQUIRED_PLATFORM_KEYS:
            if key not in platform:
                raise PinError(f"{where} is missing '{key}'")
        platform_id = _require_str(platform, "id", where)
        if platform_id in seen_ids:
            raise PinError(f"{where}: duplicate platform id {platform_id!r}")
        seen_ids.add(platform_id)
        for key in ("runner", "target", "executor", "smoke"):
            _require_str(platform, key, where)
        _require_list(platform, "cargo_packages", where)
        assets = _require_list(platform, "assets", where)
        if not all(isinstance(asset, str) and asset for asset in assets):
            raise PinError(f"{where}: every entry in 'assets' must be a non-empty string")
        if platform["executor"] not in assets:
            raise PinError(f"{where}: the executor {platform['executor']!r} must appear in 'assets'")

    return pin


def platform_by_id(pin: dict[str, Any], platform_id: str) -> dict[str, Any]:
    for platform in pin["platforms"]:
        if platform["id"] == platform_id:
            return platform
    known = ", ".join(sorted(entry["id"] for entry in pin["platforms"]))
    raise PinError(f"unknown platform {platform_id!r}; the pin declares: {known}")


# --------------------------------------------------------------------------
# byte decoding
# --------------------------------------------------------------------------

#: Every decoding a needle may hide in. A Latin1-only pass misses UTF-16, which
#: is how Windows binaries carry wide strings, so both endiannesses are read.
DECODINGS = ("utf-8", "utf-16-le", "utf-16-be")


def decoding_labels() -> list[str]:
    """The decoding views :func:`decoded_views` applies, named for the record.

    Kept as its own function so the gate report states exactly the views the
    scan used instead of a hand-written description that can drift from it.
    """
    labels = ["utf-8"]
    for encoding in DECODINGS[1:]:
        labels.extend(f"{encoding} at byte offset {offset}" for offset in (0, 1))
    return labels


def decoded_views(data: bytes) -> list[tuple[str, str]]:
    """Decode ``data`` once per encoding, dropping undecodable bytes.

    UTF-16 is read at BOTH byte offsets. A wide string in a binary starts
    wherever the preceding layout put it, so an odd-length prefix - which a
    compiler is free to produce - hides it from an offset-0 decode entirely.
    That is not hypothetical: an odd alignment is exactly how the first version
    of this gate missed a planted endpoint string.
    """
    views: list[tuple[str, str]] = [("utf-8", data.decode("utf-8", errors="ignore"))]
    for encoding in DECODINGS[1:]:
        views.extend(
            (
                f"{encoding} at byte offset {offset}",
                data[offset:].decode(encoding, errors="ignore"),
            )
            for offset in (0, 1)
        )
    return views


def read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as error:
        raise PinError(f"cannot read {path}: {error}") from error


# --------------------------------------------------------------------------
# gates
# --------------------------------------------------------------------------


def check_provider_def_files(paths: list[Path], posture: dict[str, Any]) -> list[str]:
    """Assert every generated provider definition is the non-routed form."""
    failures: list[str] = []
    must_contain = [_text(value) for value in posture["provider_def_must_contain"]]
    must_not_contain = [_text(value) for value in posture["provider_def_must_not_contain"]]
    if not paths:
        failures.append("no generated provider_def.rs was found - the mxc-sdk build script did not run, so the telemetry posture is unproven")
        return failures
    for path in paths:
        text = read_bytes(path).decode("utf-8", errors="replace")
        failures.extend(f"{path}: missing required line {needle!r}" for needle in must_contain if needle not in text)
        failures.extend(f"{path}: contains forbidden line {needle!r}" for needle in must_not_contain if needle in text)
    return failures


def find_provider_defs(target_root: Path) -> list[Path]:
    """Locate every generated ``provider_def.rs`` under a cargo target directory."""
    if not target_root.is_dir():
        raise PinError(f"cargo target directory {target_root} does not exist")
    found = sorted(target_root.rglob("provider_def.rs"))
    if not found:
        return []
    owned = [path for path in found if "mxc-sdk" in path.as_posix()]
    if not owned:
        rendered = ", ".join(str(path) for path in found)
        raise PinError(f"found provider_def.rs outside an mxc-sdk build directory: {rendered}")
    return owned


def check_endpoint_strings(files: list[Path], needles: list[str]) -> list[str]:
    """Search raw bytes for telemetry endpoint strings in UTF-8 and UTF-16."""
    failures: list[str] = []
    lowered = [(needle, needle.lower()) for needle in needles]
    for path in files:
        data = read_bytes(path)
        for encoding, text in decoded_views(data):
            haystack = text.lower()
            for needle, needle_lower in lowered:
                if needle_lower in haystack:
                    failures.append(f"{path}: contains telemetry endpoint string {needle!r} (found by {encoding} decoding)")
    return failures


def check_component_names(names: list[str], forbidden: list[str]) -> list[str]:
    """Reject any output component whose file name names telemetry."""
    failures: list[str] = []
    lowered = [(value, value.lower()) for value in forbidden]
    for name in names:
        name_lower = name.lower()
        for value, value_lower in lowered:
            if value_lower in name_lower:
                failures.append(f"output component {name!r} carries the forbidden telemetry name fragment {value!r}")
    return failures


# --------------------------------------------------------------------------
# commands
# --------------------------------------------------------------------------


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise PinError(f"expected a string in the pin, got {type(value).__name__}")
    return value


def _emit(failures: list[str], prefix: str) -> None:
    for failure in failures:
        print(f"::error::{prefix}: {failure}", file=sys.stderr)


def cmd_validate_pin(args: argparse.Namespace) -> int:
    pin = load_pin(Path(args.pin))
    print(f"pin ok: {pin['tag']} -> {pin['commit']} ({len(pin['platforms'])} platforms, licence {pin['licence']})")
    for platform in pin["platforms"]:
        assets = " ".join(platform["assets"])
        print(f"  {platform['id']}: runner={platform['runner']} assets={assets}")
    return EXIT_OK


def cmd_matrix(args: argparse.Namespace) -> int:
    """Emit ``matrix=`` and ``commit=``/``tag=``/``source=`` output lines.

    Written for ``$GITHUB_OUTPUT``: a matrix whose entries carry the joined
    package and asset strings, so the workflow never re-derives them.
    """
    pin = load_pin(Path(args.pin))
    entries = [
        {
            "id": platform["id"],
            "runner": platform["runner"],
            "target": platform["target"],
            "executor": platform["executor"],
            "smoke": platform["smoke"],
            "cargo_packages": " ".join(platform["cargo_packages"]),
            "assets": " ".join(platform["assets"]),
        }
        for platform in pin["platforms"]
    ]
    print(f"matrix={json.dumps({'include': entries}, separators=(',', ':'))}")
    print(f"commit={pin['commit']}")
    print(f"tag={pin['tag']}")
    print(f"source={pin['source_url']}")
    return EXIT_OK


def cmd_check_provider_def(args: argparse.Namespace) -> int:
    pin = load_pin(Path(args.pin))
    paths = find_provider_defs(Path(args.target_root))
    failures = check_provider_def_files(paths, pin["telemetry_posture"])
    if failures:
        _emit(failures, "telemetry posture")
        return EXIT_GATE_FAILED
    for path in paths:
        print(f"provider_def ok (non-routed): {path}")
    posture = pin["telemetry_posture"]
    print(f"checked {len(paths)} generated provider definition(s) against {len(posture['provider_def_must_contain'])} required and {len(posture['provider_def_must_not_contain'])} forbidden lines")
    return EXIT_OK


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def stage_platform(pin: dict[str, Any], platform: dict[str, Any], from_dir: Path, out_dir: Path) -> dict[str, Any]:
    """Apply the artefact gates, then copy the assets plus their manifest."""
    if not from_dir.is_dir():
        raise PinError(f"build output directory {from_dir} does not exist")
    posture = pin["telemetry_posture"]

    present = sorted(entry.name for entry in from_dir.iterdir())
    failures = check_component_names(present, posture["forbidden_component_substrings"])

    missing = [asset for asset in platform["assets"] if not (from_dir / asset).is_file()]
    for asset in missing:
        failures.append(f"expected asset {asset!r} is missing from {from_dir} (platform {platform['id']})")

    available = [from_dir / asset for asset in platform["assets"] if (from_dir / asset).is_file()]
    failures.extend(check_endpoint_strings(available, posture["forbidden_endpoint_strings"]))
    if failures:
        raise GateFailedError(failures)

    out_dir.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, Any]] = []
    for asset in platform["assets"]:
        source = from_dir / asset
        target = out_dir / asset
        if target.exists():
            target.unlink()
        shutil.copy2(source, target)
        records.append(
            {
                "name": asset,
                "size": target.stat().st_size,
                "sha256": _sha256(target),
            }
        )

    sums = "".join(f"{record['sha256']}  {record['name']}\n" for record in records)
    (out_dir / "SHA256SUMS").write_text(sums, encoding="utf-8", newline="\n")

    manifest = {
        "schema": 1,
        "platform": platform["id"],
        "executor": platform["executor"],
        "runner": platform["runner"],
        "target": platform["target"],
        "mxc": {
            "tag": pin["tag"],
            "commit": pin["commit"],
            "source_url": pin["source_url"],
            "licence": pin["licence"],
            "rust_channel": pin["rust_channel"],
        },
        "assets": records,
        # What the gates examined, so the artefact records the scan it passed
        # rather than only the fact that it did not fail.
        "gates": {
            "component_names_checked": len(present),
            "endpoint_scan_assets": len(available),
            "endpoint_scan_needles": len(posture["forbidden_endpoint_strings"]),
            "endpoint_scan_decodings": decoding_labels(),
            "findings": 0,
        },
    }
    (out_dir / "build-info.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    return manifest


def cmd_stage(args: argparse.Namespace) -> int:
    pin = load_pin(Path(args.pin))
    platform = platform_by_id(pin, args.platform)
    try:
        manifest = stage_platform(pin, platform, Path(args.source), Path(args.out))
    except GateFailedError as failure:
        _emit(failure.failures, f"stage {args.platform}")
        return EXIT_GATE_FAILED
    print(f"staged {len(manifest['assets'])} assets for {manifest['platform']} (executor {manifest['executor']}) from MXC {pin['tag']} {pin['commit']}")
    gates = manifest["gates"]
    print(f"telemetry gates: component names checked={gates['component_names_checked']}, endpoint scan assets={gates['endpoint_scan_assets']} needles={gates['endpoint_scan_needles']} decodings={len(gates['endpoint_scan_decodings'])} findings={gates['findings']}")
    for record in manifest["assets"]:
        print(f"  {record['name']}: {record['size']} bytes sha256 {record['sha256']}")
    return EXIT_OK


def _verify_one_dir(pin: dict[str, Any], platform: dict[str, Any], directory: Path) -> list[str]:
    failures: list[str] = []
    manifest_path = directory / "build-info.json"
    if not manifest_path.is_file():
        return [f"{directory}: build-info.json is missing"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        return [f"{manifest_path}: unreadable manifest ({error})"]

    if manifest.get("platform") != platform["id"]:
        failures.append(f"{manifest_path}: platform is {manifest.get('platform')!r}, expected {platform['id']!r}")
    mxc = manifest.get("mxc") or {}
    if mxc.get("commit") != pin["commit"]:
        failures.append(f"{manifest_path}: MXC commit is {mxc.get('commit')!r}, the pin says {pin['commit']!r}")

    recorded = {record.get("name"): record for record in manifest.get("assets") or []}
    for asset in platform["assets"]:
        path = directory / asset
        if not path.is_file():
            failures.append(f"{directory}: expected asset {asset!r} is missing")
            continue
        record = recorded.get(asset) or {}
        actual = _sha256(path)
        if record.get("sha256") != actual:
            failures.append(f"{path}: sha256 {actual} does not match the manifest {record.get('sha256')!r}")
        if record.get("size") != path.stat().st_size:
            failures.append(f"{path}: size {path.stat().st_size} does not match the manifest {record.get('size')!r}")

    sums_path = directory / "SHA256SUMS"
    if not sums_path.is_file():
        failures.append(f"{directory}: SHA256SUMS is missing")
    else:
        for line in sums_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            parts = line.split("  ", 1)
            if len(parts) != 2:
                failures.append(f"{sums_path}: unparsable line {line!r}")
                continue
            digest, name = parts
            path = directory / name
            if not path.is_file():
                failures.append(f"{sums_path}: names a missing file {name!r}")
                continue
            if _sha256(path) != digest:
                failures.append(f"{sums_path}: digest for {name!r} does not match the file")
    return failures


def cmd_verify_artefacts(args: argparse.Namespace) -> int:
    pin = load_pin(Path(args.pin))
    root = Path(args.root)
    if not root.is_dir():
        raise PinError(f"artefact root {root} does not exist")

    failures: list[str] = []
    for platform in pin["platforms"]:
        candidates = [root / platform["id"], root / f"mxc-{platform['id']}"]
        directory = next((path for path in candidates if path.is_dir()), None)
        if directory is None:
            failures.append(f"no downloaded artefact directory for {platform['id']} under {root} (looked for {platform['id']} and mxc-{platform['id']})")
            continue
        failures.extend(_verify_one_dir(pin, platform, directory))

    if failures:
        _emit(failures, "artefact contract")
        return EXIT_GATE_FAILED
    print(f"artefact contract ok: {len(pin['platforms'])} platforms match the pin ({pin['commit']})")
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=("Gates for the pinned MXC executor build. Exit 0 = passed, 1 = a gate failed, 2 = the check could not run."))
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--pin",
        default=str(DEFAULT_PIN),
        help=f"path to the pin file (default: {DEFAULT_PIN})",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate = subparsers.add_parser("validate-pin", parents=[common], help="validate the pin file")
    validate.set_defaults(func=cmd_validate_pin)

    matrix = subparsers.add_parser("matrix", parents=[common], help="emit the build matrix for $GITHUB_OUTPUT")
    matrix.set_defaults(func=cmd_matrix)

    provider_def = subparsers.add_parser(
        "check-provider-def",
        parents=[common],
        help="assert every generated provider_def.rs is non-routed",
    )
    provider_def.add_argument(
        "--target-root",
        required=True,
        help="cargo target directory holding the generated provider_def.rs",
    )
    provider_def.set_defaults(func=cmd_check_provider_def)

    stage = subparsers.add_parser(
        "stage",
        parents=[common],
        help="gate, copy and manifest one platform's binaries",
    )
    stage.add_argument("--platform", required=True, help="platform id from the pin")
    stage.add_argument("--from", dest="source", required=True, help="cargo release output directory")
    stage.add_argument("--out", required=True, help="artefact output directory")
    stage.set_defaults(func=cmd_stage)

    verify = subparsers.add_parser(
        "verify-artefacts",
        parents=[common],
        help="verify a downloaded artefact tree against the pin",
    )
    verify.add_argument("--root", required=True, help="directory holding one subdirectory per platform")
    verify.set_defaults(func=cmd_verify_artefacts)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except PinError as error:
        print(f"::error::mxc gate could not run: {error}", file=sys.stderr)
        return EXIT_CANNOT_RUN


if __name__ == "__main__":
    raise SystemExit(main())
