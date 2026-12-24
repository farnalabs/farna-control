"""Onboarding job policy declaration parser tests."""

from __future__ import annotations

from typing import ClassVar

import pytest

from farna.core.onboarding_jobs import (
    JobKind,
    OnboardingJobPolicyError,
    parse_onboarding_job_policy,
)
from farna.db.models.pipeline import read_pipeline_config


def test_absent_policy_returns_none() -> None:
    assert parse_onboarding_job_policy(None) is None
    assert parse_onboarding_job_policy({}) is None
    assert parse_onboarding_job_policy({"unrelated": "value"}) is None


def test_read_pipeline_config_reads_declared_and_explicit_attributes() -> None:
    class Model:
        config_json: ClassVar[dict[str, bool]] = {"declared": True}

    class StandIn:
        pass

    standin = StandIn()
    standin.config_json = ["corrupt"]
    assert read_pipeline_config(Model()) == {"declared": True}
    assert read_pipeline_config(standin) == ["corrupt"]
    assert read_pipeline_config(object()) is None


def test_explicit_null_declaration_and_non_mapping_config_are_rejected() -> None:
    with pytest.raises(OnboardingJobPolicyError) as explicit_null:
        parse_onboarding_job_policy({"onboarding_job": None})
    assert explicit_null.value.reason == "invalid_shape"
    with pytest.raises(OnboardingJobPolicyError) as non_mapping:
        parse_onboarding_job_policy(["onboarding_job"])
    assert non_mapping.value.reason == "invalid_shape"


def test_valid_find_and_fix_policy_defaults() -> None:
    policy = parse_onboarding_job_policy({"onboarding_job": {"job": "find-and-fix", "credential_scopes": ["repository.read"]}})
    assert policy is not None
    assert policy.job is JobKind.FIND_AND_FIX
    assert policy.credential_scopes == frozenset({"repository.read"})
    assert policy.default_branch == "main"
    assert not policy.changed_path_scope
    assert policy.open_pr is True


def test_valid_deliver_policy_normalises_path_scope() -> None:
    policy = parse_onboarding_job_policy(
        {
            "onboarding_job": {
                "job": "deliver-a-ticket",
                "credential_scopes": ["repository.read", "contents.write", "branch.create", "commit.create", "push", "pr.create"],
                "default_branch": "develop",
                "changed_path_scope": ["backend/src\\app", "./scripts//run"],
            }
        }
    )
    assert policy is not None
    assert policy.default_branch == "develop"
    assert policy.changed_path_scope == ("backend/src/app", "scripts/run")


def test_valid_review_policy_requires_review_scope_only() -> None:
    policy = parse_onboarding_job_policy({"onboarding_job": {"job": "review-a-pr", "credential_scopes": ["pr.review"]}})
    assert policy is not None
    assert policy.job is JobKind.REVIEW_A_PR
    assert policy.credential_scopes == frozenset({"pr.review"})


def test_find_and_fix_local_only_rejects_pr_scope() -> None:
    with pytest.raises(OnboardingJobPolicyError) as caught:
        parse_onboarding_job_policy(
            {
                "onboarding_job": {
                    "job": "find-and-fix",
                    "credential_scopes": ["repository.read", "pr.create"],
                    "open_pr": False,
                }
            }
        )
    assert caught.value.reason == "credential_scope_exceeded"


def test_invalid_shapes_raise_typed_policy_errors() -> None:
    with pytest.raises(OnboardingJobPolicyError) as caught:
        parse_onboarding_job_policy({"onboarding_job": []})
    assert caught.value.reason == "invalid_shape"
    with pytest.raises(OnboardingJobPolicyError) as unknown:
        parse_onboarding_job_policy({"onboarding_job": {"job": "review-a-pr", "credential_scopes": [], "extra": True}})
    assert unknown.value.reason == "invalid_fields"
    assert "extra" in unknown.value.message
    with pytest.raises(OnboardingJobPolicyError) as mixed:
        parse_onboarding_job_policy({"onboarding_job": {"job": "review-a-pr", "credential_scopes": [], 2: True, "extra": True}})
    assert mixed.value.reason == "invalid_fields"


def test_invalid_job_and_open_pr_raise_typed_errors() -> None:
    with pytest.raises(OnboardingJobPolicyError) as missing:
        parse_onboarding_job_policy({"onboarding_job": {"credential_scopes": []}})
    assert missing.value.reason == "invalid_job"
    with pytest.raises(OnboardingJobPolicyError) as unsupported:
        parse_onboarding_job_policy({"onboarding_job": {"job": "merge-everything", "credential_scopes": []}})
    assert unsupported.value.reason == "invalid_job"
    with pytest.raises(OnboardingJobPolicyError) as bad_open:
        parse_onboarding_job_policy({"onboarding_job": {"job": "review-a-pr", "credential_scopes": ["pr.review"], "open_pr": "yes"}})
    assert bad_open.value.reason == "invalid_open_pr"


def test_invalid_credential_scopes_raise_typed_errors() -> None:
    for scopes in ("pr.review", [1], None):
        with pytest.raises(OnboardingJobPolicyError) as caught:
            parse_onboarding_job_policy({"onboarding_job": {"job": "review-a-pr", "credential_scopes": scopes}})
        assert caught.value.reason == "invalid_credential_scopes"
    with pytest.raises(OnboardingJobPolicyError) as exceeded:
        parse_onboarding_job_policy({"onboarding_job": {"job": "review-a-pr", "credential_scopes": ["pr.review", "merge"]}})
    assert exceeded.value.reason == "credential_scope_exceeded"


def test_invalid_default_branch_raises_typed_errors() -> None:
    with pytest.raises(OnboardingJobPolicyError) as bad_type:
        parse_onboarding_job_policy({"onboarding_job": {"job": "review-a-pr", "credential_scopes": [], "default_branch": 1}})
    assert bad_type.value.reason == "invalid_default_branch"
    with pytest.raises(OnboardingJobPolicyError) as unsafe:
        parse_onboarding_job_policy({"onboarding_job": {"job": "review-a-pr", "credential_scopes": [], "default_branch": "bad..main"}})
    assert unsafe.value.reason == "invalid_default_branch"


def test_invalid_changed_path_scope_raises_typed_errors() -> None:
    with pytest.raises(OnboardingJobPolicyError) as not_list:
        parse_onboarding_job_policy({"onboarding_job": {"job": "review-a-pr", "credential_scopes": [], "changed_path_scope": "src"}})
    assert not_list.value.reason == "invalid_path_scope"
    for bad in ("", "   ", "/abs", "../escape", "C:/windows", ".", "~", "~/.ssh"):
        with pytest.raises(OnboardingJobPolicyError) as caught:
            parse_onboarding_job_policy({"onboarding_job": {"job": "review-a-pr", "credential_scopes": [], "changed_path_scope": [bad]}})
        assert caught.value.reason == "invalid_path_scope"
    with pytest.raises(OnboardingJobPolicyError) as not_string:
        parse_onboarding_job_policy({"onboarding_job": {"job": "review-a-pr", "credential_scopes": [], "changed_path_scope": [1]}})
    assert not_string.value.reason == "invalid_path_scope"
