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

## Review a PR starter job

`backend/src/farna/core/onboarding_jobs/review_pr.py` implements the
Review a Pull Request starter job. It accepts only the `pr.review` scope
(over-scoped credentials raise `CredentialScopeError`; an absent scope is
refused), verifies the forge declares `post_pull_request_review` through the
common code-source contract (an unsupported forge raises
`UnsupportedCodeSourceCapabilityError`, never a fallback to another provider)
and reads the selected pull request's diff, changed files, relevant file
contents and available checks through `CodeSourceAdapter`. A checks-list read
failure (`CodeSourceError` or `ConnectorPermissionError`) degrades to an empty
checks list, records the safe error code (or exception class name when the
error carries no code) as `evidence["checks_error"]` and logs a warning, so the
review still proceeds. A per-file content read that is missing is skipped with
an info log; another code-source or connector permission error skips that file,
records the failure in `evidence["file_read_errors"]` and logs a warning, never
aborting the review. The changed-files prompt section is bounded like the diff.
The review-post failure paths stay fail-closed.

A review target that is closed raises `ReviewTargetClosedError`, a merged one
raises `ReviewTargetMergedError`, and a private/inaccessible pull request
(`not_found`, `no_access` or `missing_scope` from the code-source contract)
raises `ReviewTargetAccessError`. Generated reviews are validated to require
decision, summary and per-finding severity, file, line and comment. The review
summary, finding file paths and finding comments are masked with
`mask_prompt_secrets` before the review is returned or posted, so
credential-shaped values are never echoed while source identifiers remain
intact in the returned review and posted body; the evidence copy is separately
redacted with `redact_secrets`.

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

`backend/src/farna/core/onboarding_jobs/review_pr_runtime.py` provides the
production entry point `run_review_pr_onboarding_job`: it validates the
review-a-pr input under the pipeline policy (`provider`, `owner`, `repository`,
`pull_number`, with `credential_scopes` defaulting to the policy's `pr.review`
grant), resolves exactly one team-visible active connector and one usable model
backend, renders the review prompt through the model, calls
`execute_review_job` and returns the outcome, token usage, cost, evidence and
idempotency records. The pipeline executor calls it from
`RunExecuteMixin._execute_onboarding_job_run` when a snapshot's
`config_json.onboarding_job` policy selects `review-a-pr`; the shipped template's
manual placeholder node carries `REVIEW_INPUT_SCHEMA` and
`REVIEW_RESULT_SCHEMA` and is validated by the same single-node/no-edges guard
as the deliver-a-ticket placeholder, with the accepted input schema bound to
the selected job kind (`REVIEW_INPUT_SCHEMA` for `review-a-pr`,
`DELIVER_INPUT_SCHEMA` for `deliver-a-ticket`). An unposted or partially posted review
fails the run with a `review.generated_not_posted` or `review.partially_posted`
error code while the generated review stays recorded. The job reads and posts
only through the code-source adapter, never edits code, pushes branches,
mutates issues or merges. Tests live in
`backend/tests/unit/core/onboarding_jobs/test_review_pr.py`,
`backend/tests/unit/core/onboarding_jobs/test_review_pr_runtime.py`,
`backend/tests/unit/core/onboarding_jobs/test_review_pr_dispatch.py` and
`backend/tests/unit/library_service/test_onboarding_review_pr_bundle.py`.

## Audit

`build_audit_event` emits frozen `AuditEvent` records for auth, credential
identity and scope, workspace decisions, input hashes, tool calls, changed
paths, commits, PRs, reviews, refusals and recovery. Details are limited to
`ALLOWED_DETAIL_FIELDS`, secrets are redacted, host paths are replaced with
`<host-path>`, and `changed_paths` must be repository-relative.

## Find and fix starter job

`backend/src/farna/core/library_service/onboarding_find_fix.py` ships the
versioned **Find and Fix a Bug** bundle (`onboarding-find-fix`): a platform
result schema (observed facts, agent claims and evidence), an inline agent
proposal output schema on the sandbox node, a sandbox-agent pipeline template
carrying the `find-and-fix` onboarding policy and a collection entry with its
prerequisites. The collection pins the result
schema in `manifest_pins`; the template carries the inline agent proposal
output schema on its sandbox node and declares the `onboarding_job` policy
with the full allowed scope set and `open_pr: true`; collection install
carries that `config_json` onto the installed pipeline.

