from __future__ import annotations

import base64
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from opentelemetry.sdk.trace import TracerProvider

from farna.connectors.azure_pipelines import AzurePipelinesConnector
from farna.connectors.base import CIRun, CIRunLog, CIRunStatus, ConnectorQuery, ConnectorResult, HealthResult
from farna.connectors.buildkite import BuildkiteConnector
from farna.connectors.ci_log_redaction import (
    CI_REDACTION_RULES,
    GENERIC_CI_PROFILE,
    ci_redaction_rule,
    redact_ci_log,
    redact_ci_payload,
    redact_ci_run,
    redact_ci_runs,
    redact_ci_text,
)
from farna.connectors.ci_runner import GitHubActionsCIRunner, GitLabCIRunner, WoodpeckerCIRunner
from farna.connectors.ci_runner.base import CIRunnerBase
from farna.connectors.circleci import CircleCIConnector
from farna.connectors.jenkins import JenkinsConnector
from farna.connectors.teamcity import TeamCityConnector
from farna.core.connector_hub import _TracedConnector
from farna.core.pipeline_engine.node_connector_seam import _run_connector_dispatch
from farna.db.crud.run_node_outputs import _sanitise_and_scrub_jsonb

_CONNECTOR_TOKEN = "ci-seed-connector-token-7f3a9c2e1b8d4a60"
_ASSIGNMENT_SECRET = "ci-seed-assignment-secret-9d8c7b6a5f4e3d2c"
_URL_SECRET = "ci-seed-url-password-1122334455667788"
_PRIVATE_KEY_BODY = "ci-seed-private-key-body-9988776655443322"

_GITHUB_TOKEN_SHAPE = "ghs_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0"
_GITLAB_TOKEN_SHAPE = "glpat-AbCdEfGhIjKlMnOpQrStUvWx1234"
_CIRCLECI_TOKEN_SHAPE = "CCIPAT_AbCdEfGhIjKlMnOpQrStUvWxYz0123456789AbCd"
_BUILDKITE_TOKEN_SHAPE = "bkua_AbCdEfGhIjKlMnOpQrStUvWxYz012345"
_AZURE_JWT_SHAPE = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJzZWVkIn0.ci-seed-jwt-signature"
_JENKINS_CRUMB_SECRET = "ci-seed-jenkins-crumb-445566778899aabb"

_CONNECTOR_TOKEN_BYTES = base64.b64encode(f"admin:{_CONNECTOR_TOKEN}".encode()).decode()
_AZURE_TOKEN_BYTES = base64.b64encode(f":{_CONNECTOR_TOKEN}".encode()).decode()


@dataclass(frozen=True)
class _Case:
    name: str
    connector: Any
    run_id: str
    provider_secret: str
    register_logs: Callable[[], None]
    register_status: Callable[[], None]
    extra_secrets: tuple[str, ...] = ()


def _seeded_log_lines(provider_line: str) -> str:
    return "\n".join(
        [
            "starting build",
            f"echo connector token {_CONNECTOR_TOKEN}",
            f"MY_API_KEY={_ASSIGNMENT_SECRET}",
            f"clone https://user:{_URL_SECRET}@ci.example.com/repo.git",
            "-----BEGIN OPENSSH PRIVATE KEY-----",
            _PRIVATE_KEY_BODY,
            "-----END OPENSSH PRIVATE KEY-----",
            provider_line,
            "build finished",
        ]
    )


def _github_connector() -> GitHubActionsCIRunner:
    return GitHubActionsCIRunner(token=_CONNECTOR_TOKEN)


def _register_github_logs() -> None:
    respx.get("https://api.github.com/repos/owner/repo/actions/runs/12345/logs").mock(
        return_value=httpx.Response(200, text=_seeded_log_lines(f"token={_GITHUB_TOKEN_SHAPE}")),
    )


def _register_github_status() -> None:
    respx.get("https://api.github.com/repos/owner/repo/actions/runs/12345").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 12345,
                "workflow_id": "ci.yml",
                "status": "completed",
                "conclusion": "success",
                "html_url": f"https://github.com/owner/repo/actions/runs/12345?token={_URL_SECRET}",
                "head_branch": "main",
                "head_sha": "abc123",
                "actor": {"login": _CONNECTOR_TOKEN},
                "created_at": "2026-01-01T00:00:00Z",
                "updated_at": "2026-01-01T00:05:00Z",
            },
        ),
    )


