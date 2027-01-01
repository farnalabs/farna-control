from __future__ import annotations

import hashlib
import json
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from farna.core import agent_catalogue
from farna.core.agent_catalogue import (
    BUNDLE_KIND_PERSONA,
    BUNDLE_KIND_RUNTIME,
    SOURCE_PROVENANCE_CLASS,
    agent_catalogue_bundle_payload,
    agent_content_diverged,
    bundle_content,
    bundle_digest,
    catalogue_source_payload,
    content_digest,
    create_agent_from_catalogue_bundle,
    get_agent_catalogue_bundle,
    list_agent_catalogue_bundles,
)


def _bundle(identifier: str) -> agent_catalogue.AgentCatalogueBundle:
    bundle = get_agent_catalogue_bundle(identifier)
    assert bundle is not None
    return bundle


def test_catalogue_lists_a_small_prebuilt_set_with_runtime_and_persona_bundles() -> None:
    bundles = list_agent_catalogue_bundles()
    assert 2 <= len(bundles) <= 6
    kinds = {bundle.kind for bundle in bundles}
    assert kinds == {BUNDLE_KIND_RUNTIME, BUNDLE_KIND_PERSONA}
    identifiers = [bundle.identifier for bundle in bundles]
    assert len(identifiers) == len(set(identifiers))


