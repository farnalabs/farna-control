"""FAR-2707 - evidence schema, redaction and the findings store.

The explorer's raw output is only useful if it is *evidence*: a record that
either meets the schema or is rejected. This module is the intake contract.

* :func:`validate_record` returns every schema violation in a record.
  :func:`partition_records` splits a raw stream into ``(valid, rejected)`` and
  the rejected records carry their reasons, so a malformed record is never
  silently dropped and never reaches the findings store.
* :func:`fingerprint` collapses a record to ``route + action + normalised
  error signature``. Volatile ids, numbers and whitespace are normalised so
  the same defect seen twice produces one fingerprint.
* :func:`update_store` maintains ``first_seen`` / ``last_seen`` / ``count``
  per fingerprint, across runs.
* :func:`redact_text` scrubs cookies, authorization headers, Bearer/JWT tokens
  and query tokens. The Node driver redacts before writing; this is the second
  pass on the Python side, so a driver bug cannot leak a credential into the
  committed store or an issue body.

Required evidence fields (all present, or the record is rejected)::

    run_id, build_sha, environment, route, action, selector, step,
    timestamp, error_signature, screenshot, console, network
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

#: Every record must carry these keys. Presence is not optional.
REQUIRED_FIELDS: tuple[str, ...] = (
    "run_id",
    "build_sha",
    "environment",
    "route",
    "action",
    "selector",
    "step",
    "timestamp",
    "error_signature",
    "screenshot",
    "console",
    "network",
)

#: Record kinds. ``ok`` is a clean page/step, ``error`` is a captured defect,
#: ``skipped`` is a control the safety policy refused to click.
RECORD_KINDS: tuple[str, ...] = ("ok", "error", "skipped")

#: Actions a record may describe.
ACTIONS: tuple[str, ...] = ("navigate", "click", "skipped")

_REDACTED = "[REDACTED]"

_JSON_SECRET_RE = re.compile(
    r'(?i)("(?:cookie|set-cookie|authorization|proxy-authorization|x-api-key|x-auth-token|token|access_token|refresh_token|id_token|api_key|apikey|secret|password|session|jwt)"\s*:\s*)"[^"]*"'
)
_HEADER_RE = re.compile(r"(?i)\b(authorization|proxy-authorization|set-cookie|cookie|x-api-key|x-auth-token)\s*:\s*[^\r\n]+")
_USERINFO_RE = re.compile(r"(?i)\b(https?://)[^/\s:@]+:[^/\s@]+@")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:token|access_token|refresh_token|id_token|api_key|apikey|key|secret|password|passwd|code|session|sessionid|jwt|signature|sig)=)[^&#\s\"']+"
)
# A console line often carries a bare "token=..." (no query string around it).
_ASSIGN_SECRET_RE = re.compile(
    r"(?i)\b(token|access_token|refresh_token|id_token|api_key|apikey|secret|password|passwd|session|sessionid|jwt|signature|sig)=[^&\s\"']+"
)

_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_LONG_HEX_RE = re.compile(r"\b[0-9a-f]{12,}\b", re.IGNORECASE)
_NUMBER_RE = re.compile(r"\b\d+\b")
_WHITESPACE_RE = re.compile(r"\s+")


class EvidenceError(ValueError):
    """Raised when a raw record cannot be accepted as evidence."""


class StoreError(ValueError):
    """Raised when a findings-store file is not a valid store."""


@dataclass(frozen=True)
class Partition:
    """The result of applying the schema to a raw record stream."""

    valid: list[dict[str, Any]]
    rejected: list[dict[str, Any]]


# --------------------------------------------------------------------------- #
# Redaction
# --------------------------------------------------------------------------- #


def redact_text(value: str) -> str:
    """Scrub credentials and tokenised query parameters from ``value``."""

    if not value:
        return ""
    text = _JSON_SECRET_RE.sub(r'\1"[REDACTED]"', value)
    text = _HEADER_RE.sub(lambda match: f"{match.group(1)}: {_REDACTED}", text)
    text = _USERINFO_RE.sub(rf"\1{_REDACTED}@", text)
    text = _BEARER_RE.sub(f"Bearer {_REDACTED}", text)
    text = _JWT_RE.sub("[REDACTED_JWT]", text)
    text = _QUERY_SECRET_RE.sub(lambda match: f"{match.group(1)}{_REDACTED}", text)
    return _ASSIGN_SECRET_RE.sub(lambda match: f"{match.group(1)}={_REDACTED}", text)


#: Fields that may contain request/response text and must be redacted.
_REDACTED_FIELDS: tuple[str, ...] = ("console", "network", "error_signature", "screenshot", "selector")


def redact_record(record: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of ``record`` with every free-text field redacted."""

    redacted: dict[str, Any] = dict(record)
    for field in _REDACTED_FIELDS:
        value = redacted.get(field)
        if isinstance(value, str):
            redacted[field] = redact_text(value)
    return redacted


