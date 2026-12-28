"""Unit tests for the two-release coexistence rehearsal harness.

The harness (``scripts/verify_compose_coexistence.py``) drives real Docker
containers, so these tests pin the pure/deterministic pieces it relies on: the
image/tag validation, the project-isolated compose argv, the environment file,
the pass/fail matrix, and - most importantly - that every credential minted at
runtime (login access token, API-key value, HITL claim token) is redacted from
the evidence directory the workflow uploads as a CI artifact.

If any of these break, the rehearsal either runs against the wrong image, leaks
a secret into a CI artifact, or reports a green matrix that does not match its
own expectations.
"""

from __future__ import annotations

import json
import sys
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from typing import Any

import pytest

for _parent in Path(__file__).resolve().parents:
    _script_path = _parent / "scripts" / "verify_compose_coexistence.py"
    if _script_path.exists():
        break
else:
    raise RuntimeError("Could not find repo root (scripts/verify_compose_coexistence.py)")

_loader = SourceFileLoader("verify_compose_coexistence", str(_script_path))
_spec = spec_from_file_location("verify_compose_coexistence", _script_path, loader=_loader)
if _spec is None:
    raise RuntimeError("Could not load verify_compose_coexistence.py")
module = module_from_spec(_spec)
sys.modules["verify_compose_coexistence"] = module
_loader.exec_module(module)

CommandResult = module.CommandResult
Evidence = module.Evidence
Rehearsal = module.Rehearsal
RehearsalError = module.RehearsalError
build_compose_command = module.build_compose_command
render_matrix = module.render_matrix
render_report = module.render_report
parse_args = module.parse_args


def _evidence_text(directory: Path) -> str:
    return "\n".join(path.read_text(encoding="utf-8", errors="replace") for path in sorted(directory.iterdir()) if path.is_file())


def _base_rehearsal(tmp_path: Path, evidence: Evidence | None = None) -> Any:
    compose_file = tmp_path / "docker-compose.coexistence.yml"
    compose_file.write_text("services: {}\n", encoding="utf-8")
    return Rehearsal(
        compose_file=compose_file,
        compose_dir=tmp_path,
        env_file=tmp_path / "compose.env",
        project_name="coexist-test",
        from_image="ghcr.io/farnalabs/farna-control:v0.0.1",
        to_image="ghcr.io/farnalabs/farna-control:head",
        from_version="v0.0.1",
        to_version="head",
        from_port=18001,
        to_port=18002,
        evidence=evidence if evidence is not None else Evidence(tmp_path / "evidence", secrets=set()),
        timeout=5,
    )


# --------------------------------------------------------------------------
# Redaction + credential handling
# --------------------------------------------------------------------------

_LOGIN_TOKEN = "login-access-token-UNIQUE-123"
_API_KEY_VALUE = "minted-api-key-value-UNIQUE-456"
_CLAIM_TOKEN = "hitl-claim-token-UNIQUE-789"
_ADMIN_PASSWORD = "RehearsalPassw0rd-UNIQUE"


def test_evidence_redacts_known_secret_literals(tmp_path: Path) -> None:
    evidence = Evidence(tmp_path / "evidence", secrets={"known-secret"})
    evidence.record(
        CommandResult("config", ("docker", "compose", "config", "known-secret"), 0, "SECRET=known-secret\n", "err known-secret\n"),
        outcome="success",
    )
    rendered = _evidence_text(evidence.directory)
    assert "known-secret" not in rendered
    assert "[REDACTED]" in rendered


def test_add_secret_scrubs_artefacts_written_before_the_secret_was_known(tmp_path: Path) -> None:
    """The credential-leak regression: a runtime token is only known after the
    response is captured, so adding it afterwards must scrub what was written."""
    evidence = Evidence(tmp_path / "evidence", secrets=set())
    evidence.record(
        CommandResult("login", ("curl", "POST", "/api/v1/auth/login"), 0, f'{{"access_token": "{_LOGIN_TOKEN}"}}\n200', ""),
        outcome="captured",
    )
    assert _LOGIN_TOKEN in (evidence.directory / "0001-login.stdout").read_text(encoding="utf-8")

    evidence.add_secret(_LOGIN_TOKEN)

    assert _LOGIN_TOKEN not in _evidence_text(evidence.directory)
    assert _LOGIN_TOKEN not in evidence._transcript.read_text(encoding="utf-8")
    assert _LOGIN_TOKEN in evidence.secrets


