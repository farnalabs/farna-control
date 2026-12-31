from __future__ import annotations

from dataclasses import replace

import pytest

import farna.catalogue_bundle_content as catalogue_bundle_content
import farna.catalogue_bundle_requirements as requirements_module
import farna.core.agent_catalogue as agent_catalogue
from farna.catalogue_bundle_requirements import (
    CATALOGUE_BUNDLE_CURRENT_VERSIONS,
    CATALOGUE_BUNDLE_REQUIREMENTS,
    CATALOGUE_BUNDLE_STACK_TUPLE_MISMATCH_CODE,
    CatalogueBundlePinMismatchError,
    CatalogueBundleRequirements,
    CatalogueBundleStackMismatchError,
    CatalogueBundleUnknownError,
    SlotCapabilityFacts,
    catalogue_bundle_compatible_stack_names,
    get_catalogue_bundle_requirements,
    resolve_catalogue_bundle_pin,
    validate_catalogue_bundle_requirements,
)
from farna.core.agent_catalogue import (
    AgentCatalogueBundle,
    AgentCatalogueBundleContent,
    agent_catalogue_bundle_payload,
    bundle_digest,
    catalogue_source_payload,
    get_agent_catalogue_bundle,
    list_agent_catalogue_bundles,
)

_IDENTIFIER = "runtime-repository"
_OLD_VERSION = "1.0.0"
_NEW_VERSION = "1.1.0"


def _workspace_slots() -> tuple[SlotCapabilityFacts, ...]:
    return (
        SlotCapabilityFacts(
            slot="execution_environment",
            adapter_identifier="e2b",
            resolved_capabilities=(
                "workspace.create",
                "workspace.exec",
                "workspace.file.read",
                "workspace.file.write",
                "workspace.teardown",
            ),
        ),
        SlotCapabilityFacts(slot="source_host", adapter_identifier="unbound:source_host", resolved_capabilities=()),
    )


def _content_for(version: str, description: str) -> AgentCatalogueBundleContent:
    base = get_agent_catalogue_bundle(_IDENTIFIER, _OLD_VERSION)
    assert base is not None
    return AgentCatalogueBundleContent(
        identifier=base.identifier,
        name=base.name,
        kind=base.kind,
        description=description,
        prompt_template=base.prompt_template,
        agent_commands=base.agent_commands,
        required_environment_capabilities=base.required_environment_capabilities,
        connector_type_refs=base.connector_type_refs,
    )


def _provisional_bundle(content: AgentCatalogueBundleContent, version: str) -> AgentCatalogueBundle:
    return AgentCatalogueBundle(
        identifier=content.identifier,
        name=content.name,
        kind=content.kind,
        version=version,
        description=content.description,
        prompt_template=content.prompt_template,
        agent_commands=content.agent_commands,
        required_environment_capabilities=content.required_environment_capabilities,
        connector_type_refs=content.connector_type_refs,
    )