def test_every_bundle_has_an_exact_version_and_sha256_digest() -> None:
    for bundle in list_agent_catalogue_bundles():
        assert bundle.version == "1.0.0"
        digest = bundle_digest(bundle)
        assert digest.startswith("sha256:")
        assert len(digest) == len("sha256:") + 64
        int(digest.split(":", 1)[1], 16)
        encoded = json.dumps(bundle_content(bundle), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        assert digest == "sha256:" + hashlib.sha256(encoded).hexdigest()


def test_get_bundle_returns_none_for_unknown_identifier() -> None:
    assert get_agent_catalogue_bundle("not-a-bundle") is None


def test_bundle_content_normalises_empty_commands_to_none() -> None:
    runtime = _bundle("runtime-repository")
    persona = _bundle("persona-pull-request-reviewer")
    assert bundle_content(runtime)["agent_commands"] == ["git status --short"]
    assert bundle_content(persona)["agent_commands"] is None
    assert not bundle_content(persona)["required_environment_capabilities"]


def test_catalogue_source_payload_records_identifier_version_digest_and_observed_class() -> None:
    bundle = _bundle("persona-pull-request-reviewer")
    payload = catalogue_source_payload(bundle)
    assert payload == {
        "identifier": bundle.identifier,
        "version": bundle.version,
        "digest": bundle_digest(bundle),
        "provenance_class": SOURCE_PROVENANCE_CLASS,
    }
    assert payload["provenance_class"] == "observed"


def test_bundle_api_payload_exposes_the_bundle_without_commerce_fields() -> None:
    bundle = _bundle("runtime-review-workspace")
    payload = agent_catalogue_bundle_payload(bundle)
    assert payload["identifier"] == bundle.identifier
    assert payload["kind"] == BUNDLE_KIND_RUNTIME
    assert payload["digest"] == bundle_digest(bundle)
    assert payload["compatible_stack_tuples"] == ["python-uv-pytest"]
    assert payload["compatible_stack_names"] == ["Python with uv and pytest"]
    assert payload["required_capabilities"] == [
        "workspace.create",
        "workspace.exec",
        "workspace.file.read",
        "workspace.teardown",
    ]
    assert payload["deprecated"] is False
    assert payload["deprecation_notice"] is None
    assert payload["replaced_by_version"] is None
    assert payload["available_versions"] == [
        {
            "version": bundle.version,
            "digest": bundle_digest(bundle),
            "description": bundle.description,
            "required_environment_capabilities": ["git"],
            "compatible_stack_tuples": ["python-uv-pytest"],
            "compatible_stack_names": ["Python with uv and pytest"],
            "deprecated": False,
            "deprecation_notice": None,
            "replaced_by_version": None,
        }
    ]
    for forbidden in ("rating", "average_rating", "review_count", "download_count", "price"):
        assert forbidden not in payload


def _diverged_from_bundle(bundle: agent_catalogue.AgentCatalogueBundle, **overrides: object) -> bool:
    content = bundle_content(bundle)
    values: dict[str, object] = dict(content)
    values.update(overrides)
    return agent_content_diverged(
        name=str(values["name"]),
        description=values["description"],
        is_executable=bool(values["is_executable"]),
        prompt_template=str(values["prompt_template"]),
        model_backend_id=values["model_backend_id"],
        input_schema_id=values["input_schema_id"],
        input_schema_version=values["input_schema_version"],
        output_schema_id=values["output_schema_id"],
        output_schema_version=values["output_schema_version"],
        template_id=values["template_id"],
        parameter_schema_id=values["parameter_schema_id"],
        schema_profile=values["schema_profile"],
        agent_commands=values["agent_commands"],
        required_environment_capabilities=values["required_environment_capabilities"],
        connector_type_refs=values["connector_type_refs"],
        checks=values["checks"],
        retry_policy=values["retry_policy"],
        token_budget=values["token_budget"],
        max_input_length=values["max_input_length"],
        prompt_always_visible=bool(values["prompt_always_visible"]),
        source_digest=bundle_digest(bundle),
    )


def test_a_fresh_copy_matches_its_source_digest() -> None:
    bundle = _bundle("persona-specification-implementer")
    assert _diverged_from_bundle(bundle) is False


def test_first_edit_diverges_the_copy_from_its_source() -> None:
    bundle = _bundle("persona-specification-implementer")
    assert _diverged_from_bundle(bundle, prompt_template="A different prompt") is True
    assert _diverged_from_bundle(bundle, is_executable=False) is True
    assert _diverged_from_bundle(bundle, model_backend_id="00000000-0000-0000-0000-000000000099") is True
    assert _diverged_from_bundle(bundle, input_schema_id="00000000-0000-0000-0000-000000000098") is True
    assert _diverged_from_bundle(bundle, retry_policy={"max_retries": 2}) is True


def test_agent_content_diverged_compares_the_response_shape() -> None:
    bundle = _bundle("runtime-repository")
    assert _diverged_from_bundle(bundle) is False
    assert _diverged_from_bundle(bundle, prompt_template="edited") is True


def test_content_digest_is_order_independent_canonical_json() -> None:
    first = content_digest({"b": 2, "a": 1})
    second = content_digest({"a": 1, "b": 2})
    assert first == second
    assert content_digest({"a": 1, "b": 3}) != first


@pytest.mark.asyncio
async def test_create_agent_from_catalogue_bundle_uses_shared_crud_with_provenance() -> None:
    bundle = _bundle("runtime-repository")
    org_id = uuid.uuid4()
    account_id = uuid.uuid4()
    workspace_id = uuid.uuid4()
    returned = SimpleNamespace(id=uuid.uuid4())
    create = AsyncMock(return_value=returned)
    with patch.object(agent_catalogue, "create_agent", create):
        result = await create_agent_from_catalogue_bundle(
            AsyncMock(),
            org_id=org_id,
            workspace_id=workspace_id,
            account_id=account_id,
            bundle=bundle,
        )
    assert result is returned
    create.assert_awaited_once()
    kwargs = create.await_args.kwargs
    assert kwargs["org_id"] == org_id
    assert kwargs["account_id"] == account_id
    assert kwargs["name"] == bundle.name
    assert kwargs["prompt_template"] == bundle.prompt_template
    assert kwargs["description"] == bundle.description
    assert kwargs["agent_commands"] == ["git status --short"]
    assert kwargs["catalogue_source"] == catalogue_source_payload(bundle)