def test_curl_registers_the_login_token_and_redacts_the_recorded_response(tmp_path: Path) -> None:
    rehearsal = _base_rehearsal(tmp_path)

    def fake_command(name: str, argv: list[str], *, expected: str = "success", timeout: int | None = None) -> Any:
        result = CommandResult(name, tuple(argv), 0, f'{{"access_token": "{_LOGIN_TOKEN}"}}\n200', "")
        rehearsal.evidence.record(result, outcome=expected)
        return result

    rehearsal.command = fake_command  # type: ignore[method-assign]
    status, data, _payload = rehearsal._curl("login", 18001, "POST", "/api/v1/auth/login", body={"email": "admin@example.com", "password": _ADMIN_PASSWORD})

    assert status == 200
    assert data == {"access_token": _LOGIN_TOKEN}
    assert _LOGIN_TOKEN in rehearsal.evidence.secrets
    assert _LOGIN_TOKEN not in _evidence_text(rehearsal.evidence.directory)


def test_claim_token_is_registered_and_redacted(tmp_path: Path) -> None:
    rehearsal = _base_rehearsal(tmp_path)

    def fake_command(name: str, argv: list[str], *, expected: str = "success", timeout: int | None = None) -> Any:
        result = CommandResult(name, tuple(argv), 0, f'{{"claim_token": "{_CLAIM_TOKEN}"}}\n200', "")
        rehearsal.evidence.record(result, outcome=expected)
        return result

    rehearsal.command = fake_command  # type: ignore[method-assign]
    token = rehearsal._claim_review("to-handover-claim", 18002, "login-token", "run-1", "review-1")

    assert token == _CLAIM_TOKEN
    assert _CLAIM_TOKEN in rehearsal.evidence.secrets
    assert _CLAIM_TOKEN not in _evidence_text(rehearsal.evidence.directory)


def test_seed_never_persists_the_api_key_value(tmp_path: Path) -> None:
    """Finding 1: the seeded-state JSON must carry the key id, never the value."""
    rehearsal = _seed_rehearsal(tmp_path)
    rehearsal._seed(18001)

    seeded_state = json.loads((rehearsal.evidence.directory / "seeded-state.json").read_text(encoding="utf-8"))
    assert seeded_state["api_key_id"] == "key-1"
    assert "api_key_value" not in seeded_state
    assert _API_KEY_VALUE not in _evidence_text(rehearsal.evidence.directory)
    # The value is still available in memory so assertion D can authenticate with it.
    assert rehearsal._api_key_value == _API_KEY_VALUE
    assert _API_KEY_VALUE in rehearsal.evidence.secrets


def _seed_rehearsal(tmp_path: Path) -> Any:
    rehearsal = _base_rehearsal(tmp_path)

    def fake_api(name: str, port: int, method: str, path: str, *, token: str | None = None, body: dict[str, Any] | None = None, expected: tuple[int, ...] = (200, 201, 202)) -> Any:
        if (method, path) == ("GET", "/api/v1/auth/me"):
            return {"org_role": "admin", "email": "admin@example.com"}
        if (method, path) == ("POST", "/api/v1/schemas"):
            return {"id": "schema-1"}
        if (method, path) == ("POST", "/api/v1/pipelines"):
            return {"id": "pipeline-1", "organisation_id": "org-1"}
        if method == "PUT" and path.startswith("/api/v1/pipelines/"):
            return {}
        if (method, path) == ("POST", "/api/v1/api-keys"):
            return {"id": "key-1", "key_value": _API_KEY_VALUE}
        return {}

    trigger_calls = {"count": 0}

    def fake_trigger(name: str, port: int, token: str, pipeline_id: str) -> str:
        trigger_calls["count"] += 1
        return "run-completed" if trigger_calls["count"] == 1 else "run-inflight"

    rehearsal.login = lambda name, port: "login-token"  # type: ignore[method-assign]
    rehearsal.api = fake_api  # type: ignore[method-assign]
    rehearsal._trigger_run = fake_trigger  # type: ignore[method-assign]
    rehearsal._wait_run_state = lambda *a, **k: {}  # type: ignore[method-assign]
    rehearsal._drive_manual_gate_to_completion = lambda *a, **k: None  # type: ignore[method-assign]
    return rehearsal