def _register_new_current_version(
    monkeypatch: pytest.MonkeyPatch,
    *,
    description: str = "Current repository runtime.",
    compatible_stack_tuples: tuple[str, ...] = ("python-uv-pytest",),
    deprecate_old_notice: str | None = "Version 1.0.0 is deprecated. Use version 1.1.0.",
) -> tuple[AgentCatalogueBundle, CatalogueBundleRequirements]:
    old_bundle = get_agent_catalogue_bundle(_IDENTIFIER, _OLD_VERSION)
    assert old_bundle is not None
    old_requirements = get_catalogue_bundle_requirements(_IDENTIFIER, _OLD_VERSION)
    assert old_requirements is not None
    new_content = _content_for(_NEW_VERSION, description)
    new_digest = bundle_digest(_provisional_bundle(new_content, _NEW_VERSION))
    new_requirements = CatalogueBundleRequirements(
        identifier=_IDENTIFIER,
        version=_NEW_VERSION,
        compatible_stack_tuples=compatible_stack_tuples,
        required_capabilities=old_requirements.required_capabilities,
        content_digest=new_digest,
    )
    deprecated_old = replace(
        old_requirements,
        deprecated=deprecate_old_notice is not None,
        deprecation_notice=deprecate_old_notice,
        replaced_by_version=_NEW_VERSION if deprecate_old_notice is not None else None,
    )
    updated_requirements = dict(CATALOGUE_BUNDLE_REQUIREMENTS)
    updated_requirements[(_IDENTIFIER, _OLD_VERSION)] = deprecated_old
    updated_requirements[(_IDENTIFIER, _NEW_VERSION)] = new_requirements
    updated_versions = dict(CATALOGUE_BUNDLE_CURRENT_VERSIONS)
    updated_versions[_IDENTIFIER] = _NEW_VERSION
    updated_content = dict(catalogue_bundle_content.CATALOGUE_BUNDLE_CONTENT_VERSIONS)
    updated_content[(_IDENTIFIER, _NEW_VERSION)] = new_content
    monkeypatch.setattr(requirements_module, "CATALOGUE_BUNDLE_REQUIREMENTS", updated_requirements)
    monkeypatch.setattr(requirements_module, "CATALOGUE_BUNDLE_CURRENT_VERSIONS", updated_versions)
    monkeypatch.setattr(catalogue_bundle_content, "CATALOGUE_BUNDLE_CONTENT_VERSIONS", updated_content)
    return old_bundle, new_requirements


def test_pinned_historical_version_resolves_after_deprecation(monkeypatch: pytest.MonkeyPatch) -> None:
    old_bundle, _new_requirements = _register_new_current_version(monkeypatch)
    old_digest = bundle_digest(old_bundle)
    current = get_agent_catalogue_bundle(_IDENTIFIER)
    assert current is not None
    assert current.version == _NEW_VERSION
    assert current.deprecated is False
    resolved_requirements = resolve_catalogue_bundle_pin(_IDENTIFIER, _OLD_VERSION, old_digest)
    assert resolved_requirements.version == _OLD_VERSION
    assert resolved_requirements.deprecated is True
    assert resolved_requirements.deprecation_notice == "Version 1.0.0 is deprecated. Use version 1.1.0."
    assert resolved_requirements.replaced_by_version == _NEW_VERSION
    resolved = get_agent_catalogue_bundle(_IDENTIFIER, _OLD_VERSION)
    assert resolved is not None
    assert resolved.version == _OLD_VERSION
    assert resolved.description == old_bundle.description
    assert bundle_digest(resolved) == old_digest


def test_payload_declares_compatibility_and_deprecation_for_every_version(monkeypatch: pytest.MonkeyPatch) -> None:
    old_bundle, _new_requirements = _register_new_current_version(monkeypatch)
    current = get_agent_catalogue_bundle(_IDENTIFIER)
    assert current is not None
    payload = agent_catalogue_bundle_payload(current)
    assert payload["version"] == _NEW_VERSION
    assert payload["compatible_stack_tuples"] == ["python-uv-pytest"]
    assert payload["compatible_stack_names"] == ["Python with uv and pytest"]
    assert payload["deprecated"] is False
    assert payload["deprecation_notice"] is None
    versions = {entry["version"]: entry for entry in payload["available_versions"]}
    assert set(versions) == {_OLD_VERSION, _NEW_VERSION}
    assert versions[_OLD_VERSION]["digest"] == bundle_digest(old_bundle)
    assert versions[_OLD_VERSION]["description"] == old_bundle.description
    assert versions[_OLD_VERSION]["required_environment_capabilities"] == list(old_bundle.required_environment_capabilities)
    assert versions[_OLD_VERSION]["deprecated"] is True
    assert versions[_OLD_VERSION]["deprecation_notice"] == "Version 1.0.0 is deprecated. Use version 1.1.0."
    assert versions[_OLD_VERSION]["replaced_by_version"] == _NEW_VERSION
    assert versions[_NEW_VERSION]["deprecated"] is False


