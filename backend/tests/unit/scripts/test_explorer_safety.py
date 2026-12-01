"""FAR-2707 - the explorer safety deny list and the click/skip plan seam."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from explorer import main as explorer_main
from explorer import safety

REPO_ROOT = Path(__file__).resolve().parents[4]
EXPLORER_CONFIG = REPO_ROOT / "configs" / "nightly-explorer.json"


def control(label: str, *, role: str = "button", href: str = "", action: str = "click") -> dict[str, str]:
    return {"action": action, "label": label, "href": href, "role": role}


@pytest.mark.parametrize("verb", safety.DENIED_VERBS)
def test_every_destructive_verb_is_denied(verb: str) -> None:
    decision = safety.decide(control(f"{verb.capitalize()} now"), "/runs")

    assert decision.allowed is False
    assert decision.reason == f"destructive_verb:{verb}"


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


def test_navigation_only_control_is_allowed() -> None:
    decision = safety.decide(control("Open evidence", role="a", href="/evidence"), "/dashboard")

    assert decision.allowed is True
    assert decision.reason == "navigation_only"


def test_word_boundary_does_not_deny_an_unrelated_word() -> None:
    decision = safety.decide(control("Runtime configuration", role="a", href="/settings/runtime-config"), "/settings")

    assert decision.allowed is True


@pytest.mark.parametrize("route", ["/billing", "/billing/overview", "/integrations/github", "/admin/users"])
def test_denied_route_is_never_visited(route: str) -> None:
    decision = safety.decide(control("Open", role="a", href=route), route)

    assert decision.allowed is False
    assert decision.reason.startswith("denied_route:")


@pytest.mark.parametrize("href", ["https://evil.example/x", "//evil.example/x", "mailto:someone@example.test"])
def test_external_or_non_http_href_is_denied(href: str) -> None:
    decision = safety.decide(control("Open", role="a", href=href), "/")

    assert decision.allowed is False
    assert decision.reason == "external_navigation"


def test_unsafe_role_is_denied() -> None:
    decision = safety.decide(control("Open", role=""), "/runs")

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


def test_cli_plan_is_the_same_decision(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    payload = {"route": "/runs", "controls": [control("Run pipeline"), control("Open evidence", role="a")]}
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(json.dumps(payload)))

    assert safety.main(["--plan"]) == 0

    plan = json.loads(capsys.readouterr().out)
    assert [entry["label"] for entry in plan["click"]] == ["Open evidence"]
    assert [entry["reason"] for entry in plan["skipped"]] == ["destructive_verb:run"]


def test_cli_describe_matches_the_constants() -> None:
    completed = subprocess.run(  # noqa: S603
        [sys.executable, str(safety.__file__), "--describe"],
        capture_output=True,
        text=True,
        check=True,
    )

    described = json.loads(completed.stdout)
    assert described["denied_verbs"] == list(safety.DENIED_VERBS)
    assert described["denied_route_markers"] == list(safety.DENIED_ROUTE_MARKERS)
    assert described["allowed_actions"] == sorted(safety.ALLOWED_ACTIONS)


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