# --------------------------------------------------------------------------
# Reconnect cursor
# --------------------------------------------------------------------------


def test_reconnect_reads_events_from_a_client_relative_cursor(tmp_path: Path) -> None:
    """Finding 5: FROM's sequence numbers must not be reused as TO's since_seq."""
    rehearsal = _base_rehearsal(tmp_path)
    rehearsal._seeded = {"inflight_run_id": "run-1"}
    captured: dict[str, int] = {}

    def fake_read_run_events(name: str, port: int, token: str, run_id: str, since_seq: int) -> list[dict[str, Any]]:
        captured["since_seq"] = since_seq
        return [{"seq": 1, "event_type": "started"}, {"seq": 2, "event_type": "awaiting_human"}]

    rehearsal.read_run_events = fake_read_run_events  # type: ignore[method-assign]

    from_events = [{"seq": 7, "event_type": "started"}, {"seq": 9, "event_type": "awaiting_human"}]
    rehearsal.assert_events_across_reconnect("to-token", from_events)

    assert captured["since_seq"] == 0
    recorded = rehearsal.result[-1]
    assert recorded.evidence["to_client_cursor"] == 0
    assert recorded.evidence["from_last_seq"] == 9
    assert recorded.evidence["to_events_count"] == 2


def test_reconnect_assertion_fails_when_to_replays_no_events(tmp_path: Path) -> None:
    rehearsal = _base_rehearsal(tmp_path)
    rehearsal._seeded = {"inflight_run_id": "run-1"}
    rehearsal.read_run_events = lambda *a, **k: []  # type: ignore[method-assign]

    rehearsal.assert_events_across_reconnect("to-token", [{"seq": 3, "event_type": "started"}])

    recorded = rehearsal.result[-1]
    assert recorded.expected == "pass"
    assert recorded.status == "FAIL"
    assert recorded.matches_expectation is False


def test_reconnect_assertion_passes_when_to_replays_events(tmp_path: Path) -> None:
    rehearsal = _base_rehearsal(tmp_path)
    rehearsal._seeded = {"inflight_run_id": "run-1"}
    rehearsal.read_run_events = lambda *a, **k: [{"seq": 1, "event_type": "started"}]  # type: ignore[method-assign]

    rehearsal.assert_events_across_reconnect("to-token", [{"seq": 1, "event_type": "started"}])

    recorded = rehearsal.result[-1]
    assert recorded.expected == "pass"
    assert recorded.status == "PASS"
    assert recorded.matches_expectation is True
    assert recorded.evidence["to_events_count"] == 1


def test_reconnect_assertion_records_failure_on_a_500_response(tmp_path: Path) -> None:
    rehearsal = _base_rehearsal(tmp_path)
    rehearsal._seeded = {"inflight_run_id": "run-1"}
    rehearsal._curl = lambda *a, **k: (500, {"detail": "session outside transaction"}, "body")  # type: ignore[method-assign]

    rehearsal.assert_events_across_reconnect("to-token", [{"seq": 1, "event_type": "started"}])

    recorded = rehearsal.result[-1]
    assert recorded.expected == "pass"
    assert recorded.status == "FAIL"
    assert recorded.matches_expectation is False
    assert "HTTP 500" in recorded.detail
    assert "HTTP 500" in recorded.evidence["read_error"]


_FROM_PRE_READ_ERROR = "from-events-before-disconnect returned HTTP 500 (expected (200, 201, 202)); body: previous release lacks the durable run-event fix"


def test_reconnect_assertion_passes_when_candidate_replays_events_despite_from_pre_read_error(tmp_path: Path) -> None:
    rehearsal = _base_rehearsal(tmp_path)
    rehearsal._seeded = {"inflight_run_id": "run-1"}
    rehearsal.read_run_events = lambda *a, **k: [{"seq": 1, "event_type": "started"}]  # type: ignore[method-assign]

    rehearsal.assert_events_across_reconnect("to-token", [], from_events_read_error=_FROM_PRE_READ_ERROR)

    recorded = rehearsal.result[-1]
    assert recorded.expected == "pass"
    assert recorded.status == "PASS"
    assert recorded.matches_expectation is True
    assert recorded.evidence["from_events_read_error"] == _FROM_PRE_READ_ERROR
    assert recorded.evidence["from_events_count"] == 0
    assert recorded.evidence["to_events_count"] == 1
    assert "previous release events pre-read failed" in recorded.detail
    assert "HTTP 500" in recorded.detail


