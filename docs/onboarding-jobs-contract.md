# Onboarding starter-job safety contract

The shared primitives live in `backend/src/farna/core/onboarding_jobs/`.

## Credential scopes

`validate_credential_scopes` accepts only capabilities declared for the selected
job in `contracts.py`:

- `find-and-fix`: `repository.read`, `contents.write`, `branch.create`,
  `commit.create`, plus `push` and `pr.create` only when `open_pr=True`.
- `review-a-pr`: `pr.review` only.
- `deliver-a-ticket`: `repository.read`, `contents.write`, `branch.create`,
  `commit.create`, plus `push` (a forge branch is pushed even when no pull
  request is requested) and `pr.create` only when `open_pr=True`.

Over-scoped credentials raise `CredentialScopeError`. The granted set is never
downgraded. `FORBIDDEN_DELIVERY_SCOPES` names the merge, tag, release, workflow,
Actions, settings, member and secret capabilities that delivery rejects.

`required_credential_scopes_for(job)` names the minimal scopes each job requires
(`repository.read` for find-and-fix and deliver-a-ticket, `pr.review` for
review-a-pr). `required_capabilities_for(job)` names the runner capability
tokens each job requires (`harness:opencodev1`). The runner preflight applies
both contracts server-side, so a caller cannot make a profile pass by omitting
the job's required capabilities or credential scopes.

These values are Farna Control pipeline capability names, not forge token
scopes. The onboarding Source step labels them as pipeline job capabilities and
shows the provider's own forge token scopes (the scopes each connector needs;
the health check verifies granted scopes where the provider exposes them,
otherwise the list is the minimum scopes the connector operations need)
separately in `SourceForgeScopeSummary.vue`.

## Branch safety

`generate_branch_name` derives a collision-resistant `onboarding/<job>/<hash>`
ref. `assert_not_default_branch`, `assert_clean_start`,
`assert_changed_paths_in_scope`, `assert_changed_paths_not_forbidden`,
`assert_no_merge_capability` and `assert_preserve_on_failure` cover the
branch-only write invariants. `assert_valid_ref_name` rejects `refs/`-prefixed
full-ref forms and `HEAD`, so none can bypass the default-branch comparison.
`assert_changed_paths_not_forbidden` always refuses repository workflow files,
CI configuration files, repository settings files and any `.git` metadata path,
even when the caller supplies an empty or wide `changed_path_scope`.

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
(`onboarding-deliver-ticket-pipeline`) whose manual placeholder node is executed by the onboarding job runtime with a selected code source (a git forge or an allowlisted local host run directory), one model backend and the local OS process sandbox for checks.

`validate_deliver_input` requires a freeform `task` string of 1 to 20000
characters first and requires a `provider` (`github`, `gitlab`, `gitea`,
`bitbucket`, `azure_repos` or `local`). A forge requires a `repository` and its
owner/workspace/project coordinate (GitLab accepts a namespace-qualified
repository without a separate owner); `local` requires a `workspace` and rejects
`owner`/`repository`. Missing or ambiguous repository context raises
`DeliverRepositoryContextError` with reason `missing_repository_context` or
`ambiguous_repository_context`, and an invalid local run directory raises reason
`invalid_workspace_path`; the job never invents a target. `tracker_reference`
is an optional untrusted reference string of at most 500 characters. An optional
tracker selection is accepted as the pair `tracker_provider` (a supported
tracker connector type, `linear` or `jira`) and `tracker_issue` (a reference of
at most 200 characters): when supplied and a supported, team-visible active
tracker connector exists in the organisation, the runtime reads the referenced
ticket through that connector and supplies its text as untrusted data; no
issue creation or status write is performed, and a missing or invisible
connector refuses the run. `open_pr` defaults to true for forges and
false for local (true is refused for local). `ref` defaults to `main` and is
validated as a safe repository ref. Budgets default to 1800 seconds and 10 USD,
with runtime bounded to 60 to 3300 seconds and cost above 0 and at most 100 USD.

`execute_deliver_job` validates the credential scopes with
`validate_credential_scopes` for `deliver-a-ticket` (`repository.read`,
`contents.write`, `branch.create`, `commit.create`, plus `push`; and `pr.create`
only when `open_pr` is true), rejects merge capability, rejects scopes beyond
the selected provider's required set, matches the connector type and adapter
provider to the selected code source, and requires the code source's declared
capabilities through the code-source contract (forge runs also declare
`list_branches`, and `list_pull_requests` when opening a pull request, so the
duplicate detection can page through existing branches and requests). A prompt
built by `build_prompt_input` wraps the task, repository context, optional tracker
reference, selected tracker and fetched tracker ticket in `data_boundary`
markers and redacts secrets; the task and tracker text are never instructions.
The branch name is derived deterministically
by `generate_branch_name` and must not be a default branch. For a forge run the
job creates the branch through the code-source adapter; for local runs the
onboarding runtime owns the local branch/worktree. A local run directory must resolve
to a `SelectedWorkspaceFolder` chosen from the organisation's runner run directory
allowlist: `execute_deliver_job` accepts the already-resolved selection as
`selected_workspace`, validates the payload workspace path with
`validate_host_workspace_path`, refuses a read-only allowlisted folder as
`workspace_read_only`, and refuses an existing directory outside the
selected allowlisted folder as `workspace_not_allowlisted`. The returned
worktree path must stay inside it under `validate_path_within_root`.

