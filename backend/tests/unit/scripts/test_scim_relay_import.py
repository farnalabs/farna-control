"""The committed SCIM recordings are publishable, and the relay importer keeps them so."""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import unquote_plus

import pytest
from scim_conformance.cli import main
from scim_conformance.core import FixtureError, load_fixture
from scim_conformance.relay_import import (
    REQUEST_HEADERS,
    RESPONSE_HEADERS,
    anonymise_text,
    find_forbidden,
    import_relay_log,
    load_relay_log,
)

EVIDENCE = Path(__file__).resolve().parents[4] / "docs" / "scim" / "evidence"
EVIDENCE_FILES = sorted(path for path in EVIDENCE.rglob("*") if path.is_file())
FIXTURES = [path for path in EVIDENCE_FILES if path.suffix == ".json" and path.parent.name.rsplit("-", 1)[-1] in {"okta", "entra"}]

TEST_NAME = re.compile(
    r"(Alice|Bob)( (Oktatest|Entratest))?( Updated)?"
    r"|(Oktatest|Entratest)( Updated)?"
    r"|SCIM( Conformance Admin)?|Conformance Admin"
    r"|scim-(okta|entra)-[a-z]+(-renamed|@example\.com)?"
    r"|00uexample[0-9a-f]{10}"
)
TEST_LOCAL_PART = re.compile(r"([0-9a-f]{32})?scim-(okta|entra|conformance)-[a-z]+")
EMAIL = re.compile(r"([A-Za-z0-9._+-]+)@example\.com")
NAME_KEYS = {"displayName", "display", "externalId", "givenName", "familyName", "middleName", "formatted"}


