"""FAR-2707 - the explorer safety deny list and the click/skip plan seam."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest
from explorer import main as explorer_main
from explorer import safety

REPO_ROOT = Path(__file__).resolve().parents[4]
EXPLORER_CONFIG = REPO_ROOT / "configs" / "nightly-explorer.json"
DRIVE_SCRIPT = REPO_ROOT / "scripts" / "explorer" / "drive.mjs"

#: FAR-2707's required deny list, written out HERE independently of the
#: constant: deleting a verb from safety.py must fail this test, which a
#: parametrisation over the constant itself could never do.
TICKET_REQUIRED_VERBS = (
    "run",
    "delete",
    "archive",
    "save",
    "invite",
    "connect",
    "disconnect",
    "rotate",
    "disable",
    "enable",
    "approve",
    "reject",
    "submit",
    "send",
)


def control(label: str, *, role: str = "button", href: str = "", action: str = "click", **sources: str) -> dict[str, str]:
    return {"action": action, "label": label, "href": href, "role": role, **sources}


@pytest.mark.parametrize("verb", safety.DENIED_VERBS)
def test_every_destructive_verb_is_denied(verb: str) -> None:
    decision = safety.decide(control(f"{verb.capitalize()} now"), "/runs")

    assert decision.allowed is False
    assert decision.reason == f"destructive_verb:{verb}"


def test_the_tickets_required_verbs_are_pinned_independently() -> None:
    """The fourteen required verbs, pinned as a literal tuple.

    A test that parametrises over ``safety.DENIED_VERBS`` cannot notice a verb
    being deleted from it. This one can.
    """

    assert len(TICKET_REQUIRED_VERBS) == 14
    assert tuple(safety.REQUIRED_DENIED_VERBS) == TICKET_REQUIRED_VERBS
    for verb in TICKET_REQUIRED_VERBS:
        assert verb in safety.DENIED_VERBS, f"required verb {verb!r} was removed from DENIED_VERBS"
        assert safety.decide(control(f"{verb.capitalize()} now"), "/runs").allowed is False


@pytest.mark.parametrize(
    ("label", "verb"),
    [
        ("Saved filters", "save"),
        ("Deleting this record", "delete"),
        ("Invited members", "invite"),
        ("Sending now", "send"),
        ("Submitted for review", "submit"),
        ("Disabled feature", "disable"),
        ("Running total", "run"),
    ],
)
def test_common_inflections_are_denied(label: str, verb: str) -> None:
    assert safety.decide(control(label), "/runs").reason == f"destructive_verb:{verb}"


def test_additional_write_verbs_are_denied() -> None:
    for label in ("Confirm and continue", "Create pipeline", "Update settings", "Start run", "Upload file"):
        assert safety.decide(control(label), "/settings/monitoring").allowed is False, label


@pytest.mark.parametrize(
    "label",
    ["Purge history", "Rename run", "Discard draft", "Deactivate member", "Terminate job", "Wipe cache", "Clear filters", "Publish map", "Promote variant"],
    ids=["purge-history", "rename-run", "discard-draft", "deactivate-member", "terminate-job", "wipe-cache", "clear-filters", "publish-map", "promote-variant"],
)
def test_the_reviewed_destructive_verbs_are_denied(label: str) -> None:
    assert safety.decide(control(label), "/runs").allowed is False, label


@pytest.mark.parametrize(
    ("label", "phrase"),
    [
        ("Sign out", "sign out"),
        ("Log out everywhere", "log out"),
        ("Sign off", "sign off"),
        ("Turn off alerts", "turn off"),
        ("Generate api key", "generate api key"),
        ("Generate token", "generate token"),
        ("Reveal secret", "reveal secret"),
        ("Show token", "show token"),
        ("Roll back release", "roll back"),
    ],
    ids=["sign-out", "log-out-everywhere", "sign-off", "turn-off-alerts", "generate-api-key", "generate-token", "reveal-secret", "show-token", "roll-back-release"],
)
def test_multi_word_write_phrases_are_denied(label: str, phrase: str) -> None:
    assert safety.decide(control(label, role="a", href="/runs"), "/runs").reason == f"denied_phrase:{phrase}"


def test_sign_out_is_denied_with_the_real_label_and_a_plain_link() -> None:
    """The exact control that let the session die mid-crawl."""

    decision = safety.decide(control("Sign out", role="a", href="/logout"), "/dashboard")

    assert decision.allowed is False
    assert decision.reason == "denied_phrase:sign out"


def test_navigation_only_control_is_allowed() -> None:
    decision = safety.decide(control("Open evidence", role="a", href="/evidence"), "/dashboard")

    assert decision.allowed is True
    assert decision.reason == "navigation_read"


def test_a_plain_in_app_link_is_allowed_without_a_read_verb() -> None:
    # NOTE: a link labelled "Runs" is (safely) over-denied, because "runs" is a
    # required destructive verb inflection. Over-denying is safe; under-denying
    # is not, so the verb stays.
    decision = safety.decide(control("Analytics", role="a", href="/analytics"), "/dashboard")

    assert decision.allowed is True
    assert decision.reason == "navigation_only"


def test_word_boundary_does_not_deny_an_unrelated_word() -> None:
    decision = safety.decide(control("Runtime configuration", role="a", href="/settings/runtime-config"), "/settings")

    assert decision.allowed is True


def test_a_control_with_no_accessible_name_is_denied() -> None:
    assert safety.decide(control("", role="a", href="/runs"), "/runs").reason == "unlabelled_control"
    assert safety.decide({"action": "click", "role": "a", "href": "/runs"}, "/runs").reason == "unlabelled_control"


def test_an_aria_label_cannot_shadow_the_visible_destructive_text() -> None:
    """The name is EVERY source concatenated, not aria-label first-wins."""

    decision = safety.decide(
        control("", role="button", href="", aria_label="Options", inner_text="Delete report"),
        "/runs",
    )

    assert decision.allowed is False
    assert decision.reason == "destructive_verb:delete"


@pytest.mark.parametrize(
    "shaped",
    [
        {"action": "click", "role": "button", "label": "Export"},
        {"action": "click", "role": "tab", "label": "Overview"},
        {"action": "click", "role": "menuitem", "label": "Settings"},
        {"action": "click", "role": "a", "label": "Details"},
        {"action": "click", "role": "summary", "label": "Advanced"},
    ],
)
def test_a_control_without_an_href_is_never_navigation_safe(shaped: dict[str, str]) -> None:
    decision = safety.decide(shaped, "/runs")

    assert decision.allowed is False
    assert decision.reason == "unsafe_no_href"


@pytest.mark.parametrize("href", ["\\\\evil.example\\x", "/foo\\bar", "..\\..\\library"])
def test_a_backslash_href_is_denied(href: str) -> None:
    decision = safety.decide(control("Open", role="a", href=href), "/runs")

    assert decision.allowed is False
    assert decision.reason == "unsafe_href:backslash"


@pytest.mark.parametrize("route", ["/billing", "/billing/overview", "/integrations/github", "/admin/users"])
def test_denied_route_is_never_visited(route: str) -> None:
    decision = safety.decide(control("Open", role="a", href=route), route)

    assert decision.allowed is False
    assert decision.reason.startswith("denied_route:")


@pytest.mark.parametrize(
    ("encoded", "marker"),
    [("/%61dmin", "admin"), ("/b%69lling", "billing"), ("/integrat%69ons", "integrations")],
)
def test_percent_encoded_route_is_decoded_before_the_deny_list(encoded: str, marker: str) -> None:
    """uvicorn decodes the path, so the policy must decode it first.

    Without ``unquote`` these three routes passed the startup check and the
    server resolved them to a denied area.
    """

    assert safety.denied_route_marker(encoded) == marker
    assert safety.check_routes([{"path": encoded}]) == [{"path": encoded, "marker": marker}]

    decision = safety.decide(control("Open", role="a", href=encoded), encoded)
    assert decision.allowed is False
    assert decision.reason == f"denied_route:{marker}"


def test_dot_segments_are_normalised_before_the_deny_list() -> None:
    assert safety.denied_route_marker("/x/../admin/users") == "admin"
    assert safety.denied_route_marker("/./integrations") == "integrations"


def test_a_double_encoded_route_is_decoded_repeatedly() -> None:
    assert safety.denied_route_marker("/%2561dmin") == "admin"


@pytest.mark.parametrize(
    "href",
    ["/logout", "/sign-in", "/signin", "/api/v1/auth/oidc/google/login", "/api/v1/auth/saml/login"],
)
def test_session_and_sso_hrefs_are_denied(href: str) -> None:
    """A harmless label must not make a session/SSO GET safe to click."""

    decision = safety.decide(control("Open", role="a", href=href), "/runs")

    assert decision.allowed is False
    assert decision.reason.startswith("denied_href:")


@pytest.mark.parametrize("href", ["/api/v1/runs/42/delete", "/api/v1/runs/42/archive", "/api/v1/projects/merge"])
def test_mutation_shaped_href_segments_are_denied(href: str) -> None:
    decision = safety.decide(control("Open", role="a", href=href), "/runs")

    assert decision.allowed is False
    assert decision.reason.startswith("destructive_verb:")


def test_a_plain_navigation_href_to_runs_is_not_over_denied() -> None:
    """``/runs`` is a navigation route, not the ``run`` action."""

    decision = safety.decide(control("Open", role="a", href="/runs"), "/governance")

    assert decision.allowed is True


@pytest.mark.parametrize("href", ["/api/v1/runs", "/api/v1/runs/42", "/api/v1/objects/merge"])
def test_api_hrefs_run_the_full_inflected_verb_check(href: str) -> None:
    """The API surface is where a GET can carry a side effect."""

    decision = safety.decide(control("Open", role="a", href=href), "/governance")

    assert decision.allowed is False
    assert decision.reason.startswith("destructive_verb:")


@pytest.mark.parametrize(
    "path",
    ["/api/v1/admin/users", "/api/v1/auth/oidc/google/login", "/api/v1/auth/saml/login", "/api/v1/runs/42/delete", "/logout"],
)
def test_mutation_shaped_get_is_denied(path: str) -> None:
    assert safety.mutation_get_reason(path) is not None


@pytest.mark.parametrize("path", ["/api/v1/runs", "/api/v1/runs?limit=10", "/api/v1/auth/me", "/api/v1/auth/login-context"])
def test_a_normal_get_is_allowed(path: str) -> None:
    assert safety.mutation_get_reason(path) is None


@pytest.mark.parametrize("href", ["https://evil.example/x", "//evil.example/x", "mailto:someone@example.test"])
def test_external_or_non_http_href_is_denied(href: str) -> None:
    decision = safety.decide(control("Open", role="a", href=href), "/")

    assert decision.allowed is False
    assert decision.reason == "external_navigation"


def test_unsafe_role_is_denied() -> None:
    decision = safety.decide(control("Open", role="", href="/runs"), "/runs")

    assert decision.allowed is False
    assert decision.reason == "unsafe_role:none"


def test_only_a_click_action_can_be_planned() -> None:
    decision = safety.decide(control("Open", role="a", href="/runs", action="navigate"), "/runs")

    assert decision.allowed is False
    assert decision.reason == "unsupported_action:navigate"


def test_a_denied_button_is_skipped_and_never_clicked() -> None:
    controls = [
        control("Open evidence", role="a", href="/evidence"),
        control("Run pipeline"),
        control("Delete run"),
        control("Archive run"),
    ]

    plan = safety.plan("/runs", controls)

    clicked_labels = [entry["label"] for entry in plan["click"]]
    skipped_labels = [entry["label"] for entry in plan["skipped"]]

    assert clicked_labels == ["Open evidence"]
    assert set(skipped_labels) == {"Run pipeline", "Delete run", "Archive run"}
    assert all(entry["allowed"] is False for entry in plan["skipped"])
    assert all(entry["allowed"] is True for entry in plan["click"])


def test_plan_emits_every_key_the_driver_reads() -> None:
    """The plan/driver contract.

    ``drive.mjs`` matches the vetted control again with ``controlKey``. When the
    plan did not emit ``tag`` the key never matched, so the crawler clicked
    nothing and exited 0. The key fields are read out of the driver source so
    adding one there fails here too.
    """

    source = DRIVE_SCRIPT.read_text(encoding="utf-8")
    declared = re.search(r"CONTROL_KEY_FIELDS = Object\.freeze\(\[([^\]]*)\]\)", source)
    assert declared is not None, "drive.mjs no longer declares CONTROL_KEY_FIELDS"
    declared_fields = set(re.findall(r"'([^']+)'", declared.group(1)))
    key_body = re.search(r"function controlKey\(control\) \{.*?\n\}", source, re.DOTALL)
    assert key_body is not None, "drive.mjs no longer defines controlKey"
    used_fields = set(re.findall(r"control\.([a-z_]+)", key_body.group(0)))

    assert declared_fields == used_fields, "CONTROL_KEY_FIELDS drifted from controlKey"
    assert declared_fields == {"tag", "role", "label", "href"}

    plan_entry = safety.plan("/runs", [control("Open evidence", role="a", href="/evidence")])["click"][0]
    missing = declared_fields - set(plan_entry)
    assert not missing, f"the safety plan omits keys controlKey reads: {sorted(missing)}"


def test_plan_carries_the_name_sources_so_the_driver_can_re_decide() -> None:
    entry = safety.plan("/runs", [control("", role="a", href="/evidence", aria_label="Open", inner_text="Evidence")])["click"][0]

    assert entry["label"] == "Open Evidence"
    assert entry["aria_label"] == "Open"
    assert entry["inner_text"] == "Evidence"
    assert not entry["tag"]


def test_check_routes_flags_a_denied_route() -> None:
    violations = safety.check_routes([{"path": "/runs"}, {"path": "/admin/users"}])

    assert violations == [{"path": "/admin/users", "marker": "admin"}]


def test_every_configured_route_passes_the_startup_check() -> None:
    config = json.loads(EXPLORER_CONFIG.read_text(encoding="utf-8"))

    assert not safety.check_routes(config["routes"])


def test_cli_plan_is_the_same_decision(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"route": "/runs", "controls": [control("Run pipeline"), control("Open evidence", role="a", href="/evidence")]}
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(json.dumps(payload)))

    assert safety.main(["--plan"]) == 0

    plan = json.loads(capsys.readouterr().out)
    assert [entry["label"] for entry in plan["click"]] == ["Open evidence"]
    assert [entry["reason"] for entry in plan["skipped"]] == ["destructive_verb:run"]


def test_cli_check_routes(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(json.dumps({"routes": [{"path": "/billing/overview"}]})))

    assert safety.main(["--check-routes"]) == 0

    assert json.loads(capsys.readouterr().out) == {"violations": [{"path": "/billing/overview", "marker": "billing"}]}


def test_cli_describe_matches_the_constants() -> None:
    completed = subprocess.run(  # noqa: S603
        [sys.executable, str(safety.__file__), "--describe"],
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
    )

    described = json.loads(completed.stdout)
    assert described["denied_verbs"] == list(safety.DENIED_VERBS)
    assert described["required_denied_verbs"] == list(TICKET_REQUIRED_VERBS)
    assert described["denied_phrases"] == list(safety.DENIED_PHRASES)
    assert described["denied_route_markers"] == list(safety.DENIED_ROUTE_MARKERS)
    assert described["denied_href_markers"] == list(safety.DENIED_HREF_MARKERS)
    assert described["denied_get_prefixes"] == list(safety.DENIED_GET_PREFIXES)
    assert described["allowed_actions"] == sorted(safety.ALLOWED_ACTIONS)


def test_cli_check_path_decodes_and_classifies(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(json.dumps({"path": "/api/v1/%61dmin/users"})))

    assert safety.main(["--check-path"]) == 0

    assert json.loads(capsys.readouterr().out) == {
        "href_reason": None,
        "marker": "admin",
        "mutation_get_reason": "denied_get_prefix:/api/v1/admin/",
    }


def test_agent_driver_refuses_to_fake_an_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """--driver agent must fail clearly, never pretend an LLM driver ran."""

    monkeypatch.delenv("EXPLORER_AGENT_CMD", raising=False)

    exit_code = explorer_main.main(
        [
            "--driver",
            "agent",
            "--config",
            str(EXPLORER_CONFIG),
            "--evidence-dir",
            str(tmp_path / "evidence"),
            "--store",
            str(tmp_path / "store.json"),
            "--report-only",
        ]
    )

    assert exit_code == explorer_main.EXIT_FAILURE
    assert "agent driver not configured" in capsys.readouterr().err