def test_current_payload_carries_deprecation_notice_when_current_version_is_deprecated(monkeypatch: pytest.MonkeyPatch) -> None:
    old_requirements = get_catalogue_bundle_requirements(_IDENTIFIER, _OLD_VERSION)
    assert old_requirements is not None
    updated_requirements = dict(CATALOGUE_BUNDLE_REQUIREMENTS)
    updated_requirements[(_IDENTIFIER, _OLD_VERSION)] = replace(
        old_requirements,
        deprecated=True,
        deprecation_notice="This version is deprecated. No replacement is declared yet.",
    )
    monkeypatch.setattr(requirements_module, "CATALOGUE_BUNDLE_REQUIREMENTS", updated_requirements)
    current = get_agent_catalogue_bundle(_IDENTIFIER)
    assert current is not None
    payload = agent_catalogue_bundle_payload(current)
    assert payload["deprecated"] is True
    assert payload["deprecation_notice"] == "This version is deprecated. No replacement is declared yet."
    assert payload["replaced_by_version"] is None


def test_pinned_historical_version_keeps_its_own_compatibility_declaration(monkeypatch: pytest.MonkeyPatch) -> None:
    old_bundle, _new_requirements = _register_new_current_version(monkeypatch, compatible_stack_tuples=("typescript-pnpm-vitest",))
    old_digest = bundle_digest(old_bundle)
    resolved_requirements = resolve_catalogue_bundle_pin(_IDENTIFIER, _OLD_VERSION, old_digest)
    assert resolved_requirements.compatible_stack_tuples == ("python-uv-pytest",)
    resolved = get_agent_catalogue_bundle(_IDENTIFIER, _OLD_VERSION)
    assert resolved is not None
    entry = {"agent_id": "a1", "catalogue_source": catalogue_source_payload(resolved)}
    validate_catalogue_bundle_requirements(_workspace_slots(), (entry,), run_stack_tuple="python-uv-pytest")
    current = get_agent_catalogue_bundle(_IDENTIFIER)
    assert current is not None
    assert current.compatible_stack_tuples == ("typescript-pnpm-vitest",)
    with pytest.raises(CatalogueBundleStackMismatchError) as exc_info:
        validate_catalogue_bundle_requirements(
            _workspace_slots(),
            ({"agent_id": "a1", "catalogue_source": catalogue_source_payload(resolved)},),
            run_stack_tuple="typescript-pnpm-vitest",
        )
    assert exc_info.value.code == CATALOGUE_BUNDLE_STACK_TUPLE_MISMATCH_CODE


def test_pinned_version_fails_closed_when_content_digest_drifts_from_its_declaration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_bundle, _new_requirements = _register_new_current_version(monkeypatch)
    old_digest = bundle_digest(old_bundle)
    drifted_content = replace(
        catalogue_bundle_content.CATALOGUE_BUNDLE_CONTENT_VERSIONS[(_IDENTIFIER, _OLD_VERSION)],
        description="Drifted content with no new declaration.",
    )
    updated_content = dict(catalogue_bundle_content.CATALOGUE_BUNDLE_CONTENT_VERSIONS)
    updated_content[(_IDENTIFIER, _OLD_VERSION)] = drifted_content
    monkeypatch.setattr(catalogue_bundle_content, "CATALOGUE_BUNDLE_CONTENT_VERSIONS", updated_content)
    with pytest.raises(CatalogueBundlePinMismatchError) as exc_info:
        resolve_catalogue_bundle_pin(_IDENTIFIER, _OLD_VERSION, old_digest)
    assert exc_info.value.bundle_version == _OLD_VERSION


def test_list_bundles_returns_current_versions_after_a_new_version_lands(monkeypatch: pytest.MonkeyPatch) -> None:
    _register_new_current_version(monkeypatch)
    bundles = {bundle.identifier: bundle for bundle in list_agent_catalogue_bundles()}
    assert bundles[_IDENTIFIER].version == _NEW_VERSION
    assert bundles[_IDENTIFIER].deprecated is False


