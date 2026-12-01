"""FAR-2707 - evidence schema, redaction and the findings store.

The explorer's raw output is only useful if it is *evidence*: a record that
either meets the schema or is rejected. This module is the intake contract.

* :func:`validate_record` returns every schema violation in a record.
  :func:`partition_records` splits a raw stream into ``(valid, rejected)`` and
  the rejected records carry their source line and reasons, so a malformed
  record is never silently dropped and never reaches the findings store.
* :func:`fingerprint` collapses a record to ``route + action + normalised
  error signature``. Query strings, UUIDs, long hex ids, numeric ids and
  whitespace are normalised and the signature is capped before hashing, so the
  same defect seen twice (with two cache-buster values) produces one
  fingerprint.
* :func:`update_store` maintains ``first_seen`` / ``last_seen`` / ``count``
  per fingerprint, across runs, and never resets a human triage verdict.
* :func:`redact_text` scrubs cookies, authorization headers, Bearer/JWT tokens,
  tokenised query parameters, secret-looking JSON/assignment keys (camelCase
  included) and one-time path tokens (``/reset/<token>``, ``/verify/<token>``,
  ``/invite/<token>``, ``/accept/<token>``). The Node driver redacts before
  writing; this is the second pass on the Python side, so a driver bug cannot
  leak a credential into the committed store or an issue body. ``route`` is
  included: the navigation crawler records the URL it visited, and a link such
  as ``/verify/<token>`` must never reach the store or the issue body.

Required evidence fields (all present, or the record is rejected)::

    run_id, build_sha, environment, route, action, selector, step,
    timestamp, error_signature, screenshot, console, network

An ``error`` record additionally needs a non-empty ``screenshot`` and at least
one non-empty ``console``/``network`` observation: an error with no artifact
and no observation is a claim, not evidence.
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

SCHEMA_VERSION = 2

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

#: Who decided a control was skipped. Only ``policy`` skips are evidence that
#: the read-only guard did its job; ``driver`` skips are crawler mechanics
#: (a control vanished on reload, a click timed out) and are counted apart.
SKIP_SOURCES: tuple[str, ...] = ("policy", "driver")

#: How long a normalised signature may be before it is hashed.
SIGNATURE_MAX_CHARS = 200

_REDACTED = "[REDACTED]"

# --- credential patterns ---------------------------------------------------- #

_COOKIE_OR_HEADER_RE = re.compile(r"(?i)\b(authorization|proxy-authorization|set-cookie|cookie|x-api-key|x-auth-token)\s*:\s*[^\r\n]+")
_USERINFO_RE = re.compile(r"(?i)\b(https?://)[^/\s:@]+:[^/\s@]+@")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_QUERY_SECRET_RE = re.compile(r"(?i)([?&](?:token|access_token|refresh_token|id_token|api_key|apikey|key|secret|password|passwd|code|session|sessionid|jwt|signature|sig)=)[^&#\s\"']+")
#: Any query parameter whose NAME looks like a credential, in any casing, so
#: ``?accessToken=...`` is caught as well as ``?access_token=...``.
_QUERY_PAIR_RE = re.compile(r"([?&])([A-Za-z0-9_.\-]{1,60})=([^&#\s\"']*)")
#: A one-time token in the PATH (reset / invite / verify / accept links).
_PATH_TOKEN_RE = re.compile(r"(?i)(/(?:reset|invite|verify|accept)/)[^/?#\s\"']+")
#: A quoted JSON key -> value pair. The key is inspected in code, so camelCase
#: (accessToken), snake_case (access_token) and kebab-case (x-api-key) all land.
_JSON_PAIR_RE = re.compile(r'"([A-Za-z0-9_.\-]{1,80})"\s*:\s*("(?:[^"\\]|\\.)*"|[^,}\]]+)')
#: A bare (unquoted) ``key=value`` / ``key: value`` assignment.
_ASSIGN_PAIR_RE = re.compile(r'(?i)\b([A-Za-z_][A-Za-z0-9_.\-]{0,60})\s*[:=]\s*("(?:[^"\\]|\\.)*"|[^\s&,;}\]]+)')

#: Key fragments (camelCase-aware) that mark a credential.
_SECRET_PARTS: frozenset[str] = frozenset(
    {
        "token",
        "tokens",
        "secret",
        "secrets",
        "password",
        "passwd",
        "passwords",
        "session",
        "sessionid",
        "jwt",
        "sig",
        "signature",
        "signatures",
        "credential",
        "credentials",
        "key",
        "keys",
        "apikey",
        "apikeys",
        "authorization",
        "cookie",
        "cookies",
        "auth",
        "accesskey",
        "secretkey",
    }
)

#: Long key names that end in a credential word (refreshToken, clientSecret).
_SECRET_SUFFIXES: tuple[str, ...] = (
    "token",
    "secret",
    "password",
    "passwd",
    "credential",
    "session",
    "jwt",
    "signature",
    "apikey",
    "accesskey",
    "secretkey",
)

# --- normalisation patterns ------------------------------------------------- #

_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_LONG_HEX_RE = re.compile(r"\b[0-9a-f]{12,}\b", re.IGNORECASE)
#: An ISO-8601 date-time (``2026-12-01T03:30:00.000Z``) or an epoch-ms stamp.
#: Two signatures that differ only by the moment they were observed must
#: fingerprint identically, or every nightly run reports a "new" defect.
_ISO_TIMESTAMP_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[t ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:z|[+-]\d{2}:?\d{2})?\b",
    re.IGNORECASE,
)
_EPOCH_MS_RE = re.compile(r"\b\d{13}\b")
#: Any alphanumeric run of 6+ characters that contains a digit (cache busters,
#: ULIDs, short ids, content hashes).
_ALNUM_ID_RE = re.compile(r"\b(?=[a-z0-9]{6,}\b)(?=[a-z0-9]*[0-9])[a-z0-9]+")
_NUMBER_RE = re.compile(r"\b\d+\b")
_QUERY_OR_FRAGMENT_RE = re.compile(r"[?#][^\s]*")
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


def _key_parts(key: str) -> list[str]:
    """Split a key into lower-case words on camelCase and separators."""

    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", key)
    return [part.lower() for part in re.split(r"[^A-Za-z0-9]+", spaced) if part]


def is_secret_key(key: str) -> bool:
    """True when ``key`` names a credential, in any casing or separator style.

    ``accessToken``, ``refresh_token``, ``X-Api-Key`` and ``clientSecret`` all
    match; ``keyword`` and ``monkey`` do not.
    """

    parts = _key_parts(key)
    if not parts:
        return False
    if any(part in _SECRET_PARTS for part in parts):
        return True
    joined = "".join(parts)
    return len(joined) > 8 and any(joined.endswith(suffix) for suffix in _SECRET_SUFFIXES)


def _redact_json_pair(match: re.Match[str]) -> str:
    key = match.group(1)
    if not is_secret_key(key):
        return match.group(0)
    return f'"{key}": "{_REDACTED}"'


def _redact_assignment(match: re.Match[str]) -> str:
    key = match.group(1)
    if not is_secret_key(key):
        return match.group(0)
    return f"{key}={_REDACTED}"


def _redact_query_pair(match: re.Match[str]) -> str:
    separator, key = match.group(1), match.group(2)
    if not is_secret_key(key):
        return match.group(0)
    return f"{separator}{key}={_REDACTED}"


def redact_text(value: str) -> str:
    """Scrub credentials and tokenised parameters from ``value``."""

    if not value:
        return ""
    text = _JSON_PAIR_RE.sub(_redact_json_pair, value)
    text = _COOKIE_OR_HEADER_RE.sub(lambda match: f"{match.group(1)}: {_REDACTED}", text)
    text = _USERINFO_RE.sub(rf"\1{_REDACTED}@", text)
    text = _BEARER_RE.sub(f"Bearer {_REDACTED}", text)
    text = _JWT_RE.sub("[REDACTED_JWT]", text)
    text = _PATH_TOKEN_RE.sub(rf"\1{_REDACTED}", text)
    text = _QUERY_SECRET_RE.sub(lambda match: f"{match.group(1)}{_REDACTED}", text)
    text = _QUERY_PAIR_RE.sub(_redact_query_pair, text)
    return _ASSIGN_PAIR_RE.sub(_redact_assignment, text)


#: Fields that may contain request/response text and must be redacted. ``route``
#: is included because a discovered navigation link such as ``/verify/<token>``
#: is recorded verbatim by the driver and would otherwise leak the one-time
#: token into the evidence file, the findings store and the issue body.
_REDACTED_FIELDS: tuple[str, ...] = ("route", "console", "network", "error_signature", "screenshot", "selector")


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


def validate_record(record: Mapping[str, Any]) -> list[str]:  # NOSONAR python:S3776 - one linear schema walk; splitting the field checks hurts auditability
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

    # ``schema_version`` is written by the driver and is not part of the
    # required field set (older evidence files predate it). When present it must
    # be an integer this intake understands: a version newer than
    # ``SCHEMA_VERSION`` may carry fields whose meaning this code would misread,
    # so it is rejected rather than silently accepted. A lower version is a
    # legacy record the current schema still validates field-by-field.
    if "schema_version" in record:
        version = record.get("schema_version")
        if isinstance(version, bool) or not isinstance(version, int):
            problems.append(f"schema_version must be an integer, got {version!r}")
        elif version < 1 or version > SCHEMA_VERSION:
            problems.append(f"schema_version must be between 1 and {SCHEMA_VERSION}, got {version!r}")

    problems.extend(f"{field} must be a non-empty string" for field in ("run_id", "build_sha", "environment", "route") if not _is_non_empty_str(record.get(field)))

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

    problems.extend(f"{field} must be a string" for field in ("screenshot", "console", "network") if not isinstance(record.get(field), str))

    if kind == "error":
        if not _is_non_empty_str(record.get("screenshot")) and not _is_non_empty_str(record.get("video")):
            problems.append("an error record needs a non-empty screenshot or video")
        if not _is_non_empty_str(record.get("console")) and not _is_non_empty_str(record.get("network")):
            problems.append("an error record needs at least one non-empty console or network observation")

    if kind == "skipped":
        skipped_by = record.get("skipped_by")
        if skipped_by not in SKIP_SOURCES:
            problems.append(f"a skipped record needs skipped_by one of {SKIP_SOURCES}, got {skipped_by!r}")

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
    """Collapse a raw error signature to its stable shape, capped for hashing.

    The query string (a cache buster) is dropped entirely; UUIDs, long hex ids
    and any alphanumeric run of 6+ containing a digit become ``<id>``; bare
    numbers become ``<n>``; whitespace is collapsed; the result is capped.
    """

    text = (signature or "").strip().lower()
    text = _QUERY_OR_FRAGMENT_RE.sub("", text)
    text = _ISO_TIMESTAMP_RE.sub("<ts>", text)
    text = _EPOCH_MS_RE.sub("<ts>", text)
    text = _UUID_RE.sub("<id>", text)
    text = _LONG_HEX_RE.sub("<id>", text)
    text = _ALNUM_ID_RE.sub("<id>", text)
    text = _NUMBER_RE.sub("<n>", text)
    text = _WHITESPACE_RE.sub(" ", text).strip()
    return text[:SIGNATURE_MAX_CHARS].strip()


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
    number and reason; it never aborts the read. Each accepted object carries
    ``_source_line`` so a later schema rejection can name its source line too.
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
        value["_source_line"] = line_number
        objects.append(value)
    return objects, rejected


def write_jsonl(path: Path, records: Iterable[Mapping[str, Any]]) -> int:
    """Write ``records`` as JSONL and return the number of records written."""

    path.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        for record in records:
            row = {key: value for key, value in record.items() if not key.startswith("_")}
            handle.write(json.dumps(row, sort_keys=True, ensure_ascii=True))
            handle.write("\n")
            count += 1
    return count


def strip_source_line(record: Mapping[str, Any]) -> dict[str, Any]:
    """Return ``record`` without the internal ``_source_line`` marker."""

    return {key: value for key, value in record.items() if not key.startswith("_")}


def partition_records(records: Sequence[Mapping[str, Any]]) -> Partition:
    """Split ``records`` into schema-valid evidence and rejected-with-reason.

    Each rejected entry carries the record's ``kind`` and ``route`` when it has
    them, so the intake can tell a dropped ``error`` (which must fail the run)
    from a dropped ``ok``/``skipped`` record. See :func:`rejected_errors`.
    """

    valid: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for position, record in enumerate(records):
        problems = validate_record(record)
        if problems:
            entry: dict[str, Any] = {"index": position, "reason": "; ".join(problems)}
            line = record.get("_source_line")
            if isinstance(line, int):
                entry["line"] = line
            kind = record.get("kind")
            if isinstance(kind, str) and kind:
                entry["kind"] = kind
            route = record.get("route")
            if isinstance(route, str) and route:
                entry["route"] = route
            rejected.append(entry)
        else:
            valid.append(dict(record))
    return Partition(valid=valid, rejected=rejected)


#: The record kind whose rejection must never pass unnoticed.
LOSS_CRITICAL_KIND = "error"


def rejected_errors(rejected: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return the rejected entries that came from a captured ``error`` record.

    A schema rejection is how an error record disappears: the driver emits it,
    the store never sees it, ``has_new`` is false and the workflow is green. A
    caller must fail the run when this is non-empty - a schema-dropped error is
    a hole in the evidence, not an all-clear.
    """

    return [dict(entry) for entry in rejected if entry.get("kind") == LOSS_CRITICAL_KIND]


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
    ``accepted`` / ``confirmed`` record a human triage verdict and are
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
                "confirmed": False,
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


