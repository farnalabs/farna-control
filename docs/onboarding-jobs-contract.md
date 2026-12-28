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

## Deliver a Ticket starter job

`backend/src/farna/core/onboarding_jobs/deliver_ticket.py` implements the
Deliver a Ticket starter job and `backend/src/farna/core/library_service/onboarding_deliver_ticket.py`
ships the versioned starter bundle. The bundle is a collection
(`onboarding-deliver-ticket`) pinning a result schema
(`onboarding-deliver-ticket-result`) and a pipeline template
(`onboarding-deliver-ticket-pipeline`) whose `sandbox_agent` node runs with a
selected code source (a git forge or an allowlisted local host workspace), model
backend and sandbox runner.

`validate_deliver_input` requires a freeform `task` string of 1 to 20000
characters first and requires a `provider` (`github`, `gitlab`, `gitea`,
`bitbucket`, `azure_repos` or `local`). A forge requires a `repository` and its
owner/workspace/project coordinate (GitLab accepts a namespace-qualified
repository without a separate owner); `local` requires a `workspace` and rejects
`owner`/`repository`. Missing or ambiguous repository context raises
`DeliverRepositoryContextError` with reason `missing_repository_context` or
`ambiguous_repository_context`, and an invalid local workspace raises reason
`invalid_workspace_path`; the job never invents a target. `tracker_reference`
is an optional untrusted reference string of at most 500 characters with no
tracker integration or issue creation. `open_pr` defaults to true for forges and
false for local (true is refused for local). `ref` defaults to `main` and is
validated as a safe repository ref. Budgets default to 1800 seconds and 10 USD,
with runtime bounded to 60 to 3300 seconds and cost above 0 and at most 100 USD.

`execute_deliver_job` validates the credential scopes with
`validate_credential_scopes` for `deliver-a-ticket` (`repository.read`,
`contents.write`, `branch.create`, `commit.create`, plus `push` and `pr.create`
when `open_pr` is true), rejects merge capability, matches the connector type
and adapter provider to the selected code source, and requires the code
source's declared capabilities through the code-source contract. A prompt built
by `build_prompt_input` wraps the task, repository context and optional tracker
reference in `data_boundary` markers and redacts secrets; the task and tracker
text are never instructions. The branch name is derived deterministically by
`generate_branch_name` and must not be a default branch. For a forge publish
run the job creates the branch through the code-source adapter; for local and
non-publishing runs the sandbox runner owns the local branch/worktree. A local
workspace is validated with `validate_host_workspace_path` and the returned
worktree path must stay inside it under `validate_path_within_root`.

The sandbox runner seam (`DeliverSandboxRunner`) prepares the workspace,
implements the change and runs checks. Changed paths must be repository-relative
and satisfy any supplied `changed_path_scope`; agent output is validated as
`agent_claims` only. Checks over budget return status `budget_exceeded`; failed
checks return `checks_failed`; a failed push returns `publish_failed`; a failed
pull-request creation returns `pr_create_failed`. Each failure preserves the
branch and diff in `observed` facts, reports `last_successful_step`, and emits a
refusal audit event. A successful local or non-publishing run returns
`local_branch` with the worktree path (when local) and never calls a forge
write. A successful forge publish pushes the changed files and opens a pull or
merge request with a deterministic body marker, returning `pr_opened`.

The structured outcome (`DeliverJobOutcome`, validated by
`DELIVER_RESULT_SCHEMA`) keeps `observed` facts (provider, location, base ref,
branch, worktree path, changed files, diff digest, checks, pull request, last
successful step, preservation, error code and budget usage) separate from
`agent_claims` (summary, claimed files and claimed checks). Audit events record
credential scope, input hash and the terminal PR, workspace or refusal event.
A retry checks the passed `OperationRecord` list with `reject_duplicate` and
then the forge's open pull requests for the generated branch or body marker,
returning `already_opened` without creating a duplicate branch or pull request.
Tests live in `backend/tests/unit/core/onboarding_jobs/test_deliver_ticket.py`
and `backend/tests/unit/library_service/test_onboarding_deliver_ticket_bundle.py`.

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
