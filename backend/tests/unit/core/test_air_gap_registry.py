"""Structural guard + toggle tests for the FAR-1784 air-gap registry.

The registry is CURATED, so the failure this file guards against is silent
drift between it and the source registries it names:

- a curated connector type that the hub cannot actually build;
- a curated model provider the API would reject;
- a category that loses its last capable entry without an explicit
  ``AIR_GAP_KNOWN_GAPS`` entry (or a stale gap entry that is no longer empty);
- a category identifier that is not in its own capability frozenset.

Plus the toggle parsing contract: strict, case-insensitive true/1/yes/on.
"""

from __future__ import annotations

from collections.abc import Generator

import pytest

from farna.core.air_gap import (
    AIR_GAP_CAPABLE_CONNECTOR_TYPES,
    AIR_GAP_CAPABLE_MODEL_PROVIDERS,
    AIR_GAP_CATEGORIES,
    AIR_GAP_KNOWN_GAPS,
    AIR_GAP_MODE_KEY,
    is_air_gap_mode_enabled,
)
from farna.core.connector_hub import buildable_connector_type_ids
from farna.core.runtime_config.store import RuntimeConfigStore, get_runtime_config_store

_EXPECTED_CATEGORIES = frozenset(
    {
        "forge",
        "ci",
        "issues",
        "quality",
        "secrets",
        "observability",
        "models",
        "notifications",
    }
)
_MODEL_CATEGORY = "models"


@pytest.fixture(autouse=True)
def _isolated_runtime_config() -> Generator[None, None, None]:
    """Each test starts from a fresh store with the toggle absent from the env."""
    RuntimeConfigStore.reset()
    yield
    RuntimeConfigStore.reset()


class TestRegistry:
    def test_categories_are_exactly_the_readiness_vocabulary(self) -> None:
        assert set(AIR_GAP_CATEGORIES) == _EXPECTED_CATEGORIES

    def test_capable_connector_types_are_hub_buildable(self) -> None:
        unknown = AIR_GAP_CAPABLE_CONNECTOR_TYPES - buildable_connector_type_ids()
        assert not unknown, f"air-gap registry names connector type(s) the hub cannot build: {sorted(unknown)}"

    def test_capable_model_providers_are_known_providers(self) -> None:
        # The provider vocabulary the create/update API validates against.
        from farna.api.routes.model_backends import _VALID_PROVIDERS

        unknown = AIR_GAP_CAPABLE_MODEL_PROVIDERS - _VALID_PROVIDERS
        assert not unknown, f"air-gap registry names unknown model provider(s): {sorted(unknown)}"

    def test_models_category_is_the_capable_provider_registry(self) -> None:
        assert AIR_GAP_CATEGORIES[_MODEL_CATEGORY] == AIR_GAP_CAPABLE_MODEL_PROVIDERS

    def test_category_entries_belong_to_their_capability_registry(self) -> None:
        for category, entries in AIR_GAP_CATEGORIES.items():
            source = AIR_GAP_CAPABLE_MODEL_PROVIDERS if category == _MODEL_CATEGORY else AIR_GAP_CAPABLE_CONNECTOR_TYPES
            stray = entries - source
            assert not stray, f"category {category!r} names entries absent from its air-gap capability registry: {sorted(stray)}"

    def test_category_connector_entries_are_hub_buildable(self) -> None:
        buildable = buildable_connector_type_ids()
        for category, entries in AIR_GAP_CATEGORIES.items():
            if category == _MODEL_CATEGORY:
                continue
            unknown = entries - buildable
            assert not unknown, f"category {category!r} names connector type(s) the hub cannot build: {sorted(unknown)}"

    def test_no_category_silently_loses_its_last_capable_entry(self) -> None:
        empty_categories = {category for category, entries in AIR_GAP_CATEGORIES.items() if not entries}
        undeclared = empty_categories - set(AIR_GAP_KNOWN_GAPS)
        assert not undeclared, f"categories with no capable entry but no AIR_GAP_KNOWN_GAPS reason: {sorted(undeclared)}"

    def test_known_gaps_exactly_match_the_empty_categories(self) -> None:
        empty_categories = {category for category, entries in AIR_GAP_CATEGORIES.items() if not entries}
        assert set(AIR_GAP_KNOWN_GAPS) == empty_categories, f"AIR_GAP_KNOWN_GAPS must list exactly the categories with no capable entry; declared={sorted(AIR_GAP_KNOWN_GAPS)} empty={sorted(empty_categories)}"

    def test_known_gap_reasons_are_non_empty(self) -> None:
        for category, reason in AIR_GAP_KNOWN_GAPS.items():
            assert reason.strip(), f"AIR_GAP_KNOWN_GAPS[{category!r}] has a blank reason"

    def test_base_url_is_not_sufficient_and_connect_is_not_standalone(self) -> None:
        """FAR-1784: ``base_url`` support is necessary but NOT sufficient.

        GitHub / GitHub Actions accept a GHES ``base_url`` yet stay cloud-coupled
        for licensing and Actions; 1Password Connect requires a 1Password cloud
        account. None may appear in a capability set or in any category.
        """
        forbidden = {"github", "github_actions_ci", "onepassword"}
        assert not (forbidden & AIR_GAP_CAPABLE_CONNECTOR_TYPES)
        category_entries = set().union(*(entries for name, entries in AIR_GAP_CATEGORIES.items() if name != _MODEL_CATEGORY))
        assert not (forbidden & category_entries), f"excluded connector type(s) still listed in a category: {sorted(forbidden & category_entries)}"

    def test_forge_and_ci_keep_only_in_perimeter_types(self) -> None:
        assert AIR_GAP_CATEGORIES["forge"] == frozenset({"gitea", "gitlab"})
        assert AIR_GAP_CATEGORIES["ci"] == frozenset({"woodpecker", "jenkins", "teamcity", "gitlab_ci"})

    def test_secrets_is_a_known_gap(self) -> None:
        assert not AIR_GAP_CATEGORIES["secrets"]
        assert "secrets" in AIR_GAP_KNOWN_GAPS


class TestToggleParsing:
    @pytest.mark.parametrize(
        "value",
        ["true", "TRUE", "True", "1", "yes", "YES", "on", "ON", "On"],
        ids=["lower-true", "upper-true", "title-true", "one", "lower-yes", "upper-yes", "lower-on", "upper-on", "title-on"],
    )
    def test_enabled_spellings_turn_the_mode_on(self, value: str) -> None:
        get_runtime_config_store().set_override(AIR_GAP_MODE_KEY, value)
        assert is_air_gap_mode_enabled() is True

    @pytest.mark.parametrize(
        "value",
        ["false", "FALSE", "0", "no", "off", "", " true", "true ", "enabled", "2", "y"],
        ids=["lower-false", "upper-false", "zero", "lower-no", "lower-off", "empty", "leading-space", "trailing-space", "enabled-word", "two", "y"],
    )
    def test_everything_else_leaves_the_mode_off(self, value: str) -> None:
        get_runtime_config_store().set_override(AIR_GAP_MODE_KEY, value)
        assert is_air_gap_mode_enabled() is False

    def test_default_is_off(self) -> None:
        assert is_air_gap_mode_enabled() is False

    def test_environment_value_is_read(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(AIR_GAP_MODE_KEY, "yes")
        RuntimeConfigStore.reset()
        assert is_air_gap_mode_enabled() is True
