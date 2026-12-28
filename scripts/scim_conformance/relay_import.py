"""Turn a logging-relay recording of real IdP traffic into an anonymised fixture.

The input is JSON Lines, one exchange per line::

    {"recorded_at": ..., "name": ..., "request": {method, path, query, headers,
     body}, "response": {status, headers, body}}

The output is a normal ``scim-conformance/fixture/v1`` document. This repository
is public, so anonymisation fails closed: headers are reduced to an allow-list,
addresses and identifiers are replaced by placeholders, and the writer refuses a
fixture in which :func:`find_forbidden` still finds something.

Placeholders are derived from a hash of the original value, so the same person
or resource keeps the same placeholder across recordings made at different
times. Raw recordings are never committed.

Standard library only, like the rest of the harness.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from .core import FIXTURE_SCHEMA, REDACTED, TOOL_VERSION, FixtureError, SecretLeakError, write_fixture

PLACEHOLDER_DOMAIN = "example.com"
PLACEHOLDER_ORIGIN = "https://scim.example.com"
UUID_PREFIX = "00000000-0000-4000-8000-"
HEX_PREFIX = UUID_PREFIX.replace("-", "")
OKTA_ID_PREFIX = "00uexample"

#: Headers that describe the SCIM exchange itself. Everything else (hosts,
#: client addresses, relay and platform request ids) is dropped.
REQUEST_HEADERS = ("accept", "accept-charset", "adscimversion", "authorization", "content-type", "user-agent")
RESPONSE_HEADERS = ("content-type", "location", "www-authenticate")

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE)
# A bare 32-hex object id. The ``%22`` alternative covers one that directly
# follows a URL-encoded quote, whose trailing ``22`` is itself hex.
_HEX32 = re.compile(r"(?:(?<=%22)|(?<![0-9a-f]))[0-9a-f]{32}(?![0-9a-f])", re.IGNORECASE)
_OKTA_ID = re.compile(r"00u[0-9A-Za-z]{17}(?![0-9A-Za-z])")
_EMAIL_DOMAIN = re.compile(r"(@|%40)((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})")
_ORIGIN = re.compile(r"https?://[A-Za-z0-9.-]+(?::\d+)?")

_FORBIDDEN_TEXT = {
    "tailnet hostname": re.compile(r"\.ts\.net|tail[0-9a-f]{6}", re.IGNORECASE),
    "Microsoft tenant domain": re.compile(r"onmicrosoft", re.IGNORECASE),
    "real product or company domain": re.compile(r"farna|modulo", re.IGNORECASE),
    "IPv4 address": re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])"),
    "bearer token": re.compile(r"bearer\s+[A-Za-z0-9._~+/-]{8,}", re.IGNORECASE),
    "relay or platform header": re.compile(r"x-forwarded|tailscale-|fly-request-id|x-request-id", re.IGNORECASE),
}


def _digest(value: str) -> str:
    return hashlib.sha256(value.lower().encode("utf-8")).hexdigest()[:12]


def anonymise_text(text: str) -> str:
    """Replace addresses and identifiers in ``text`` with stable placeholders."""
    text = _UUID.sub(lambda m: m[0] if m[0].startswith(UUID_PREFIX) else UUID_PREFIX + _digest(m[0]), text)
    text = _HEX32.sub(lambda m: m[0] if m[0].startswith(HEX_PREFIX) else HEX_PREFIX + _digest(m[0]), text)
    text = _OKTA_ID.sub(lambda m: m[0] if m[0].startswith(OKTA_ID_PREFIX) else OKTA_ID_PREFIX + _digest(m[0])[:10], text)
    text = _EMAIL_DOMAIN.sub(lambda m: m[1] + PLACEHOLDER_DOMAIN, text)
    return _ORIGIN.sub(PLACEHOLDER_ORIGIN, text)


def find_forbidden(text: str) -> list[str]:
    """Return a description of everything in ``text`` that must not be published."""
    findings = [f"{label}: {match[0]}" for label, pattern in _FORBIDDEN_TEXT.items() for match in pattern.finditer(text)]
    findings += [f"UUID: {m[0]}" for m in _UUID.finditer(text) if not m[0].startswith(UUID_PREFIX)]
    findings += [f"object id: {m[0]}" for m in _HEX32.finditer(text) if not m[0].startswith(HEX_PREFIX)]
    findings += [f"Okta id: {m[0]}" for m in _OKTA_ID.finditer(text) if not m[0].startswith(OKTA_ID_PREFIX)]
    findings += [f"email domain: {m[2]}" for m in _EMAIL_DOMAIN.finditer(text) if m[2] != PLACEHOLDER_DOMAIN]
    findings += [f"URL origin: {m[0]}" for m in _ORIGIN.finditer(text) if m[0] != PLACEHOLDER_ORIGIN]
    return findings


def _headers(raw: Mapping[str, Any], allowed: Sequence[str]) -> dict[str, str]:
    kept: dict[str, str] = {}
    for name, value in raw.items():
        lowered = name.lower()
        if lowered in allowed:
            kept[name] = REDACTED if lowered == "authorization" else anonymise_text(str(value))
    return kept


def _body(raw: Any) -> str | None:
    if raw is None or raw == "":
        return None
    return anonymise_text(raw if isinstance(raw, str) else json.dumps(raw, separators=(",", ":")))


def convert_exchange(exchange: Mapping[str, Any], line_number: int) -> dict[str, Any]:
    """Convert one relay exchange into an anonymised fixture transaction."""
    try:
        request = exchange["request"]
        response = exchange["response"]
        return {
            "name": f"{exchange['name']}#{line_number}",
            "recorded_at": exchange["recorded_at"],
            "request": {
                "method": request["method"],
                "path": anonymise_text(request["path"]),
                "query": anonymise_text(request.get("query") or ""),
                "headers": _headers(request.get("headers") or {}, REQUEST_HEADERS),
                "body": _body(request.get("body")),
            },
            "response": {
                "status": response["status"],
                "headers": _headers(response.get("headers") or {}, RESPONSE_HEADERS),
                "body": _body(response.get("body")) or "",
            },
        }
    except (KeyError, TypeError, AttributeError) as exc:
        raise FixtureError(f"relay line {line_number} is missing or malformed: {exc!r}") from exc


def _parse_instant(value: str) -> dt.datetime:
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError as exc:
        raise FixtureError(f"not an ISO 8601 timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        raise FixtureError(f"timestamp has no timezone: {value!r}")
    return parsed


def load_relay_log(path: str | Path, *, since: str = "", until: str = "") -> list[dict[str, Any]]:
    """Load and convert the exchanges recorded in ``[since, until)``."""
    source = Path(path)
    try:
        lines = source.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise FixtureError(f"cannot read relay log {source}: {exc}") from exc
    lower = _parse_instant(since) if since else None
    upper = _parse_instant(until) if until else None
    transactions: list[dict[str, Any]] = []
    for line_number, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            exchange = json.loads(line)
        except json.JSONDecodeError as exc:
            raise FixtureError(f"relay line {line_number} is not valid JSON: {exc}") from exc
        transaction = convert_exchange(exchange, line_number)
        recorded = _parse_instant(transaction["recorded_at"])
        if (lower is None or recorded >= lower) and (upper is None or recorded < upper):
            transactions.append(transaction)
    return transactions


def apply_current_expectations(transactions: Sequence[dict[str, Any]], entries: Iterable[str]) -> None:
    """Label exchanges whose recorded status is no longer the expected behaviour.

    Each entry is ``NAME=STATUS=REASON``. The recorded response is kept exactly
    as observed; the label says what a replay must see now.
    """
    by_name = {transaction["name"]: transaction for transaction in transactions}
    for entry in entries:
        name, _, rest = entry.partition("=")
        status, _, reason = rest.partition("=")
        if name not in by_name or not status.isdigit() or not reason:
            raise FixtureError(f"current expectation {entry!r} must be NAME=STATUS=REASON naming a selected exchange")
        by_name[name]["current_expectation"] = {"status": int(status), "reason": reason}


def import_relay_log(
    source: str | Path,
    destination: str | Path,
    *,
    scenario: str,
    tenant: str,
    build_sha: str,
    since: str = "",
    until: str = "",
    note: str = "",
    current_expectations: Iterable[str] = (),
) -> int:
    """Write one anonymised fixture and return its transaction count."""
    transactions = load_relay_log(source, since=since, until=until)
    if not transactions:
        raise FixtureError(f"no exchanges in {source} match the requested time window")
    apply_current_expectations(transactions, current_expectations)
    provenance = {
        "scenario": scenario,
        "tool_version": TOOL_VERSION,
        "recorded_at": transactions[0]["recorded_at"],
        "base_url": PLACEHOLDER_ORIGIN,
        "build_sha": build_sha,
        "tenant": tenant,
        "source": "logging relay, anonymised",
    }
    if note:
        provenance["note"] = note
    fixture = {"schema": FIXTURE_SCHEMA, "provenance": provenance, "transactions": transactions}
    findings = find_forbidden(json.dumps(fixture))
    if findings:
        raise SecretLeakError("refusing to write an un-anonymised fixture: " + "; ".join(sorted(set(findings))))
    write_fixture(destination, fixture)
    return len(transactions)
