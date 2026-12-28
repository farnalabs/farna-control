# CI connector log and status redaction (FAR-1147)

Owner: Security (Sage). Status: implemented. Tracking: FAR-1147, ADR 042 open item 1.

This document records the per-connector redaction table for the shipped CI-runner
connectors and the exposure gate that closes ADR 042 open item 1. The implementation
is `backend/src/farna/connectors/ci_log_redaction.py`, wired into each CI adapter's
retrieval methods and re-applied at the `_TracedConnector` hub boundary in
`backend/src/farna/core/connector_hub/__init__.py`. The per-connector proof is
`backend/tests/unit/connectors/test_ci_log_redaction.py`.

## ADR 042 tension and the exposure gate

ADR 042 open item 1 states that a connector-specific redaction table is needed before
the CI connectors ship. The seven CI-runner connectors shipped in FAR-1141 ahead of
that table. The resolution is recorded here because the ADR file itself lives outside
this repository (`Repos/devtools/adr/042-governed-run-contract.md`); the ADR owner
should amend it to reference this document.

The exposure gate is the retrieval boundary, before the returned log or status enters
run state or persistence. Redaction is not deferred to render time:

- Every shipped CI runner calls `_redact_retrieved_log` / `_redact_retrieved_run` /
  `_redact_retrieved_runs` (or `_redact_retrieved_lines` before cursor slicing) before
  returning a `CIRunLog` or `CIRun`, and every CI `query()` adapter routes its records
  through `_redact_retrieved_result` / `redact_ci_payload` before returning a
  `ConnectorResult`; the `_TracedConnector` proxy calls the same helpers again for both
  retrieval and `query()` so a future or third-party adapter that forgets them still
  cannot pass raw secrets into the dispatch node state.
- The run `id` is deliberately not redacted: it is the run-id contract key that
  `get_run_status` / `get_run_logs` consume for polling.
- Every adapter redacts the complete retrieved log before applying cursor slicing
  (GitHub Actions, Jenkins, TeamCity and Woodpecker), so a cursor page that starts
  inside a multi-line private-key block cannot expose the key body. The GitHub Actions
  adapter therefore fetches the complete log archive without an upstream `start_line`
  parameter, redacts it, and only then slices locally; when a cursor is at or past the
  end of the redacted log it returns `next_cursor=None`.
- An unknown or missing `ci_redaction_profile` fails closed to the generic rule
  (every known provider token shape, canonical secret patterns, structural credential
  assignments, tokenised URLs and the connector's exact credential values still apply).
  Each adapter declares its profile row explicitly, and the table test pins every shipped
  row.
- No separate feature flag or connector block is introduced: the retrieval boundary is
  the gate, and `backend/tests/unit/connectors/test_ci_log_redaction.py` proves per
  connector that a seeded secret in the retrieved log or status payload is absent from
  the persisted node-output payload.

## Shared redaction layers

`redact_ci_text` applies, in order:

1. Connector-specific provider patterns (the table below).
2. Structural credential assignments, `KEY=value` and `KEY: value`, whose key ends in a
   credential word such as `TOKEN`, `SECRET`, `SECRET_KEY`, `PASSWORD`, `API_KEY`,
   `APIKEY`, `CREDENTIAL`, `PRIVATE_KEY`, `ACCESS_KEY`, `SIGNING_KEY`, `AUTH_KEY`,
   `ENCRYPTION_KEY`, `MASTER_KEY`, `BEARER`, `PASSPHRASE` (metadata suffixes such as
   `TOKEN_COUNT` are left intact).
3. Tokenised URL query parameters (`?token=`, `?access_token=`, `?private_token=`,
   `?api_key=`, `?pat=` and siblings) and URL userinfo (`scheme://userinfo@host`),
   preserving non-secret query parameters.
4. Canonical secret-value patterns from `backend/src/farna/credential_redaction.py`
   (`mask_secret_values_in_text`): GitHub/GitLab/OpenAI-style keys, JWTs, private-key
   blocks, connection-string userinfo, Bearer and validated Basic auth.
5. Exact replacement of the connector's own `_credential_values()` (including Basic-auth
   wire forms supplied by Jenkins and Azure Pipelines), which catches arbitrary
   self-hosted tokens that match no public prefix.

## Per-connector redaction table