def test_reconnect_assertion_fails_when_candidate_errors_despite_from_pre_read_error(tmp_path: Path) -> None:
    rehearsal = _base_rehearsal(tmp_path)
    rehearsal._seeded = {"inflight_run_id": "run-1"}
    rehearsal._curl = lambda *a, **k: (500, {"detail": "candidate events endpoint failed"}, "body")  # type: ignore[method-assign]

    rehearsal.assert_events_across_reconnect("to-token", [], from_events_read_error=_FROM_PRE_READ_ERROR)

    recorded = rehearsal.result[-1]
    assert recorded.expected == "pass"
    assert recorded.status == "FAIL"
    assert recorded.matches_expectation is False
    assert recorded.evidence["from_events_read_error"] == _FROM_PRE_READ_ERROR
    assert "HTTP 500" in recorded.evidence["read_error"]
    assert "previous release events pre-read failed" in recorded.detail
    assert "Reading the events endpoint failed" in recorded.detail


def test_reconnect_assertion_fails_when_candidate_returns_no_events_despite_from_pre_read_error(tmp_path: Path) -> None:
    rehearsal = _base_rehearsal(tmp_path)
    rehearsal._seeded = {"inflight_run_id": "run-1"}
    rehearsal.read_run_events = lambda *a, **k: []  # type: ignore[method-assign]

    rehearsal.assert_events_across_reconnect("to-token", [], from_events_read_error=_FROM_PRE_READ_ERROR)

    recorded = rehearsal.result[-1]
    assert recorded.expected == "pass"
    assert recorded.status == "FAIL"
    assert recorded.matches_expectation is False
    assert recorded.evidence["from_events_read_error"] == _FROM_PRE_READ_ERROR
    assert recorded.evidence["to_events_count"] == 0
    assert "previous release events pre-read failed" in recorded.detail
    assert "The durable log returned no events for the run." in recorded.detail


def test_execute_tolerates_from_pre_read_failure_and_still_evaluates_c(tmp_path: Path, capsys: Any) -> None:
    rehearsal = _base_rehearsal(tmp_path)
    rehearsal._seeded = {"inflight_run_id": "run-1"}
    calls: list[str] = []

    def fake_read_run_events(name: str, port: int, token: str, run_id: str, since_seq: int) -> list[dict[str, Any]]:
        calls.append(name)
        if name == "from-events-before-disconnect":
            raise RehearsalError(_FROM_PRE_READ_ERROR)
        return [{"seq": 1, "event_type": "started"}]

    def fake_revisions(name: str) -> tuple[str, ...]:
        if name == "database-revisions-before-migration":
            return ("0373_licence_gate",)
        return ("0375_eval_collection_pins",)

    rehearsal.command = lambda *a, **k: None  # type: ignore[method-assign]
    rehearsal.compose = lambda *a, **k: None  # type: ignore[method-assign]
    rehearsal.wait_ready = lambda *a, **k: {}  # type: ignore[method-assign]
    rehearsal._seed = lambda *a, **k: None  # type: ignore[method-assign]
    rehearsal.login = lambda *a, **k: "token"  # type: ignore[method-assign]
    rehearsal.read_run_events = fake_read_run_events  # type: ignore[method-assign]
    rehearsal.snapshot_database = lambda *a, **k: None  # type: ignore[method-assign]
    rehearsal.write_probe_row = lambda *a, **k: None  # type: ignore[method-assign]
    rehearsal.database_revisions = fake_revisions  # type: ignore[method-assign]
    rehearsal.alembic_heads_in_image = lambda *a, **k: "0375_eval_collection_pins"  # type: ignore[method-assign]
    rehearsal.assert_from_serves = lambda *a, **k: None  # type: ignore[method-assign]
    rehearsal.assert_from_readiness = lambda *a, **k: None  # type: ignore[method-assign]
    rehearsal.assert_handover = lambda *a, **k: None  # type: ignore[method-assign]
    rehearsal.assert_queue_shared = lambda *a, **k: None  # type: ignore[method-assign]
    rehearsal.assert_seeded_data = lambda *a, **k: calls.append("assert_seeded_data")  # type: ignore[method-assign]

    module._execute(rehearsal)

    assert "from-events-before-disconnect" in calls
    assert "to-reconnect-events" in calls
    assert "assert_seeded_data" in calls
    recorded = rehearsal.result[-1]
    assert recorded.assertion_id == "C-events-across-reconnect"
    assert recorded.status == "PASS"
    assert recorded.matches_expectation is True
    assert recorded.evidence["from_events_read_error"] == _FROM_PRE_READ_ERROR
    assert recorded.evidence["to_events_count"] == 1
    captured = capsys.readouterr()
    assert "previous release events pre-read failed" in captured.err
    assert "HTTP 500" in captured.err


