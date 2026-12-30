"""Unit tests for the SCIM conformance record/replay harness (FAR-3218).

The harness is a standalone CLI, so these tests inject a fake transport and
never touch the network. They pin the two properties the ticket depends on:
secrets never reach a fixture, and replay re-issues the recorded requests with
the current bearer token.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from scim_conformance.cli import _call_request_list, load_request_list, main
from scim_conformance.core import (
    CaptureSession,
    FixtureError,
    HttpResponse,
    _remap_ids,
    load_fixture,
    redact_headers,
    replay,
    write_fixture,
)
from scim_conformance.scenarios import SCENARIOS

TOKEN = "scim-test-token-do-not-leak-0123456789"
RESOURCE_ID = "00000000-0000-0000-0000-000000000001"


def _transport(status: int = 200, body: str = "{}"):
    calls = []

    def send(request):
        calls.append(request)
        return HttpResponse(status=status, headers={"content-type": "application/scim+json"}, body=body)

    return send, calls


def _captured_fixture(tmp_path: Path, *, status: int = 200, body: str = "{}") -> Path:
    transport, _ = _transport(status, body)
    session = CaptureSession(
        base_url="https://install.example.test",
        token=TOKEN,
        transport=transport,
        suffix="abc123",
    )
    session.call("users.list", "GET", "/scim/v2/Users", query={"filter": 'userName eq "a@example.test"'})
    fixture = session.build_fixture(scenario="unit", build_sha="deadbeef")
    return write_fixture(tmp_path / "fixture.json", fixture, secrets=[TOKEN])


def test_redact_headers_masks_sensitive_values_case_insensitively() -> None:
    redacted = redact_headers(
        {
            "Authorization": "Bearer secret",
            "accept": "application/scim+json",
            "Cookie": "session=abc",
        }
    )
    assert redacted["Authorization"] == "[REDACTED]"
    assert redacted["accept"] == "application/scim+json"
    assert redacted["Cookie"] == "[REDACTED]"


def test_capture_writes_a_redacted_replayable_fixture(tmp_path: Path) -> None:
    path = _captured_fixture(tmp_path)
    text = path.read_text(encoding="utf-8")
    assert TOKEN not in text
    assert "[REDACTED]" in text
    fixture = load_fixture(path)
    assert fixture["schema"] == "scim-conformance/fixture/v1"
    assert fixture["provenance"]["build_sha"] == "deadbeef"
    transaction = fixture["transactions"][0]
    assert transaction["request"]["method"] == "GET"
    assert transaction["request"]["path"] == "/scim/v2/Users"
    assert transaction["request"]["query"].startswith("filter=userName+eq+")
    assert transaction["request"]["headers"]["Authorization"] == "[REDACTED]"
    assert transaction["response"]["status"] == 200


def test_capture_encodes_the_query_and_sends_the_scim_accept_header() -> None:
    transport, calls = _transport()
    session = CaptureSession(base_url="https://install.example.test", token=TOKEN, transport=transport)
    session.call("users.list", "GET", "/scim/v2/Users", query={"filter": 'userName eq "a@example.test"'})
    assert calls[0].url.startswith("https://install.example.test/scim/v2/Users?filter=")
    assert calls[0].headers["Accept"] == "application/scim+json"


def test_secrets_in_request_and_response_bodies_are_scrubbed(tmp_path: Path) -> None:
    transport, _ = _transport(200, json.dumps({"echo": TOKEN}))
    session = CaptureSession(base_url="https://install.example.test", token=TOKEN, transport=transport)
    session.call("users.create", "POST", "/scim/v2/Users", body={"note": TOKEN, "userName": "a@example.test"})
    path = write_fixture(
        tmp_path / "fixture.json",
        session.build_fixture(scenario="unit"),
        secrets=[TOKEN],
    )
    text = path.read_text(encoding="utf-8")
    assert TOKEN not in text
    assert text.count("[REDACTED]") >= 2
    assert "a@example.test" in text


def test_load_fixture_rejects_an_unknown_schema(tmp_path: Path) -> None:
    path = tmp_path / "bad.json"
    path.write_text(json.dumps({"schema": "other/v1", "transactions": []}), encoding="utf-8")
    with pytest.raises(FixtureError, match="schema"):
        load_fixture(path)


def test_replay_flags_a_status_mismatch(tmp_path: Path) -> None:
    fixture = load_fixture(_captured_fixture(tmp_path))
    transport, _ = _transport(500)
    results = replay(fixture, base_url="https://install.example.test", token=TOKEN, transport=transport)
    assert len(results) == 1
    assert not results[0].matches
    assert results[0].recorded_status == 200
    assert results[0].replayed_status == 500


def test_replay_matches_an_identical_status(tmp_path: Path) -> None:
    fixture = load_fixture(_captured_fixture(tmp_path))
    transport, _ = _transport(200)
    results = replay(fixture, base_url="https://install.example.test", token=TOKEN, transport=transport)
    assert results[0].matches


def test_replay_sends_the_current_token_not_the_recorded_one(tmp_path: Path) -> None:
    fixture = load_fixture(_captured_fixture(tmp_path))
    transport, calls = _transport(200)
    replay(fixture, base_url="https://install.example.test", token="current-token", transport=transport)
    assert calls[0].headers["Authorization"] == "Bearer current-token"


def test_replay_remaps_created_resource_ids_into_later_requests() -> None:
    recorded_id = "11111111-1111-1111-1111-111111111111"
    replayed_id = "22222222-2222-2222-2222-222222222222"
    fixture = {
        "schema": "scim-conformance/fixture/v1",
        "transactions": [
            {
                "name": "users.create",
                "request": {"method": "POST", "path": "/scim/v2/Users", "headers": {}, "body": "{}"},
                "response": {"status": 201, "headers": {}, "body": json.dumps({"id": recorded_id})},
            },
            {
                "name": "users.get",
                "request": {"method": "GET", "path": f"/scim/v2/Users/{recorded_id}", "headers": {}, "body": None},
                "response": {"status": 200, "headers": {}, "body": json.dumps({"id": recorded_id})},
            },
            {
                "name": "groups.add-member",
                "request": {
                    "method": "PATCH",
                    "path": "/scim/v2/Groups/group-1",
                    "headers": {},
                    "body": json.dumps({"Operations": [{"op": "add", "value": [{"value": recorded_id}]}]}),
                },
                "response": {"status": 200, "headers": {}, "body": "{}"},
            },
        ],
    }
    calls = []

    def transport(request):
        calls.append(request)
        if request.method == "POST":
            return HttpResponse(status=201, headers={}, body=json.dumps({"id": replayed_id}))
        return HttpResponse(status=200, headers={}, body="{}")

    results = replay(fixture, base_url="https://install.example.test", token=TOKEN, transport=transport)
    assert all(result.matches for result in results)
    assert calls[1].url == f"https://install.example.test/scim/v2/Users/{replayed_id}"
    assert replayed_id in calls[2].body.decode("utf-8")
    assert recorded_id not in calls[2].body.decode("utf-8")


def test_remap_ids_respects_id_boundaries_and_ignores_empty() -> None:
    assert _remap_ids("/scim/v2/Users/1/12", {"1": "X", "": "Y"}) == "/scim/v2/Users/X/12"


def test_replay_report_write_failure_returns_the_fixture_error_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    fixture_path = _captured_fixture(tmp_path)
    monkeypatch.setattr(
        "scim_conformance.cli.urllib_transport",
        lambda request, timeout=30.0: HttpResponse(status=200, headers={}, body="{}"),
    )
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    report = blocker / "replay-report.json"
    code = main(
        [
            "replay",
            "--base-url",
            "https://install.example.test",
            "--token",
            TOKEN,
            "--fixture",
            str(fixture_path),
            "--report",
            str(report),
        ]
    )
    assert code == 3
    assert "cannot write replay report" in capsys.readouterr().err


def test_skipped_step_is_preserved_as_evidence(tmp_path: Path) -> None:
    transport, _ = _transport()
    session = CaptureSession(base_url="https://install.example.test", token=TOKEN, transport=transport)
    session.mark_skipped("users.get", "users.create did not return a resource id")
    path = write_fixture(tmp_path / "fixture.json", session.build_fixture(scenario="unit"), secrets=[TOKEN])
    transaction = load_fixture(path)["transactions"][0]
    assert transaction["request"] is None
    assert transaction["skipped"] == "users.create did not return a resource id"
    results = replay(load_fixture(path), base_url="https://install.example.test", token=TOKEN, transport=transport)
    assert not results[0].matches
    assert results[0].error is not None


def test_load_request_list_rejects_a_non_array(tmp_path: Path) -> None:
    path = tmp_path / "requests.json"
    path.write_text(json.dumps({"method": "GET"}), encoding="utf-8")
    with pytest.raises(FixtureError, match="array"):
        load_request_list(path)


def test_request_list_is_driven_through_the_session(tmp_path: Path) -> None:
    path = tmp_path / "requests.json"
    path.write_text(
        json.dumps(
            [
                {"name": "discovery", "method": "GET", "path": "/scim/v2/ServiceProviderConfig"},
                {"name": "create", "method": "POST", "path": "/scim/v2/Users", "body": {"userName": "a@example.test"}},
            ]
        ),
        encoding="utf-8",
    )
    transport, calls = _transport(201)
    session = CaptureSession(base_url="https://install.example.test", token=TOKEN, transport=transport)
    _call_request_list(session, load_request_list(path))
    assert [call.method for call in calls] == ["GET", "POST"]
    assert [transaction["name"] for transaction in session.transactions] == ["discovery", "create"]


def test_scenarios_cover_both_idps_and_discovery() -> None:
    assert set(SCENARIOS) == {"discovery", "okta-full-cycle", "entra-full-cycle"}


@pytest.mark.parametrize(
    ("scenario_name", "expected_step"),
    [
        ("okta-full-cycle", "users.patch.deactivate"),
        ("entra-full-cycle", "users.patch.deactivate-replace-capitalised"),
    ],
)
def test_builtin_scenarios_record_their_lifecycle_steps(scenario_name: str, expected_step: str) -> None:
    transport, _ = _transport(200, json.dumps({"id": RESOURCE_ID}))
    session = CaptureSession(
        base_url="https://install.example.test",
        token=TOKEN,
        transport=transport,
        suffix="abc123",
    )
    SCENARIOS[scenario_name].run(session)
    names = [transaction["name"] for transaction in session.transactions]
    assert "users.create" in names
    assert expected_step in names


def _patch_operation(transactions: list[dict], name: str) -> dict:
    transaction = next(transaction for transaction in transactions if transaction["name"] == name)
    assert transaction["request"]["method"] == "PATCH"
    body = json.loads(transaction["request"]["body"])
    assert len(body["Operations"]) == 1
    return body["Operations"][0]


def test_okta_scenario_uses_real_okta_shapes_and_never_deletes_a_user() -> None:
    transport, _ = _transport(200, json.dumps({"id": RESOURCE_ID}))
    session = CaptureSession(
        base_url="https://install.example.test",
        token=TOKEN,
        transport=transport,
        suffix="abc123",
    )
    SCENARIOS["okta-full-cycle"].run(session)
    transactions = session.transactions
    names = [transaction["name"] for transaction in transactions]
    put_updates = [transaction for transaction in transactions if transaction["name"] == "users.put.update-name"]
    assert len(put_updates) == 1
    assert put_updates[0]["request"]["method"] == "PUT"
    assert "users.repost-same-external-id" in names
    for step, active in (
        ("users.patch.deactivate", False),
        ("users.patch.reactivate", True),
        ("users.patch.final-deactivate", False),
        ("users.patch.cleanup-deactivate", False),
    ):
        operation = _patch_operation(transactions, step)
        assert operation == {"op": "replace", "value": {"active": active}}
        assert "path" not in operation
    assert names.index("users.patch.final-deactivate") < names.index("users.repost-same-external-id")
    assert not any(name.startswith("users.delete") for name in names)
    assert not any(transaction["request"] is not None and transaction["request"]["method"] == "DELETE" and transaction["request"]["path"].startswith("/scim/v2/Users") for transaction in transactions)


def test_scenarios_command_lists_the_builtin_scenarios(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["scenarios"]) == 0
    output = capsys.readouterr().out
    assert "okta-full-cycle" in output
    assert "entra-full-cycle" in output