| Connector id | Connector | Log and status payload | Status fields that can carry secrets | Redaction rule |
|---|---|---|---|---|
| `github_actions_ci` | GitHub Actions | Actions log archive text (redirect-followed signed CDN URL), one joined text stream; can echo `GITHUB_TOKEN`/`ACTIONS_RUNTIME_TOKEN` JWTs, `x-access-token` clone URLs, Authorization headers, `secrets.*` and `INPUT_*` environment dumps. | `pipeline_id`, `url`, `branch`, `commit_sha`, `created_at`, `updated_at`, `triggered_by` | Redact `x-access-token` userinfo, tokenised URL query/userinfo, canonical GitHub token/JWT/Bearer/Basic/private-key patterns, credential-named assignments, and the connector's exact token value. |
| `gitlab_ci` | GitLab CI | Per-job trace text from `/projects/:id/jobs/:job/trace` (`Accept: text/plain`), concatenated with job headers; can echo `CI_JOB_TOKEN`, `PRIVATE-TOKEN` headers, `glpat-`/`gldt-`/`glrt-`/`glcbt-`/`glptt-`/`glft-` tokens and echoed CI variables. | `pipeline_id`, `url`, `branch`, `commit_sha`, `created_at`, `updated_at`, `triggered_by` | Redact GitLab token prefixes, `PRIVATE-TOKEN`/Authorization headers via structural assignment or canonical patterns, tokenised URLs, canonical secret values, and the connector's exact token value. |
| `circleci` | CircleCI | Per-job output messages from `/project/:slug/:job_number/outputs` (`message` field) framed by workflow/job headers; can echo `CIRCLE_TOKEN`, `Circle-Token` headers, `CCIPAT_` tokens and environment variables. | `pipeline_id`, `url`, `branch`, `commit_sha`, `created_at`, `updated_at`, `triggered_by` | Redact `CCIPAT_` tokens, `Circle-Token`/`CIRCLE_TOKEN` assignments, tokenised URLs, canonical secret values, and the connector's exact token value. |
| `buildkite` | Buildkite | Job log text from `/organizations/:org/pipelines/:slug/builds/:n/jobs/:job/log` plus job headers; can echo `BUILDKITE_AGENT_TOKEN`, Authorization Bearer headers, `bkua_`/`bka_`/`bkag_`/`bkat_` tokens and echoed environment variables. | `pipeline_id`, `url`, `branch`, `commit_sha`, `created_at`, `updated_at`, `triggered_by` | Redact Buildkite `bk*_` token shapes, Bearer/Authorization and credential-named assignments, tokenised URLs, canonical secret values, and the connector's exact token value. |
| `jenkins` | Jenkins | Console text from `/job/:job/:build/consoleText`; can echo `Authorization: Basic` base64(`username:token`), `Jenkins-Crumb` values, API tokens in URL query strings (`?token=`), and `JENKINS_*` environment dumps. | `pipeline_id`, `url`, `branch`, `commit_sha`, `created_at`, `updated_at`, `triggered_by` | Redact `Jenkins-Crumb` values, validated Basic-auth headers, tokenised URLs, credential-named assignments, canonical secret values, and the connector's exact token and Basic wire forms. |
| `teamcity` | TeamCity | Build log text from `/app/rest/builds/id:.../text`; can echo `Authorization: Bearer` headers, TeamCity token/password/secret build properties and `TEAMCITY_*` environment dumps. | `pipeline_id`, `url`, `branch`, `commit_sha`, `created_at`, `updated_at`, `triggered_by` | Redact TeamCity credential property assignments, Bearer/Authorization headers, tokenised URLs, canonical secret values, and the connector's exact token value. |
| `azure_pipelines` | Azure Pipelines | Per-log content fetched from each log entry URL under `/_apis/pipelines/:pipeline/runs/:run/logs`, prefixed by log headers; can echo `SYSTEM_ACCESSTOKEN` JWTs, `Authorization: Basic` base64(`:PAT`), `AZURE_*_PAT` values, `AZURE_*` environment variables and template parameter values. | `pipeline_id`, `url`, `branch`, `commit_sha`, `created_at`, `updated_at`, `triggered_by` | Redact `SYSTEM_ACCESSTOKEN` and `AZURE_*_PAT` assignments, validated Basic-auth headers, tokenised URLs, credential-named assignments, canonical secret values, and the connector's exact token and Basic wire forms. |
| `woodpecker` | Woodpecker | Per-step log entries from `/repos/:repo_id/logs/:number/:step_id` (base64 data decoded into lines); can echo `Authorization: Bearer` headers, `WOODPECKER_TOKEN`/`DRONE_TOKEN` environment variables and forge credentials. | `pipeline_id`, `url`, `branch`, `commit_sha`, `created_at`, `updated_at`, `triggered_by` | Redact Bearer/Authorization headers via canonical patterns, credential-named assignments, tokenised URLs, canonical secret values, and the connector's exact token value. |

Woodpecker is the eighth shipped CI-runner connector and is covered by the same table
and per-connector test as the seven ADR 042 connectors.

## Related code and tests

- `backend/src/farna/connectors/ci_log_redaction.py` - table and redaction helpers.
- `backend/src/farna/connectors/base.py` - `ci_redaction_profile` and retrieval helpers.
- `backend/src/farna/core/connector_hub/__init__.py` - `_TracedConnector` boundary
  redaction for `trigger_run`, `get_run_status`, `get_run_logs`, `list_runs` and `query`.
- `backend/tests/unit/connectors/test_ci_log_redaction.py` - per-connector secret
  containment and table/doc proofs.