def test_execute_redacts_credentials_from_from_pre_read_warning(tmp_path: Path, capsys: Any) -> None:
    leaked_secret = "minted-token-UNIQUE-pre-read-123"
    evidence = Evidence(tmp_path / "evidence", secrets={leaked_secret})
    rehearsal = _base_rehearsal(tmp_path, evidence=evidence)
    rehearsal._seeded = {"inflight_run_id": "run-1"}

    def fake_read_run_events(name: str, port: int, token: str, run_id: str, since_seq: int) -> list[dict[str, Any]]:
        if name == "from-events-before-disconnect":
            raise RehearsalError(f"from-events-before-disconnect failed with {leaked_secret}")
        return [{"seq": 1, "event_type": "started"}]

    def fake_revisions(name: str) -> tuple[str, ...]:
        if name == "database-revisions-before-migration":
            return ("0373_licence_gate",)
        return ("0375_eval_collection_pins",)

    rehearsal.command = lambda *a, **k: None  # type: ignore[method-assign]
    rehearsal.compose = lambda *a, **k: None  # type: ignore[method-assign]
    rehearsal.wait_ready = lambda *a, **k: {}  # type: ignore[method-assign]
    rehearsal._seed = lambda *a, **k: None  # type: ignore[method-assign]
    rehearsal.login = lambda *a, **k: "token"  # type: ignore[method-assign]
    rehearsal.read_run_events = fake_read_run_events  # type: ignore[method-assign]
    rehearsal.snapshot_database = lambda *a, **k: None  # type: ignore[method-assign]
    rehearsal.write_probe_row = lambda *a, **k: None  # type: ignore[method-assign]
    rehearsal.database_revisions = fake_revisions  # type: ignore[method-assign]
    rehearsal.alembic_heads_in_image = lambda *a, **k: "0375_eval_collection_pins"  # type: ignore[method-assign]
    rehearsal.assert_from_serves = lambda *a, **k: None  # type: ignore[method-assign]
    rehearsal.assert_from_readiness = lambda *a, **k: None  # type: ignore[method-assign]
    rehearsal.assert_handover = lambda *a, **k: None  # type: ignore[method-assign]
    rehearsal.assert_queue_shared = lambda *a, **k: None  # type: ignore[method-assign]
    rehearsal.assert_seeded_data = lambda *a, **k: None  # type: ignore[method-assign]

    module._execute(rehearsal)

    captured = capsys.readouterr()
    assert "previous release events pre-read failed" in captured.err
    assert leaked_secret not in captured.err
    assert "[REDACTED]" in captured.err


# --------------------------------------------------------------------------
# Image / tag validation
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("v0.4.7", "ghcr.io/farnalabs/farna-control:v0.4.7"),
        ("ghcr.io/farnalabs/farna-control@sha256:abc123", "ghcr.io/farnalabs/farna-control@sha256:abc123"),
    ],
)
def test_validate_image_ref_accepts_tags_and_full_refs(value: str, expected: str) -> None:
    assert module._validate_image_ref(value, name="--to-tag") == expected


@pytest.mark.parametrize("value", ["", "v0.4.7; rm -rf /", "foo bar", "$(curl evil)"])
def test_validate_image_ref_rejects_argv_injection(value: str) -> None:
    with pytest.raises(RehearsalError):
        module._validate_image_ref(value, name="--to-tag")


def test_safe_project_name_is_bounded_and_sanitised() -> None:
    assert module._safe_project_name("Coexistence Rehearsal!") == "coexistence-rehearsal"
    assert len(module._safe_project_name("x" * 200)) == 60
    assert module._safe_project_name("!!!") == "coexistence"