def _gitlab_connector() -> GitLabCIRunner:
    return GitLabCIRunner(token=_CONNECTOR_TOKEN)


def _register_gitlab_logs() -> None:
    respx.get("https://gitlab.com/api/v4/projects/12345/pipelines/678/jobs").mock(
        return_value=httpx.Response(200, json=[{"id": 11, "name": "test"}]),
    )
    respx.get("https://gitlab.com/api/v4/projects/12345/jobs/11/trace").mock(
        return_value=httpx.Response(200, text=_seeded_log_lines(f"PRIVATE-TOKEN: {_GITLAB_TOKEN_SHAPE}")),
    )


def _register_gitlab_status() -> None:
    respx.get("https://gitlab.com/api/v4/projects/12345/pipelines/678").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 678,
                "project_id": 12345,
                "status": "success",
                "web_url": f"https://gitlab.com/p/12345/-/pipelines/678?private_token={_URL_SECRET}",
                "ref": "main",
                "sha": "abc123",
                "user": {"username": _CONNECTOR_TOKEN},
            },
        ),
    )


def _circleci_connector() -> CircleCIConnector:
    return CircleCIConnector(token=_CONNECTOR_TOKEN)


def _register_circleci_logs() -> None:
    respx.get("https://circleci.com/api/v2/pipeline/pipe-uuid-123/workflow").mock(
        return_value=httpx.Response(200, json={"items": [{"id": "wf-uuid-1", "name": "build"}]}),
    )
    respx.get("https://circleci.com/api/v2/workflow/wf-uuid-1/job").mock(
        return_value=httpx.Response(
            200,
            json={"items": [{"id": "job-1", "job_number": 1, "name": "test", "project_slug": "gh/owner/repo"}]},
        ),
    )
    respx.get("https://circleci.com/api/v2/project/gh/owner/repo/1/outputs").mock(
        return_value=httpx.Response(
            200,
            json={"items": [{"message": _seeded_log_lines(f"Circle-Token: {_CIRCLECI_TOKEN_SHAPE}")}]},
        ),
    )


def _register_circleci_status() -> None:
    respx.get("https://circleci.com/api/v2/pipeline/pipe-uuid-123").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "pipe-uuid-123",
                "number": 42,
                "project_slug": "gh/owner/repo",
                "state": "success",
                "trigger": {"actor": {"login": _CONNECTOR_TOKEN}},
                "vcs": {"branch": _CONNECTOR_TOKEN, "revision": "abc123"},
            },
        ),
    )


def _buildkite_connector() -> BuildkiteConnector:
    return BuildkiteConnector(token=_CONNECTOR_TOKEN)


def _register_buildkite_logs() -> None:
    respx.get("https://api.buildkite.com/v2/organizations/my-org/pipelines/my-pipeline/builds/42/jobs").mock(
        return_value=httpx.Response(200, json=[{"id": "job-1", "name": "build"}]),
    )
    respx.get("https://api.buildkite.com/v2/organizations/my-org/pipelines/my-pipeline/builds/42/jobs/job-1/log").mock(
        return_value=httpx.Response(200, text=_seeded_log_lines(f"Bearer {_BUILDKITE_TOKEN_SHAPE}")),
    )


def _register_buildkite_status() -> None:
    respx.get("https://api.buildkite.com/v2/organizations/my-org/pipelines/my-pipeline/builds/42").mock(
        return_value=httpx.Response(
            200,
            json={
                "number": 42,
                "pipeline": {"slug": "my-pipeline"},
                "state": "passed",
                "web_url": f"https://buildkite.com/my-org/my-pipeline/builds/42?token={_URL_SECRET}",
                "branch": "main",
                "commit": "abc123",
                "created_at": "2026-01-01T00:00:00Z",
                "creator": {"name": _CONNECTOR_TOKEN},
            },
        ),
    )


def _jenkins_connector() -> JenkinsConnector:
    return JenkinsConnector(username="admin", token=_CONNECTOR_TOKEN, base_url="http://jenkins.example.com")