`backend/src/farna/core/onboarding_jobs/find_and_fix.py` implements the job.
`parse_find_fix_input` validates the provider/source, optional bug focus, bounds
on time and cost, `allowed_paths`, `default_branch` and credential scopes
(over-scoped credentials raise `CredentialScopeError`; the job requires the four
core scopes and never accepts a merge scope). `workspace` is required for every
provider because the job runs tests and commits in a local checkout; local
sources must not carry `owner`/`repository` and forge sources require
`repository` (and `owner` except GitLab), matching the input schema. When `ref`
is omitted it defaults to the resolved `default_branch`. The published
`FIND_FIX_INPUT_SCHEMA` intentionally omits `additionalProperties: false`
because a run's raw input may carry pipeline-level fields that
`build_find_fix_input` filters to the declared properties, and leaves `run_id`
out of `required` because the runtime injects it; direct
`parse_find_fix_input` rejects unknown fields and a missing `run_id`, and the
parser also enforces the repository-relative `allowed_paths` path shape that
the schema leaves to its description. The runtime policy applies the policy `default_branch` (a payload
that names a different branch is rejected) and resolves the effective `open_pr`
before defaulting
`credential_scopes`, narrowing the defaulted scopes to
`allowed_scopes_for(JobKind.FIND_AND_FIX, open_pr=effective_open_pr)` so a
branch-only request is accepted with core scopes only. Context collection reads
a bounded number of repository files at the selected ref (local sources use the
ref's git tree, never gitignored or dependency/cache directories), redacts
secrets and wraps source metadata, bug focus and file text in `data_boundary`,
then hands the agent a single prompt input whose hash is recorded. Writes refuse
symlinks, paths escaping the workspace, existing untracked files and gitignored
paths, so a proposal cannot overwrite local secrets or ignored user data. The runtime calls the model backend with that
prompt and parses one JSON object from the chat reply (it does not read
`/home/user/output.json`, and does not pass `output_schema` because native
structured-output serialization drops the provider usage metadata needed for
cost accounting); the prompt therefore asks for the JSON reply. The proposal is
validated strictly against the
same shape as the proposal schema: unknown fields, unsafe paths, duplicate
paths, out-of-scope test files, non-array or non-empty `changes` on a
no-defect proposal, wrong-typed ignored fields and commands outside the
test/check allowlist are refused.

Test and check commands are validated against an explicit executable and
argument allowlist (`pytest`, `python -m pytest`, `ruff`, `mypy`, `npm`/`pnpm`
test and run scripts, read-only `git` commands such as `status`, `diff`, `log`,
`show`, `rev-parse`, `ls-files` and branch listing, etc.); shell wrappers,
arbitrary binaries, path escapes, absolute paths, environment assignments and
unsafe flags are refused. Git command validation rejects `checkout`, `switch`
and branch creation/mutation so a test or check command cannot change `HEAD` or
refs (the sandbox also treats a `HEAD`/ref/config/attribute modification as a
violation), default-branch writes are refused, and `_LocalGitSandbox.commit`
verifies the workspace `HEAD` is still on the prepared dedicated branch before
staging or committing. `prepare` reuses
an existing dedicated branch; before verification `_deliver_verified_change`
resets a reused dedicated branch back to the source ref so the failing-test
check runs against the base tree, preserving the previous attempt commit under
`refs/farna-control/attempts/<sha>`. An empty `allowed_paths` list is refused
when the policy declares a `changed_path_scope`. The local sandbox
runner executes agent-proposed test and check commands from a validated argv
list (no user-supplied shell wrapper; tokens are serialised with shell-safe
quoting for the sandbox backend) through the OS-sandboxed local runtime
(`ProcessSandbox`, Microsoft Execution Containers) against the selected
workspace path. The sandbox grants read-write access to that workspace plus a
private per-command temporary directory (created fresh per command and removed
afterwards), denies network by default, and gives the child only an explicit
environment allowlist (no host environment inheritance), so host credentials
such as `SECRET_KEY`, `FERNET_KEY` and database URLs never reach command-derived
subprocesses. An unavailable or unusable OS-sandbox executor fails closed with
`find_fix.sandbox_unavailable` — there is no unsandboxed host fallback. Trusted
fixed workspace mechanics operate directly on the host workspace: git plumbing
runs with hooks, fsmonitor, repository-configured filters and gpg signing
disabled, refuses repository config (including a linked worktree's common git
config) that includes another config file or sets `core.worktree`, and rejects
any sandboxed command that modifies git config, `HEAD`, `refs`, `packed-refs`,
the index, `info/exclude`, hooks, or `.gitattributes` in the workspace (at any
depth outside dependency/cache directories, whose top-level `.gitattributes`
is still checked); the workspace root must be a git repository root (a linked
worktree pointer that resolves back to the workspace is accepted, a subfolder
of another repository is not), and file writes refuse symbolic-link path
components and paths escaping the workspace root.

The job verifies the fix with observed commands: the failing test must exit
non-zero before the change, then exit zero after the change, followed by the
declared checks; a budget overrun stops the job. The cost budget is enforced
from the agent backend's reported token usage: the runtime extracts
`usage_metadata` (or `response_metadata.token_usage`) from the reply, prices it
with the model pricing table (falling back to the platform per-token rates for
unlisted models) and records the usage and cost in `observed.model_usage` and
`observed.budget`; local sandbox commands report zero model cost. The pipeline's
`max_duration_seconds` and `token_budget` also cap the job, and the onboarding
node's configured timeout is registered before the node-deadline watchdog
starts. Branch and pull-request lookups are bounded by a page cap and lookup
time budget. A failed verification reverts unexpected or out-of-scope workspace changes and
commits its proposal attempt on the dedicated branch so the workspace stays
clean for a retry, and an exception after agent invocation carries the observed
facts, audit trail and model usage on its attached failure outcome so the run
still persists them. A command
timeout or cancellation kills and reaps the child process instead of leaving it
running; command subprocesses also set `PYTHONDONTWRITEBYTECODE=1` and
known generated test artifacts (`__pycache__`, `.pytest_cache`, cache dirs,
`.coverage*`) are ignored when diffing observed paths so verification tools do
not fail the change-set check. A failure preserves the dedicated branch,
commit and changed paths and never deletes work. The changed paths are checked against the
repository-relative path rules and the declared `allowed_paths` scope, then
committed on the dedicated branch. Observed facts (test exit codes, changed
files, commit SHA, branch, worktree path, model usage, pull request URL, failure
code) are returned separately from the agent's reported claims, with audit
events and operation records in the evidence.

Publishing never writes the default branch, never merges, never force-pushes and
never deletes user work: a local code source reports the local branch and
worktree path without forge writes; a forge without `push` or `pr.create`
permission reports a branch-only result; a permitted forge pushes the branch and
opens a pull request. Retries are idempotent across `run.create`, `branch.push`
and `pr.create`: the executor persists the outcome (including operation records)
as the run's node output, `run_find_and_fix_onboarding_job` reloads those
operation records from the run's stored node outputs when the same run is
re-executed, and existing operation records and existing branches/pull requests
are detected and reused instead of duplicated. A recorded-PR replay preserves
the stored outcome's context hash, agent claims, observed facts and audit events
instead of replacing them with the request hash, empty claims and an empty
observation, and a recorded-branch retry preserves the stored verification
evidence and refuses a proposal whose changed paths or claims drifted. A valid
no-confident-bug proposal returns `no_defect_found` with the inspected files and
input hash when no recorded branch/push conflict exists; on a recorded-branch
retry a no-defect proposal is refused as a recorded-branch mismatch failure
(`publish_failed`).

A run of an installed pipeline whose snapshot `config_json` declares
`onboarding_job.job == "find-and-fix"` routes through
`PipelineExecutor._execute_onboarding_job_run`
(`backend/src/farna/core/pipeline_engine/executor_parts/run_execute.py`) into
`run_find_and_fix_onboarding_job`
(`backend/src/farna/core/onboarding_jobs/find_and_fix_runtime.py`), which parses
the run input under the pipeline policy and calls `execute_find_and_fix_job`.
The runtime resolves the code-source adapter from the run connector hub (or the
local filesystem workspace), requires a local checkout workspace that is exactly
an allowlisted read-write folder root (subfolders are not implicitly allowed and
read-only folders are refused) for the git sandbox, and resolves the agent
callback from the run model backend hub. Connector and model-backend selection
honours team visibility with an org-scoped, team-blind execution context: an
org-visible row is shared across the organisation, while a team-private row is
usable only by a pipeline owned by the same team. A model backend is usable
only when it is active, credential-bearing, not `in_dev` and visible to the
pipeline owner team; a connector ACL denying read refuses the run and one
denying write produces the branch-only result. Node-scoped checks configured
on the onboarding node are evaluated against the outcome (including attached
failure outcomes), an onboarding pipeline with more than one node or any edge
is refused, and an inserted onboarding node run signals first-node progress and
node-deadline lifecycle hooks so the zombie and node watches apply (using the
node timeout or the pipeline's `node_timeout_seconds`). The git sandbox disables
repository hooks for its own git operations, refuses repository filters with
unsafe driver names, gives sandboxed commands `GIT_OPTIONAL_LOCKS=0` so allowed
read-only git commands cannot refresh the index, and snapshots the index,
`info/exclude`, hooks and gitignored workspace files alongside config, refs and
`.gitattributes`. A
workspace outside the allowlist, one whose root is not a git repository root,
or an over-scoped policy request fails closed.
Recorded PR responses are normalised across provider-native field shapes, and a
pushed branch commit SHA is read from the push response or resolved from the
branch ref, so observed evidence carries the actual remote commit. When a
recorded `branch.push` exists, a retry reuses the preserved branch/commit and
publishes without re-running verification, so a retry after a publish failure
can complete. An expected job failure keeps its
typed error code (branch-safety and credential-scope refusals map to
`find_fix.branch_safety_refused` and `find_fix.credential_scope_exceeded`); an
unexpected failure is logged as a sanitized structured record (`error_code`,
`error_detail`, `exception_type`) without raw `exc_info`, mapped through the
canonical error taxonomy, and written to the run with a sanitised detail.
Pinned by
`backend/tests/unit/core/onboarding_jobs/test_find_and_fix_dispatch.py`.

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
