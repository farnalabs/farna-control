"""Core record/replay primitives for the SCIM conformance harness.

Standard library only: this module is deliberately independent of the product
package so the CLI can run against a live deployment from any checkout. It
records redacted SCIM request/response transactions into a JSON fixture and can
replay the recorded requests against a live server.

The fixture schema is ``scim-conformance/fixture/v1`` and is documented in
``README.md`` beside this file.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

FIXTURE_SCHEMA = "scim-conformance/fixture/v1"
TOOL_VERSION = "1.0.0"
REDACTED = "[REDACTED]"

#: Header names whose values are always replaced before a fixture is written.
SENSITIVE_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "x-scim-token",
        "scim-token",
    }
)


class FixtureError(Exception):
    """A fixture could not be read, written or replayed."""


class SecretLeakError(FixtureError):
    """Refusing to write a fixture that still contains a live secret."""


class TransportError(FixtureError):
    """The live server could not be reached."""


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Return ``headers`` with every sensitive value replaced by ``[REDACTED]``."""
    redacted: dict[str, str] = {}
    for name, value in headers.items():
        redacted[name] = REDACTED if name.lower() in SENSITIVE_HEADERS else value
    return redacted


def redact_text(text: str, secrets: Iterable[str]) -> str:
    """Replace every occurrence of each non-empty secret with ``[REDACTED]``."""
    scrubbed = text
    for secret in secrets:
        if secret:
            scrubbed = scrubbed.replace(secret, REDACTED)
    return scrubbed


def _scrub(value: Any, secrets: Iterable[str]) -> Any:
    """Recursively scrub secrets from every string in a JSON-compatible value."""
    if isinstance(value, str):
        return redact_text(value, secrets)
    if isinstance(value, list):
        return [_scrub(item, secrets) for item in value]
    if isinstance(value, dict):
        return {key: _scrub(item, secrets) for key, item in value.items()}
    return value


@dataclass(frozen=True)
class HttpRequest:
    """One outgoing HTTP request."""

    method: str
    url: str
    headers: dict[str, str]
    body: bytes | None


@dataclass(frozen=True)
class HttpResponse:
    """One captured HTTP response. Header names are lower-cased."""

    status: int
    headers: dict[str, str]
    body: str