def _register_jenkins_logs() -> None:
    respx.get("http://jenkins.example.com/job/my-job/42/consoleText").mock(
        return_value=httpx.Response(
            200,
            text=_seeded_log_lines(
                f"Authorization: Basic {_CONNECTOR_TOKEN_BYTES}\nJenkins-Crumb: {_JENKINS_CRUMB_SECRET}",
            ),
        ),
    )


def _register_jenkins_status() -> None:
    respx.get("http://jenkins.example.com/job/my-job/42/api/json").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": "42",
                "result": "SUCCESS",
                "url": f"http://jenkins.example.com/job/my-job/42/?token={_URL_SECRET}",
                "fullDisplayName": _CONNECTOR_TOKEN,
                "timestamp": 1700000000000,
                "duration": 120000,
            },
        ),
    )


def _teamcity_connector() -> TeamCityConnector:
    return TeamCityConnector(token=_CONNECTOR_TOKEN, base_url="http://teamcity.example.com")


def _register_teamcity_logs() -> None:
    respx.get("http://teamcity.example.com/app/rest/builds/id:42/text").mock(
        return_value=httpx.Response(200, text=_seeded_log_lines(f"Authorization: Bearer {_CONNECTOR_TOKEN}")),
    )


def _register_teamcity_status() -> None:
    respx.get("http://teamcity.example.com/app/rest/builds/id:42").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 42,
                "state": "finished",
                "status": "SUCCESS",
                "buildType": {"buildTypeId": "MyBuild", "id": "MyBuild"},
                "href": f"/app/rest/builds/id:42?token={_URL_SECRET}",
                "branchName": _CONNECTOR_TOKEN,
                "startDate": "2024-07-01T12:00:00+0000",
                "finishDate": "2024-07-01T12:05:00+0000",
                "duration": 300000,
            },
        ),
    )


def _azure_connector() -> AzurePipelinesConnector:
    return AzurePipelinesConnector(token=_CONNECTOR_TOKEN, organization="myorg", project="myproject")


def _register_azure_logs() -> None:
    respx.get("https://dev.azure.com/myorg/myproject/_apis/pipelines/1/runs/101/logs").mock(
        return_value=httpx.Response(
            200,
            json={
                "value": [
                    {
                        "id": 1,
                        "name": "Job 1",
                        "url": "https://dev.azure.com/myorg/myproject/_apis/pipelines/1/runs/101/logs/1",
                    }
                ]
            },
        ),
    )
    respx.get("https://dev.azure.com/myorg/myproject/_apis/pipelines/1/runs/101/logs/1").mock(
        return_value=httpx.Response(
            200,
            text=_seeded_log_lines(
                f"Authorization: Basic {_AZURE_TOKEN_BYTES}\nSYSTEM_ACCESSTOKEN={_AZURE_JWT_SHAPE}",
            ),
        ),
    )


def _register_azure_status() -> None:
    respx.get("https://dev.azure.com/myorg/myproject/_apis/pipelines/1/runs/101").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 101,
                "pipeline": {"id": 1},
                "state": "completed",
                "result": "succeeded",
                "_links": {"web": {"href": f"https://dev.azure.com/myorg/myproject/_build/results?buildId=101&token={_URL_SECRET}"}},
                "templateParameters": {"triggeredBy": _CONNECTOR_TOKEN},
                "createdDate": "2026-01-01T00:00:00Z",
            },
        ),
    )


def _woodpecker_connector() -> WoodpeckerCIRunner:
    return WoodpeckerCIRunner(token=_CONNECTOR_TOKEN, base_url="https://ci.example.com")


def _register_woodpecker_logs() -> None:
    respx.get("https://ci.example.com/api/repos/lookup/acme/widget").mock(
        return_value=httpx.Response(200, json={"id": 7, "default_branch": "main"}),
    )
    respx.get("https://ci.example.com/api/repos/7/pipelines/42").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 42,
                "number": 42,
                "status": "success",
                "workflows": [
                    {"id": 1, "name": "build", "children": [{"id": 11, "name": "build"}]},
                ],
            },
        ),
    )
    log_entries = [{"line": index, "data": base64.b64encode(line.encode()).decode(), "type": 0} for index, line in enumerate(_seeded_log_lines(f"Authorization: Bearer {_CONNECTOR_TOKEN}").splitlines(), start=1)]
    respx.get("https://ci.example.com/api/repos/7/logs/42/11").mock(
        return_value=httpx.Response(200, json=log_entries),
    )


