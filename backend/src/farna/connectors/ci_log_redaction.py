"""Per-connector CI log/status redaction at retrieval (ADR 042 open item 1).

ADR 042's open item 1 requires a connector-specific redaction table for the
CI-runner connectors: their returned logs and status payloads are free text
owned by an external CI system, and that text can echo the connector's own
credential, provider tokens, tokenised URLs, JWTs or environment dumps.

This module is the single redaction point applied AT RETRIEVAL, before a CI
result enters run state or persistence. It is not render-time redaction:

* :data:`CI_REDACTION_RULES` is the per-connector table. Every shipped CI
  runner (the seven ADR 042 connectors plus the later-shipped Woodpecker)
  carries a row describing its log/status payloads, the status fields that can
  carry secrets, and its provider-specific redaction rule.
* :func:`redact_ci_text` applies the provider patterns, shared structural
  credential-assignment scrubbing, tokenised-URL scrubbing, the canonical
  secret-value patterns from :mod:`farna.credential_redaction`, and finally
  exact replacement of the connector's own credential values (including
  Basic-auth wire forms supplied by the adapter's ``_credential_values``).
* :func:`redact_ci_run` / :func:`redact_ci_log` return copied dataclasses with
  redacted text fields; the run ``id`` is deliberately preserved because it is
  the polling key the run-id contract depends on.

Unknown / missing profiles fail CLOSED to the generic rule: the canonical
patterns, structural assignments, tokenised URLs and exact connector
credential values still apply, so a future CI adapter cannot silently ship an
unredacted profile. The per-connector unit tests pin every table row.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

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
    status_fields: tuple[str, ...]
    redaction_rule: str
    log_patterns: tuple[re.Pattern[str], ...] = ()


# Provider-specific secret shapes and credential carriers that a CI log can
# echo. Shared canonical shapes (GitHub/GitLab/OpenAI keys, JWTs, private keys,
# connection-string userinfo, Bearer/Basic auth) come from
# ``farna.credential_redaction.mask_secret_values_in_text`` and are applied in
# addition to these connector-specific rules.
_X_ACCESS_TOKEN = re.compile(r"(?i)\bx-access-token:[^\s'\"@]+")
_GITLAB_TOKEN = re.compile(r"\bgl(?:pat|dt|rt|cbt|ptt|ft|soat|imt|agent|sec)-[A-Za-z0-9_-]{8,}")
_CIRCLECI_TOKEN = re.compile(r"\bCCIPAT_[A-Za-z0-9_-]{8,}")
_BUILDKITE_TOKEN = re.compile(r"\bbk(?:ua|a|ag|at)_[A-Za-z0-9_-]{8,}")
_JENKINS_CRUMB = re.compile(r"(?i)\bJenkins-Crumb\s*[:=]\s*[^\s'\"<>]+")
_TEAMCITY_PROPERTY = re.compile(
    r"(?i)\bteamcity[._-][A-Za-z0-9_.-]*(?:token|password|secret|credential)[A-Za-z0-9_.-]*\s*[:=]\s*[^\s'\"<>]+",
)
_AZURE_ACCESS_TOKEN = re.compile(r"(?i)\bSYSTEM_ACCESSTOKEN\b\s*[:=]\s*[^\s'\"<>]+")
_AZURE_PAT = re.compile(r"(?i)\b(?:AZURE|AZDO|AZURE_DEVOPS)[A-Z0-9_]*PAT\b\s*[:=]\s*[^\s'\"<>]+")

# Shared status fields whose free text can carry a secret (URLs with query
# tokens / userinfo, actor names, branch names, timestamps echoed verbatim).
# ``id`` is excluded: it is the run-id contract key used for polling and must
# round-trip unchanged.
CI_RUN_TEXT_FIELDS: tuple[str, ...] = (
    "pipeline_id",
    "url",
    "branch",
    "commit_sha",
    "created_at",
    "updated_at",
    "triggered_by",
)

_STATUS_FIELDS: tuple[str, ...] = CI_RUN_TEXT_FIELDS

CI_REDACTION_RULES: dict[str, CIRedactionRule] = {
    "github_actions_ci": CIRedactionRule(
        connector_id="github_actions_ci",
        label="GitHub Actions",
        log_payload=("Actions log archive text (redirect-followed signed CDN URL), one joined text stream; can echo GITHUB_TOKEN/ACTIONS_RUNTIME_TOKEN JWTs, x-access-token clone URLs, Authorization headers, secrets.* and INPUT_* environment dumps."),
        status_fields=_STATUS_FIELDS,
        redaction_rule=("Redact x-access-token userinfo, tokenised URL query/userinfo, canonical GitHub token/JWT/Bearer/Basic/private-key patterns, credential-named KEY=value or KEY: value assignments, and the connector's exact token value before the CIRun/CIRunLog is returned."),
        log_patterns=(_X_ACCESS_TOKEN,),
    ),
    "gitlab_ci": CIRedactionRule(
        connector_id="gitlab_ci",
        label="GitLab CI",
        log_payload=("Per-job trace text from /projects/:id/jobs/:job/trace (Accept: text/plain), concatenated with job headers; can echo CI_JOB_TOKEN, PRIVATE-TOKEN headers, glpat-/gldt-/glrt-/glcbt-/glptt-/glft- tokens and echoed CI variables."),
        status_fields=_STATUS_FIELDS,
        redaction_rule=("Redact GitLab token prefixes, PRIVATE-TOKEN/Authorization headers via structural credential assignment or canonical patterns, tokenised URL query/userinfo, canonical secret values, and the connector's exact token value before returning the CIRun/CIRunLog."),
        log_patterns=(_GITLAB_TOKEN,),
    ),
    "circleci": CIRedactionRule(
        connector_id="circleci",
        label="CircleCI",
        log_payload=("Per-job output messages from /project/:slug/:job_number/outputs (the message field) framed by workflow/job headers; can echo CIRCLE_TOKEN, Circle-Token headers, CCIPAT_ tokens and environment variables."),
        status_fields=_STATUS_FIELDS,
        redaction_rule=("Redact CircleCI CCIPAT_ tokens, Circle-Token/CIRCLE_TOKEN assignments, tokenised URL query/userinfo, canonical secret values, and the connector's exact token value before returning the CIRun/CIRunLog."),
        log_patterns=(_CIRCLECI_TOKEN,),
    ),
    "buildkite": CIRedactionRule(
        connector_id="buildkite",
        label="Buildkite",
        log_payload=("Job log text from /organizations/:org/pipelines/:slug/builds/:n/jobs/:job/log plus job headers; can echo BUILDKITE_AGENT_TOKEN, Authorization Bearer headers, bkua_/bka_/bkag_/bkat_ tokens and echoed environment variables."),
        status_fields=_STATUS_FIELDS,
        redaction_rule=("Redact Buildkite bk*_ token shapes, Bearer/Authorization and credential-named assignments, tokenised URL query/userinfo, canonical secret values, and the connector's exact token value before returning the CIRun/CIRunLog."),
        log_patterns=(_BUILDKITE_TOKEN,),
    ),
    "jenkins": CIRedactionRule(
        connector_id="jenkins",
        label="Jenkins",
        log_payload=("Console text from /job/:job/:build/consoleText; can echo Authorization: Basic base64(username:token), Jenkins-Crumb values, API tokens in URL query strings (?token=), and JENKINS_* environment dumps."),
        status_fields=_STATUS_FIELDS,
        redaction_rule=("Redact Jenkins-Crumb values, Basic-auth headers (validated base64), tokenised URL query/userinfo, credential-named assignments, canonical secret values, and the connector's exact token and Basic wire forms before returning the CIRun/CIRunLog."),
        log_patterns=(_JENKINS_CRUMB,),
    ),
    "teamcity": CIRedactionRule(
        connector_id="teamcity",
        label="TeamCity",
        log_payload=("Build log text from /app/rest/builds/id:.../text; can echo Authorization: Bearer headers, TeamCity token/password/secret build properties and TEAMCITY_* environment dumps."),
        status_fields=_STATUS_FIELDS,
        redaction_rule=("Redact TeamCity credential property assignments, Bearer/Authorization headers, tokenised URL query/userinfo, canonical secret values, and the connector's exact token value before returning the CIRun/CIRunLog."),
        log_patterns=(_TEAMCITY_PROPERTY,),
    ),
    "azure_pipelines": CIRedactionRule(
        connector_id="azure_pipelines",
        label="Azure Pipelines",
        log_payload=("Per-log content fetched from each log entry URL under /_apis/pipelines/:pipeline/runs/:run/logs, prefixed by log headers; can echo SYSTEM_ACCESSTOKEN JWTs, Authorization: Basic base64(:PAT), AZURE_* environment variables and template parameter values."),
        status_fields=_STATUS_FIELDS,
        redaction_rule=("Redact SYSTEM_ACCESSTOKEN assignments, Basic-auth headers (validated base64), tokenised URL query/userinfo, credential-named assignments, canonical secret values, and the connector's exact token and Basic wire forms before returning the CIRun/CIRunLog."),
        log_patterns=(_AZURE_ACCESS_TOKEN, _AZURE_PAT),
    ),
    "woodpecker": CIRedactionRule(
        connector_id="woodpecker",
        label="Woodpecker",
        log_payload=("Per-step log entries from /repos/:repo_id/logs/:number/:step_id (base64 data decoded into lines); can echo Authorization: Bearer headers, WOODPECKER_TOKEN/DRONE_TOKEN environment variables and forge credentials."),
        status_fields=_STATUS_FIELDS,
        redaction_rule=("Redact Bearer/Authorization headers via canonical patterns, credential-named assignments, tokenised URL query/userinfo, canonical secret values, and the connector's exact token value before returning the CIRun/CIRunLog."),
        log_patterns=(),
    ),
}

_GENERIC_RULE = CIRedactionRule(
    connector_id="generic",
    label="generic CI runner",
    log_payload="Unmapped CI log/status text; fail-closed generic redaction applies.",
    status_fields=_STATUS_FIELDS,
    redaction_rule=("Redact tokenised URL query/userinfo, canonical secret patterns, credential-named assignments and the connector's exact credential values."),
)

#: Fallback profile id used when a CI adapter has no explicit table row.
GENERIC_CI_PROFILE = "generic"

# ``KEY=value`` / ``KEY: value`` assignment whose name is credential-shaped.
# Deliberately excludes bare ``key`` and metadata suffixes (TOKEN_COUNT etc.):
# the match requires the credential word to END the key immediately before the
# separator.
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"""(?ix)
    (?<![A-Za-z0-9_.-])
    (?P<key>["']?[A-Z0-9_.-]*(?:TOKEN|SECRET|PASSWORD|PASSWD|API[_-]?KEY|APIKEY|CREDENTIALS?|PRIVATE[_-]?KEY|ACCESS[_-]?KEY|SIGNING[_-]?KEY|AUTH[_-]?KEY|BEARER|PASSPHRASE))
    (?P<quote>["']?)
    (?P<sep>\s*[:=]\s*)
    (?P<value>"[^"\n]*"|'[^'\n]*'|[^\s,;&]+)
    """
)

# Tokenised URL query parameters and URL userinfo (a PAT used as the username
# often has no ``user:pass@`` colon, so the canonical connection-string pattern
# alone does not catch it).
_URL_SECRET_QUERY = re.compile(
    r"(?i)([?&](?:token|access_token|private_token|api_token|api_key|apikey|pat|auth|secret|key|password|passwd)=)([^&\s'\"<>]+)",
)
_URL_USERINFO = re.compile(r"(?i)([a-z][a-z0-9+.\-]*://)([^\s/@'\"<>]+)@")


def ci_redaction_rule(connector_id: str | None) -> CIRedactionRule:
    """Return the table row for *connector_id*, or the fail-closed generic rule."""
    if connector_id is None:
        return _GENERIC_RULE
    return CI_REDACTION_RULES.get(connector_id, _GENERIC_RULE)


def _redact_credential_assignments(text: str) -> str:
    def _replace(match: re.Match[str]) -> str:
        return f"{match.group('key')}{match.group('quote')}{match.group('sep')}{REDACTED_VALUE}"

    return _CREDENTIAL_ASSIGNMENT.sub(_replace, text)


def _redact_tokenized_urls(text: str) -> str:
    redacted = _URL_SECRET_QUERY.sub(lambda match: f"{match.group(1)}{REDACTED_VALUE}", text)
    return _URL_USERINFO.sub(lambda match: f"{match.group(1)}{REDACTED_VALUE}@", redacted)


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
    if not isinstance(text, str) or not text:
        return text
    rule = ci_redaction_rule(connector_id)
    redacted = text
    for pattern in rule.log_patterns:
        redacted = pattern.sub(REDACTED_VALUE, redacted)
    redacted = _redact_credential_assignments(redacted)
    redacted = _redact_tokenized_urls(redacted)
    redacted = mask_secret_values_in_text(redacted)
    if credential_values:
        redacted = CredentialRedactor(tuple(credential_values)).redact(redacted)
    return redacted


def redact_ci_log(
    connector_id: str | None,
    log: CIRunLog,
    credential_values: Sequence[str] = (),
) -> CIRunLog:
    """Return *log* with every retrieved log line redacted before persistence."""
    redacted_lines = [redact_ci_text(connector_id, line, credential_values) for line in log.lines]
    if redacted_lines == list(log.lines):
        return log
    return replace(log, lines=redacted_lines)


def redact_ci_run(
    connector_id: str | None,
    run: CIRun,
    credential_values: Sequence[str] = (),
) -> CIRun:
    """Return *run* with its free-text status fields redacted.

    ``id``, ``status`` and ``duration_seconds`` are contract values and are
    never rewritten.
    """
    changes: dict[str, str] = {}
    for field in CI_RUN_TEXT_FIELDS:
        value = getattr(run, field, None)
        if not isinstance(value, str) or not value:
            continue
        redacted = redact_ci_text(connector_id, value, credential_values)
        if redacted != value:
            changes[field] = redacted
    if not changes:
        return run
    return replace(
        run,
        pipeline_id=changes.get("pipeline_id", run.pipeline_id),
        url=changes.get("url", run.url),
        branch=changes.get("branch", run.branch),
        commit_sha=changes.get("commit_sha", run.commit_sha),
        created_at=changes.get("created_at", run.created_at),
        updated_at=changes.get("updated_at", run.updated_at),
        triggered_by=changes.get("triggered_by", run.triggered_by),
    )


def redact_ci_runs(
    connector_id: str | None,
    runs: Sequence[CIRun],
    credential_values: Sequence[str] = (),
) -> list[CIRun]:
    """Redact every CIRun in *runs* (used by ``list_runs``)."""
    return [redact_ci_run(connector_id, run, credential_values) for run in runs]


__all__ = [
    "CI_REDACTION_RULES",
    "CI_RUN_TEXT_FIELDS",
    "GENERIC_CI_PROFILE",
    "CIRedactionRule",
    "ci_redaction_rule",
    "redact_ci_log",
    "redact_ci_run",
    "redact_ci_runs",
    "redact_ci_text",
]