def _has(finding: Mapping[str, Any], key: str) -> bool:
    return bool(finding.get(key))


def triage_counts(store: Mapping[str, Any]) -> dict[str, int]:
    """Return ``total`` / ``accepted`` / ``confirmed`` / ``triaged`` for a store.

    ``triaged`` is every finding a human has judged (accepted as noise or
    confirmed as real). It is the denominator of the false-positive rate, so a
    store with no judgement reports ``triaged == 0`` rather than a 0.0 rate
    that looks measured.
    """

    findings = store.get("findings") or {}
    accepted = sum(1 for finding in findings.values() if _has(finding, "accepted"))
    confirmed = sum(1 for finding in findings.values() if _has(finding, "confirmed") and not _has(finding, "accepted"))
    return {
        "total": len(findings),
        "accepted": accepted,
        "confirmed": confirmed,
        "triaged": accepted + confirmed,
    }


def false_positive_rate(store: Mapping[str, Any]) -> float | None:
    """Return accepted / triaged, or ``None`` when nothing has been triaged.

    A store whose findings have not been judged reports ``None`` (rendered as
    "untriaged"), never a measured-looking ``0.0``.
    """

    counts = triage_counts(store)
    if counts["triaged"] == 0:
        return None
    return counts["accepted"] / counts["triaged"]


def mark_finding(store: dict[str, Any], fingerprint_value: str, *, accepted: bool, confirmed: bool = False) -> dict[str, Any]:
    """Record a human triage verdict on one finding and return it.

    Raises :class:`StoreError` when the fingerprint is not in the store, so a
    typo can never create a phantom triage entry.
    """

    findings = store.setdefault("findings", {})
    finding = findings.get(fingerprint_value)
    if finding is None:
        raise StoreError(f"no finding with fingerprint {fingerprint_value!r}")
    finding["accepted"] = bool(accepted)
    finding["confirmed"] = bool(confirmed) and not accepted
    finding["triaged_at"] = utc_now().isoformat()
    return finding


def utc_now() -> datetime:
    """Return the current time in UTC (a single seam for tests)."""

    return datetime.now(tz=UTC)