Transport = Callable[[HttpRequest], HttpResponse]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Return 3xx responses to the caller instead of silently following them.

    A SCIM path that redirects to a login page must be recorded as a redirect so
    the acceptance contract can fail it. Following it would hide the defect.
    """

    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def urllib_transport(request: HttpRequest, timeout: float = 30.0) -> HttpResponse:
    """Default transport: a single HTTP request with redirects disabled."""
    outgoing = urllib.request.Request(  # noqa: S310 - caller-supplied base URL
        request.url,
        data=request.body,
        headers=request.headers,
        method=request.method,
    )
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(outgoing, timeout=timeout) as response:
            return HttpResponse(
                status=response.status,
                headers={name.lower(): value for name, value in response.headers.items()},
                body=response.read().decode("utf-8", "replace"),
            )
    except urllib.error.HTTPError as exc:
        return HttpResponse(
            status=exc.code,
            headers={name.lower(): value for name, value in exc.headers.items()},
            body=exc.read().decode("utf-8", "replace"),
        )
    except urllib.error.URLError as exc:
        raise TransportError(f"{request.method} {request.url}: {exc.reason}") from exc
    except OSError as exc:
        raise TransportError(f"{request.method} {request.url}: {exc}") from exc


@dataclass
class CaptureSession:
    """Accumulates redacted request/response transactions for one scenario run."""

    base_url: str
    token: str = ""
    transport: Transport = urllib_transport
    suffix: str = ""
    provenance: dict[str, Any] = field(default_factory=dict)
    transactions: list[dict[str, Any]] = field(default_factory=list)

    def build_request(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, Any] | str | None = None,
        body: Any | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> HttpRequest:
        """Build the outgoing request for one SCIM call."""
        normalized_path = path if path.startswith("/") else f"/{path}"
        url = self.base_url.rstrip("/") + normalized_path
        if isinstance(query, str):
            query_string = query
        elif query:
            query_string = urllib.parse.urlencode(query, doseq=True)
        else:
            query_string = ""
        if query_string:
            url = f"{url}?{query_string}"
        merged_headers: dict[str, str] = {"Accept": "application/scim+json"}
        payload: bytes | None = None
        if body is not None:
            merged_headers["Content-Type"] = "application/scim+json"
            payload = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        if self.token:
            merged_headers["Authorization"] = f"Bearer {self.token}"
        if headers:
            merged_headers.update(headers)
        return HttpRequest(method=method.upper(), url=url, headers=merged_headers, body=payload)

    def call(
        self,
        name: str,
        method: str,
        path: str,
        *,
        query: Mapping[str, Any] | str | None = None,
        body: Any | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> HttpResponse:
        """Issue one request and append its redacted record; return the response."""
        request = self.build_request(method, path, query=query, body=body, headers=headers)
        response = self.transport(request)
        self.transactions.append(_record_transaction(name, request, response, self.token))
        return response

    def mark_skipped(self, name: str, reason: str) -> None:
        """Record that a step could not run, so the omission is visible evidence."""
        self.transactions.append({"name": name, "request": None, "response": None, "skipped": reason})

    def build_fixture(self, *, scenario: str, build_sha: str = "", recorded_at: str = "") -> dict[str, Any]:
        """Assemble the fixture document without serialising it."""
        provenance: dict[str, Any] = {
            "scenario": scenario,
            "tool_version": TOOL_VERSION,
            "recorded_at": recorded_at or _utc_now(),
            "base_url": self.base_url.rstrip("/"),
        }
        if build_sha:
            provenance["build_sha"] = build_sha
        provenance.update(self.provenance)
        return {
            "schema": FIXTURE_SCHEMA,
            "provenance": provenance,
            "transactions": self.transactions,
        }


def _record_transaction(name: str, request: HttpRequest, response: HttpResponse, token: str) -> dict[str, Any]:
    parsed = urllib.parse.urlsplit(request.url)
    request_body: str | None = None
    if request.body is not None:
        request_body = redact_text(request.body.decode("utf-8", "replace"), [token])
    return {
        "name": name,
        "request": {
            "method": request.method,
            "path": parsed.path,
            "query": parsed.query,
            "headers": redact_headers(request.headers),
            "body": request_body,
        },
        "response": {
            "status": response.status,
            "headers": redact_headers(response.headers),
            "body": redact_text(response.body, [token]),
        },
    }


def _utc_now() -> str:
    return dt.datetime.now(tz=dt.UTC).isoformat().replace("+00:00", "Z")


def dumps_fixture(fixture: Mapping[str, Any], *, secrets: Iterable[str] = ()) -> str:
    """Serialise a fixture, scrubbing secrets and refusing any that survive."""
    secret_list = [secret for secret in secrets if secret]
    scrubbed = _scrub(dict(fixture), secret_list)
    text = json.dumps(scrubbed, indent=2, sort_keys=False)
    for secret in secret_list:
        if secret in text:
            raise SecretLeakError("refusing to write a fixture that contains a live secret")
    return text + "\n"


def write_fixture(path: str | Path, fixture: Mapping[str, Any], *, secrets: Iterable[str] = ()) -> Path:
    """Write a redacted fixture and return its path."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(dumps_fixture(fixture, secrets=secrets), encoding="utf-8")
    return destination


