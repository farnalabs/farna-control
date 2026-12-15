#!/usr/bin/env python3
"""Measured per-file duration balancing for merge-train test shards.

The merge train shards its test suites by dealing a sorted file list
round-robin. That is deterministic and guarantees an exact-once partition, but
it ignores how long each file actually takes, so one shard can carry most of
the wall-clock cost.

This helper keeps the exact-once partition and adds a measured mode:

``load_history``
    Read bounded, read-only ``train-evidence-*.json`` files from prior
    successful main runs. Only validated JSON is parsed - nothing from history
    is executed, imported, or evaluated. Each source must follow the downstream
    evidence contract (a ``tests`` list of ``{file, seconds, outcome}``
    entries); files with an unexpected shape, an unsupported schema version,
    unsafe paths, non-finite/out-of-range seconds, unknown outcomes, a
    non-regular file (including symlinks), or an excessive size are skipped
    safely and never abort the run. Per-file durations are the mean of the
    per-source totals across the valid sources that mention the file.

``snapshot``
    Merge the bounded timing history for each named suite into one deterministic
    sanitised JSON artifact, including empty/fallback entries, so every shard in
    a run reads the exact same timing snapshot.

``assign_shards``
    Partition the exact selected file set once across the requested shards.
    With measurable per-file durations the files are placed longest-first onto
    the currently least-loaded shard (LPT greedy balancing, deterministic
    tie-breaks). Files missing from history share the median measured duration
    so new files still balance. When history is absent, unreadable, malformed,
    or matches none of the selected files with a positive duration, the
    existing round-robin fallback is preserved (including the merge train's
    unit-shard and integration-shard mappings).

Optional glob pins preserve the integration suite's existing fixture rules
(real-IdP auth modules pinned to shard 4) and ``--exclusive-shard`` keeps a
pinned shard reserved for those files.

Standard library only, no network, no writes except the requested output
files and stdout.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import math
import os
import re
import stat
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
SNAPSHOT_SCHEMA_VERSION = 1

#: Outcomes permitted by the downstream evidence contract.
OUTCOMES = frozenset({"passed", "failed", "error", "skipped"})

HISTORY_FILENAME_PREFIX = "train-evidence-"
HISTORY_FILENAME_SUFFIX = ".json"

DEFAULT_MAX_HISTORY_FILES = 64
DEFAULT_MAX_HISTORY_BYTES = 8 * 1024 * 1024
DEFAULT_MAX_HISTORY_ENTRIES = 500_000

#: Matches scripts/train_evidence.py's per-entry clamp.
MAX_ENTRY_SECONDS = 86_400.0

#: A repo-relative path: no drive letters, URLs, absolute roots or parent escapes.
_SAFE_PATH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/\-]*$")


@dataclass(frozen=True)
class HistoryLoad:
    """Result of loading prior test-timing evidence."""

    durations: dict[str, float]
    sources_loaded: int
    sources_skipped: int
    entries_loaded: int
    skipped: tuple[str, ...]


@dataclass(frozen=True)
class ShardPartition:
    """Exact-once partition of the selected files across the shards."""

    shards: dict[int, list[str]]
    totals: dict[int, float]
    method: str
    ordered_files: list[str]


def normalise_path(raw: str, root: str = "") -> str | None:
    """Normalise a test path to a safe repo-relative path, or ``None``.

    ``root`` (for example ``backend``) is prefixed when the path is reported
    relative to the package working directory (``tests/unit/test_a.py``), while
    a path already starting with that root is left as-is. Absolute paths,
    URLs, drive letters and ``..`` escapes are rejected.
    """
    if not isinstance(raw, str):
        return None
    path = raw.strip().replace("\\", "/")
    if not path or "://" in path:
        return None
    while path.startswith("./"):
        path = path[2:]
    if path.startswith("/") or re.match(r"^[A-Za-z]:/", path):
        return None
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    root_norm = root.strip().strip("/").replace("\\", "/")
    if root_norm:
        root_parts = root_norm.split("/")
        if parts[: len(root_parts)] != root_parts:
            path = f"{root_norm}/{path}"
            parts = path.split("/")
            if any(part in ("", ".", "..") for part in parts):
                return None
    if not _SAFE_PATH_RE.match(path):
        return None
    return path


def _validate_evidence_payload(payload: Any, suite: str | None, max_entries: int) -> list[Any]:
    if not isinstance(payload, dict):
        raise ValueError("payload is not a JSON object")
    if "schema_version" in payload:
        version = payload["schema_version"]
        if isinstance(version, bool) or not isinstance(version, int) or version != SCHEMA_VERSION:
            raise ValueError("unsupported schema_version")
    if suite and "suite" in payload and payload.get("suite") != suite:
        raise ValueError("unexpected suite")
    tests = payload.get("tests")
    if not isinstance(tests, list):
        raise ValueError("tests is not a list")
    if len(tests) > max_entries:
        raise ValueError("too many test entries")
    return tests


def _parse_entry_seconds(raw_seconds: Any) -> float:
    if isinstance(raw_seconds, bool) or not isinstance(raw_seconds, (int, float)):
        raise ValueError("test entry seconds is invalid")
    try:
        seconds = float(raw_seconds)
    except (OverflowError, ValueError) as exc:
        raise ValueError("test entry seconds is out of bounds") from exc
    if not math.isfinite(seconds) or seconds < 0.0 or seconds > MAX_ENTRY_SECONDS:
        raise ValueError("test entry seconds is out of bounds")
    return seconds


def _parse_test_entry(entry: Any, root: str) -> tuple[str, float]:
    if not isinstance(entry, dict):
        raise ValueError("test entry is not an object")
    raw_file = entry.get("file")
    if not isinstance(raw_file, str):
        raise ValueError("test entry file is invalid")
    file_path = normalise_path(raw_file, root)
    if file_path is None:
        raise ValueError("test entry file path is unsafe")
    seconds = _parse_entry_seconds(entry.get("seconds"))
    outcome = entry.get("outcome")
    if not isinstance(outcome, str) or outcome not in OUTCOMES:
        raise ValueError("test entry outcome is invalid")
    return file_path, seconds


def _parse_evidence(
    payload: Any,
    *,
    root: str,
    suite: str | None,
    max_entries: int,
) -> tuple[dict[str, float], int]:
    """Validate one evidence payload and return per-file totals and entry count."""
    tests = _validate_evidence_payload(payload, suite, max_entries)
    per_file: dict[str, float] = {}
    for entry in tests:
        file_path, seconds = _parse_test_entry(entry, root)
        per_file[file_path] = per_file.get(file_path, 0.0) + seconds
    return per_file, len(tests)


def _is_evidence_filename(path: Path, prefix: str) -> bool:
    return path.name.startswith(prefix) and path.name.endswith(HISTORY_FILENAME_SUFFIX)


def _add_history_candidate(
    path: Path,
    *,
    filename_prefix: str,
    max_files: int,
    seen_paths: set[str],
    candidates: list[Path],
    skipped: list[str],
    overflow_state: list[bool],
) -> bool:
    if not _is_evidence_filename(path, filename_prefix):
        return False
    try:
        info = path.lstat()
    except OSError:
        skipped.append(f"{path.name}: missing or unreadable")
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        skipped.append(f"{path.name}: not a regular file")
        return False
    identity = str(path.absolute())
    if identity in seen_paths:
        return False
    if len(candidates) >= max_files:
        if not overflow_state[0]:
            skipped.append(f"history file limit {max_files} reached; additional files ignored")
            overflow_state[0] = True
        return True
    seen_paths.add(identity)
    candidates.append(path)
    return False


def _discover_history_directory(
    path: Path,
    *,
    filename_prefix: str,
    max_files: int,
    seen_paths: set[str],
    candidates: list[Path],
    skipped: list[str],
    overflow_state: list[bool],
) -> bool:
    truncated = False
    for dirpath, dirnames, filenames in os.walk(path, followlinks=False):
        dirnames.sort()
        if truncated:
            break
        for name in sorted(filenames):
            if truncated:
                break
            candidate = Path(dirpath) / name
            if _is_evidence_filename(candidate, filename_prefix):
                truncated = _add_history_candidate(
                    candidate,
                    filename_prefix=filename_prefix,
                    max_files=max_files,
                    seen_paths=seen_paths,
                    candidates=candidates,
                    skipped=skipped,
                    overflow_state=overflow_state,
                )
    return truncated


def _discover_history_path(
    path: Path,
    *,
    filename_prefix: str,
    max_files: int,
    seen_paths: set[str],
    candidates: list[Path],
    skipped: list[str],
    overflow_state: list[bool],
) -> bool:
    try:
        info = path.lstat()
    except OSError:
        skipped.append(f"{path.name or path}: missing or unreadable")
        return False
    if stat.S_ISLNK(info.st_mode):
        skipped.append(f"{path.name or path}: symlink not trusted")
        return False
    if stat.S_ISDIR(info.st_mode):
        return _discover_history_directory(
            path,
            filename_prefix=filename_prefix,
            max_files=max_files,
            seen_paths=seen_paths,
            candidates=candidates,
            skipped=skipped,
            overflow_state=overflow_state,
        )
    if stat.S_ISREG(info.st_mode):
        if not _is_evidence_filename(path, filename_prefix):
            skipped.append(f"{path.name}: untrusted evidence filename")
            return False
        return _add_history_candidate(
            path,
            filename_prefix=filename_prefix,
            max_files=max_files,
            seen_paths=seen_paths,
            candidates=candidates,
            skipped=skipped,
            overflow_state=overflow_state,
        )
    skipped.append(f"{path.name}: unsupported history path type")
    return False


def _load_history_candidate(
    path: Path,
    *,
    root: str,
    suite: str | None,
    max_file_bytes: int,
    max_entries: int,
) -> tuple[dict[str, float], int]:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError("not a regular file")
    if info.st_size > max_file_bytes:
        raise ValueError(f"exceeds {max_file_bytes} byte limit")
    with path.open("rb") as handle:
        raw_bytes = handle.read(max_file_bytes + 1)
    if len(raw_bytes) > max_file_bytes:
        raise ValueError(f"exceeds {max_file_bytes} byte limit")
    payload = json.loads(raw_bytes.decode("utf-8"))
    return _parse_evidence(payload, root=root, suite=suite, max_entries=max_entries)


def load_history(
    history_paths: Sequence[Path | str] = (),
    *,
    root: str = "",
    suite: str | None = "python",
    max_files: int = DEFAULT_MAX_HISTORY_FILES,
    max_file_bytes: int = DEFAULT_MAX_HISTORY_BYTES,
    max_entries: int = DEFAULT_MAX_HISTORY_ENTRIES,
    filename_prefix: str = HISTORY_FILENAME_PREFIX,
) -> HistoryLoad:
    """Load bounded timing durations from trusted prior evidence files.

    ``history_paths`` may contain files or directories. Directories are walked
    without following symlinks; only regular files whose names match
    ``<filename_prefix>*.json`` are considered. At most ``max_files`` sources
    are read, each at most ``max_file_bytes`` bytes with at most ``max_entries``
    test entries. Invalid or untrusted sources are skipped with a reason and
    never affect the loaded durations.
    """
    if max_files < 0 or max_file_bytes < 0 or max_entries < 0:
        raise ValueError("history bounds must be non-negative")

    candidates: list[Path] = []
    seen_paths: set[str] = set()
    skipped: list[str] = []
    overflow_state = [False]
    for raw_item in history_paths:
        _discover_history_path(
            Path(raw_item),
            filename_prefix=filename_prefix,
            max_files=max_files,
            seen_paths=seen_paths,
            candidates=candidates,
            skipped=skipped,
            overflow_state=overflow_state,
        )

    source_totals: dict[str, list[float]] = {}
    sources_loaded = 0
    entries_loaded = 0
    for path in candidates:
        try:
            per_file, entry_count = _load_history_candidate(
                path,
                root=root,
                suite=suite,
                max_file_bytes=max_file_bytes,
                max_entries=max_entries,
            )
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, OverflowError, RecursionError) as exc:
            skipped.append(f"{path.name}: {exc}")
            continue
        sources_loaded += 1
        entries_loaded += entry_count
        for file_path, total in per_file.items():
            source_totals.setdefault(file_path, []).append(total)

    durations = {file_path: round(sum(values) / len(values), 6) for file_path, values in source_totals.items() if values}
    return HistoryLoad(
        durations=durations,
        sources_loaded=sources_loaded,
        sources_skipped=len(skipped),
        entries_loaded=entries_loaded,
        skipped=tuple(skipped),
    )


def build_snapshot(
    histories: Mapping[str, Sequence[Path | str]],
    *,
    root: str = "",
    suite: str | None = "python",
    max_files: int = DEFAULT_MAX_HISTORY_FILES,
    max_file_bytes: int = DEFAULT_MAX_HISTORY_BYTES,
    max_entries: int = DEFAULT_MAX_HISTORY_ENTRIES,
    filename_prefix: str = HISTORY_FILENAME_PREFIX,
) -> dict[str, Any]:
    """Merge and sanitise timing history for each named suite into one snapshot.

    Every requested suite gets an entry even when all of its history is absent,
    unreadable or invalid: the durations mapping is then empty and the suite
    records ``fallback: true`` so shards deterministically use round-robin.
    """
    suites: dict[str, Any] = {}
    for name in sorted(histories):
        if not isinstance(name, str) or not name.strip() or "=" in name:
            raise ValueError(f"invalid snapshot suite name: {name!r}")
        loaded = load_history(
            histories[name],
            root=root,
            suite=suite,
            max_files=max_files,
            max_file_bytes=max_file_bytes,
            max_entries=max_entries,
            filename_prefix=filename_prefix,
        )
        suites[name] = {
            "durations": dict(sorted(loaded.durations.items())),
            "sources_loaded": loaded.sources_loaded,
            "sources_skipped": loaded.sources_skipped,
            "entries_loaded": loaded.entries_loaded,
            "fallback": not bool(loaded.durations),
        }
    return {
        "schema_version": SNAPSHOT_SCHEMA_VERSION,
        "suites": suites,
    }


def write_snapshot(path_text: str, snapshot: Mapping[str, Any]) -> None:
    """Write ``snapshot`` as deterministic, UTF-8 JSON (LF line endings)."""
    path = Path(path_text)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(snapshot, sort_keys=True, indent=2, ensure_ascii=True) + "\n"
    path.write_text(text, encoding="utf-8", newline="\n")


def load_snapshot(
    path: Path | str,
    suite_key: str,
    *,
    root: str = "",
) -> HistoryLoad:
    """Load one named suite's durations from a merged timing snapshot.

    The snapshot is a trusted current-run artifact but is still validated: an
    unreadable, malformed or unknown suite fails loudly instead of silently
    falling back, which would hide broken plan/shard wiring.
    """
    snapshot_path = Path(path)
    try:
        payload = json.loads(snapshot_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, OverflowError, RecursionError) as exc:
        raise ValueError(f"timing snapshot unreadable: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("schema_version") != SNAPSHOT_SCHEMA_VERSION:
        raise ValueError("timing snapshot has an unsupported schema_version")
    suites = payload.get("suites")
    if not isinstance(suites, dict):
        raise ValueError("timing snapshot suites is not an object")
    suite_payload = suites.get(suite_key)
    if not isinstance(suite_payload, dict):
        raise ValueError(f"timing snapshot has no {suite_key!r} suite")
    raw_durations = suite_payload.get("durations")
    if not isinstance(raw_durations, dict):
        raise ValueError(f"timing snapshot {suite_key!r} durations is not an object")
    durations = _canonical_durations(raw_durations, root)

    def _count(name: str) -> int:
        value = suite_payload.get(name, 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return 0
        return value

    return HistoryLoad(
        durations=durations,
        sources_loaded=_count("sources_loaded"),
        sources_skipped=_count("sources_skipped"),
        entries_loaded=_count("entries_loaded"),
        skipped=(),
    )


def _median(values: Sequence[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _pin_items(
    pins: Mapping[str, int] | Sequence[tuple[str, int]] | None,
    total_shards: int,
) -> list[tuple[str, int]]:
    if pins is None:
        raw_items: list[tuple[str, int]] = []
    elif isinstance(pins, Mapping):
        raw_items = [(str(pattern), int(shard)) for pattern, shard in pins.items()]
    else:
        raw_items = [(str(pattern), int(shard)) for pattern, shard in pins]
    items: list[tuple[str, int]] = []
    for pattern, shard in sorted(raw_items, key=lambda item: item[0]):
        if not pattern:
            raise ValueError("pin pattern must not be empty")
        if shard < 1 or shard > total_shards:
            raise ValueError(f"pin shard {shard} is outside 1..{total_shards}")
        items.append((pattern, shard))
    return items


def _matches_pin(original: str, canonical: str, pattern: str, root: str) -> bool:
    candidates = {original, canonical}
    root_norm = root.strip().strip("/").replace("\\", "/")
    if root_norm and canonical.startswith(root_norm + "/"):
        candidates.add(canonical[len(root_norm) + 1 :])
    return any(fnmatch.fnmatchcase(candidate, pattern) for candidate in candidates)


def _canonical_durations(durations: Mapping[str, float], root: str) -> dict[str, float]:
    resolved: dict[str, float] = {}
    for raw_path, raw_seconds in durations.items():
        canonical = normalise_path(raw_path, root)
        if canonical is None or isinstance(raw_seconds, bool):
            continue
        try:
            seconds = float(raw_seconds)
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(seconds) or seconds < 0.0:
            continue
        resolved[canonical] = seconds
    return resolved


def _canonical_selection(files: Sequence[str], root: str) -> list[tuple[str, str]]:
    deduped: dict[str, str] = {}
    for raw_file in sorted(files):
        canonical = normalise_path(raw_file, root)
        if canonical is None:
            raise ValueError(f"unsafe test file path: {raw_file!r}")
        if canonical not in deduped:
            deduped[canonical] = raw_file
    return sorted(deduped.items())


def _resolve_pin_assignments(
    ordered_pairs: Sequence[tuple[str, str]],
    pin_items: Sequence[tuple[str, int]],
    root: str,
) -> dict[str, int]:
    pin_assignments: dict[str, int] = {}
    for canonical, original in ordered_pairs:
        matched = {shard for pattern, shard in pin_items if _matches_pin(original, canonical, pattern, root)}
        if len(matched) > 1:
            raise ValueError(f"file {original!r} matches pins in more than one shard")
        if matched:
            pin_assignments[canonical] = next(iter(matched))
    return pin_assignments


def _assignment_weights(
    ordered_pairs: Sequence[tuple[str, str]],
    lookup: Mapping[str, float],
    non_pinned: Sequence[tuple[str, str]],
) -> tuple[dict[str, float], bool]:
    known_positive = [lookup[canonical] for canonical, _original in non_pinned if canonical in lookup and lookup[canonical] > 0.0]
    measured = bool(known_positive)
    if not measured:
        return {canonical: lookup.get(canonical, 0.0) for canonical, _original in ordered_pairs}, False
    default_unknown = _median(known_positive)
    weights = {canonical: lookup.get(canonical, default_unknown) for canonical, _original in ordered_pairs}
    return weights, True


def _assign_measured(
    non_pinned: Sequence[tuple[str, str]],
    allowed_shards: Sequence[int],
    weights: Mapping[str, float],
    shards: dict[int, list[str]],
    loads: dict[int, float],
) -> None:
    non_pinned_sorted = sorted(non_pinned, key=lambda pair: (-weights[pair[0]], pair[0]))
    for canonical, original in non_pinned_sorted:
        target = min(allowed_shards, key=lambda shard: (loads[shard], len(shards[shard]), shard))
        shards[target].append(original)
        loads[target] += weights[canonical]


def _assign_round_robin(
    non_pinned: Sequence[tuple[str, str]],
    allowed_shards: Sequence[int],
    total_shards: int,
    *,
    preserve_global_order: bool,
    weights: Mapping[str, float],
    shards: dict[int, list[str]],
    loads: dict[int, float],
) -> None:
    for index, (canonical, original) in enumerate(non_pinned):
        global_target = ((index + 1) % total_shards) + 1
        restricted_target = allowed_shards[index % len(allowed_shards)]
        target = global_target if preserve_global_order else restricted_target
        shards[target].append(original)
        loads[target] += weights[canonical]


def _validate_exclusive_shards(total_shards: int, exclusive_shards: Iterable[int]) -> set[int]:
    exclusive = {int(shard) for shard in exclusive_shards}
    for shard in sorted(exclusive):
        if shard < 1 or shard > total_shards:
            raise ValueError(f"exclusive shard {shard} is outside 1..{total_shards}")
    return exclusive


def _apply_pinned_files(
    ordered_pairs: Sequence[tuple[str, str]],
    pin_assignments: Mapping[str, int],
    weights: Mapping[str, float],
    shards: dict[int, list[str]],
    loads: dict[int, float],
) -> None:
    for canonical, original in ordered_pairs:
        if canonical in pin_assignments:
            shard = pin_assignments[canonical]
            shards[shard].append(original)
            loads[shard] += weights[canonical]


def _sort_shard_files(
    shards: dict[int, list[str]],
    canonical_by_original: Mapping[str, str],
) -> None:
    for shard_files in shards.values():
        shard_files.sort(key=lambda original: canonical_by_original[original])


def assign_shards(
    files: Sequence[str],
    total_shards: int,
    durations: Mapping[str, float] | None = None,
    *,
    root: str = "",
    pins: Mapping[str, int] | Sequence[tuple[str, int]] | None = None,
    exclusive_shards: Iterable[int] = (),
) -> ShardPartition:
    """Partition ``files`` exactly once across ``total_shards`` 1-based shards.

    Returns a :class:`ShardPartition` carrying each shard's sorted file list,
    its estimated load total, and the method used (``measured`` when at least
    one non-pinned selected file has a positive measured duration, otherwise
    the preserved ``round-robin`` fallback).
    """
    if total_shards < 1:
        raise ValueError("total_shards must be at least 1")
    exclusive = _validate_exclusive_shards(total_shards, exclusive_shards)
    pin_items = _pin_items(pins, total_shards)
    ordered_pairs = _canonical_selection(files, root)
    ordered_files = [original for _canonical, original in ordered_pairs]
    pin_assignments = _resolve_pin_assignments(ordered_pairs, pin_items, root)
    lookup = _canonical_durations(durations or {}, root)
    allowed_shards = [shard for shard in range(1, total_shards + 1) if shard not in exclusive]
    non_pinned = [(canonical, original) for canonical, original in ordered_pairs if canonical not in pin_assignments]
    if non_pinned and not allowed_shards:
        raise ValueError("no shard is available for non-pinned files")
    weights, measured = _assignment_weights(ordered_pairs, lookup, non_pinned)
    shards: dict[int, list[str]] = {shard: [] for shard in range(1, total_shards + 1)}
    loads: dict[int, float] = dict.fromkeys(range(1, total_shards + 1), 0.0)
    _apply_pinned_files(ordered_pairs, pin_assignments, weights, shards, loads)
    if measured:
        _assign_measured(non_pinned, allowed_shards, weights, shards, loads)
        method = "measured"
    else:
        _assign_round_robin(
            non_pinned,
            allowed_shards,
            total_shards,
            preserve_global_order=not pin_assignments and not exclusive,
            weights=weights,
            shards=shards,
            loads=loads,
        )
        method = "round-robin"
    canonical_by_original = {original: canonical for canonical, original in ordered_pairs}
    _sort_shard_files(shards, canonical_by_original)
    totals = {shard: round(load, 6) for shard, load in loads.items()}
    return ShardPartition(shards=shards, totals=totals, method=method, ordered_files=ordered_files)


def _parse_pin(raw: str) -> tuple[str, int]:
    pattern, sep, shard_text = raw.rpartition("=")
    if not sep or not pattern or not shard_text.isdigit():
        raise ValueError(f"invalid --pin entry: {raw!r} (expected PATTERN=SHARD)")
    shard = int(shard_text)
    if shard < 1:
        raise ValueError(f"invalid --pin shard: {shard}")
    return pattern, shard


def _read_file_list(source: str) -> list[str]:
    text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    return [line.strip() for line in text.splitlines() if line.strip()]


def _write_lines(path_text: str, lines: Sequence[str]) -> None:
    if not path_text:
        return
    path = Path(path_text)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8", newline="\n")


def _cli_select(args: argparse.Namespace) -> int:
    pins = [_parse_pin(raw) for raw in args.pin]
    if args.snapshot:
        if args.history_dir:
            raise ValueError("--snapshot cannot be combined with --history-dir")
        if not args.snapshot_key:
            raise ValueError("--snapshot requires --snapshot-key")
        loaded = load_snapshot(args.snapshot, args.snapshot_key, root=args.root)
    else:
        if args.snapshot_key:
            raise ValueError("--snapshot-key requires --snapshot")
        loaded = load_history(
            [Path(path) for path in args.history_dir],
            root=args.root,
            suite=args.suite,
            max_files=args.max_history_files,
            max_file_bytes=args.max_history_bytes,
            max_entries=args.max_history_entries,
        )
    files = _read_file_list(args.list)
    partition = assign_shards(
        files,
        args.total_shards,
        loaded.durations,
        root=args.root,
        pins=pins,
        exclusive_shards=args.exclusive_shard,
    )
    if args.shard < 1 or args.shard > args.total_shards:
        raise ValueError(f"shard {args.shard} is outside 1..{args.total_shards}")
    selected = partition.shards.get(args.shard, [])
    selected_set = set(selected)
    ignores = [file_path for file_path in partition.ordered_files if file_path not in selected_set]
    _write_lines(args.files_out, selected)
    _write_lines(args.ignores_out, ignores)
    print(f"shard {args.shard}/{args.total_shards}: assigned {len(selected)} file(s), {len(ignores)} ignored; method={partition.method}; history_loaded={loaded.sources_loaded} history_skipped={loaded.sources_skipped}")
    for reason in loaded.skipped[:5]:
        print(f"::notice::train_shards skipped history source: {reason}")
    return 0


def _cli_snapshot(args: argparse.Namespace) -> int:
    histories: dict[str, list[Path]] = {}
    for raw in args.history:
        name, sep, path_text = raw.partition("=")
        if not sep or not name.strip() or not path_text:
            raise ValueError(f"invalid --history entry: {raw!r} (expected NAME=DIR)")
        suite_name = name.strip()
        if suite_name in histories:
            raise ValueError(f"duplicate --history suite name: {suite_name!r}")
        histories[suite_name] = [Path(path_text)]
    if not histories:
        raise ValueError("snapshot requires at least one --history NAME=DIR")
    snapshot = build_snapshot(
        histories,
        root=args.root,
        suite=args.suite,
        max_files=args.max_history_files,
        max_file_bytes=args.max_history_bytes,
        max_entries=args.max_history_entries,
    )
    write_snapshot(args.out, snapshot)
    for name, suite_payload in snapshot["suites"].items():
        print(f"snapshot suite {name}: {len(suite_payload['durations'])} file(s), sources_loaded={suite_payload['sources_loaded']} sources_skipped={suite_payload['sources_skipped']} fallback={suite_payload['fallback']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Measured per-file duration balancing for merge-train test shards")
    sub = parser.add_subparsers(dest="command", required=True)

    snapshot = sub.add_parser("snapshot", help="Merge and sanitise timing history into one snapshot artifact")
    snapshot.add_argument("--history", action="append", default=[], metavar="NAME=DIR", help="Named timing-history directory (repeatable)")
    snapshot.add_argument("--out", required=True, help="Write the merged timing snapshot JSON here")
    snapshot.add_argument("--root", default="", help="Repo-relative working directory the evidence paths are relative to")
    snapshot.add_argument("--suite", default="python", help="Evidence suite to accept (empty accepts any)")
    snapshot.add_argument("--max-history-files", type=int, default=DEFAULT_MAX_HISTORY_FILES)
    snapshot.add_argument("--max-history-bytes", type=int, default=DEFAULT_MAX_HISTORY_BYTES)
    snapshot.add_argument("--max-history-entries", type=int, default=DEFAULT_MAX_HISTORY_ENTRIES)
    snapshot.set_defaults(func=_cli_snapshot)

    select = sub.add_parser("select", help="Select one shard's files and its ignores")
    select.add_argument("--list", required=True, help="File listing test paths (one per line), or '-' for stdin")
    select.add_argument("--shard", type=int, required=True, help="1-based shard number to select")
    select.add_argument("--total-shards", type=int, required=True)
    select.add_argument("--history-dir", action="append", default=[], help="Directory of train-evidence-*.json timing history")
    select.add_argument("--snapshot", default="", help="Merged timing snapshot JSON from the plan job")
    select.add_argument("--snapshot-key", default="", help="Named suite entry to read from --snapshot")
    select.add_argument("--root", default="", help="Repo-relative working directory the selected paths are relative to")
    select.add_argument("--suite", default="python", help="Evidence suite to accept (empty accepts any)")
    select.add_argument("--pin", action="append", default=[], help="Glob=SHARD pin (repeatable)")
    select.add_argument("--exclusive-shard", action="append", default=[], type=int, help="Shard reserved for pinned files (repeatable)")
    select.add_argument("--files-out", default="", help="Write this shard's selected files here")
    select.add_argument("--ignores-out", default="", help="Write the files owned by other shards here")
    select.add_argument("--max-history-files", type=int, default=DEFAULT_MAX_HISTORY_FILES)
    select.add_argument("--max-history-bytes", type=int, default=DEFAULT_MAX_HISTORY_BYTES)
    select.add_argument("--max-history-entries", type=int, default=DEFAULT_MAX_HISTORY_ENTRIES)
    select.set_defaults(func=_cli_select)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ValueError, OSError) as exc:
        print(f"train_shards: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