def _register_woodpecker_status() -> None:
    respx.get("https://ci.example.com/api/repos/lookup/acme/widget").mock(
        return_value=httpx.Response(200, json={"id": 7, "default_branch": "main"}),
    )
    respx.get("https://ci.example.com/api/repos/7/pipelines/42").mock(
        return_value=httpx.Response(
            200,
            json={
                "id": 42,
                "number": 42,
                "status": "success",
                "branch": _CONNECTOR_TOKEN,
                "commit": "abc123",
                "author": _CONNECTOR_TOKEN,
                "created": 1700000000,
                "updated": 1700000060,
            },
        ),
    )


_CASES: tuple[_Case, ...] = (
    _Case("github-actions", _github_connector(), "owner/repo/12345", _GITHUB_TOKEN_SHAPE, _register_github_logs, _register_github_status),
    _Case("gitlab-ci", _gitlab_connector(), "12345/678", _GITLAB_TOKEN_SHAPE, _register_gitlab_logs, _register_gitlab_status),
    _Case("circleci", _circleci_connector(), "pipe-uuid-123", _CIRCLECI_TOKEN_SHAPE, _register_circleci_logs, _register_circleci_status),
    _Case("buildkite", _buildkite_connector(), "my-org/my-pipeline/42", _BUILDKITE_TOKEN_SHAPE, _register_buildkite_logs, _register_buildkite_status),
    _Case("jenkins", _jenkins_connector(), "my-job/42", _JENKINS_CRUMB_SECRET, _register_jenkins_logs, _register_jenkins_status, (_CONNECTOR_TOKEN_BYTES,)),
    _Case("teamcity", _teamcity_connector(), "42", _CONNECTOR_TOKEN, _register_teamcity_logs, _register_teamcity_status),
    _Case("azure-pipelines", _azure_connector(), "1/101", _AZURE_JWT_SHAPE, _register_azure_logs, _register_azure_status, (_AZURE_TOKEN_BYTES,)),
    _Case("woodpecker", _woodpecker_connector(), "acme/widget/42", _CONNECTOR_TOKEN, _register_woodpecker_logs, _register_woodpecker_status),
)

_CASE_IDS = [case.name for case in _CASES]


def _assert_secrets_absent(text: str, case: _Case) -> None:
    secrets = {
        "connector-token": _CONNECTOR_TOKEN,
        "assignment-secret": _ASSIGNMENT_SECRET,
        "url-secret": _URL_SECRET,
        "private-key-body": _PRIVATE_KEY_BODY,
        "provider-shape": case.provider_secret,
    }
    for label, secret in secrets.items():
        assert secret, f"empty secret for {case.name}/{label}"
        assert secret not in text, f"{case.name}: {label} survived in {text!r}"
    for extra in case.extra_secrets:
        assert extra not in text, f"{case.name}: extra secret {extra!r} survived in {text!r}"


@pytest.mark.parametrize("case", _CASES, ids=_CASE_IDS)
@respx.mock
async def test_seeded_secret_in_retrieved_log_does_not_reach_persistence(case: _Case) -> None:
    case.register_logs()

    logs = await case.connector.get_run_logs(case.run_id)
    retrieved_text = "\n".join(logs.lines)
    _assert_secrets_absent(retrieved_text, case)

    dispatch_state = await _run_connector_dispatch(
        case.connector,
        resource="logs",
        filters={},
        data={"run_id": case.run_id},
        dispatch_action="get_run_logs",
    )
    persisted, _illegal_changed, _credential_changed = _sanitise_and_scrub_jsonb(dispatch_state)
    persisted_text = json.dumps(persisted, sort_keys=True)
    _assert_secrets_absent(persisted_text, case)