def test_build_compose_command_is_project_isolated(tmp_path: Path) -> None:
    argv = build_compose_command(tmp_path / "compose.yml", "coexist-abc", tmp_path / ".env", "up", "-d", "from-app")
    assert argv[:2] == ["docker", "compose"]
    assert "-p" in argv
    assert argv[argv.index("-p") + 1] == "coexist-abc"
    assert "--env-file" in argv
    assert argv[-3:] == ["up", "-d", "from-app"]


# --------------------------------------------------------------------------
# Environment file
# --------------------------------------------------------------------------


def test_write_env_file_returns_every_secret(tmp_path: Path) -> None:
    path = tmp_path / "compose.env"
    secrets = module._write_env_file(
        path,
        from_image="ghcr.io/farnalabs/farna-control:v0.4.7",
        to_image="ghcr.io/farnalabs/farna-control:head",
        from_version="v0.4.7",
        to_version="head",
        from_port=18001,
        to_port=18002,
    )
    rendered = path.read_text(encoding="utf-8")
    assert "FROM_IMAGE=ghcr.io/farnalabs/farna-control:v0.4.7" in rendered
    assert "TO_IMAGE=ghcr.io/farnalabs/farna-control:head" in rendered
    assert "FROM_PORT=18001" in rendered
    assert len(secrets) == 5
    for secret in secrets:
        assert secret
        assert secret in rendered


# --------------------------------------------------------------------------
# Matrix / report
# --------------------------------------------------------------------------


def _assertion(assertion_id: str, expected: str, status: str) -> Any:
    return module.AssertionResult(
        assertion_id=assertion_id,
        title=f"{assertion_id} title",
        expected=expected,
        status=status,
        detail="",
        evidence={},
        elapsed_seconds=0.0,
    )


def test_matrix_passes_only_when_every_assertion_matches_its_expectation() -> None:
    meta = {"from_image": "a", "from_version": "1", "to_image": "b", "to_version": "2", "compose_file": "c", "project_name": "p", "from_port": 1, "to_port": 2, "host": "h"}
    matching = render_matrix([_assertion("A", "pass", "PASS"), _assertion("C", "fail", "FAIL")], meta)
    assert matching["passed_expectations"] is True

    unexpected = render_matrix([_assertion("A", "pass", "FAIL")], meta)
    assert unexpected["passed_expectations"] is False

    stale = render_matrix([_assertion("C", "fail", "PASS")], meta)
    assert stale["passed_expectations"] is False


def test_report_renders_each_assertion_and_the_verdict() -> None:
    meta = {"from_image": "a", "from_version": "1", "to_image": "b", "to_version": "2", "compose_file": "c", "project_name": "p", "from_port": 1, "to_port": 2, "host": "h"}
    matrix = render_matrix([_assertion("A-from-serves", "pass", "PASS"), _assertion("C-events-across-reconnect", "pass", "PASS")], meta)
    report = render_report(matrix)
    assert "A-from-serves" in report
    assert "C-events-across-reconnect" in report
    assert "All expectations matched: True" in report
    assert "expected red" not in report


def test_final_evidence_redacts_matrix_and_report(tmp_path: Path) -> None:
    """matrix.json/report.txt are uploaded artifacts, so they must be redacted too."""
    secret = "minted-api-key-UNIQUE-evidence"
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir()
    meta = {"from_image": "a", "from_version": "1", "to_image": "b", "to_version": "2", "compose_file": "c", "project_name": "p", "from_port": 1, "to_port": 2, "host": "h"}
    assertion = _assertion("A-from-serves", "pass", "PASS")
    assertion.detail = f"captured body = {{'api_key': '{secret}'}}"
    matrix = render_matrix([assertion], meta)
    matrix["step_error"] = f"RehearsalError: upstream said {{'api_key': '{secret}'}}"

    report = module._write_final_evidence(evidence_dir, matrix, {secret})

    assert secret not in (evidence_dir / "matrix.json").read_text(encoding="utf-8")
    assert secret not in (evidence_dir / "report.txt").read_text(encoding="utf-8")
    assert secret not in report


# --------------------------------------------------------------------------
# A-from-readiness: consistency with the gating-only aggregate (FAR-3129)
# --------------------------------------------------------------------------


