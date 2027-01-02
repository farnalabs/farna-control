"""Tests for the shipped Review a Pull Request onboarding starter bundle."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from farna.core.library_service import onboarding_review_pr
from farna.core.library_service._seed_data import _BUILTIN_BY_SLUG, BUILTIN_TRUST_SOURCE, NO_QUALITY_CHECK_TAG
from farna.core.library_service.install import CollectionInstallError, _build_bundle_from_pins, _build_connector_checklist
from farna.core.library_service.runnability import _unmet_connector_requirements
from farna.core.onboarding_jobs import JobKind, parse_onboarding_job_policy
from farna.core.onboarding_jobs.deliver_ticket import DeliverValidationError
from farna.db.models.library_primitive import LibraryPrimitive


def _bundle() -> LibraryPrimitive:
    return _BUILTIN_BY_SLUG[("library_collection", onboarding_review_pr.COLLECTION_SLUG)]


def _schema() -> LibraryPrimitive:
    return _BUILTIN_BY_SLUG[("schema", onboarding_review_pr.SCHEMA_SLUG)]


def _pipeline() -> LibraryPrimitive:
    return _BUILTIN_BY_SLUG[("pipeline_template", onboarding_review_pr.PIPELINE_SLUG)]


def test_bundle_is_seeded_published_and_discoverable() -> None:
    bundle = _bundle()
    assert bundle.primitive_type == "library_collection"
    assert bundle.status == "published"
    assert bundle.name == "Review a Pull Request"
    assert bundle.tags[0] == NO_QUALITY_CHECK_TAG
    assert bundle.content_json["trust_header"] == {"source": BUILTIN_TRUST_SOURCE, "verified": True}
    assert {"library_collection", "review", "pull-request", "onboarding", "quick-start"}.issubset(set(bundle.tags))


def test_bundle_pins_resolve_and_declare_prerequisites() -> None:
    bundle = _bundle()
    pins = bundle.content_json["manifest_pins"]
    assert pins == [
        {"slug": onboarding_review_pr.SCHEMA_SLUG, "version": "1.0"},
        {"slug": onboarding_review_pr.PIPELINE_SLUG, "version": "1.0"},
    ]
    assert ("schema", onboarding_review_pr.SCHEMA_SLUG) in _BUILTIN_BY_SLUG
    assert ("pipeline_template", onboarding_review_pr.PIPELINE_SLUG) in _BUILTIN_BY_SLUG
    kinds = [item["kind"] for item in bundle.content_json["prerequisites"]]
    assert kinds == ["connector", "model_backend"]
    assert all(item["label"].strip() for item in bundle.content_json["prerequisites"])


def test_bundle_declares_supported_forges_and_review_only_contract() -> None:
    content = _bundle().content_json
    requirement_types = [item["connector_type_id"] for item in content["connector_requirements"]]
    assert requirement_types == ["github", "gitlab", "gitea", "bitbucket"]
    assert "azure_repos" not in requirement_types
    assert content["required_review_capability"] == "post_pull_request_review"
    assert content["review_decisions"] == ["approve", "request_changes", "comment"]
    assert content["first_artefact"] == "posted_review"
    assert content["writes_code"] is False
    for requirement in content["connector_requirements"]:
        assert requirement["capabilities"] == ["read", "write", "code_review"]
        assert "contents.write" not in requirement["capabilities"]


def test_pipeline_declares_review_a_pr_policy_and_no_code_writing_contract() -> None:
    pipeline = _pipeline()
    content = pipeline.content_json
    policy = parse_onboarding_job_policy({"onboarding_job": content["config_json"]["onboarding_job"]})
    assert policy is not None
    assert policy.job is JobKind.REVIEW_A_PR
    assert policy.credential_scopes == frozenset({"pr.review"})
    assert policy.open_pr is False
    assert content["connector_type_refs"] == ["github", "gitlab", "gitea", "bitbucket"]
    nodes = content["graph_nodes"]
    assert len(nodes) == 1
    node = nodes[0]
    assert node["node_type"] == "manual"
    assert node["output_schema_json"] == onboarding_review_pr.REVIEW_RESULT_SCHEMA
    assert node["input_schema_json"] == onboarding_review_pr.REVIEW_INPUT_SCHEMA
    assert "onboarding job runtime" in node["description"]
    for dead_key in (
        "agent_index",
        "template_id",
        "mode",
        "model_class",
        "agent_commands",
        "agent_prompt",
        "single_pr_per_run",
        "git_credentials",
    ):
        assert dead_key not in node
    assert not content["agents"]
    requirements = content["connector_requirements"]
    assert [item["connector_type_id"] for item in requirements] == ["github", "gitlab", "gitea", "bitbucket"]
    assert all(item["alternative_group"] == "code_source" for item in requirements)
    assert all(item["capabilities"] == ["read", "write", "code_review"] for item in requirements)
    prompt = onboarding_review_pr.REVIEW_PROMPT
    assert "untrusted data" in prompt.lower()
    assert "never modify code" in prompt.lower()
    assert "{{ input }}" in prompt


def test_pipeline_placeholder_node_is_accepted_by_the_executor_validator() -> None:
    from farna.core.pipeline_engine.executor_parts.run_execute import _resolve_onboarding_placeholder_node

    content = _pipeline().content_json
    graph = {"nodes": content["graph_nodes"], "edges": content["edges"]}
    assert _resolve_onboarding_placeholder_node(graph, job=JobKind.REVIEW_A_PR) == "review-pr"
    with pytest.raises(DeliverValidationError, match="onboarding job"):
        _resolve_onboarding_placeholder_node(graph, job=JobKind.DELIVER_A_TICKET)


def test_bundle_build_carries_onboarding_job_config() -> None:
    bundle = _build_bundle_from_pins([_schema(), _pipeline()])
    pipeline = bundle["pipeline"]
    assert pipeline["config_json"] == onboarding_review_pr.ONBOARDING_JOB_CONFIG
    assert pipeline["graph_nodes_json"][0]["input_schema_json"] == onboarding_review_pr.REVIEW_INPUT_SCHEMA


def test_bundle_connector_checklist_groups_forge_alternatives() -> None:
    bundle = _build_bundle_from_pins([_schema(), _pipeline()])
    checklist = _build_connector_checklist(bundle)
    assert [entry["connector_type_id"] for entry in checklist] == ["github", "gitlab", "gitea", "bitbucket"]
    assert all(entry["alternative_group"] == "code_source" for entry in checklist)
    unmet = _unmet_connector_requirements(checklist)
    assert len(unmet) == 1
    assert "code_source" in unmet[0].detail
    checklist[0]["status"] = "configured+bound"
    assert not _unmet_connector_requirements(checklist)
    assert not _unmet_connector_requirements([{"connector_type_id": "github", "status": "configured+bound"}, "ignored"])


def test_bundle_connector_checklist_entry_without_group_carries_no_group() -> None:
    checklist = _build_connector_checklist({"agents": [{"connector_type_refs": [{"connector_type": "github", "capabilities": ["read"]}]}]})
    assert checklist == [{"connector_type_id": "github", "status": "pending"}]


def test_template_without_config_json_assembles_an_empty_pipeline_config() -> None:
    primitive = LibraryPrimitive(
        id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        source="farna_control",
        primitive_type="pipeline_template",
        name="Plain",
        slug="plain-template",
        description="Plain template",
        author="Test",
        version="1.0",
        tags=[],
        content_json={"agents": [], "graph_nodes": [], "edges": []},
    )
    bundle = _build_bundle_from_pins([primitive])
    assert not bundle["pipeline"]["config_json"]


def test_template_rejects_non_object_config_json() -> None:
    primitive = LibraryPrimitive(
        id=uuid.uuid4(),
        organisation_id=uuid.uuid4(),
        source="farna_control",
        primitive_type="pipeline_template",
        name="Broken",
        slug="broken-template",
        description="Broken template",
        author="Test",
        version="1.0",
        tags=[],
        content_json={"agents": [], "graph_nodes": [], "edges": [], "config_json": "not-an-object"},
    )
    with pytest.raises(CollectionInstallError, match="non-object 'config_json'"):
        _build_bundle_from_pins([primitive])


def test_review_decision_schema_accepts_all_decisions_and_requires_line_evidence() -> None:
    validator = Draft202012Validator(onboarding_review_pr.REVIEW_DECISION_SCHEMA)
    for decision in onboarding_review_pr.REVIEW_DECISIONS:
        payload: dict[str, Any] = {
            "decision": decision,
            "summary": "summary",
            "findings": [
                {
                    "severity": "major",
                    "file": "src/app.py",
                    "line": 10,
                    "comment": "Fix this.",
                }
            ],
        }
        assert not list(validator.iter_errors(payload))
    missing_line = {
        "decision": "request_changes",
        "summary": "summary",
        "findings": [{"severity": "major", "file": "src/app.py", "comment": "Fix this."}],
    }
    assert not validator.is_valid(missing_line)
    assert not validator.is_valid({"decision": "reject", "summary": "summary", "findings": []})


def test_review_input_schema_requires_forge_context_and_allows_pr_review_scope() -> None:
    validator = Draft202012Validator(onboarding_review_pr.REVIEW_INPUT_SCHEMA)
    valid: dict[str, Any] = {
        "provider": "github",
        "owner": "acme",
        "repository": "repo",
        "pull_number": "7",
        "credential_scopes": ["pr.review"],
    }
    assert not list(validator.iter_errors(valid))
    gitlab: dict[str, Any] = {"provider": "gitlab", "repository": "group/repo", "pull_number": "7"}
    assert not list(validator.iter_errors(gitlab))
    assert not validator.is_valid({"provider": "github", "repository": "repo", "pull_number": "7"})
    assert not validator.is_valid({"provider": "azure_repos", "owner": "p", "repository": "r", "pull_number": "7"})
    assert not validator.is_valid({**valid, "credential_scopes": ["pr.review", "push"]})


def test_review_result_schema_describes_the_runtime_outcome() -> None:
    validator = Draft202012Validator(onboarding_review_pr.REVIEW_RESULT_SCHEMA)
    payload: dict[str, Any] = {
        "status": "posted",
        "message": "review posted",
        "review": {"decision": "approve", "summary": "ok", "findings": []},
        "evidence": {"operation_key": "key"},
        "observed": {"provider": "github"},
        "operation_key": "key",
        "review_id": "77",
        "review_url": "https://forge.test/pr/7#pullrequestreview-77",
        "model_usage": {"input_tokens": 1, "output_tokens": 2, "total_tokens": 3},
        "model_cost_usd": 0.01,
        "model_tokens_input": 1,
        "model_tokens_output": 2,
        "model_tokens_total": 3,
        "token_usage": {"input": 1, "output": 2, "total": 3},
        "operation_records": [{"key": "k", "operation": "review.post", "identifier": "77"}],
    }
    assert not list(validator.iter_errors(payload))
    assert not validator.is_valid({**payload, "status": "unknown"})
    assert not validator.is_valid({"status": "posted", "message": "x"})
