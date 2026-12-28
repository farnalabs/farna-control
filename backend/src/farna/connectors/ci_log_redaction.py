"""Per-connector CI log/status redaction at retrieval (ADR 042 open item 1).

Applies the per-connector redaction table and shared secret patterns at the
retrieval boundary, before CI output can enter run state or persistence.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from farna.connectors.security import CredentialRedactor
from farna.credential_redaction import REDACTED_VALUE, mask_secret_values_in_text

if TYPE_CHECKING:
    from farna.connectors.base import CIRun, CIRunLog


@dataclass(frozen=True)
class CIRedactionRule:
    """One row of the per-connector CI redaction table."""

    connector_id: str
    label: str
    log_payload: str
    redaction_rule: str
    log_patterns: tuple[re.Pattern[str], ...] = ()


_X_ACCESS_TOKEN = re.compile(r"(?i)\bx-access-token:[^\s'\"@]+")
_GITLAB_TOKEN = re.compile(r"\bgl(?:pat|dt|rt|cbt|ptt|ft|soat|imt|agent|sec)-[A-Za-z0-9_-]{8,}")
_CIRCLECI_TOKEN = re.compile(r"\bCCIPAT_[A-Za-z0-9_-]{8,}")
_BUILDKITE_TOKEN = re.compile(r"\bbk(?:ua|a|ag|at)_[A-Za-z0-9_-]{8,}")
_JENKINS_CRUMB = re.compile(r"(?i)\bJenkins-Crumb\s*[:=]\s*[^\s'\"<>]+")
_TEAMCITY_PROPERTY = re.compile(
    r"(?i)\b(?P<key>teamcity[._-][A-Z0-9_.-]{1,64})\s*[:=]\s*(?P<value>[^\s'\"<>]+)",
)
_TEAMCITY_CREDENTIAL_MARKERS = ("token", "password", "secret", "credential")
_AZURE_ACCESS_TOKEN = re.compile(r"(?i)\bSYSTEM_ACCESSTOKEN\b\s*[:=]\s*[^\s'\"<>]+")
_AZURE_PAT = re.compile(r"(?i)\b(?:AZURE|AZDO|AZURE_DEVOPS)[A-Z0-9_]*PAT\b\s*[:=]\s*[^\s'\"<>]+")

CI_RUN_TEXT_FIELDS: tuple[str, ...] = (
    "pipeline_id",
    "url",
    "branch",
    "commit_sha",
    "created_at",
    "updated_at",
    "triggered_by",
)

CI_REDACTION_RULES: dict[str, CIRedactionRule] = {
    "github_actions_ci": CIRedactionRule(
        connector_id="github_actions_ci",
        label="GitHub Actions",
        log_payload=("Actions log archive text (redirect-followed signed CDN URL), one joined text stream; can echo GITHUB_TOKEN/ACTIONS_RUNTIME_TOKEN JWTs, x-access-token clone URLs, Authorization headers, secrets.* and INPUT_* environment dumps."),
        redaction_rule=("Redact x-access-token userinfo, tokenised URL query/userinfo, canonical GitHub token/JWT/Bearer/Basic/private-key patterns, credential-named KEY=value or KEY: value assignments, and the connector's exact token value before the CIRun/CIRunLog is returned."),
        log_patterns=(_X_ACCESS_TOKEN,),
    ),
    "gitlab_ci": CIRedactionRule(
        connector_id="gitlab_ci",
        label="GitLab CI",
        log_payload=("Per-job trace text from /projects/:id/jobs/:job/trace (Accept: text/plain), concatenated with job headers; can echo CI_JOB_TOKEN, PRIVATE-TOKEN headers, glpat-/gldt-/glrt-/glcbt-/glptt-/glft- tokens and echoed CI variables."),
        redaction_rule=("Redact GitLab token prefixes, PRIVATE-TOKEN/Authorization headers via structural credential assignment or canonical patterns, tokenised URL query/userinfo, canonical secret values, and the connector's exact token value before returning the CIRun/CIRunLog."),
        log_patterns=(_GITLAB_TOKEN,),
    ),
    "circleci": CIRedactionRule(
        connector_id="circleci",
        label="CircleCI",
        log_payload=("Per-job output messages from /project/:slug/:job_number/outputs (the message field) framed by workflow/job headers; can echo CIRCLE_TOKEN, Circle-Token headers, CCIPAT_ tokens and environment variables."),
        redaction_rule=("Redact CircleCI CCIPAT_ tokens, Circle-Token/CIRCLE_TOKEN assignments, tokenised URL query/userinfo, canonical secret values, and the connector's exact token value before returning the CIRun/CIRunLog."),
        log_patterns=(_CIRCLECI_TOKEN,),
    ),
    "buildkite": CIRedactionRule(
        connector_id="buildkite",
        label="Buildkite",
        log_payload=("Job log text from /organizations/:org/pipelines/:slug/builds/:n/jobs/:job/log plus job headers; can echo BUILDKITE_AGENT_TOKEN, Authorization Bearer headers, bkua_/bka_/bkag_/bkat_ tokens and echoed environment variables."),
        redaction_rule=("Redact Buildkite bk*_ token shapes, Bearer/Authorization and credential-named assignments, tokenised URL query/userinfo, canonical secret values, and the connector's exact token value before returning the CIRun/CIRunLog."),
        log_patterns=(_BUILDKITE_TOKEN,),
    ),
    "jenkins": CIRedactionRule(
        connector_id="jenkins",
        label="Jenkins",
        log_payload=("Console text from /job/:job/:build/consoleText; can echo Authorization: Basic base64(username:token), Jenkins-Crumb values, API tokens in URL query strings (?token=), and JENKINS_* environment dumps."),
        redaction_rule=("Redact Jenkins-Crumb values, Basic-auth headers (validated base64), tokenised URL query/userinfo, credential-named assignments, canonical secret values, and the connector's exact token and Basic wire forms before returning the CIRun/CIRunLog."),
        log_patterns=(_JENKINS_CRUMB,),
    ),
    "teamcity": CIRedactionRule(
        connector_id="teamcity",
        label="TeamCity",
        log_payload=("Build log text from /app/rest/builds/id:.../text; can echo Authorization: Bearer headers, TeamCity token/password/secret build properties and TEAMCITY_* environment dumps."),
        redaction_rule=("Redact TeamCity credential property assignments, Bearer/Authorization headers, tokenised URL query/userinfo, canonical secret values, and the connector's exact token value before returning the CIRun/CIRunLog."),
        log_patterns=(),
    ),
    "azure_pipelines": CIRedactionRule(
        connector_id="azure_pipelines",
        label="Azure Pipelines",
        log_payload=("Per-log content fetched from each log entry URL under /_apis/pipelines/:pipeline/runs/:run/logs, prefixed by log headers; can echo SYSTEM_ACCESSTOKEN JWTs, Authorization: Basic base64(:PAT), AZURE_* environment variables and template parameter values."),
        redaction_rule=("Redact SYSTEM_ACCESSTOKEN assignments, Basic-auth headers (validated base64), tokenised URL query/userinfo, credential-named assignments, canonical secret values, and the connector's exact token and Basic wire forms before returning the CIRun/CIRunLog."),
        log_patterns=(_AZURE_ACCESS_TOKEN, _AZURE_PAT),
    ),
    "woodpecker": CIRedactionRule(
        connector_id="woodpecker",
        label="Woodpecker",
        log_payload=("Per-step log entries from /repos/:repo_id/logs/:number/:step_id (base64 data decoded into lines); can echo Authorization: Bearer headers, WOODPECKER_TOKEN/DRONE_TOKEN environment variables and forge credentials."),
        redaction_rule=("Redact Bearer/Authorization headers via canonical patterns, credential-named assignments, tokenised URL query/userinfo, canonical secret values, and the connector's exact token value before returning the CIRun/CIRunLog."),
        log_patterns=(),
    ),
}

_GENERIC_RULE = CIRedactionRule(
    connector_id="generic",
    label="generic CI runner",
    log_payload="Unmapped CI log/status text; fail-closed generic redaction applies.",
    redaction_rule=("Redact every known CI provider token shape, tokenised URL query/userinfo, canonical secret patterns, credential-named assignments and the connector's exact credential values."),
    log_patterns=(
        _X_ACCESS_TOKEN,
        _GITLAB_TOKEN,
        _CIRCLECI_TOKEN,
        _BUILDKITE_TOKEN,
        _JENKINS_CRUMB,
        _AZURE_ACCESS_TOKEN,
        _AZURE_PAT,
    ),
)

_PRIVATE_KEY_BEGIN = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")
_PRIVATE_KEY_END = re.compile(r"-----END (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")

GENERIC_CI_PROFILE = "generic"

_CREDENTIAL_KEY_SUFFIXES: tuple[str, ...] = (
    "TOKEN",
    "SECRET",
    "SECRET_KEY",
    "SECRET-KEY",
    "SECRETKEY",
    "PASSWORD",
    "PASSWD",
    "API_KEY",
    "API-KEY",
    "APIKEY",
    "CREDENTIAL",
    "CREDENTIALS",
    "PRIVATE_KEY",
    "PRIVATE-KEY",
    "PRIVATEKEY",
    "ACCESS_KEY",
    "ACCESS-KEY",
    "ACCESSKEY",
    "SIGNING_KEY",
    "SIGNING-KEY",
    "SIGNINGKEY",
    "AUTH_KEY",
    "AUTH-KEY",
    "AUTHKEY",
    "ENCRYPTION_KEY",
    "ENCRYPTION-KEY",
    "ENCRYPTIONKEY",
    "MASTER_KEY",
    "MASTER-KEY",
    "MASTERKEY",
    "BEARER",
    "PASSPHRASE",
)

_CREDENTIAL_ASSIGNMENT = re.compile(
    r"""(?ix)
    (?<![A-Z0-9_.-])
    (?P<key>["']?[A-Z0-9_.-]{1,128})
    (?P<quote>["']?)
    (?P<sep>\s*[:=]\s*)
    (?P<value>(?P<vq>["']).*?(?P=vq)|[^\s,;&]+)
    """
)

_URL_SECRET_QUERY = re.compile(
    r"(?i)([?&](?:token|access_token|private_token|api_token|api_key|apikey|pat|auth|secret|key|password|passwd)=)([^&\s'\"<>]+)",
)
_URL_USERINFO = re.compile(r"(?i)([a-z][a-z0-9+.\-]*://)([^\s/@'\"<>]+)@")


def ci_redaction_rule(connector_id: str | None) -> CIRedactionRule:
    """Return the table row for *connector_id*, or the fail-closed generic rule."""
    if connector_id is None:
        return _GENERIC_RULE
    return CI_REDACTION_RULES.get(connector_id, _GENERIC_RULE)


def _is_credential_key(key: str) -> bool:
    normalized = key.strip("\"'").upper()
    return normalized.endswith(_CREDENTIAL_KEY_SUFFIXES)


def _redact_credential_assignments(text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        if not _is_credential_key(match.group("key")):
            return match.group(0)
        return f"{match.group('key')}{match.group('quote')}{match.group('sep')}{REDACTED_VALUE}"

    return _CREDENTIAL_ASSIGNMENT.sub(_replace, text)


def _redact_teamcity_properties(text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        key = match.group("key")
        if not any(marker in key.lower() for marker in _TEAMCITY_CREDENTIAL_MARKERS):
            return match.group(0)
        return f"{key}={REDACTED_VALUE}"

    return _TEAMCITY_PROPERTY.sub(_replace, text)


def _redact_tokenized_urls(text: str) -> str:
    redacted = _URL_SECRET_QUERY.sub(lambda match: f"{match.group(1)}{REDACTED_VALUE}", text)
    return _URL_USERINFO.sub(lambda match: f"{match.group(1)}{REDACTED_VALUE}@", redacted)


def _redact_ci_text(
    connector_id: str | None,
    text: str,
    redactor: CredentialRedactor | None,
) -> str:
    if not isinstance(text, str) or not text:
        return text
    rule = ci_redaction_rule(connector_id)
    redacted = text
    for pattern in rule.log_patterns:
        redacted = pattern.sub(REDACTED_VALUE, redacted)
    redacted = _redact_teamcity_properties(redacted)
    redacted = _redact_credential_assignments(redacted)
    redacted = _redact_tokenized_urls(redacted)
    redacted = mask_secret_values_in_text(redacted)
    if redactor is not None:
        redacted = redactor.redact(redacted)
    return redacted


def _credential_redactor(credential_values: Sequence[str]) -> CredentialRedactor | None:
    if not credential_values:
        return None
    return CredentialRedactor(tuple(credential_values))


def redact_ci_text(
    connector_id: str | None,
    text: str,
    credential_values: Sequence[str] = (),
) -> str:
    """Redact secrets from one retrieved CI text value.

    Applies, in order: the connector's provider-specific patterns, the shared
    structural credential-assignment scrub, tokenised-URL query/userinfo scrub,
    the canonical secret-value patterns, and exact replacement of the
    connector's own credential values.
    """
    return _redact_ci_text(connector_id, text, _credential_redactor(credential_values))


def redact_ci_lines(
    connector_id: str | None,
    lines: Sequence[str],
    credential_values: Sequence[str] = (),
) -> list[str]:
    """Redact every line of a retrieved CI log before any cursor slicing."""
    redactor = _credential_redactor(credential_values)
    redacted_lines: list[str] = []
    in_private_key = False
    for line in lines:
        if in_private_key:
            redacted_lines.append(REDACTED_VALUE)
            if _PRIVATE_KEY_END.search(line):
                in_private_key = False
            continue
        redacted = _redact_ci_text(connector_id, line, redactor)
        if _PRIVATE_KEY_BEGIN.search(line) and not _PRIVATE_KEY_END.search(line):
            in_private_key = True
        redacted_lines.append(redacted)
    return redacted_lines


def redact_ci_log(
    connector_id: str | None,
    log: CIRunLog,
    credential_values: Sequence[str] = (),
) -> CIRunLog:
    """Return *log* with every retrieved log line redacted before persistence."""
    from farna.connectors.base import CIRunLog as CIRunLogType

    redacted_lines = redact_ci_lines(connector_id, log.lines, credential_values)
    if redacted_lines == list(log.lines):
        return log
    return CIRunLogType(
        run_id=log.run_id,
        lines=redacted_lines,
        next_cursor=log.next_cursor,
        truncated=log.truncated,
    )


def redact_ci_run(
    connector_id: str | None,
    run: CIRun,
    credential_values: Sequence[str] = (),
) -> CIRun:
    """Return *run* with its free-text status fields redacted.

    ``id``, ``status`` and ``duration_seconds`` are contract values and are
    never rewritten.
    """
    redactor = _credential_redactor(credential_values)
    changes: dict[str, str] = {}
    for field in CI_RUN_TEXT_FIELDS:
        value = getattr(run, field, None)
        if not isinstance(value, str) or not value:
            continue
        redacted = _redact_ci_text(connector_id, value, redactor)
        if redacted != value:
            changes[field] = redacted
    if not changes:
        return run
    from farna.connectors.base import CIRun as CIRunType

    return CIRunType(
        id=run.id,
        pipeline_id=changes.get("pipeline_id", run.pipeline_id),
        status=run.status,
        url=changes.get("url", run.url),
        branch=changes.get("branch", run.branch),
        commit_sha=changes.get("commit_sha", run.commit_sha),
        created_at=changes.get("created_at", run.created_at),
        updated_at=changes.get("updated_at", run.updated_at),
        duration_seconds=run.duration_seconds,
        triggered_by=changes.get("triggered_by", run.triggered_by),
    )


def redact_ci_runs(
    connector_id: str | None,
    runs: Sequence[CIRun],
    credential_values: Sequence[str] = (),
) -> list[CIRun]:
    """Redact every CIRun in *runs* (used by ``list_runs``)."""
    return [redact_ci_run(connector_id, run, credential_values) for run in runs]


def _redact_ci_payload(
    connector_id: str | None,
    value: Any,
    redactor: CredentialRedactor | None,
) -> Any:
    if isinstance(value, str):
        return _redact_ci_text(connector_id, value, redactor)
    if isinstance(value, dict):
        redacted: dict[Any, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and _is_credential_key(key):
                redacted[key] = REDACTED_VALUE
            else:
                redacted[key] = _redact_ci_payload(connector_id, item, redactor)
        return redacted
    if isinstance(value, list):
        return [_redact_ci_payload(connector_id, item, redactor) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_ci_payload(connector_id, item, redactor) for item in value)
    return value


def redact_ci_payload(
    connector_id: str | None,
    payload: Any,
    credential_values: Sequence[str] = (),
) -> Any:
    """Recursively redact string values in retrieved payloads (``query()`` records)."""
    return _redact_ci_payload(connector_id, payload, _credential_redactor(credential_values))


__all__ = [
    "CI_REDACTION_RULES",
    "CI_RUN_TEXT_FIELDS",
    "GENERIC_CI_PROFILE",
    "CIRedactionRule",
    "ci_redaction_rule",
    "redact_ci_lines",
    "redact_ci_log",
    "redact_ci_payload",
    "redact_ci_run",
    "redact_ci_runs",
    "redact_ci_text",
]