# --------------------------------------------------------------------------- #
# Schema validation
# --------------------------------------------------------------------------- #


def _is_non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _parse_timestamp(value: str) -> bool:
    text = value.strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    try:
        datetime.fromisoformat(text)
    except ValueError:
        return False
    return True


def validate_record(record: Mapping[str, Any]) -> list[str]:
    """Return every schema violation in ``record`` (empty means valid)."""

    problems: list[str] = []
    if not isinstance(record, Mapping):
        return ["record is not an object"]

    problems.extend(f"missing field: {field}" for field in REQUIRED_FIELDS if field not in record)
    if problems:
        return problems

    kind = record.get("kind")
    if kind not in RECORD_KINDS:
        problems.append(f"kind must be one of {RECORD_KINDS}, got {kind!r}")

    problems.extend(
        f"{field} must be a non-empty string" for field in ("run_id", "build_sha", "environment", "route") if not _is_non_empty_str(record.get(field))
    )

    action = record.get("action")
    if action not in ACTIONS:
        problems.append(f"action must be one of {ACTIONS}, got {action!r}")

    if not isinstance(record.get("selector"), str):
        problems.append("selector must be a string")

    step = record.get("step")
    if isinstance(step, bool) or not isinstance(step, int) or step < 0:
        problems.append("step must be a non-negative integer")

    timestamp = record.get("timestamp")
    if not _is_non_empty_str(timestamp) or not _parse_timestamp(timestamp):
        problems.append("timestamp must be an ISO-8601 string")

    signature = record.get("error_signature")
    if not isinstance(signature, str):
        problems.append("error_signature must be a string")
    elif kind == "error" and not signature.strip():
        problems.append("error_signature must be non-empty for an error record")

    problems.extend(
        f"{field} must be a string" for field in ("screenshot", "console", "network") if not isinstance(record.get(field), str)
    )

    return problems