@pytest.mark.parametrize(
    ("case", "cursor"),
    [(_CASES[0], "5"), (_CASES[4], "5"), (_CASES[5], "5"), (_CASES[7], "6")],
    ids=["github-actions", "jenkins", "teamcity", "woodpecker"],
)
@respx.mock
async def test_cursor_starting_inside_private_key_block_stays_redacted(case: _Case, cursor: str) -> None:
    case.register_logs()

    logs = await case.connector.get_run_logs(case.run_id, cursor=cursor)
    text = "\n".join(logs.lines)
    assert logs.lines
    assert _PRIVATE_KEY_BODY not in text
    assert "OPENSSH PRIVATE KEY" not in text


@pytest.mark.parametrize("case", _CASES, ids=_CASE_IDS)
@respx.mock
async def test_seeded_secret_in_retrieved_status_does_not_reach_persistence(case: _Case) -> None:
    case.register_status()

    run = await case.connector.get_run_status(case.run_id)
    fields_text = json.dumps(
        {
            "id": run.id,
            "pipeline_id": run.pipeline_id,
            "url": run.url,
            "branch": run.branch,
            "commit_sha": run.commit_sha,
            "created_at": run.created_at,
            "updated_at": run.updated_at,
            "triggered_by": run.triggered_by,
        },
        sort_keys=True,
    )
    for secret in (_CONNECTOR_TOKEN, _URL_SECRET):
        assert secret not in fields_text, f"{case.name}: status secret survived in {fields_text!r}"

    dispatch_state = await _run_connector_dispatch(
        case.connector,
        resource="status",
        filters={},
        data={"run_id": case.run_id},
        dispatch_action="get_run_status",
    )
    persisted, _illegal_changed, _credential_changed = _sanitise_and_scrub_jsonb(dispatch_state)
    persisted_text = json.dumps(persisted, sort_keys=True)
    for secret in (_CONNECTOR_TOKEN, _URL_SECRET):
        assert secret not in persisted_text, f"{case.name}: status secret survived persistence: {persisted_text!r}"


_SEVEN_ADR042_CONNECTORS = (
    "github_actions_ci",
    "gitlab_ci",
    "circleci",
    "buildkite",
    "jenkins",
    "teamcity",
    "azure_pipelines",
)

_CONNECTOR_PROFILES: tuple[tuple[Any, str], ...] = (
    (_github_connector, "github_actions_ci"),
    (_gitlab_connector, "gitlab_ci"),
    (_circleci_connector, "circleci"),
    (_buildkite_connector, "buildkite"),
    (_jenkins_connector, "jenkins"),
    (_teamcity_connector, "teamcity"),
    (_azure_connector, "azure_pipelines"),
    (_woodpecker_connector, "woodpecker"),
)


def test_redaction_table_covers_every_shipped_ci_runner_connector() -> None:
    for connector_id in (*_SEVEN_ADR042_CONNECTORS, "woodpecker"):
        assert connector_id in CI_REDACTION_RULES
        rule = CI_REDACTION_RULES[connector_id]
        assert rule.connector_id == connector_id
        assert rule.label
        assert rule.log_payload
        assert rule.redaction_rule
    for factory, connector_id in _CONNECTOR_PROFILES:
        connector = factory()
        assert connector.ci_redaction_profile == connector_id
        assert ci_redaction_rule(connector_id) is CI_REDACTION_RULES[connector_id]


def test_unknown_or_missing_profile_fails_closed_to_generic_rule() -> None:
    assert ci_redaction_rule(None).connector_id == GENERIC_CI_PROFILE
    assert ci_redaction_rule("unmapped-future-ci") is ci_redaction_rule(None)
    secret = "generic-arbitrary-secret-5566778899"
    text = f"MY_API_KEY={secret} https://user:{secret}@host.example/p?token={secret} CCIPAT_unmapped-provider-shape-1234"
    redacted = redact_ci_text("unmapped-future-ci", text)
    assert secret not in redacted
    assert "CCIPAT_unmapped-provider-shape-1234" not in redacted


def test_doc_table_lists_every_connector_rule() -> None:
    doc_path = Path(__file__).resolve().parents[4] / "docs" / "architecture" / "ci-connector-log-redaction.md"
    doc = doc_path.read_text(encoding="utf-8")
    for connector_id, rule in CI_REDACTION_RULES.items():
        assert connector_id in doc, f"redaction doc is missing table row {connector_id}"
        assert rule.label in doc, f"redaction doc is missing label {rule.label}"