def load_fixture(path: str | Path) -> dict[str, Any]:
    """Load and validate a fixture document."""
    source = Path(path)
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except OSError as exc:
        raise FixtureError(f"cannot read fixture {source}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise FixtureError(f"fixture {source} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise FixtureError(f"fixture {source} must be a JSON object")
    if data.get("schema") != FIXTURE_SCHEMA:
        raise FixtureError(f"fixture {source} has schema {data.get('schema')!r}, expected {FIXTURE_SCHEMA!r}")
    transactions = data.get("transactions")
    if not isinstance(transactions, list):
        raise FixtureError(f"fixture {source} has no transactions list")
    return data


@dataclass(frozen=True)
class ReplayResult:
    """Status of one replayed transaction."""

    name: str
    recorded_status: int | None
    replayed_status: int | None
    matches: bool
    error: str | None = None


def _remap_ids(text: str, id_map: Mapping[str, str]) -> str:
    """Replace each recorded resource id with the id from its replayed create.

    Matching is bounded by a non-id character so a short recorded id cannot
    corrupt a longer one (a numeric ``1`` must never rewrite ``12``); resource
    ids are otherwise opaque.
    """
    for recorded_id, replayed_id in id_map.items():
        if not recorded_id:
            continue
        pattern = rf"(?<![0-9A-Za-z-]){re.escape(recorded_id)}(?![0-9A-Za-z-])"
        text = re.sub(pattern, lambda _match, new=replayed_id: new, text)
    return text


def _body_resource_id(body: Any) -> str | None:
    """Return the top-level ``id`` of a JSON resource body, if it has one."""
    if not isinstance(body, str):
        return None
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return None
    if isinstance(parsed, Mapping):
        value = parsed.get("id")
        if isinstance(value, str) and value:
            return value
    return None


def _replay_request(
    record: Mapping[str, Any],
    base_url: str,
    token: str,
    id_map: Mapping[str, str],
) -> HttpRequest | None:
    request = record.get("request")
    if not isinstance(request, Mapping):
        return None
    path = _remap_ids(str(request.get("path") or ""), id_map)
    query = _remap_ids(str(request.get("query") or ""), id_map)
    url = base_url.rstrip("/") + (path if path.startswith("/") else f"/{path}")
    if query:
        url = f"{url}?{query}"
    headers = {str(name): str(value) for name, value in (request.get("headers") or {}).items() if str(name).lower() not in SENSITIVE_HEADERS}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body_text = request.get("body")
    if isinstance(body_text, str):
        body_text = _remap_ids(body_text, id_map)
    body = body_text.encode("utf-8") if isinstance(body_text, str) else None
    return HttpRequest(method=str(request.get("method") or "GET").upper(), url=url, headers=headers, body=body)


def _replay_record(
    record: Mapping[str, Any],
    base_url: str,
    token: str,
    transport: Transport,
    id_map: Mapping[str, str],
) -> tuple[ReplayResult, str | None]:
    """Replay one transaction; return its result and any id from a create.

    The second element is the server-assigned ``id`` from a successful replayed
    ``POST`` create, so the caller can remap that recorded id onto every later
    id-scoped request.
    """
    name = str(record.get("name") or "<unnamed>")
    response = record.get("response")
    recorded_status = response.get("status") if isinstance(response, Mapping) else None
    expected = recorded_status if isinstance(recorded_status, int) else None
    request = _replay_request(record, base_url, token, id_map)
    if request is None:
        return (
            ReplayResult(
                name=name,
                recorded_status=expected,
                replayed_status=None,
                matches=False,
                error="transaction was skipped during capture and cannot be replayed",
            ),
            None,
        )
    try:
        replayed = transport(request)
    except TransportError as exc:
        return (
            ReplayResult(
                name=name,
                recorded_status=expected,
                replayed_status=None,
                matches=False,
                error=str(exc),
            ),
            None,
        )
    result = ReplayResult(
        name=name,
        recorded_status=expected,
        replayed_status=replayed.status,
        matches=expected is not None and replayed.status == expected,
    )
    created_id = _body_resource_id(replayed.body) if request.method == "POST" and 200 <= replayed.status < 300 else None
    return result, created_id


def replay(
    fixture: Mapping[str, Any],
    *,
    base_url: str,
    token: str = "",
    transport: Transport = urllib_transport,
) -> list[ReplayResult]:
    """Replay every recorded request against a live server and compare status.

    A recorded create returns a server-assigned ``id`` that differs on the
    replayed install, so every later id-scoped ``GET``/``PATCH``/``DELETE`` path
    and body is rewritten with the id from the replayed create response. That
    lets a full write cycle replay against a fresh install (new ids) or the
    capture install (the original resource was deleted during cleanup).
    """
    results: list[ReplayResult] = []
    id_map: dict[str, str] = {}
    for record in fixture.get("transactions") or []:
        if not isinstance(record, Mapping):
            continue
        response = record.get("response")
        recorded_id = _body_resource_id(response.get("body")) if isinstance(response, Mapping) else None
        result, replayed_id = _replay_record(record, base_url, token, transport, id_map)
        results.append(result)
        if recorded_id and replayed_id and recorded_id != replayed_id:
            id_map[recorded_id] = replayed_id
    return results
