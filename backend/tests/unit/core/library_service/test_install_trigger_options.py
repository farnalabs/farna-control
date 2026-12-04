"""FAR-2841: ``_apply_trigger_options`` on the shared installer.

The MCP ``install_bundle`` tool exposes ``create_triggers`` and
``trigger_presets``; both are applied by the ONE existing installer through this
helper, so this test pins the helper's contract:

* ``create_triggers=False`` suppresses every declared trigger;
* a preset overrides only the allowlisted non-secret scheduling fields;
* a credential-bearing field (``config_json``) can never be supplied by a
  preset;
* a preset for an unknown trigger name is ignored;
* declarations with no preset are returned untouched.
"""

from __future__ import annotations

from farna.core.library_service.install import _apply_trigger_options


def _declaration(name: str = "nightly") -> dict[str, object]:
    return {
        "name": name,
        "trigger_type": "cron",
        "cron_expression": "0 2 * * *",
        "config_json": {"token": "original-secret"},
    }


def test_create_triggers_false_suppresses_every_declaration() -> None:
    assert not _apply_trigger_options([_declaration()], create_triggers=False, presets=None)


def test_no_presets_returns_the_original_declarations() -> None:
    declarations = [_declaration()]
    assert _apply_trigger_options(declarations, create_triggers=True, presets=None) is declarations


def test_preset_overrides_allowed_scheduling_fields() -> None:
    merged = _apply_trigger_options(
        [_declaration()],
        create_triggers=True,
        presets={"nightly": {"cron_expression": "0 4 * * *", "active": False}},
    )

    assert len(merged) == 1
    assert merged[0]["cron_expression"] == "0 4 * * *"
    assert merged[0]["active"] is False


def test_preset_cannot_override_identity_or_credential_fields() -> None:
    merged = _apply_trigger_options(
        [_declaration()],
        create_triggers=True,
        presets={"nightly": {"name": "renamed", "trigger_type": "webhook", "config_json": {"token": "injected"}}},
    )

    assert merged[0]["name"] == "nightly"
    assert merged[0]["trigger_type"] == "cron"
    assert merged[0]["config_json"] == {"token": "original-secret"}


def test_preset_for_an_unknown_trigger_name_is_ignored() -> None:
    merged = _apply_trigger_options(
        [_declaration()],
        create_triggers=True,
        presets={"other": {"cron_expression": "0 4 * * *"}},
    )

    assert merged[0]["cron_expression"] == "0 2 * * *"