def test_redact_ci_text_handles_empty_input_and_short_credentials() -> None:
    assert not redact_ci_text("github_actions_ci", "")
    assert redact_ci_text("github_actions_ci", "ab", ("ab",)) == "ab"


def test_structural_credential_and_tokenized_url_redaction() -> None:
    text = (
        "MY_API_KEY=assignment-secret-123456 "
        "GITHUB_TOKEN: token-value-abcdef "
        "SECRET_KEY=secret-key-value-111 "
        "ENCRYPTION_KEY=encryption-key-value-222 "
        "MASTER_KEY=master-key-value-333 "
        "TOKEN_COUNT=5 COMPAT=1 "
        "build_url=https://user:pass-secret@host.example/repo.git "
        "plain=https://token-secret@host.example/repo "
        "call=https://host.example/build?token=query-secret&buildId=42"
    )
    redacted = redact_ci_text("github_actions_ci", text)
    for secret in (
        "assignment-secret-123456",
        "token-value-abcdef",
        "secret-key-value-111",
        "encryption-key-value-222",
        "master-key-value-333",
        "pass-secret",
        "token-secret",
        "query-secret",
    ):
        assert secret not in redacted
    assert "TOKEN_COUNT=5" in redacted
    assert "COMPAT=1" in redacted
    assert "buildId=42" in redacted
    assert redact_ci_text("teamcity", "teamcity.build.id=42") == "teamcity.build.id=42"


def test_credential_assignment_quoted_values_preserve_exact_redaction() -> None:
    cases = [
        ('DB_PASSWORD="it\'s secret"', "DB_PASSWORD=[REDACTED]"),
        ("API_TOKEN='say \"hi\" now'", "API_TOKEN=[REDACTED]"),
        ('MY_SECRET=""', "MY_SECRET=[REDACTED]"),
        ("MY_SECRET=''", "MY_SECRET=[REDACTED]"),
        ('MY_SECRET="unterminated', "MY_SECRET=[REDACTED]"),
        ("MY_SECRET=\"abc def'", "MY_SECRET=[REDACTED] def'"),
        ("MY_SECRET=\"abc\" MY_TOKEN='x y'", "MY_SECRET=[REDACTED] MY_TOKEN=[REDACTED]"),
        ('MY_SECRET="line1\nline2"', 'MY_SECRET=[REDACTED]\nline2"'),
    ]
    for raw, expected in cases:
        assert redact_ci_text("generic", raw) == expected


@pytest.mark.parametrize(
    ("connector_id", "line", "secret"),
    [
        ("github_actions_ci", "git clone https://x-access-token:xaccess-secret-111@github.com/o/r", "xaccess-secret-111"),
        ("gitlab_ci", "leaked gldt-gitlab-deploy-secret-222 token", "gldt-gitlab-deploy-secret-222"),
        ("circleci", "CCIPAT_circleci-shape-secret-333", "CCIPAT_circleci-shape-secret-333"),
        ("buildkite", "bkua_buildkite-shape-secret-444", "bkua_buildkite-shape-secret-444"),
        ("jenkins", "Jenkins-Crumb: jenkins-crumb-secret-555", "jenkins-crumb-secret-555"),
        ("teamcity", "teamcity.auth.token=teamcity-property-secret-666", "teamcity-property-secret-666"),
        ("azure_pipelines", "SYSTEM_ACCESSTOKEN=azure-access-secret-777 AZURE_DEVOPS_EXT_PAT=azure-pat-secret-778", "azure-pat-secret-778"),
        ("woodpecker", "Authorization: Bearer woodpecker-bearer-secret-888", "woodpecker-bearer-secret-888"),
    ],
    ids=[
        "github_actions_ci",
        "gitlab_ci",
        "circleci",
        "buildkite",
        "jenkins",
        "teamcity",
        "azure_pipelines",
        "woodpecker",
    ],
)
def test_provider_specific_pattern_redacts_without_credential_values(connector_id: str, line: str, secret: str) -> None:
    redacted = redact_ci_text(connector_id, line)
    assert secret not in redacted