def _readiness_body(*, aggregate: str, migrations: str, extra: dict[str, str] | None = None) -> dict[str, Any]:
    checks: dict[str, Any] = {
        "database": {"status": "ok"},
        "redis": {"status": "ok"},
        "checkpointer": {"status": "ok"},
        "migrations": {"status": migrations},
        "saq_workers": {"status": "ok"},
        "system_crons": {"status": "ok"},
    }
    for name, value in (extra or {}).items():
        checks[name] = {"status": value}
    return {"status": aggregate, "checks": checks}


def _readiness_rehearsal(tmp_path: Path, *, http: int, body: dict[str, Any]) -> Any:
    rehearsal = _base_rehearsal(tmp_path)
    rehearsal._curl = lambda *a, **k: (http, body, "")  # type: ignore[method-assign]
    return rehearsal


def test_from_readiness_passes_when_only_advisory_checks_degrade(tmp_path: Path) -> None:
    """The aggregate is gating-only; always-degraded advisory checks must not fail it.

    break_glass is always degraded in this stack and the sweep checks never run,
    so re-deriving the expectation from every body check would fail the
    rehearsal spuriously even though the product's own aggregate is ``ok``.
    """
    body = _readiness_body(
        aggregate="ok",
        migrations="ok",
        extra={"break_glass": "degraded", "event_loop_lag": "degraded", "stale_run_recovery": "degraded"},
    )
    rehearsal = _readiness_rehearsal(tmp_path, http=200, body=body)
    rehearsal.assert_from_readiness()
    assert rehearsal.result[-1].status == "PASS"


def test_from_readiness_passes_when_migrations_degrade(tmp_path: Path) -> None:
    body = _readiness_body(aggregate="degraded", migrations="degraded", extra={"break_glass": "degraded"})
    rehearsal = _readiness_rehearsal(tmp_path, http=200, body=body)
    rehearsal.assert_from_readiness()
    assert rehearsal.result[-1].status == "PASS"


def test_from_readiness_fails_when_http_disagrees_with_aggregate(tmp_path: Path) -> None:
    body = _readiness_body(aggregate="ok", migrations="ok")
    rehearsal = _readiness_rehearsal(tmp_path, http=503, body=body)
    rehearsal.assert_from_readiness()
    assert rehearsal.result[-1].status == "FAIL"


def test_from_readiness_fails_when_migrations_unavailable(tmp_path: Path) -> None:
    body = _readiness_body(aggregate="unavailable", migrations="unavailable")
    rehearsal = _readiness_rehearsal(tmp_path, http=503, body=body)
    rehearsal.assert_from_readiness()
    assert rehearsal.result[-1].status == "FAIL"


def test_from_readiness_fails_when_the_body_has_no_checks(tmp_path: Path) -> None:
    rehearsal = _readiness_rehearsal(tmp_path, http=200, body={"status": "ok", "checks": {}})
    rehearsal.assert_from_readiness()
    assert rehearsal.result[-1].status == "FAIL"


def test_from_readiness_fails_on_an_unknown_aggregate(tmp_path: Path) -> None:
    body = _readiness_body(aggregate="sideways", migrations="ok")
    rehearsal = _readiness_rehearsal(tmp_path, http=200, body=body)
    rehearsal.assert_from_readiness()
    assert rehearsal.result[-1].status == "FAIL"


# --------------------------------------------------------------------------
# Argument / env parsing
# --------------------------------------------------------------------------


def test_parse_args_requires_an_evidence_dir() -> None:
    with pytest.raises(SystemExit):
        parse_args([])


def test_parse_args_defaults() -> None:
    args = parse_args(["--evidence-dir", "/tmp/evidence"])
    assert args.to_tag == module._HEAD_SENTINEL
    assert args.from_tag == module._DEFAULT_FROM_TAG
    assert args.keep is False


def test_parse_env_file_reads_and_strips_quotes(tmp_path: Path) -> None:
    path = tmp_path / ".env"
    path.write_text("A=plain\nB=\"quoted value\"\nC='single'\n# comment\n", encoding="utf-8")
    assert module._parse_env_file(path) == {"A": "plain", "B": "quoted value", "C": "single"}


def test_resolve_images_rejects_head_when_no_build_allowed(tmp_path: Path) -> None:
    args = parse_args(["--evidence-dir", str(tmp_path / "e"), "--to-tag", module._HEAD_SENTINEL, "--no-build"])
    with pytest.raises(RehearsalError):
        module._resolve_images(args, tmp_path)