def require_valid(record: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``record`` or raise :class:`EvidenceError` listing its problems."""

    problems = validate_record(record)
    if problems:
        raise EvidenceError("invalid evidence record: " + "; ".join(problems))
    return dict(record)


# --------------------------------------------------------------------------- #
# Fingerprinting
# --------------------------------------------------------------------------- #


def normalise_signature(signature: str) -> str:
    """Collapse a raw error signature to its stable shape."""

    text = (signature or "").strip().lower()
    text = _UUID_RE.sub("<id>", text)
    text = _LONG_HEX_RE.sub("<hex>", text)
    text = _NUMBER_RE.sub("<n>", text)
    text = _WHITESPACE_RE.sub(" ", text)
    return text.strip()


def fingerprint(record: Mapping[str, Any]) -> str:
    """Return the fingerprint of an error record.

    The fingerprint is ``sha256(route|action|normalised signature)``. A record
    without a normalised signature cannot be fingerprinted; callers should
    only fingerprint records whose ``kind`` is ``error``.
    """

    normalised = normalise_signature(str(record.get("error_signature") or ""))
    if not normalised:
        raise EvidenceError("cannot fingerprint a record without an error signature")
    material = f"{record.get('route', '')}|{record.get('action', '')}|{normalised}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Reading raw evidence
# --------------------------------------------------------------------------- #


def read_jsonl(path: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read a JSONL file into ``(objects, rejected)``.

    A line that is not a JSON object becomes a rejected entry with its line
    number and reason; it never aborts the read.
    """

    objects: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    if not path.exists():
        raise FileNotFoundError(path)
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            rejected.append({"line": line_number, "reason": f"invalid_json: {exc.msg}"})
            continue
        if not isinstance(value, dict):
            rejected.append({"line": line_number, "reason": "not_an_object"})
            continue
        objects.append(value)
    return objects, rejected


def write_jsonl(path: Path, records: Iterable[Mapping[str, Any]]) -> int:
    """Write ``records`` as JSONL and return the number of records written."""

    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for record in records:
            handle.write(json.dumps(record, sort_keys=True, ensure_ascii=True))
            handle.write("\n")
            count += 1
    return count


def partition_records(records: Sequence[Mapping[str, Any]]) -> Partition:
    """Split ``records`` into schema-valid evidence and rejected-with-reason."""

    valid: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for position, record in enumerate(records):
        problems = validate_record(record)
        if problems:
            rejected.append({"index": position, "reason": "; ".join(problems)})
        else:
            valid.append(dict(record))
    return Partition(valid=valid, rejected=rejected)


# --------------------------------------------------------------------------- #
# Findings store
# --------------------------------------------------------------------------- #


def empty_store() -> dict[str, Any]:
    """Return a new, empty findings store."""

    return {"version": SCHEMA_VERSION, "findings": {}}


def load_store(path: Path) -> dict[str, Any]:
    """Load the findings store, or return an empty one when the file is absent."""

    if not path.exists():
        return empty_store()
    try:
        store = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise StoreError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(store, dict) or not isinstance(store.get("findings"), dict):
        raise StoreError(f"{path} is not a findings store")
    return store


def save_store(path: Path, store: Mapping[str, Any]) -> None:
    """Atomically write the findings store."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f"{path.name}.tmp")
    temporary.write_text(json.dumps(store, indent=2, sort_keys=True, ensure_ascii=True) + "\n", encoding="utf-8")
    temporary.replace(path)


@dataclass(frozen=True)
class StoreUpdate:
    """The per-run delta produced by :func:`update_store`."""

    new: list[dict[str, Any]]
    repeated: list[dict[str, Any]]
    error_records: int


def update_store(store: dict[str, Any], records: Sequence[Mapping[str, Any]], *, run_id: str, now: datetime) -> StoreUpdate:
    """Fold this run's error records into ``store``.

    Only ``kind == "error"`` records with a fingerprintable signature are
    stored. ``count`` counts occurrences; ``run_count`` counts distinct runs.
    ``accepted`` marks a finding a human accepted as a false positive and is
    deliberately never reset by this function.
    """

    findings: dict[str, Any] = store.setdefault("findings", {})
    seen_before = set(findings)

    occurrences: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        if record.get("kind") != "error":
            continue
        normalised = normalise_signature(str(record.get("error_signature") or ""))
        if not normalised:
            continue
        key = fingerprint(record)
        occurrences.setdefault(key, []).append(record)

    timestamp = now.astimezone(UTC).isoformat()
    for key, grouped in occurrences.items():
        existing = findings.get(key)
        if existing is None:
            findings[key] = {
                "fingerprint": key,
                "route": grouped[0].get("route", ""),
                "action": grouped[0].get("action", ""),
                "error_signature": normalise_signature(str(grouped[0].get("error_signature") or "")),
                "first_seen": timestamp,
                "last_seen": timestamp,
                "count": len(grouped),
                "run_count": 1,
                "last_run_id": run_id,
                "accepted": False,
            }
        else:
            existing["last_seen"] = timestamp
            existing["count"] = int(existing.get("count", 0)) + len(grouped)
            if existing.get("last_run_id") != run_id:
                existing["run_count"] = int(existing.get("run_count", 0)) + 1
            existing["last_run_id"] = run_id

    observed = set(occurrences)
    new = [findings[key] for key in observed if key not in seen_before]
    repeated = [findings[key] for key in observed if key in seen_before]
    new.sort(key=lambda finding: (finding["route"], finding["error_signature"]))
    repeated.sort(key=lambda finding: (finding["route"], finding["error_signature"]))
    return StoreUpdate(new=new, repeated=repeated, error_records=sum(len(grouped) for grouped in occurrences.values()))


def false_positive_rate(store: Mapping[str, Any]) -> float:
    """Return accepted findings / total findings (0.0 for an empty store).

    The default is zero accepted findings, so a fresh store reports a 0.0
    false-positive rate - not an unmeasured one.
    """

    findings = store.get("findings") or {}
    total = len(findings)
    if total == 0:
        return 0.0
    accepted = sum(1 for finding in findings.values() if finding.get("accepted"))
    return accepted / total


def utc_now() -> datetime:
    """Return the current time in UTC (a single seam for tests)."""

    return datetime.now(tz=UTC)