def test_multiline_private_key_in_log_is_redacted() -> None:
    single_line_key = f"-----BEGIN PRIVATE KEY-----{_PRIVATE_KEY_BODY}-----END PRIVATE KEY-----"
    log = CIRunLog(
        run_id="r-1",
        lines=[
            "before",
            "-----BEGIN OPENSSH PRIVATE KEY-----",
            _PRIVATE_KEY_BODY,
            "-----END OPENSSH PRIVATE KEY-----",
            single_line_key,
            "after",
        ],
    )
    redacted = redact_ci_log("github_actions_ci", log)
    text = "\n".join(redacted.lines)
    assert _PRIVATE_KEY_BODY not in text
    assert "BEGIN OPENSSH PRIVATE KEY" not in text
    assert "END OPENSSH PRIVATE KEY" not in text
    assert "BEGIN PRIVATE KEY" not in text
    assert redacted.lines[0] == "before"
    assert redacted.lines[-1] == "after"


def test_redact_ci_log_and_run_preserve_clean_objects() -> None:
    clean_log = CIRunLog(run_id="r-1", lines=["build ok"], next_cursor="1", truncated=True)
    assert redact_ci_log("github_actions_ci", clean_log) is clean_log
    dirty_log = CIRunLog(run_id="r-1", lines=[f"leak {_CONNECTOR_TOKEN}"], next_cursor=None)
    redacted_log = redact_ci_log("github_actions_ci", dirty_log, (_CONNECTOR_TOKEN,))
    assert redacted_log is not dirty_log
    assert _CONNECTOR_TOKEN not in "\n".join(redacted_log.lines)
    assert redacted_log.run_id == "r-1"

    clean_run = CIRun(id="run-1", pipeline_id="p", status=CIRunStatus.SUCCESS, url="https://ci.example/1", branch="main")
    assert redact_ci_run("github_actions_ci", clean_run) is clean_run
    dirty_run = CIRun(
        id="run-1",
        pipeline_id="p",
        status=CIRunStatus.SUCCESS,
        url=f"https://ci.example/1?token={_URL_SECRET}",
        triggered_by=_CONNECTOR_TOKEN,
        branch="",
    )
    redacted_run = redact_ci_run("github_actions_ci", dirty_run, (_CONNECTOR_TOKEN,))
    assert redacted_run is not dirty_run
    assert redacted_run.id == "run-1"
    assert redacted_run.status == CIRunStatus.SUCCESS
    assert _URL_SECRET not in redacted_run.url
    assert _CONNECTOR_TOKEN not in redacted_run.triggered_by
    assert not redact_ci_runs("github_actions_ci", [])
    redacted_runs = redact_ci_runs("github_actions_ci", [clean_run, dirty_run], (_CONNECTOR_TOKEN,))
    assert redacted_runs[0] is clean_run
    assert redacted_runs[1] is not dirty_run


class _RawCIConnector(CIRunnerBase):
    ci_redaction_profile = "github_actions_ci"

    def __init__(self, token: str) -> None:
        self._token = token

    def _credential_values(self) -> tuple[str, ...]:
        return (self._token,)

    async def health_check(self) -> HealthResult:
        return HealthResult(ok=True)

    async def query(self, q: ConnectorQuery) -> ConnectorResult:
        return ConnectorResult(records=[{"token": self._token, "url": f"https://ci.example/?token={_URL_SECRET}"}])

    async def trigger_run(self, pipeline_id: str, branch: str = "", variables: dict[str, str] | None = None) -> CIRun:
        return CIRun(id="run-1", pipeline_id=pipeline_id, status=CIRunStatus.QUEUED, url=f"https://ci.example/?token={_URL_SECRET}")

    async def get_run_status(self, run_id: str) -> CIRun:
        return CIRun(id=run_id, pipeline_id="p", status=CIRunStatus.SUCCESS, triggered_by=self._token)

    async def get_run_logs(self, run_id: str, cursor: str | None = None) -> CIRunLog:
        return CIRunLog(run_id=run_id, lines=[f"echo {self._token}"])

    async def list_runs(self, pipeline_id: str | None = None, status: CIRunStatus | None = None, limit: int = 20) -> list[CIRun]:
        return [CIRun(id="run-1", pipeline_id="p", status=CIRunStatus.SUCCESS, url=f"https://ci.example/?token={_URL_SECRET}")]