def _names(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in NAME_KEYS and isinstance(item, str):
                yield item
            yield from _names(item)
    elif isinstance(value, list):
        for item in value:
            yield from _names(item)


def test_evidence_folder_holds_fixtures_for_both_idps() -> None:
    assert {path.parent.name.rsplit("-", 1)[-1] for path in FIXTURES} == {"okta", "entra"}


@pytest.mark.parametrize("path", EVIDENCE_FILES, ids=lambda path: path.name)
def test_evidence_file_carries_no_identifying_data(path: Path) -> None:
    assert not find_forbidden(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("path", FIXTURES, ids=lambda path: path.name)
def test_fixture_email_addresses_belong_to_test_accounts(path: Path) -> None:
    local_parts = EMAIL.findall(unquote_plus(path.read_text(encoding="utf-8")))

    assert not [local for local in local_parts if not TEST_LOCAL_PART.fullmatch(local)]


@pytest.mark.parametrize("path", FIXTURES, ids=lambda path: path.name)
def test_fixture_keeps_only_allowed_headers_names_and_provenance(path: Path) -> None:
    fixture = load_fixture(path)

    assert re.fullmatch(r"[0-9a-f]{40}", fixture["provenance"]["build_sha"])
    for transaction in fixture["transactions"]:
        request, response = transaction["request"], transaction["response"]
        assert {name.lower() for name in request["headers"]} <= set(REQUEST_HEADERS)
        assert {name.lower() for name in response["headers"]} <= set(RESPONSE_HEADERS)
        assert request["headers"]["Authorization"] == "[REDACTED]"
        for body in (request["body"], response["body"]):
            unknown = [name for name in _names(json.loads(body or "{}")) if not TEST_NAME.fullmatch(name)]
            assert not unknown, transaction["name"]


SAMPLE_IDS = "9b2f4c1e-7d3a-4e58-a6b0-1c2d3e4f5a6b"
SAMPLE_OBJECT_ID = "abcdef0123456789abcdef0123456789"
SAMPLE_OKTA_ID = "00uAbCdEfGh12345678x"


@pytest.mark.parametrize(
    "raw",
    [
        "someone@contoso.onmicrosoft.com",
        "filter=userName+eq+%22someone%40corp.io%22",
        "https://box.tail0a1b2c.ts.net/scim/v2",
        SAMPLE_IDS,
        SAMPLE_OBJECT_ID,
        f"filter=userName+eq+%22{SAMPLE_OBJECT_ID}someone%40corp.io%22",
        SAMPLE_OKTA_ID,
    ],
)
def test_anonymise_text_removes_each_identifying_shape_and_is_stable(raw: str) -> None:
    assert find_forbidden(raw)

    cleaned = anonymise_text(raw)

    assert not find_forbidden(cleaned)
    assert anonymise_text(cleaned) == cleaned
    assert anonymise_text(raw) == cleaned


@pytest.mark.parametrize("raw", ["203.0.113.7", "Bearer abcdefgh12345678", "X-Forwarded-For"])
def test_find_forbidden_reports_what_the_text_rules_do_not_rewrite(raw: str) -> None:
    assert find_forbidden(raw)


def _exchange(at: Any, *, status: int = 200, body: Any = "", query: str = "") -> dict[str, Any]:
    return {
        "recorded_at": at,
        "name": "okta.get.Users",
        "request": {
            "method": "GET",
            "path": "/scim/v2/Users",
            "query": query,
            "headers": {"Authorization": "Bearer live-secret-value", "Host": "box.tail0a1b2c.ts.net", "Accept": "application/scim+json"},
            "body": "",
        },
        "response": {"status": status, "headers": {"content-type": "application/scim+json", "x-request-id": "abc"}, "body": body},
    }


def _write_log(tmp_path: Path, *lines: str) -> Path:
    log = tmp_path / "relay.jsonl"
    log.write_text("\n".join(lines), encoding="utf-8")
    return log


def _import_args(log: Path, out: Path, *extra: str) -> list[str]:
    return [
        "import-relay",
        "--input",
        str(log),
        "--out",
        str(out),
        "--scenario",
        "sample",
        "--tenant",
        "okta-dev",
        "--build-sha",
        "a" * 40,
        *extra,
    ]


def test_import_relay_writes_a_loadable_anonymised_fixture(tmp_path: Path) -> None:
    log = _write_log(
        tmp_path,
        json.dumps(_exchange("2026-01-01T00:00:00+00:00", status=400, body={"id": SAMPLE_IDS})),
        "",
        json.dumps(_exchange("2026-01-01T02:00:00+00:00")),
    )
    out = tmp_path / "fixture.json"

    code = main(
        _import_args(
            log,
            out,
            "--since",
            "2026-01-01T00:00:00+00:00",
            "--until",
            "2026-01-01T01:00:00+00:00",
            "--note",
            "sample note",
            "--current-expectation",
            "okta.get.Users#0=200=fixed since",
        )
    )

    assert code == 0
    fixture = load_fixture(out)
    assert fixture["provenance"]["note"] == "sample note"
    [transaction] = fixture["transactions"]
    assert transaction["request"]["headers"] == {"Authorization": "[REDACTED]", "Accept": "application/scim+json"}
    assert transaction["response"]["headers"] == {"content-type": "application/scim+json"}
    assert transaction["response"]["status"] == 400
    assert transaction["current_expectation"] == {"status": 200, "reason": "fixed since"}
    assert not find_forbidden(out.read_text(encoding="utf-8"))


def test_import_relay_refuses_data_it_cannot_anonymise(tmp_path: Path) -> None:
    log = _write_log(tmp_path, json.dumps(_exchange("2026-01-01T00:00:00+00:00", body="client 203.0.113.7")))
    out = tmp_path / "fixture.json"

    assert main(_import_args(log, out)) == 2
    assert not out.exists()


@pytest.mark.parametrize(
    ("line", "extra"),
    [
        ("not json", []),
        ('{"name": "x"}', []),
        (json.dumps(_exchange("yesterday")), []),
        (json.dumps(_exchange("2026-01-01T00:00:00")), []),
        (json.dumps(_exchange("2026-01-01T00:00:00+00:00")), ["--since", "2027-01-01T00:00:00+00:00"]),
        (json.dumps(_exchange("2026-01-01T00:00:00+00:00")), ["--current-expectation", "missing#9=200=reason"]),
        (json.dumps(_exchange("2026-01-01T00:00:00+00:00")), ["--current-expectation", "okta.get.Users#0=ok=reason"]),
        (json.dumps(_exchange("2026-01-01T00:00:00+00:00")), ["--current-expectation", "okta.get.Users#0=200"]),
        (json.dumps(_exchange(1700000000)), []),
    ],
    ids=[
        "not-json",
        "missing-request",
        "unparseable-time",
        "time-without-zone",
        "empty-window",
        "unknown-exchange-name",
        "non-numeric-status",
        "missing-reason",
        "non-string-time",
    ],
)
def test_import_relay_fails_loudly_on_bad_input(tmp_path: Path, line: str, extra: list[str]) -> None:
    out = tmp_path / "fixture.json"

    assert main(_import_args(_write_log(tmp_path, line), out, *extra)) == 3
    assert not out.exists()


@pytest.mark.parametrize("build_sha", ["", "not-a-sha", "A" * 40])
def test_import_relay_log_rejects_a_build_sha_that_is_not_full_hex(tmp_path: Path, build_sha: str) -> None:
    log = _write_log(tmp_path, json.dumps(_exchange("2026-01-01T00:00:00+00:00")))
    out = tmp_path / "fixture.json"

    with pytest.raises(FixtureError, match="build_sha"):
        import_relay_log(log, out, scenario="sample", tenant="okta-dev", build_sha=build_sha)
    assert not out.exists()


def test_load_relay_log_reports_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(FixtureError, match="cannot read relay log"):
        load_relay_log(tmp_path / "absent.jsonl")
