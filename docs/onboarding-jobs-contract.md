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