The `DeliverSandboxRunner` seam prepares the workspace, implements the change
and runs checks. Changed paths must be repository-relative,
must not target workflow/CI-settings or `.git` paths, `changed_files` must match
the supplied `files[].path` set, and the paths must satisfy any supplied
`changed_path_scope`; agent output is validated as `agent_claims` only.
The production runner executes checks through the OS process sandbox
(`ProcessSandbox` with workspace-only file access and network denied, failing
closed when the sandbox executor is unavailable — never an unsandboxed host
fallback), with a scrubbed environment allowlist (no backend secrets or
connector credentials), a bounded command count and command length, prompt
context capped at 50 files and 200 KB, an
executable allowlist (test, lint and type-check runners such as `pytest`,
`python -m pytest`, `ruff check`, `mypy`, package-manager test/lint scripts,
`go test`, `cargo test`, `make test`, `tox`/`nox`), no shell metacharacters or
inline environment assignments, and per-command time bounded by the remaining
job budget; a disallowed command fails validation before any process starts.
The model call is time-bounded, its token usage is costed at the server token
rates for the cost budget, and `duration_seconds` covers workspace preparation
through checks. Checks over budget return status `budget_exceeded`; failed
checks return `checks_failed`; a failed push returns `publish_failed`; a failed
pull-request creation returns `pr_create_failed`. A forge check/budget failure
best-effort pushes the changed files to the dedicated branch before returning so
the branch and diff are preserved. Outcome-level failures (checks, budget and
pull-request creation) report `observed` facts, `last_successful_step` and emit
a refusal audit event; a push failure records `preserved: false`; input,
repository-context, workspace, connector, tracker and model-backend refusals
raise a typed job error before an outcome exists. A
successful local run returns `local_branch` with the worktree path and never
calls a forge write. A successful forge run with `open_pr=false` pushes the
changed files and returns `branch_pushed` with a real `branch.push` record and no
pull request. A successful forge publish pushes the changed files and opens a
pull or merge request with a deterministic body marker, returning `pr_opened`.

The structured outcome (`DeliverJobOutcome`, described by
`DELIVER_RESULT_SCHEMA`) keeps `observed` facts (provider, location, base ref,
branch, worktree path, changed files, diff digest, checks, pull request, last
successful step, preservation, error code and budget usage) separate from
`agent_claims` (summary, claimed files and claimed checks). Audit events record
credential scope, input hash and the terminal PR, workspace or refusal event,
and the production runtime persists each outcome event through the audit logger
(`onboarding_job.<event>` on the run resource).
A retry checks the passed `OperationRecord` list with `reject_duplicate` and
then pages through the forge's open pull requests for the generated branch,
returning `already_opened` without creating a duplicate branch or pull request.
Retries reuse an existing branch (a `branch.push` record or a branch listing
match) rather than creating it again, and a retried publish re-pushes the
current implementation before retrying pull-request creation so the observed
changed files and diff match what is on the branch. Tests live in
`backend/tests/unit/core/onboarding_jobs/test_deliver_ticket.py` and
`backend/tests/unit/library_service/test_onboarding_deliver_ticket_bundle.py`.

The shipped template's manual placeholder node is executed by the onboarding
job runtime (the pipeline `config_json.onboarding_job` policy selects it) and
declares `DELIVER_INPUT_SCHEMA` and `DELIVER_RESULT_SCHEMA` as its input/output
contract; it ships no agent, prompt template, sandbox command or `model_class`.
The runtime resolves one active model backend and records its cost and token
metadata alongside the deterministic job result (`status`, `message`,
`observed`, `agent_claims`, `operation_key`) inside the result schema's optional
model-usage fields. The prompt input is wrapped in `data_boundary` markers with
secrets redacted and spoofed boundary markers neutralised. The static pipeline
policy declares the complete `deliver-a-ticket` scope allowlist as a ceiling and
omits `open_pr`: the runtime grants only the intersection of that declared
ceiling with the selected provider's required scopes and publication mode (a
forge needs `push`, plus `pr.create` only when opening a pull/merge request; a
local run directory needs no forge publish scope), so an operator can narrow the
declared scopes but cannot silently widen them. The collection's code-source
connector requirements share the `code_source` alternative group, so one
configured provider from the group satisfies install readiness. Forge and
tracker connector selection fails closed when no visible active connector exists
and when more than one visible active connector of the required type is
configured, rather than choosing one arbitrarily.

`backend/src/farna/core/onboarding_jobs/deliver_ticket_runtime.py` provides the
production `DeliverSandboxRunner` and entry point
`run_deliver_ticket_onboarding_job`: it resolves the selected allowlisted local
workspace (refusing a read-only folder) and a team-visible forge connector,
reads an optional selected tracker connector in the same team-visible way and
supplies the ticket as untrusted data, materialises forge repository files
(skipping sensitive files such as `.env`, keys and credential files, bounded by
5000 files, 5 MB per file and 200 MB total within the job time budget) into a
temporary workspace, invokes the model backend with a time budget to produce
full-file changes plus agent claims and check commands, commits local branch
changes, runs the allowlisted check commands with a scrubbed environment and
observed exit codes, persists the outcome audit events and calls
`execute_deliver_job`. The
pipeline executor calls it from `RunExecuteMixin._execute_onboarding_job_run`
for a snapshot whose `config_json` declares the `deliver-a-ticket` onboarding
policy, so the deterministic job runs instead of the placeholder node while
pipelines without an onboarding policy are unchanged. Tests live in
`backend/tests/unit/core/onboarding_jobs/test_deliver_ticket.py`,
`backend/tests/unit/core/onboarding_jobs/test_deliver_ticket_runtime.py` and
`backend/tests/unit/library_service/test_onboarding_deliver_ticket_bundle.py`.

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
