# Onboarding starter-job safety contract

The shared primitives live in `backend/src/farna/core/onboarding_jobs/`.

## Credential scopes

`validate_credential_scopes` accepts only capabilities declared for the selected
job in `contracts.py`:

- `find-and-fix`: `repository.read`, `contents.write`, `branch.create`,
  `commit.create`, plus `push` and `pr.create` only when `open_pr=True`.
- `review-a-pr`: `pr.review` only.
- `deliver-a-ticket`: `repository.read`, `contents.write`, `branch.create`,
  `commit.create`, plus `push` and `pr.create` only when `open_pr=True`.

Over-scoped credentials raise `CredentialScopeError`. The granted set is never
downgraded. `FORBIDDEN_DELIVERY_SCOPES` names the merge, tag, release, workflow,
Actions, settings, member and secret capabilities that delivery rejects.

## Branch safety

`generate_branch_name` derives a collision-resistant `onboarding/<job>/<hash>`
ref. `assert_not_default_branch`, `assert_clean_start`,
`assert_changed_paths_in_scope`, `assert_no_merge_capability` and
`assert_preserve_on_failure` cover the branch-only write invariants.
`assert_valid_ref_name` rejects `refs/`-prefixed full-ref forms and `HEAD`, so
none can bypass the default-branch comparison.

## Untrusted content and secrets

`data_boundary` wraps repository, pull-request, ticket, comment or commit text
as inert data and neutralises spoofed boundary markers. `redact_secrets` scrubs
token-like values (including quoted JSON keys and bare `ghp_`,
`github_pat_`, `sk-` and `xoxb-` token prefixes). `hash_input` returns a
canonical SHA-256 hash over JSON values; sets are sorted for cross-process
stability and non-JSON types are rejected.

## Idempotency

`operation_key` derives a stable key for `run.create`, `branch.push`,
`pr.create` and `review.post`. `reject_duplicate` raises
`DuplicateOperationError` carrying the existing identifier, so a retry stops
and preserves the branch or PR rather than creating a duplicate.

## Review a PR starter job

`backend/src/farna/core/onboarding_jobs/review_pr.py` implements the
Review a Pull Request starter job. It accepts only the `pr.review` scope
(over-scoped credentials raise `CredentialScopeError`; an absent scope is
refused), verifies the forge declares `post_pull_request_review` through the
common code-source contract (an unsupported forge raises
`UnsupportedCodeSourceCapabilityError`, never a fallback to another provider)
and reads the selected pull request's diff, changed files, relevant file
contents and available checks through `CodeSourceAdapter`.

A review target that is closed raises `ReviewTargetClosedError`, a merged one
raises `ReviewTargetMergedError`, and a private/inaccessible pull request
(`not_found`, `no_access` or `missing_scope` from the code-source contract)
raises `ReviewTargetAccessError`. Generated reviews are validated to require
decision, summary and per-finding severity, file, line and comment.

The `review.post` operation key is derived with `operation_key`, embedded in a
deterministic review-body marker and checked across every page of the forge's
existing pull-request reviews (and the passed `OperationRecord` list) before
posting, so a retry does not post a duplicate review. When posting fails (or
the existing-review check fails) before any side effect, the job returns the
generated review with its findings, diff digest, checks and refusal evidence
with status `generated_not_posted` and the message `review generated, not
posted`, and writes a refusal audit event rather than discarding the review.
When a connector applied one side effect before a later step failed (for
example Approve/Request changes posted but the review body comment did not),
it raises `ConnectorPartialWriteError`; the job preserves the generated review
and reports status `partially_posted` with a `review partially posted: ...`
message and `evidence["posted_id"]` (when a review id is known), never the
false not-posted state. A successful post returns the posted review id, a
provider-appropriate review URL, its evidence and a `REVIEW_RECORDED` audit
event.

## Audit

`build_audit_event` emits frozen `AuditEvent` records for auth, credential
identity and scope, workspace decisions, input hashes, tool calls, changed
paths, commits, PRs, reviews, refusals and recovery. Details are limited to
`ALLOWED_DETAIL_FIELDS`, secrets are redacted, host paths are replaced with
`<host-path>`, and `changed_paths` must be repository-relative.

## Pipeline policy declaration hook

The persisted source is `pipelines.config_json` (optional pipeline config,
empty object by default; migration `0398_pipeline_config_json`). A pipeline
with an `onboarding_job` object is validated fail-closed when created or
updated, and `create_snapshot_from_live_graph` freezes `pipelines.config_json`
verbatim onto `PipelineSnapshot.config_json` so runs evaluate the snapshot's
declaration rather than the live row.

`GraphValidator.validate_definition` accepts `pipeline_config`; the save-time
graph routes pass the pipeline's persisted config and `GraphValidator.validate`
/ `validate_for_run` read the snapshot's `config_json`. A config with an
`onboarding_job` object is parsed by `parse_onboarding_job_policy` and an
invalid or over-scoped declaration produces the blocking
`ONBOARDING_JOB_POLICY_INVALID` validation error. A config without
`onboarding_job` is a no-op and behaves exactly as before; an explicit
`onboarding_job: null`, a non-mapping non-None config, or a non-mapping
declaration is rejected as `invalid_shape` rather than treated as absent
(`None` config itself means no declaration).