async def test_traced_hub_boundary_redacts_even_when_inner_connector_forgets() -> None:
    tracer = TracerProvider().get_tracer("test-ci-redaction")
    traced = _TracedConnector(_RawCIConnector(_CONNECTOR_TOKEN), tracer=tracer)

    logs = await traced.get_run_logs("r-1")
    assert _CONNECTOR_TOKEN not in "\n".join(logs.lines)
    status = await traced.get_run_status("r-1")
    assert _CONNECTOR_TOKEN not in status.triggered_by
    runs = await traced.list_runs("p")
    assert all(_URL_SECRET not in run.url for run in runs)
    triggered = await traced.trigger_run("p")
    assert _URL_SECRET not in triggered.url
    queried = await traced.query(ConnectorQuery(resource="records"))
    assert _CONNECTOR_TOKEN not in json.dumps(queried.records)
    assert _URL_SECRET not in json.dumps(queried.records)


def test_redact_ci_payload_handles_containers_and_scalars() -> None:
    payload = {
        "id": 7,
        "enabled": True,
        "note": f"Bearer {_CONNECTOR_TOKEN}",
        "MY_SECRET_KEY": "plain-secret-value",
        "nested": ({"lines": [f"echo {_CONNECTOR_TOKEN}", 42]},),
    }
    redacted = redact_ci_payload("github_actions_ci", payload, (_CONNECTOR_TOKEN,))
    assert redacted["id"] == 7
    assert redacted["enabled"] is True
    assert "plain-secret-value" not in json.dumps(redacted)
    assert _CONNECTOR_TOKEN not in json.dumps(redacted)
    assert isinstance(redacted["nested"], tuple)


@respx.mock
async def test_query_results_are_redacted_for_every_ci_query_adapter() -> None:
    secret = "ci-query-secret-value-778899aabb"
    respx.get("https://dev.azure.com/myorg/myproject/_apis/pipelines/1/runs").mock(
        return_value=httpx.Response(
            200,
            json={
                "value": [
                    {
                        "id": 101,
                        "templateParameters": {
                            "triggeredBy": _CONNECTOR_TOKEN,
                            "MY_SECRET_KEY": secret,
                            "nested": {"items": [f"Bearer {_CONNECTOR_TOKEN}", 5]},
                        },
                    }
                ],
                "count": 1,
            },
        ),
    )
    respx.get("https://api.buildkite.com/v2/organizations/my-org/pipelines/my-pipeline/builds").mock(
        return_value=httpx.Response(200, json=[{"number": 42, "creator": {"name": _CONNECTOR_TOKEN}, "env": {"BUILDKITE_TOKEN": secret}}]),
    )
    respx.get("http://jenkins.example.com/api/json").mock(
        return_value=httpx.Response(200, json={"jobs": [{"name": _CONNECTOR_TOKEN, "url": f"http://jenkins.example.com/job/x/?token={secret}"}]}),
    )
    respx.get("http://teamcity.example.com/app/rest/projects").mock(
        return_value=httpx.Response(200, json={"project": [{"id": _CONNECTOR_TOKEN, "secretKey": secret}]}),
    )
    respx.get("https://circleci.com/api/v2/project/gh/owner/repo/pipeline").mock(
        return_value=httpx.Response(
            200,
            json={"items": [{"id": _CONNECTOR_TOKEN, "parameters": {"accessToken": secret}}], "next_page_token": None},
        ),
    )

    results = [
        await _azure_connector().query(ConnectorQuery(resource="runs", filters={"pipeline_id": "1"})),
        await _buildkite_connector().query(
            ConnectorQuery(resource="builds", filters={"organization": "my-org", "pipeline": "my-pipeline"}),
        ),
        await _jenkins_connector().query(ConnectorQuery(resource="jobs")),
        await _teamcity_connector().query(ConnectorQuery(resource="projects")),
        await _circleci_connector().query(ConnectorQuery(resource="pipelines", filters={"slug": "gh/owner/repo"})),
    ]
    for result in results:
        dumped = json.dumps(result.records, sort_keys=True)
        assert _CONNECTOR_TOKEN not in dumped
        assert secret not in dumped
