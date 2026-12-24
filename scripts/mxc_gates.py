#!/usr/bin/env python3
"""Build, licence, toolchain and telemetry gates for the pinned MXC build (FAR-3318).

MXC ships an optional Windows telemetry provider (ETW) whose routing is decided
at BUILD time by one environment variable,
``MXC_TELEMETRY_PROVIDER_GROUP_GUID``. With the variable unset the generated
``provider_def.rs`` carries ``IS_UTC_ROUTED: bool = false``, no ``group_id(...)``,
the provider-local event keyword ``0x1`` and privacy tag ``0x0``; with it set the
provider joins Microsoft's telemetry pipeline. The native bundles must ship the
non-routed form, and an MXC bump must never be able to change that silently, so
these gates fail the build instead of reporting a diff for a human to notice.

Everything the gates assert lives in ``deploy/mxc/PIN.json`` -- the pinned commit,
the expected ``provider_def.rs`` lines, the forbidden endpoint strings, the
licence file and its required notice text, the toolchain file/channel, the
per-platform containment type and asset list. This module holds the checks,
never the values, so an MXC bump edits one file.

Gate vocabulary (see also ``--help`` and ``deploy/mxc/README.md``):

* ``validate-pin``         - the pin file parses and is internally consistent.
* ``matrix``               - emit the GitHub Actions matrix and pin-derived
                              outputs (switch, toolchain, commit) for ``$GITHUB_OUTPUT``.
* ``check-provider-def``   - every generated ``provider_def.rs`` is non-routed.
* ``check-toolchain``      - the pinned toolchain file and the observed rustc /
                              cargo / active toolchain match ``PIN.json``.
* ``stage``                - run the gates (expected assets non-empty, no
                              telemetry-named component anywhere in the output
                              tree, no telemetry endpoint string, provider_def
                              non-routed, MIT licence text present), then copy the
                              assets, ``LICENSE``, notices, provider_def copies,
                              SHA256SUMS and build-info.json out.
* ``verify-artefacts``     - re-run the provider_def, component, endpoint and
                              licence gates on the DOWNLOADED bytes as well as
                              checking sizes, digests, manifest and pin. A
                              downloaded artefact directory may also carry
                              build logs/evidence records; they are ignored
                              here and never copied into a bundle (bundle and
                              installed trees enforce the exact file set).
* ``attest-subjects``      - list the staged files a build-provenance
                              attestation must cover (and verify).

Exit codes are one vocabulary and never borrowed from a verdict:
``0`` every gate passed, ``1`` a gate failed, ``2`` the check could not run (an
unreadable pin, a missing directory). ``2`` is never a pass.

Usage:
    python3 scripts/mxc_gates.py validate-pin [--pin PATH]
    python3 scripts/mxc_gates.py matrix [--pin PATH]
    python3 scripts/mxc_gates.py check-provider-def --target-root DIR [--pin PATH]
    python3 scripts/mxc_gates.py check-toolchain --source-root DIR --observed FILE [--pin PATH]
    python3 scripts/mxc_gates.py stage --platform ID --from DIR --source-root DIR \
        --provider-def-root DIR --out DIR [--pin PATH]
    python3 scripts/mxc_gates.py verify-artefacts --root DIR [--pin PATH]
    python3 scripts/mxc_gates.py attest-subjects --root DIR [--platform ID] [--pin PATH]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_GATE_FAILED = 1
EXIT_CANNOT_RUN = 2

DEFAULT_PIN = Path("deploy/mxc/PIN.json")

_BUILD_INFO_NAME = "build-info.json"
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")

COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")

#: Mach-O magic bytes accepted as a thin or fat (universal) header. Shared by
#: the macOS bundle contract gate so the parser has one owner.
_MACHO_THIN_MAGICS = frozenset({b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe"})
_MACHO_FAT_MAGICS = frozenset({b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"})

#: The containment values the product adapter (FAR-3279) authors.
SUPPORTED_CONTAINMENTS = ("processcontainer", "bubblewrap", "seatbelt")

_REQUIRED_TOP_LEVEL = (
    "tag",
    "commit",
    "source_url",
    "licence",
    "licence_file",
    "notice_files",
    "licence_text_must_contain",
    "rust_channel",
    "toolchain_file",
    "telemetry_posture",
    "platforms",
)

_REQUIRED_PLATFORM_KEYS = (
    "id",
    "runner",
    "target",
    "cargo_packages",
    "executor",
    "containment",
    "assets",
)

_REQUIRED_POSTURE_KEYS = (
    "switch",
    "switch_must_be",
    "provider_def_must_contain",
    "provider_def_must_not_contain",
    "forbidden_endpoint_strings",
    "forbidden_component_substrings",
)

#: Cargo's intermediate trees inside a release directory. They are compiler
#: bookkeeping (build-script outputs, rlibs, incremental caches), not output
#: components, and a build script legitimately generates files whose names
#: contain "telemetry" (mxc-sdk's own telemetry_consent_resource.rs). The
#: component scan still checks the directory name itself and recurses into
#: every other directory in the release tree.
_CARGO_INTERMEDIATE_DIRS = frozenset({"build", "deps", "examples", "incremental", ".fingerprint"})

_TOOLCHAIN_CHANNEL_RE = re.compile(r'^\s*channel\s*=\s*["\']([^"\']+)["\']', re.MULTILINE)
_RUSTC_VERSION_RE = re.compile(r"^rustc\s+(\S+)", re.MULTILINE)
_CARGO_VERSION_RE = re.compile(r"^cargo\s+(\S+)", re.MULTILINE)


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


def _require_list_of_strings(mapping: dict[str, Any], key: str, where: str, *, allow_empty: bool = False) -> list[str]:
    value = mapping.get(key)
    if not isinstance(value, list):
        raise PinError(f"{where}: '{key}' must be a list, got {type(value).__name__}")
    if not value and not allow_empty:
        raise PinError(f"{where}: '{key}' must not be empty")
    if not all(isinstance(entry, str) and entry.strip() for entry in value):
        raise PinError(f"{where}: every entry in '{key}' must be a non-empty string")
    return value


def _require_str(mapping: dict[str, Any], key: str, where: str) -> str:
    value = mapping.get(key)
    if not isinstance(value, str):
        raise PinError(f"{where}: '{key}' must be a string, got {type(value).__name__}")
    if not value.strip():
        raise PinError(f"{where}: '{key}' must not be empty")
    return value


def _read_pin_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise PinError(f"cannot read pin file {path}: {error}") from error


def _parse_pin_json(path: Path, raw: str) -> dict[str, Any]:
    try:
        pin = json.loads(raw)
    except json.JSONDecodeError as error:
        raise PinError(f"pin file {path} is not valid JSON: {error}") from error
    if not isinstance(pin, dict):
        raise PinError(f"pin file {path} must hold a JSON object")
    return pin


def _validate_top_level(path: Path, pin: dict[str, Any]) -> None:
    for key in _REQUIRED_TOP_LEVEL:
        if key not in pin:
            raise PinError(f"{path}: missing required key '{key}'")

    commit = _require_str(pin, "commit", str(path))
    if not COMMIT_RE.match(commit):
        raise PinError(f"{path}: 'commit' must be a 40-character lowercase hex SHA, got {commit!r}")
    for key in ("tag", "source_url", "licence", "licence_file", "rust_channel", "toolchain_file"):
        _require_str(pin, key, str(path))
    _require_list_of_strings(pin, "notice_files", str(path), allow_empty=True)
    _require_list_of_strings(pin, "licence_text_must_contain", str(path))


def _validate_telemetry_posture(path: Path, pin: dict[str, Any]) -> None:
    posture = pin["telemetry_posture"]
    if not isinstance(posture, dict):
        raise PinError(f"{path}: 'telemetry_posture' must be an object")
    for key in _REQUIRED_POSTURE_KEYS:
        if key not in posture:
            raise PinError(f"{path}: 'telemetry_posture' is missing '{key}'")
    where = f"{path}: telemetry_posture"
    _require_str(posture, "switch", where)
    _require_str(posture, "switch_must_be", where)
    for key in (
        "provider_def_must_contain",
        "provider_def_must_not_contain",
        "forbidden_endpoint_strings",
        "forbidden_component_substrings",
    ):
        _require_list_of_strings(posture, key, where)


def _validate_platform(path: Path, index: int, platform: Any, seen_ids: set[str]) -> None:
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
    for key in ("runner", "target", "executor", "containment"):
        _require_str(platform, key, where)
    if platform["containment"] not in SUPPORTED_CONTAINMENTS:
        raise PinError(f"{where}: containment {platform['containment']!r} is not one of {', '.join(SUPPORTED_CONTAINMENTS)}")
    _require_list_of_strings(platform, "cargo_packages", where)
    assets = _require_list_of_strings(platform, "assets", where)
    if platform["executor"] not in assets:
        raise PinError(f"{where}: the executor {platform['executor']!r} must appear in 'assets'")


def _validate_platforms(path: Path, pin: dict[str, Any]) -> None:
    platforms = pin["platforms"]
    if not isinstance(platforms, list):
        raise PinError(f"{path}: 'platforms' must be a list")
    if not platforms:
        raise PinError(f"{path}: 'platforms' must not be empty")
    seen_ids: set[str] = set()
    for index, platform in enumerate(platforms):
        _validate_platform(path, index, platform, seen_ids)


def load_pin(path: Path) -> dict[str, Any]:
    """Parse and sanity-check the pin file. Raises :class:`PinError`."""
    pin = _parse_pin_json(path, _read_pin_text(path))
    _validate_top_level(path, pin)
    _validate_telemetry_posture(path, pin)
    _validate_platforms(path, pin)
    return pin


def platform_by_id(pin: dict[str, Any], platform_id: str) -> dict[str, Any]:
    for platform in pin["platforms"]:
        if platform["id"] == platform_id:
            return platform
    known = ", ".join(sorted(entry["id"] for entry in pin["platforms"]))
    raise PinError(f"unknown platform {platform_id!r}; the pin declares: {known}")


def selected_platforms(pin: dict[str, Any], platform_ids: str | None = None) -> list[dict[str, Any]]:
    """Return the pin platforms selected by a whitespace/comma separated id list.

    An empty/None selection means every platform in the pin (the standalone
    build's behaviour). Every requested id must exist in the pin; an unknown id
    is a :class:`PinError` (exit 2 - could not run), never an empty matrix that
    silently builds nothing. The order follows the pin so output is stable.
    """
    requested: list[str] = []
    if platform_ids is not None:
        requested = [token for token in platform_ids.replace(",", " ").split() if token]
    if not requested:
        return list(pin["platforms"])
    # Validate every id first through the one lookup, then filter in pin order.
    for platform_id in requested:
        platform_by_id(pin, platform_id)
    wanted = set(requested)
    return [platform for platform in pin["platforms"] if platform["id"] in wanted]


def _artefact_map(platforms: list[dict[str, Any]]) -> dict[str, str]:
    """Map each selected pin platform id to the artefact name the build uploads."""
    return {platform["id"]: f"mxc-{platform['id']}" for platform in platforms}


def platform_containment(platform: dict[str, Any]) -> str:
    """Return the validated containment type for a pin platform entry."""
    containment = _require_str(platform, "containment", f"platform {platform.get('id')!r}")
    if containment not in SUPPORTED_CONTAINMENTS:
        raise PinError(f"platform {platform.get('id')!r}: unsupported containment {containment!r}")
    return containment


# --------------------------------------------------------------------------
# byte decoding
# --------------------------------------------------------------------------

#: Every decoding a needle may hide in. UTF-16 is how Windows binaries carry
#: wide strings; UTF-32 also appears in some toolchains and resource tables. A
#: Latin1-only pass misses both, so each encoding is read at every byte offset
#: a wide code unit can start at (0/1 for UTF-16, 0..3 for UTF-32).
#:
#: Deliberately NOT decoded: base64-encoded, compressed or encrypted copies of
#: a string. They are opaque without the transform, so the scan cannot claim
#: them as covered; see deploy/mxc/README.md ("Decoding limits").
_DECODING_OFFSETS: dict[str, tuple[int, ...]] = {
    "utf-16-le": (0, 1),
    "utf-16-be": (0, 1),
    "utf-32-le": (0, 1, 2, 3),
    "utf-32-be": (0, 1, 2, 3),
}

DECODINGS = ("utf-8", *_DECODING_OFFSETS)


def decoding_labels() -> list[str]:
    """The decoding views :func:`decoded_views` applies, named for the record.

    Kept as its own function so the gate report states exactly the views the
    scan used instead of a hand-written description that can drift from it.
    """
    labels = ["utf-8"]
    for encoding, offsets in _DECODING_OFFSETS.items():
        labels.extend(f"{encoding} at byte offset {offset}" for offset in offsets)
    return labels


def decoded_views(data: bytes) -> list[tuple[str, str]]:
    """Decode ``data`` once per encoding/offset view, dropping undecodable bytes.

    UTF-16 is read at BOTH byte offsets and UTF-32 at all four: a wide string
    in a binary starts wherever the preceding layout put it, so an odd-length
    (or non-4-aligned) prefix hides it from an offset-0 decode. That is not
    hypothetical: an odd alignment is exactly how an earlier version of this
    gate missed a planted endpoint string.
    """
    views: list[tuple[str, str]] = [("utf-8", data.decode("utf-8", errors="ignore"))]
    for encoding, offsets in _DECODING_OFFSETS.items():
        views.extend(
            (
                f"{encoding} at byte offset {offset}",
                data[offset:].decode(encoding, errors="ignore"),
            )
            for offset in offsets
        )
    return views


def read_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as error:
        raise PinError(f"cannot read {path}: {error}") from error


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def safe_relative_path_problem(name: str) -> str | None:
    """Why *name* is not a safe relative manifest path, or ``None`` when it is.

    Rejects absolute paths (POSIX or Windows drive), backslashes, and empty,
    ``.`` or ``..`` components so a checksum manifest cannot point outside the
    directory it describes.
    """
    if not name or name != name.strip():
        return "is empty or has surrounding whitespace"
    if "\\" in name:
        return "contains a backslash"
    if name.startswith("/") or _WINDOWS_DRIVE_RE.match(name):
        return "is an absolute path"
    if any(component in {"", ".", ".."} for component in name.split("/")):
        return "contains an empty, '.' or '..' path component"
    return None


def is_macho_header(header: bytes) -> bool:
    """True when *header* (at least the first 4 bytes) starts a Mach-O file."""
    magic = header[:4]
    if magic in _MACHO_THIN_MAGICS:
        return True
    return magic in _MACHO_FAT_MAGICS and len(header) >= 8 and 0 < int.from_bytes(header[4:8], "big") < 20


def is_macho_file(path: Path) -> bool:
    """True when *path* carries a Mach-O header (thin or fat)."""
    return is_macho_header(read_bytes(path)[:8])


def _tree_entry_problems(root: Path) -> list[str]:
    """Symlink and non-regular-entry violations anywhere under *root*.

    Walks without following links so a symlinked directory cannot smuggle
    files past the digest/endpoint/component gates. Must run BEFORE any
    ``rglob`` scan of the tree.
    """
    failures: list[str] = []
    if root.is_symlink():
        return [f"{root}: symlinked artefact directory is not allowed"]
    for current, dirs, files in os.walk(root, followlinks=False):
        base = Path(current)
        for name in sorted(dirs) + sorted(files):
            entry = base / name
            if entry.is_symlink():
                failures.append(f"{entry}: symlink inside the MXC artefact tree is not allowed")
    return failures


def _normalise_whitespace(text: str) -> str:
    return " ".join(text.split())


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
        if path.is_symlink():
            failures.append(f"{path}: provider_def.rs is a symlink, which is not allowed")
            continue
        text = read_bytes(path).decode("utf-8", errors="replace")
        failures.extend(f"{path}: missing required line {needle!r}" for needle in must_contain if needle not in text)
        failures.extend(f"{path}: contains forbidden line {needle!r}" for needle in must_not_contain if needle in text)
    return failures


def find_provider_defs(target_root: Path) -> list[Path]:
    """Locate EVERY generated ``provider_def.rs`` under a cargo target directory.

    Deliberately not filtered by crate path: any crate can emit a
    ``provider_def.rs``, and a crate-path filter would silently skip one built
    under a renamed or moved build directory. Every match is gated; an empty
    result is handled as a failure by :func:`check_provider_def_files`.

    Uses a no-follow walk and prunes symlinked directories so a cargo target's
    macOS ``.dSYM`` symlink litter cannot escape the tree or be misread as
    artefact content; a symlinked ``provider_def.rs`` itself is rejected by
    :func:`check_provider_def_files`.
    """
    if not target_root.is_dir():
        raise PinError(f"cargo target directory {target_root} does not exist")
    found: list[Path] = []
    for current, dirs, files in os.walk(target_root, followlinks=False):
        base = Path(current)
        dirs[:] = sorted(name for name in dirs if not (base / name).is_symlink())
        found.extend(base / name for name in sorted(files) if name == "provider_def.rs")
    return sorted(found)


def check_endpoint_strings(files: list[Path], needles: list[str]) -> list[str]:
    """Search raw bytes for telemetry endpoint strings in every decoded view."""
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


def output_component_entries(root: Path) -> list[str]:
    """Every output entry under ``root``, recursing except cargo intermediate trees."""
    entries: list[str] = []
    for current, dirs, files in os.walk(root, followlinks=False):
        base = Path(current)
        if base == root:
            dirs[:] = [name for name in dirs if name not in _CARGO_INTERMEDIATE_DIRS]
        else:
            # Symlinked directories are recorded as entries below but never
            # traversed, so the component scan cannot escape the build root.
            dirs[:] = [name for name in dirs if not (base / name).is_symlink()]
        entries.extend((base / name).relative_to(root).as_posix() for name in sorted(dirs))
        entries.extend((base / name).relative_to(root).as_posix() for name in sorted(files))
    return sorted(set(entries))


def check_component_names(names: list[str], forbidden: list[str]) -> list[str]:
    """Reject any output component whose path or name carries a forbidden fragment.

    Callers pass every entry (directories and files) recursively relative to
    the tree root, so a telemetry-named component nested inside a subdirectory
    is caught as well as a top-level one.
    """
    failures: list[str] = []
    lowered = [(value, value.lower()) for value in forbidden]
    for name in names:
        name_lower = name.lower()
        for value, value_lower in lowered:
            if value_lower in name_lower:
                failures.append(f"output component {name!r} carries the forbidden telemetry name fragment {value!r}")
    return failures


def check_licence_text(pin: dict[str, Any], text: str) -> list[str]:
    """Assert the licence text carries every required MIT notice phrase in the pin."""
    failures: list[str] = []
    normalised = _normalise_whitespace(text)
    for phrase in pin["licence_text_must_contain"]:
        needle = _normalise_whitespace(_text(phrase))
        if needle not in normalised:
            failures.append(f"licence text is missing required notice phrase {phrase!r}")
    return failures


def check_toolchain(pin: dict[str, Any], source_root: Path, observed: Path) -> list[str]:
    """Assert the pinned toolchain file and the observed toolchain agree with the pin."""
    failures: list[str] = []
    channel = pin["rust_channel"]
    toolchain_path = source_root / pin["toolchain_file"]
    if not toolchain_path.is_file():
        failures.append(f"pinned toolchain file {pin['toolchain_file']!r} is missing from {source_root}")
    else:
        match = _TOOLCHAIN_CHANNEL_RE.search(toolchain_path.read_text(encoding="utf-8", errors="replace"))
        if match is None:
            failures.append(f'{toolchain_path}: no `channel = "..."` entry found')
        elif match.group(1) != channel:
            failures.append(f"{toolchain_path}: channel is {match.group(1)!r}, the pin records {channel!r}")

    if not observed.is_file():
        failures.append(f"observed toolchain output {observed} is missing")
        return failures
    observed_text = observed.read_text(encoding="utf-8", errors="replace")
    lines = [line for line in observed_text.splitlines() if line.strip()]
    if not lines:
        failures.append(f"{observed}: observed toolchain output is empty")
        return failures

    active_token = lines[0].split()[0]
    if active_token != channel and not active_token.startswith(channel + "-"):
        failures.append(f"observed active toolchain {active_token!r} does not match the pin rust_channel {channel!r}")

    for tool, pattern in (("rustc", _RUSTC_VERSION_RE), ("cargo", _CARGO_VERSION_RE)):
        match = pattern.search(observed_text)
        if match is None:
            failures.append(f"{observed}: observed output has no `{tool} --version` line")
            continue
        version = match.group(1)
        if version != channel and not version.startswith(channel + "."):
            failures.append(f"observed {tool} version {version!r} does not match the pin rust_channel {channel!r}")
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
        print(f"  {platform['id']}: runner={platform['runner']} containment={platform['containment']} assets={assets}")
    return EXIT_OK


def cmd_matrix(args: argparse.Namespace) -> int:
    """Emit ``matrix=`` plus pin-derived scalar outputs for ``$GITHUB_OUTPUT``.

    The workflow reads the telemetry switch name/value, rust channel,
    toolchain file, release metadata and per-platform containment/executor from
    these lines instead of hardcoding them. ``--platforms`` narrows the matrix
    and emits the selected ``platforms`` / ``artefacts`` outputs for a reusable
    workflow_call; empty means every platform in the pin.
    """
    pin = load_pin(Path(args.pin))
    platforms = selected_platforms(pin, args.platforms)
    entries = [
        {
            "id": platform["id"],
            "runner": platform["runner"],
            "target": platform["target"],
            "executor": platform["executor"],
            "containment": platform_containment(platform),
            "cargo_packages": " ".join(platform["cargo_packages"]),
            "assets": " ".join(platform["assets"]),
        }
        for platform in platforms
    ]
    posture = pin["telemetry_posture"]
    print(f"matrix={json.dumps({'include': entries}, separators=(',', ':'))}")
    print(f"platforms={','.join(platform['id'] for platform in platforms)}")
    print(f"artefacts={json.dumps(_artefact_map(platforms), separators=(',', ':'))}")
    print(f"commit={pin['commit']}")
    print(f"tag={pin['tag']}")
    print(f"source={pin['source_url']}")
    print(f"switch={posture['switch']}")
    print(f"switch_must_be={posture['switch_must_be']}")
    print(f"rust_channel={pin['rust_channel']}")
    print(f"toolchain_file={pin['toolchain_file']}")
    print(f"licence={pin['licence']}")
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


def cmd_check_toolchain(args: argparse.Namespace) -> int:
    pin = load_pin(Path(args.pin))
    failures = check_toolchain(pin, Path(args.source_root), Path(args.observed))
    if failures:
        _emit(failures, "toolchain")
        return EXIT_GATE_FAILED
    print(f"toolchain ok: pin {pin['rust_channel']} == {pin['toolchain_file']} == observed rustc/cargo {pin['rust_channel']}")
    return EXIT_OK


def _copy_file(source: Path, target: Path) -> dict[str, Any]:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    shutil.copy2(source, target)
    return {"size": target.stat().st_size, "sha256": _sha256(target)}


def _collect_asset_paths(platform: dict[str, Any], from_dir: Path) -> tuple[list[Path], list[str]]:
    asset_paths: list[Path] = []
    failures: list[str] = []
    for asset in platform["assets"]:
        path = from_dir / asset
        if path.is_symlink():
            failures.append(f"expected asset {asset!r} is a symlink in {from_dir} (platform {platform['id']}), which is not allowed")
            continue
        if not path.is_file():
            failures.append(f"expected asset {asset!r} is missing from {from_dir} (platform {platform['id']})")
            continue
        if path.stat().st_size == 0:
            failures.append(f"expected asset {asset!r} is empty (0 bytes) in {from_dir} (platform {platform['id']})")
            continue
        asset_paths.append(path)
    return asset_paths, failures


def _check_licence_source(pin: dict[str, Any], source_root: Path) -> tuple[Path, list[str]]:
    failures: list[str] = []
    licence_source = source_root / pin["licence_file"]
    if not licence_source.is_file():
        failures.append(f"licence file {pin['licence_file']!r} is missing from the pinned source at {source_root}")
        return licence_source, failures
    if licence_source.stat().st_size == 0:
        failures.append(f"licence file {pin['licence_file']!r} at {licence_source} is empty")
        return licence_source, failures
    licence_text = read_bytes(licence_source).decode("utf-8", errors="replace")
    failures.extend(check_licence_text(pin, licence_text))
    return licence_source, failures


def _collect_notice_sources(pin: dict[str, Any], source_root: Path) -> tuple[list[tuple[str, str, Path]], list[str]]:
    notice_sources: list[tuple[str, str, Path]] = []
    failures: list[str] = []
    for notice in pin["notice_files"]:
        source = source_root / notice
        if not source.is_file():
            failures.append(f"notice file {notice!r} is missing from the pinned source at {source_root}")
            continue
        if source.stat().st_size == 0:
            failures.append(f"notice file {notice!r} at {source} is empty")
            continue
        notice_sources.append((Path(notice).name, notice, source))
    return notice_sources, failures


def stage_platform(
    pin: dict[str, Any],
    platform: dict[str, Any],
    from_dir: Path,
    out_dir: Path,
    *,
    source_root: Path,
    provider_def_root: Path,
    source_commit: str | None = None,
    source_ref: str | None = None,
) -> dict[str, Any]:
    """Apply the artefact gates, then copy the assets and their manifest.

    *source_commit* / *source_ref* record the farna-control checkout the
    artefact was built from (the true build source, which may differ from the
    triggering run's commit when a caller checks out another ref).
    """
    if not from_dir.is_dir():
        raise PinError(f"build output directory {from_dir} does not exist")
    if not source_root.is_dir():
        raise PinError(f"pinned source root {source_root} does not exist")
    posture = pin["telemetry_posture"]
    failures: list[str] = []

    # The component scan walks the output tree recursively (excluding cargo's
    # intermediate build/deps trees), not only its top level; it never follows
    # symlinked directories, and asset/provider_def symlinks are rejected below.
    entries = output_component_entries(from_dir)
    failures.extend(check_component_names(entries, posture["forbidden_component_substrings"]))

    asset_paths, asset_failures = _collect_asset_paths(platform, from_dir)
    failures.extend(asset_failures)
    failures.extend(check_endpoint_strings(asset_paths, posture["forbidden_endpoint_strings"]))

    provider_defs = find_provider_defs(provider_def_root)
    failures.extend(check_provider_def_files(provider_defs, posture))

    licence_source, licence_failures = _check_licence_source(pin, source_root)
    failures.extend(licence_failures)
    notice_sources, notice_failures = _collect_notice_sources(pin, source_root)
    failures.extend(notice_failures)

    if failures:
        raise GateFailedError(failures)

    out_dir.mkdir(parents=True, exist_ok=True)
    records: list[dict[str, Any]] = []
    copied: list[tuple[str, dict[str, Any]]] = []

    for asset in platform["assets"]:
        source = from_dir / asset
        target = out_dir / asset
        meta = _copy_file(source, target)
        record = {"name": asset, "size": meta["size"], "sha256": meta["sha256"]}
        records.append(record)
        copied.append((asset, meta))

    licence_meta = _copy_file(licence_source, out_dir / "LICENSE")
    licence_record = {
        "spdx": pin["licence"],
        "file": "LICENSE",
        "source_path": pin["licence_file"],
        "size": licence_meta["size"],
        "sha256": licence_meta["sha256"],
    }
    copied.append(("LICENSE", licence_meta))

    notice_records: list[dict[str, Any]] = []
    for name, relative, source in notice_sources:
        meta = _copy_file(source, out_dir / name)
        notice_records.append(
            {
                "file": name,
                "source_path": relative,
                "size": meta["size"],
                "sha256": meta["sha256"],
            }
        )
        copied.append((name, meta))

    provider_def_records: list[dict[str, Any]] = []
    for index, source in enumerate(provider_defs):
        relative = f"provider-def/{index:02d}/provider_def.rs"
        meta = _copy_file(source, out_dir / relative)
        provider_def_records.append(
            {
                "file": relative,
                "source_path": source.as_posix(),
                "size": meta["size"],
                "sha256": meta["sha256"],
            }
        )
        copied.append((relative, meta))

    sums = "".join(f"{meta['sha256']}  {name}\n" for name, meta in copied)
    (out_dir / "SHA256SUMS").write_text(sums, encoding="utf-8", newline="\n")

    manifest = {
        "schema": 1,
        "platform": platform["id"],
        "executor": platform["executor"],
        "containment": platform_containment(platform),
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
        "licence": licence_record,
        "notices": notice_records,
        "provider_defs": provider_def_records,
        # What the gates examined, so the artefact records the scan it passed
        # rather than only the fact that it did not fail.
        "gates": {
            "component_names_checked": len(entries),
            "endpoint_scan_assets": len(asset_paths),
            "endpoint_scan_needles": len(posture["forbidden_endpoint_strings"]),
            "endpoint_scan_decodings": decoding_labels(),
            "licence_phrases_checked": len(pin["licence_text_must_contain"]),
            "provider_defs_checked": len(provider_defs),
            "findings": 0,
        },
    }
    if source_commit or source_ref:
        manifest["build_source"] = {
            "repository": "farnalabs/farna-control",
            "commit": source_commit or "",
            "ref": source_ref or "",
        }
    (out_dir / _BUILD_INFO_NAME).write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    return manifest


def cmd_stage(args: argparse.Namespace) -> int:
    pin = load_pin(Path(args.pin))
    platform = platform_by_id(pin, args.platform)
    try:
        manifest = stage_platform(
            pin,
            platform,
            Path(args.source),
            Path(args.out),
            source_root=Path(args.source_root),
            provider_def_root=Path(args.provider_def_root),
            source_commit=args.source_commit,
            source_ref=args.source_ref,
        )
    except GateFailedError as failure:
        _emit(failure.failures, f"stage {args.platform}")
        return EXIT_GATE_FAILED
    print(f"staged {len(manifest['assets'])} assets for {manifest['platform']} (executor {manifest['executor']}, containment {manifest['containment']}) from MXC {pin['tag']} {pin['commit']}")
    gates = manifest["gates"]
    print(f"telemetry gates: component names checked={gates['component_names_checked']}, endpoint scan assets={gates['endpoint_scan_assets']} needles={gates['endpoint_scan_needles']} decodings={len(gates['endpoint_scan_decodings'])} findings={gates['findings']}")
    print(f"licence gate: {manifest['licence']['spdx']} text staged as {manifest['licence']['file']} ({manifest['licence']['size']} bytes, {gates['licence_phrases_checked']} notice phrases verified)")
    print(f"provider_def gate: {gates['provider_defs_checked']} generated definition(s) staged under provider-def/")
    for record in manifest["assets"]:
        print(f"  {record['name']}: {record['size']} bytes sha256 {record['sha256']}")
    return EXIT_OK


def _verify_licence(pin: dict[str, Any], manifest: dict[str, Any], manifest_path: Path, directory: Path) -> list[str]:
    failures: list[str] = []
    licence_path = directory / "LICENSE"
    licence_meta = manifest.get("licence")
    if not isinstance(licence_meta, dict):
        failures.append(f"{manifest_path}: no licence record; the artefact does not record its pinned licence")
    else:
        if licence_meta.get("spdx") != pin["licence"]:
            failures.append(f"{manifest_path}: licence spdx is {licence_meta.get('spdx')!r}, the pin says {pin['licence']!r}")
        if licence_meta.get("source_path") != pin["licence_file"]:
            failures.append(f"{manifest_path}: licence source_path is {licence_meta.get('source_path')!r}, the pin says {pin['licence_file']!r}")
    if not licence_path.is_file():
        failures.append(f"{directory}: LICENSE is missing")
        return failures
    size = licence_path.stat().st_size
    if size == 0:
        failures.append(f"{licence_path}: LICENSE is empty")
    text = read_bytes(licence_path).decode("utf-8", errors="replace")
    failures.extend(check_licence_text(pin, text))
    if isinstance(licence_meta, dict):
        actual = _sha256(licence_path)
        if licence_meta.get("sha256") != actual:
            failures.append(f"{licence_path}: sha256 {actual} does not match build-info {licence_meta.get('sha256')!r}")
        if licence_meta.get("size") != size:
            failures.append(f"{licence_path}: size {size} does not match build-info {licence_meta.get('size')!r}")
    return failures


def _verify_notice(notice: str, recorded: dict[Any, Any], manifest_path: Path, directory: Path) -> list[str]:
    failures: list[str] = []
    name = Path(notice).name
    path = directory / name
    entry = recorded.get(name)
    if entry is None:
        failures.append(f"{manifest_path}: no notice record for {name!r}")
    if not path.is_file():
        failures.append(f"{directory}: notice file {name!r} is missing")
        return failures
    if path.stat().st_size == 0:
        failures.append(f"{path}: notice file is empty")
    if isinstance(entry, dict):
        actual = _sha256(path)
        if entry.get("sha256") != actual:
            failures.append(f"{path}: sha256 {actual} does not match build-info {entry.get('sha256')!r}")
        if entry.get("size") != path.stat().st_size:
            failures.append(f"{path}: size {path.stat().st_size} does not match build-info {entry.get('size')!r}")
    return failures


def _verify_manifest_files(manifest: dict[str, Any], manifest_path: Path, pin: dict[str, Any], directory: Path) -> list[str]:
    """Verify the optional NOTICE files the pin declares are present and recorded."""
    failures: list[str] = []
    entries = manifest.get("notices")
    if not isinstance(entries, list):
        failures.append(f"{manifest_path}: no notices list")
        entries = []
    recorded = {str(entry.get("file")): entry for entry in entries if isinstance(entry, dict) and isinstance(entry.get("file"), str)}
    for notice in pin["notice_files"]:
        failures.extend(_verify_notice(notice, recorded, manifest_path, directory))
    extra = sorted(set(recorded) - {Path(notice).name for notice in pin["notice_files"]})
    failures.extend(f"{manifest_path}: notice record {name!r} is not declared by the pin" for name in extra)
    return failures


def _verify_provider_defs(pin: dict[str, Any], manifest: dict[str, Any], manifest_path: Path, directory: Path) -> list[str]:
    failures: list[str] = []
    downloaded = sorted(directory.rglob("provider_def.rs"))
    failures.extend(check_provider_def_files(downloaded, pin["telemetry_posture"]))

    entries = manifest.get("provider_defs")
    if not isinstance(entries, list) or not entries:
        failures.append(f"{manifest_path}: no provider_defs record; the artefact carries no generated provider definition")
        return failures
    recorded_names: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            failures.append(f"{manifest_path}: malformed provider_defs entry {entry!r}")
            continue
        relative = entry.get("file")
        if not isinstance(relative, str) or not relative:
            failures.append(f"{manifest_path}: provider_defs entry has no file {entry!r}")
            continue
        recorded_names.add(relative)
        path = directory / relative
        if not path.is_file():
            failures.append(f"{directory}: provider definition {relative!r} is missing")
            continue
        actual = _sha256(path)
        if entry.get("sha256") != actual:
            failures.append(f"{path}: sha256 {actual} does not match build-info {entry.get('sha256')!r}")
        if entry.get("size") != path.stat().st_size:
            failures.append(f"{path}: size {path.stat().st_size} does not match build-info {entry.get('size')!r}")

    downloaded_names = {path.relative_to(directory).as_posix() for path in downloaded}
    failures.extend(f"{manifest_path}: downloaded provider definition {missing!r} is not recorded in build-info" for missing in sorted(downloaded_names - recorded_names))
    failures.extend(f"{directory}: recorded provider definition {absent!r} is missing from the downloaded bytes" for absent in sorted(recorded_names - downloaded_names))
    return failures


def _load_manifest(directory: Path) -> tuple[dict[str, Any] | None, list[str]]:
    manifest_path = directory / _BUILD_INFO_NAME
    if not manifest_path.is_file():
        return None, [f"{directory}: {_BUILD_INFO_NAME} is missing"]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        return None, [f"{manifest_path}: unreadable manifest ({error})"]
    return manifest, []


def _verify_manifest_identity(pin: dict[str, Any], platform: dict[str, Any], manifest: dict[str, Any], manifest_path: Path) -> list[str]:
    failures: list[str] = []
    if manifest.get("platform") != platform["id"]:
        failures.append(f"{manifest_path}: platform is {manifest.get('platform')!r}, expected {platform['id']!r}")
    mxc = manifest.get("mxc") or {}
    if mxc.get("commit") != pin["commit"]:
        failures.append(f"{manifest_path}: MXC commit is {mxc.get('commit')!r}, the pin says {pin['commit']!r}")
    if mxc.get("licence") != pin["licence"]:
        failures.append(f"{manifest_path}: MXC licence is {mxc.get('licence')!r}, the pin says {pin['licence']!r}")
    return failures


def _verify_downloaded_assets(manifest: dict[str, Any], platform: dict[str, Any], directory: Path) -> tuple[list[str], list[Path]]:
    failures: list[str] = []
    recorded = {record.get("name"): record for record in manifest.get("assets") or [] if isinstance(record, dict)}
    downloaded_assets: list[Path] = []
    for asset in platform["assets"]:
        path = directory / asset
        if not path.is_file():
            failures.append(f"{directory}: expected asset {asset!r} is missing")
            continue
        size = path.stat().st_size
        if size == 0:
            failures.append(f"{path}: expected asset is empty (0 bytes)")
        record = recorded.get(asset) or {}
        actual = _sha256(path)
        if record.get("sha256") != actual:
            failures.append(f"{path}: sha256 {actual} does not match the manifest {record.get('sha256')!r}")
        if record.get("size") != size:
            failures.append(f"{path}: size {size} does not match the manifest {record.get('size')!r}")
        downloaded_assets.append(path)
    return failures, downloaded_assets


def _verify_sums_line(sums_path: Path, directory: Path, line: str, sums_names: set[str]) -> list[str]:
    if not line.strip():
        return []
    parts = line.split("  ", 1)
    if len(parts) != 2:
        return [f"{sums_path}: unparsable line {line!r}"]
    digest, name = parts
    problem = safe_relative_path_problem(name)
    if problem is not None:
        return [f"{sums_path}: unsafe path {name!r} ({problem})"]
    sums_names.add(name)
    path = directory / name
    if path.is_symlink():
        return [f"{sums_path}: names a symlink {name!r}"]
    if not path.is_file():
        return [f"{sums_path}: names a missing file {name!r}"]
    if _sha256(path) != digest:
        return [f"{sums_path}: digest for {name!r} does not match the file"]
    return []


def _expected_copied_names(pin: dict[str, Any], platform: dict[str, Any], manifest: dict[str, Any]) -> set[str]:
    expected_copied = set(platform["assets"]) | {"LICENSE"}
    expected_copied.update(Path(notice).name for notice in pin["notice_files"])
    for entry in manifest.get("provider_defs") or []:
        if isinstance(entry, dict) and isinstance(entry.get("file"), str):
            expected_copied.add(entry["file"])
    return expected_copied


def _expected_artefact_files(pin: dict[str, Any], platform: dict[str, Any], manifest: dict[str, Any]) -> set[str]:
    """The exact file set a staged or installed MXC artefact directory holds."""
    return _expected_copied_names(pin, platform, manifest) | {"SHA256SUMS", _BUILD_INFO_NAME}


def _verify_exact_file_set(directory: Path, expected: set[str]) -> list[str]:
    actual = {path.relative_to(directory).as_posix() for path in directory.rglob("*") if path.is_file() or path.is_symlink()}
    failures = [f"{directory}: unexpected file {name!r} is not covered by SHA256SUMS" for name in sorted(actual - expected)]
    failures.extend(f"{directory}: expected file {name!r} is missing" for name in sorted(expected - actual))
    return failures


def _verify_sha256sums(pin: dict[str, Any], platform: dict[str, Any], manifest: dict[str, Any], directory: Path) -> tuple[list[str], set[str]]:
    failures: list[str] = []
    sums_path = directory / "SHA256SUMS"
    sums_names: set[str] = set()
    if not sums_path.is_file():
        failures.append(f"{directory}: SHA256SUMS is missing")
    else:
        for line in sums_path.read_text(encoding="utf-8").splitlines():
            failures.extend(_verify_sums_line(sums_path, directory, line, sums_names))
    expected_copied = _expected_copied_names(pin, platform, manifest)
    failures.extend(f"{sums_path}: does not cover {name!r}" for name in sorted(expected_copied - sums_names))
    return failures, sums_names


def _verify_one_dir(pin: dict[str, Any], platform: dict[str, Any], directory: Path, *, exact_file_set: bool = False) -> list[str]:
    if not directory.is_dir():
        return [f"{directory}: artefact directory is missing"]
    symlink_failures = _tree_entry_problems(directory)
    if symlink_failures:
        return symlink_failures
    manifest, load_failures = _load_manifest(directory)
    if manifest is None:
        return load_failures
    manifest_path = directory / _BUILD_INFO_NAME
    failures: list[str] = []
    failures.extend(_verify_manifest_identity(pin, platform, manifest, manifest_path))
    asset_failures, downloaded_assets = _verify_downloaded_assets(manifest, platform, directory)
    failures.extend(asset_failures)
    failures.extend(_verify_provider_defs(pin, manifest, manifest_path, directory))
    failures.extend(_verify_licence(pin, manifest, manifest_path, directory))
    failures.extend(_verify_manifest_files(manifest, manifest_path, pin, directory))

    # Re-run the component gate over the downloaded tree (recursively).
    downloaded_entries = sorted(path.relative_to(directory).as_posix() for path in directory.rglob("*"))
    failures.extend(check_component_names(downloaded_entries, pin["telemetry_posture"]["forbidden_component_substrings"]))

    # Re-run the endpoint gate on the downloaded binary bytes.
    failures.extend(check_endpoint_strings(downloaded_assets, pin["telemetry_posture"]["forbidden_endpoint_strings"]))
    sums_failures, _sums_names = _verify_sha256sums(pin, platform, manifest, directory)
    failures.extend(sums_failures)
    if exact_file_set and not sums_failures:
        failures.extend(_verify_exact_file_set(directory, _expected_artefact_files(pin, platform, manifest)))
    return failures


def verify_platform_directory(pin: dict[str, Any], platform: dict[str, Any], directory: Path, *, exact_file_set: bool = False) -> list[str]:
    """Verify one staged/downloaded platform artefact directory against the pin.

    THE single verifier used by the bundle staging helper, the Windows payload
    check and ``verify-artefacts``: manifest identity, asset sizes/digests,
    provider definitions, licence, re-run component/endpoint gates, safe
    SHA256SUMS paths and symlink rejection. With ``exact_file_set=True`` it also
    rejects every file outside the SHA256SUMS-covered set and the two manifests
    (no unlisted files): bundle and installed trees enable it, while
    ``verify-artefacts`` leaves it off because a downloaded artefact directory
    may retain build logs/evidence that staging never copies into a bundle.
    """
    return _verify_one_dir(pin, platform, directory, exact_file_set=exact_file_set)


# --------------------------------------------------------------------------
# post-sign proof and refresh
# --------------------------------------------------------------------------

#: The signing methods whose signatures this gate can actually verify. A method
#: with no verifier fails closed: an unverifiable claim that a binary was signed
#: is exactly what would launder tampered bytes into the refreshed manifest.
_SIGNING_METHOD_PROOF: dict[str, str] = {
    "azure-trusted-signing": "authenticode",
    "windows-authenticode": "authenticode",
    "macos-codesign": "codesign",
}


def _verify_authenticode_signature(path: Path) -> list[str]:
    """Require a valid Authenticode signature on *path* via Get-AuthenticodeSignature."""
    shell = shutil.which("powershell") or shutil.which("pwsh")
    if shell is None:
        return [f"{path}: no valid signature proof: PowerShell (Get-AuthenticodeSignature) is not available"]
    script = "$sig = Get-AuthenticodeSignature -LiteralPath $env:MXC_VERIFY_SIGNATURE_PATH; if ($sig.Status -ne 'Valid' -or $null -eq $sig.SignerCertificate) { [Console]::Error.WriteLine('Authenticode status=' + $sig.Status); exit 1 }"
    try:
        result = subprocess.run(
            [shell, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            env={**os.environ, "MXC_VERIFY_SIGNATURE_PATH": str(path)},
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return [f"{path}: Authenticode signature verification could not run: {error}"]
    if result.returncode != 0:
        detail = " ".join((result.stderr or result.stdout or "").split())[:300]
        return [f"{path}: no valid Authenticode signature (verifier exit {result.returncode}: {detail or 'no detail'})"]
    return []


def _verify_codesign_signature(path: Path) -> list[str]:
    """Require a valid codesign signature on *path* via ``codesign --verify --strict``."""
    codesign = shutil.which("codesign")
    if codesign is None:
        return [f"{path}: no valid signature proof: codesign is not available"]
    try:
        result = subprocess.run(
            [codesign, "--verify", "--strict", "--verbose=2", str(path)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return [f"{path}: codesign signature verification could not run: {error}"]
    if result.returncode != 0:
        detail = " ".join((result.stderr or result.stdout or "").split())[:300]
        return [f"{path}: no valid codesign signature (codesign --verify --strict exit {result.returncode}: {detail or 'no detail'})"]
    return []


def verify_signed_asset_proof(path: Path, method: str) -> list[str]:
    """Return why *path* lacks a valid signature for *method* ([] means proven).

    The production path runs the real platform verifier. Tests simulate a
    legitimate signing operation by injecting a proof verifier through
    :func:`refresh_platform_directory`'s ``proof_verifier`` seam; an unknown
    signing method or a missing verifier fails closed and never passes.
    """
    kind = _SIGNING_METHOD_PROOF.get(method)
    if kind == "authenticode":
        return _verify_authenticode_signature(path)
    if kind == "codesign":
        return _verify_codesign_signature(path)
    return [f"{path}: signing method {method!r} has no signature verifier, so a signed asset cannot be proven"]


def _record_manifest_digest(
    records: dict[str, str],
    failures: list[str],
    manifest_path: Path,
    name: Any,
    digest: Any,
    label: str,
) -> None:
    if not isinstance(name, str) or not name:
        failures.append(f"{manifest_path}: {label} has no file name")
        return
    if not isinstance(digest, str) or not digest:
        failures.append(f"{manifest_path}: {label} for {name!r} has no sha256 digest")
        return
    if name in records and records[name] != digest:
        failures.append(f"{manifest_path}: conflicting sha256 records for {name!r}")
        return
    records[name] = digest


def _record_manifest_file_entries(
    entries: Any,
    manifest_path: Path,
    records: dict[str, str],
    failures: list[str],
    key: str,
) -> None:
    if not isinstance(entries, list):
        failures.append(f"{manifest_path}: no {key} list")
        return
    for entry in entries:
        if isinstance(entry, dict):
            _record_manifest_digest(
                records,
                failures,
                manifest_path,
                entry.get("file"),
                entry.get("sha256"),
                f"{key} record",
            )
        else:
            failures.append(f"{manifest_path}: malformed {key} entry {entry!r}")


def _manifest_file_digests(manifest: dict[str, Any], manifest_path: Path) -> tuple[dict[str, str], list[str]]:
    """Every file digest the prior manifest records, keyed by relative name."""
    failures: list[str] = []
    records: dict[str, str] = {}
    for entry in manifest.get("assets") or []:
        if isinstance(entry, dict):
            _record_manifest_digest(
                records,
                failures,
                manifest_path,
                entry.get("name"),
                entry.get("sha256"),
                "asset record",
            )
        else:
            failures.append(f"{manifest_path}: malformed asset record {entry!r}")
    licence = manifest.get("licence")
    if isinstance(licence, dict):
        _record_manifest_digest(
            records,
            failures,
            manifest_path,
            licence.get("file"),
            licence.get("sha256"),
            "licence record",
        )
    else:
        failures.append(f"{manifest_path}: no licence record")
    for key in ("notices", "provider_defs"):
        _record_manifest_file_entries(manifest.get(key), manifest_path, records, failures, key)
    return records, failures


def _refresh_expected_files(pin: dict[str, Any], platform: dict[str, Any], manifest: dict[str, Any]) -> set[str]:
    """The exact file set a staged (or refreshed) MXC artefact directory holds."""
    return _expected_artefact_files(pin, platform, manifest)


def _split_asset_names(value: str) -> list[str]:
    return [token for token in value.replace(",", " ").split() if token]


def _read_refresh_sums(sums_path: Path) -> tuple[dict[str, str], list[str], list[str]]:
    prior_sums: dict[str, str] = {}
    sums_order: list[str] = []
    failures: list[str] = []
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        parts = line.split("  ", 1)
        if len(parts) != 2:
            failures.append(f"{sums_path}: unparsable line {line!r}")
            continue
        digest, name = parts
        problem = safe_relative_path_problem(name)
        if problem is not None:
            failures.append(f"{sums_path}: unsafe path {name!r} ({problem})")
            continue
        if name in prior_sums:
            failures.append(f"{sums_path}: duplicate entry for {name!r}")
            continue
        prior_sums[name] = digest
        sums_order.append(name)
    return prior_sums, sums_order, failures


def _validate_refresh_files(
    directory: Path,
    sums_path: Path,
    expected_files: set[str],
    expected_sums_names: set[str],
    actual_files: set[str],
    sums_order: list[str],
) -> list[str]:
    return [
        *(f"{directory}: unexpected file {name!r} is not covered by SHA256SUMS" for name in sorted(actual_files - expected_files)),
        *(f"{directory}: expected file {name!r} is missing before signing refresh" for name in sorted(expected_files - actual_files)),
        *(f"{sums_path}: unexpected SHA256SUMS entry {name!r}" for name in sorted(set(sums_order) - expected_sums_names)),
        *(f"{sums_path}: does not cover {name!r}" for name in sorted(expected_sums_names - set(sums_order))),
    ]


def _validate_refresh_digests(
    directory: Path,
    manifest_path: Path,
    sums_path: Path,
    platform: dict[str, Any],
    expected_sums_names: set[str],
    prior_sums: dict[str, str],
    manifest_digests: dict[str, str],
    recorded_assets: dict[str, dict[str, Any]],
    signed: list[str],
) -> list[str]:
    failures: list[str] = []
    for asset in platform["assets"]:
        record = recorded_assets.get(asset)
        if record is None:
            failures.append(f"{manifest_path}: no asset record for {asset!r}")
        elif prior_sums.get(asset) != record.get("sha256"):
            failures.append(f"{sums_path}: pre-sign digest for {asset!r} does not match the manifest record")
    for name in sorted(expected_sums_names):
        recorded = manifest_digests.get(name)
        if recorded is None:
            failures.append(f"{manifest_path}: no digest record for {name!r}; the prior manifest cannot vouch for it")
            continue
        if prior_sums.get(name) != recorded:
            failures.append(f"{sums_path}: pre-sign digest for {name!r} does not match the manifest record")
            continue
        path = directory / name
        if path.is_symlink() or not path.is_file():
            failures.append(f"{directory}: expected file {name!r} is missing or not a regular file")
            continue
        actual = _sha256(path)
        if name not in signed and actual != recorded:
            failures.append(f"{path}: changed on disk after staging (sha256 {actual}) and is not a declared signed asset (prior manifest {recorded})")
    return failures


def _refresh_asset_records(
    directory: Path,
    recorded_assets: dict[str, dict[str, Any]],
) -> tuple[dict[str, str], dict[str, str]]:
    pre_sign: dict[str, str] = {}
    signed_digests: dict[str, str] = {}
    for asset, record in recorded_assets.items():
        path = directory / asset
        actual = _sha256(path)
        prior = record.get("pre_sign_sha256") if isinstance(record.get("pre_sign_sha256"), str) else record.get("sha256")
        pre_sign[asset] = str(prior)
        signed_digests[asset] = actual
        record["pre_sign_sha256"] = pre_sign[asset]
        record["sha256"] = actual
        record["size"] = path.stat().st_size
    return pre_sign, signed_digests


def _refresh_manifest_file_record(
    directory: Path,
    manifest: dict[str, Any],
    name: str,
    digest: str,
) -> None:
    entries_by_key = {
        "licence": [manifest.get("licence")],
        "notices": manifest.get("notices"),
        "provider_defs": manifest.get("provider_defs"),
    }
    for entries in entries_by_key.values():
        for entry in entries or []:
            if isinstance(entry, dict) and entry.get("file") == name:
                entry["sha256"] = digest
                entry["size"] = (directory / name).stat().st_size


def _refresh_manifest_records(
    directory: Path,
    manifest: dict[str, Any],
    recorded_assets: dict[str, dict[str, Any]],
    sums_order: list[str],
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    pre_sign, signed_digests = _refresh_asset_records(directory, recorded_assets)
    updated_sums: dict[str, str] = {}
    for name in sums_order:
        digest = _sha256(directory / name)
        updated_sums[name] = digest
        if name in recorded_assets:
            recorded_assets[name]["sha256"] = digest
        _refresh_manifest_file_record(directory, manifest, name, digest)
    return pre_sign, signed_digests, updated_sums


def refresh_platform_directory(
    pin: dict[str, Any],
    platform: dict[str, Any],
    directory: Path,
    *,
    method: str,
    signed_assets: Iterable[str],
    proof_verifier: Callable[[Path, str], list[str]] | None = None,
) -> dict[str, Any]:
    """Refresh SHA256SUMS + build-info.json after code signing changed asset bytes.

    Laundering-by-rewrite is impossible: every on-disk file is hashed against
    the prior manifest BEFORE anything is rewritten, and any file that is not a
    declared signed asset must still match it exactly (so a changed non-signed
    asset fails). Each declared signed asset must carry a valid signature for
    *method*, proven through *proof_verifier* (default
    :func:`verify_signed_asset_proof`: Windows Authenticode via
    Get-AuthenticodeSignature, macOS ``codesign --verify --strict``) - the proof
    is what binds a byte change to an actual signing operation. ``signed_assets``
    is the explicit list of assets the caller signed and must be a subset of the
    pin's platform assets; every other changed file is refused.

    Both digest sets are recorded: each asset record carries ``sha256`` (the
    post-sign digest) and ``pre_sign_sha256`` (from the verified prior manifest),
    and the top-level ``signing`` block records the method, the explicit
    ``signed_assets``, both digest maps, and ``post_sign_verified`` (flipped to
    true only after :func:`verify_platform_directory` and the exact-file-set
    check pass on the refreshed tree).

    Raises :class:`GateFailedError` on any failure; nothing is written until
    the prior manifest, file set and signature proofs are all verified.
    """
    if not directory.is_dir():
        raise PinError(f"artefact directory {directory} does not exist")
    failures: list[str] = []
    failures.extend(_tree_entry_problems(directory))
    manifest, load_failures = _load_manifest(directory)
    if manifest is None:
        raise GateFailedError([*failures, *load_failures])
    manifest_path = directory / _BUILD_INFO_NAME
    failures.extend(_verify_manifest_identity(pin, platform, manifest, manifest_path))

    signed = list(dict.fromkeys(signed_assets))
    known_assets = set(platform["assets"])
    if not signed:
        failures.append("no signed assets were declared: refresh-after-sign requires the explicit list of assets that were signed")
    unknown_signed = sorted(set(signed) - known_assets)
    if unknown_signed:
        failures.append(f"signed asset list names {', '.join(unknown_signed)}, which is not a pin asset for {platform['id']} (only pinned platform assets can be refreshed as signed)")

    manifest_digests, record_failures = _manifest_file_digests(manifest, manifest_path)
    failures.extend(record_failures)

    sums_path = directory / "SHA256SUMS"
    if not sums_path.is_file():
        raise GateFailedError([*failures, f"{directory}: SHA256SUMS is missing"])
    prior_sums, sums_order, sums_failures = _read_refresh_sums(sums_path)
    failures.extend(sums_failures)
    expected_files = _refresh_expected_files(pin, platform, manifest)
    expected_sums_names = expected_files - {_BUILD_INFO_NAME, "SHA256SUMS"}
    actual_files = {path.relative_to(directory).as_posix() for path in directory.rglob("*") if path.is_file() or path.is_symlink()}
    failures.extend(_validate_refresh_files(directory, sums_path, expected_files, expected_sums_names, actual_files, sums_order))
    recorded_assets = {entry["name"]: entry for entry in manifest.get("assets") or [] if isinstance(entry, dict) and isinstance(entry.get("name"), str)}
    failures.extend(_validate_refresh_digests(directory, manifest_path, sums_path, platform, expected_sums_names, prior_sums, manifest_digests, recorded_assets, signed))

    if failures:
        raise GateFailedError(failures)

    proof = proof_verifier if proof_verifier is not None else verify_signed_asset_proof
    proof_failures: list[str] = []
    for asset in signed:
        proof_failures.extend(proof(directory / asset, method))
    if proof_failures:
        raise GateFailedError(proof_failures)

    existing_signing = manifest.get("signing")
    signing = existing_signing if isinstance(existing_signing, dict) else {}
    pre_sign, signed_digests, updated_sums = _refresh_manifest_records(directory, manifest, recorded_assets, sums_order)
    sums = "".join(f"{updated_sums[name]}  {name}\n" for name in sums_order)
    sums_path.write_text(sums, encoding="utf-8", newline="\n")
    signing.update(
        {
            "method": method,
            "signed_assets": signed,
            "pre_sign_sha256": pre_sign,
            "signed_sha256": signed_digests,
            "post_sign_verified": False,
        }
    )
    manifest["signing"] = signing
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")

    post_failures = _verify_one_dir(pin, platform, directory, exact_file_set=True)
    if post_failures:
        raise GateFailedError(post_failures)
    signing["post_sign_verified"] = True
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    return manifest


def cmd_refresh_after_sign(args: argparse.Namespace) -> int:
    pin = load_pin(Path(args.pin))
    platform = platform_by_id(pin, args.platform)
    directory = Path(args.directory)
    signed_assets = _split_asset_names(args.signed_assets)
    try:
        manifest = refresh_platform_directory(
            pin,
            platform,
            directory,
            method=args.method,
            signed_assets=signed_assets,
        )
    except GateFailedError as failure:
        _emit(failure.failures, f"post-sign {args.platform}")
        return EXIT_GATE_FAILED
    signing = manifest["signing"]
    print(f"post-sign manifests refreshed for {platform['id']} ({args.method}); proved signed assets: {', '.join(signing['signed_assets'])}")
    for name in sorted(str(key) for key in signing["pre_sign_sha256"]):
        print(f"  {name}: pre-sign {signing['pre_sign_sha256'][name]} -> signed {signing['signed_sha256'][name]}")
    return EXIT_OK


def cmd_verify_artefacts(args: argparse.Namespace) -> int:
    pin = load_pin(Path(args.pin))
    root = Path(args.root)
    if not root.is_dir():
        raise PinError(f"artefact root {root} does not exist")
    platforms = selected_platforms(pin, args.platforms)

    failures: list[str] = []
    allow_flat_root = len(platforms) == 1
    for platform in platforms:
        directory = _artefact_directory(root, platform, allow_flat_root=allow_flat_root)
        if directory is None:
            failures.append(f"no downloaded artefact directory for {platform['id']} under {root} (looked for {platform['id']} and mxc-{platform['id']})")
            continue
        failures.extend(verify_platform_directory(pin, platform, directory))

    if failures:
        _emit(failures, "artefact contract")
        return EXIT_GATE_FAILED
    print(f"artefact contract ok: {len(platforms)} platforms match the pin ({pin['commit']}); re-ran provider_def, component, endpoint and licence gates on the downloaded bytes (build logs/evidence alongside the verified files are ignored)")
    return EXIT_OK


def _artefact_directory(root: Path, platform: dict[str, Any], *, allow_flat_root: bool = False) -> Path | None:
    """Locate one platform's artefact directory under ``root``.

    A multi-artefact download (the standalone build verifies every platform)
    extracts each artefact into ``<root>/mxc-<platform>/`` (or ``<root>/<platform>/``).
    The artifact action flattens a download when it matches exactly one
    artefact, so a single-platform caller is also allowed to point at a flat
    directory whose root carries ``build-info.json`` directly; the manifest
    identity check then proves it is that platform's artefact.
    """
    candidates = [root / platform["id"], root / f"mxc-{platform['id']}"]
    if allow_flat_root:
        candidates.append(root)
    for path in candidates:
        if not path.is_dir():
            continue
        if path == root and not (path / _BUILD_INFO_NAME).is_file():
            continue
        return path
    return None


def _artefact_subjects(platform: dict[str, Any], directory: Path) -> list[Path]:
    manifest_path = directory / _BUILD_INFO_NAME
    if not manifest_path.is_file():
        raise PinError(f"{directory}: {_BUILD_INFO_NAME} is missing; cannot determine the files to attest")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise PinError(f"{manifest_path}: unreadable manifest ({error})") from error

    names: list[str] = list(platform["assets"])
    names.extend(["LICENSE", "SHA256SUMS", _BUILD_INFO_NAME])
    for key in ("notices", "provider_defs"):
        entries = manifest.get(key)
        if isinstance(entries, list):
            names.extend(entry["file"] for entry in entries if isinstance(entry, dict) and isinstance(entry.get("file"), str))

    subjects: list[Path] = []
    seen: set[str] = set()
    for name in names:
        if name in seen:
            continue
        seen.add(name)
        path = directory / name
        if not path.is_file():
            raise PinError(f"{path}: missing artefact file cannot be attested")
        subjects.append(path)
    return subjects


def cmd_attest_subjects(args: argparse.Namespace) -> int:
    pin = load_pin(Path(args.pin))
    root = Path(args.root)
    if not root.is_dir():
        raise PinError(f"artefact root {root} does not exist")
    if args.platform and args.platforms:
        raise PinError("--platform and --platforms are mutually exclusive")
    platforms = [platform_by_id(pin, args.platform)] if args.platform else selected_platforms(pin, args.platforms)
    allow_flat_root = len(platforms) == 1
    for platform in platforms:
        directory = _artefact_directory(root, platform, allow_flat_root=allow_flat_root)
        if directory is None:
            raise PinError(f"no artefact directory for {platform['id']} under {root}")
        for subject in _artefact_subjects(platform, directory):
            print(subject.as_posix())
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

    matrix = subparsers.add_parser("matrix", parents=[common], help="emit the build matrix and pin outputs for $GITHUB_OUTPUT")
    matrix.add_argument(
        "--platforms",
        default="",
        help="whitespace/comma separated pin platform ids to select (default: every platform in the pin)",
    )
    matrix.set_defaults(func=cmd_matrix)

    provider_def = subparsers.add_parser(
        "check-provider-def",
        parents=[common],
        help="assert every generated provider_def.rs is non-routed",
    )
    provider_def.add_argument(
        "--target-root",
        required=True,
        help="cargo target directory holding the generated provider_def.rs files",
    )
    provider_def.set_defaults(func=cmd_check_provider_def)

    toolchain = subparsers.add_parser(
        "check-toolchain",
        parents=[common],
        help="assert the pinned toolchain file and observed rustc/cargo match the pin",
    )
    toolchain.add_argument("--source-root", required=True, help="checked-out pinned MXC source root")
    toolchain.add_argument("--observed", required=True, help="file recording rustup/rustc/cargo output")
    toolchain.set_defaults(func=cmd_check_toolchain)

    stage = subparsers.add_parser(
        "stage",
        parents=[common],
        help="gate, copy and manifest one platform's binaries",
    )
    stage.add_argument("--platform", required=True, help="platform id from the pin")
    stage.add_argument("--from", dest="source", required=True, help="cargo release output directory")
    stage.add_argument("--source-root", required=True, help="checked-out pinned MXC source root (for LICENSE/NOTICE)")
    stage.add_argument("--provider-def-root", required=True, help="cargo target directory holding provider_def.rs")
    stage.add_argument("--out", required=True, help="artefact output directory")
    stage.add_argument("--source-commit", default=None, help="farna-control commit the artefact was built from (recorded in build-info.json)")
    stage.add_argument("--source-ref", default=None, help="farna-control git ref the artefact was built from (recorded in build-info.json)")
    stage.set_defaults(func=cmd_stage)

    verify = subparsers.add_parser(
        "verify-artefacts",
        parents=[common],
        help="re-run every gate on a downloaded artefact tree and verify it against the pin",
    )
    verify.add_argument("--root", required=True, help="directory holding one subdirectory per platform")
    verify.add_argument(
        "--platforms",
        default="",
        help="whitespace/comma separated pin platform ids to verify (default: every platform in the pin)",
    )
    verify.set_defaults(func=cmd_verify_artefacts)

    refresh = subparsers.add_parser(
        "refresh-after-sign",
        parents=[common],
        help="refresh SHA256SUMS/build-info.json after signing changed the explicitly signed assets, then re-verify the signed tree",
    )
    refresh.add_argument("--platform", required=True, help="pin platform id whose artefact directory is being refreshed")
    refresh.add_argument("--directory", required=True, help="the staged/downloaded artefact directory whose assets were signed")
    refresh.add_argument("--method", required=True, help="signing method recorded in build-info.json (supported: azure-trusted-signing, windows-authenticode, macos-codesign)")
    refresh.add_argument(
        "--signed-assets",
        required=True,
        help="comma/whitespace separated pin asset names that were signed; every other on-disk file must be byte-identical to the prior manifest (an empty list is refused)",
    )
    refresh.set_defaults(func=cmd_refresh_after_sign)

    attest = subparsers.add_parser(
        "attest-subjects",
        parents=[common],
        help="list the staged files a build-provenance attestation covers",
    )
    attest.add_argument("--root", required=True, help="directory holding one subdirectory per platform")
    attest.add_argument("--platform", default=None, help="restrict to one platform id")
    attest.add_argument(
        "--platforms",
        default="",
        help="whitespace/comma separated pin platform ids to attest (default: every platform in the pin)",
    )
    attest.set_defaults(func=cmd_attest_subjects)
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