def test_compatible_stack_name_helper_round_trips_unknown_tuple_to_its_id() -> None:
    assert catalogue_bundle_compatible_stack_names(("python-uv-pytest",)) == ("Python with uv and pytest",)
    assert catalogue_bundle_compatible_stack_names(("not-a-declared-stack",)) == ("not-a-declared-stack",)


def test_list_bundles_skips_an_identifier_without_a_current_version(monkeypatch: pytest.MonkeyPatch) -> None:
    updated_versions = dict(CATALOGUE_BUNDLE_CURRENT_VERSIONS)
    updated_versions.pop(_IDENTIFIER)
    monkeypatch.setattr(requirements_module, "CATALOGUE_BUNDLE_CURRENT_VERSIONS", updated_versions)
    identifiers = [bundle.identifier for bundle in list_agent_catalogue_bundles()]
    assert _IDENTIFIER not in identifiers
    assert len(identifiers) == 3


def test_list_bundles_fails_loud_when_current_version_has_no_content(monkeypatch: pytest.MonkeyPatch) -> None:
    updated_versions = dict(CATALOGUE_BUNDLE_CURRENT_VERSIONS)
    updated_versions[_IDENTIFIER] = "2.0.0"
    monkeypatch.setattr(requirements_module, "CATALOGUE_BUNDLE_CURRENT_VERSIONS", updated_versions)
    with pytest.raises(ValueError, match="without a complete content and lifecycle declaration"):
        list_agent_catalogue_bundles()


def test_list_bundle_versions_fails_loud_when_a_declaration_has_no_content(monkeypatch: pytest.MonkeyPatch) -> None:
    old_requirements = get_catalogue_bundle_requirements(_IDENTIFIER, _OLD_VERSION)
    assert old_requirements is not None
    orphan = CatalogueBundleRequirements(
        identifier=_IDENTIFIER,
        version="2.0.0",
        compatible_stack_tuples=("python-uv-pytest",),
        required_capabilities=(),
        content_digest="sha256:" + "a" * 64,
    )
    updated_requirements = dict(CATALOGUE_BUNDLE_REQUIREMENTS)
    updated_requirements[(_IDENTIFIER, "2.0.0")] = orphan
    monkeypatch.setattr(requirements_module, "CATALOGUE_BUNDLE_REQUIREMENTS", updated_requirements)
    with pytest.raises(ValueError, match="lifecycle declaration without content"):
        agent_catalogue.list_agent_catalogue_bundle_versions(_IDENTIFIER)


def test_get_bundle_returns_none_when_lifecycle_declaration_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    updated_requirements = {key: value for key, value in CATALOGUE_BUNDLE_REQUIREMENTS.items() if key != (_IDENTIFIER, _OLD_VERSION)}
    monkeypatch.setattr(requirements_module, "CATALOGUE_BUNDLE_REQUIREMENTS", updated_requirements)
    assert get_agent_catalogue_bundle(_IDENTIFIER) is None


def test_resolve_pinned_bundle_fails_closed_when_content_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    old_requirements = get_catalogue_bundle_requirements(_IDENTIFIER, _OLD_VERSION)
    assert old_requirements is not None
    orphan = replace(old_requirements, version="2.0.0")
    updated_requirements = dict(CATALOGUE_BUNDLE_REQUIREMENTS)
    updated_requirements[(_IDENTIFIER, "2.0.0")] = orphan
    monkeypatch.setattr(requirements_module, "CATALOGUE_BUNDLE_REQUIREMENTS", updated_requirements)
    with pytest.raises(CatalogueBundleUnknownError) as exc_info:
        resolve_catalogue_bundle_pin(_IDENTIFIER, "2.0.0", orphan.content_digest)
    assert exc_info.value.bundle_version == "2.0.0"


def test_compatibility_validation_fails_closed_for_an_unknown_bundle_version() -> None:
    from farna.catalogue_bundle_requirements import validate_catalogue_bundle_compatibility

    with pytest.raises(CatalogueBundleUnknownError) as exc_info:
        validate_catalogue_bundle_compatibility(_IDENTIFIER, "9.9.9", "python-uv-pytest")
    assert exc_info.value.bundle_version == "9.9.9"
