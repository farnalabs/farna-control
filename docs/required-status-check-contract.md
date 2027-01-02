# Required status check contract (all forges)

Farna Control does not merge pull requests. It publishes a delivery verdict to a
forge as a commit status under one stable context, `farna-control/verdict`, and
reads branch protection back to report whether that status is actually required.
A published check that is not marked required blocks nothing, so the value of
the feature is the pair of operations:

1. publish the verdict as a commit status, and
2. read branch protection to prove the verdict is a **required** check.

The contract started on GitHub (FAR-2862) and now covers GitHub, Gitea, Forgejo
and GitLab (FAR-2917). GitHub remains the reference implementation and its
contract is [`github-required-status-check.md`](./github-required-status-check.md).

## The check context (stable, documented)

```
farna-control/verdict
```

The shared constant is `REQUIRED_CHECK_CONTEXT` in
`backend/src/farna/connectors/required_check.py`. GitHub re-exports it as
`farna.connectors.github.REQUIRED_CHECK_CONTEXT`, and a unit test
(`backend/tests/unit/connectors/test_gitea_required_check.py::test_shared_vocabulary_matches_github_constants`)
asserts the GitHub connector does not redeclare the constant and that both names
equal `farna-control/verdict`, so the vocabulary cannot drift. Treat
the context as a contract: a repository's branch-protection rule references
this string (exactly on GitHub and GitLab, or as a matching glob pattern on
Gitea and Forgejo), so renaming it
silently un-blocks every merge until an operator updates the rule. Do not
change it without a documented migration.

The context is namespaced under `farna-control/` so it cannot collide with a CI
job's check name, and `verdict` names exactly what it publishes: Farna
Control's pass/fail decision, not a build.

## The verdict states

A Farna Control verdict is binary. The write validation accepts exactly
`success` and `failure` (`VERDICT_STATES` in
`backend/src/farna/connectors/required_check.py`). `pending` and `error` are not
verdicts (`pending` is not a decision; `error` is a plumbing or transport
failure), so every connector rejects them before publishing anything.

The forge's own status API may spell the states differently; the connector maps
them at the boundary and reports the Farna vocabulary back in its result.

| Farna state | GitHub, Gitea, Forgejo status | GitLab status | Meaning |
|---|---|---|---|
| `success` | `success` | `success` | The delivery passed; the check is satisfied. |
| `failure` | `failure` | `failed` | The delivery failed; a required check blocks the merge. |

A GitLab write of `failure` posts `state: "failed"` and the returned `check`
reports `"state": "failure"` again (`_GITLAB_STATUS_STATES` in
`backend/src/farna/connectors/gitlab/__init__.py`).

## The two operations

Every forge connector implements the same two resource names:

- `write("commit_status")` publishes the verdict for a commit. It validates
  every input before any request that publishes or changes state, then posts
  the status. When `branch` is supplied it reads that branch's protection
  **before** publishing and adds the resulting `enforcement` record to the
  result.
- `query("branch_protection")` reads one branch's protection for one context
  and returns a single enforcement record.

### Read-before-publish invariant

When a `commit_status` write supplies `branch`, the protection read runs before
the status POST. A read that raises, for example an HTTP error from a token
that may write statuses but not read branch protection, propagates before any
status is posted, so a retry can never duplicate a real side effect. A
protection response that cannot be interpreted does not raise: the read returns
an `unknown` / `protection_unreadable` enforcement record and the connector
still publishes the status, returning that record under `enforcement`. Fail
closed on `unknown`. The branch to evaluate is the branch the merge would
target (usually the pull request base branch), not necessarily the branch the
commit was authored on.

### Validation before any publish or mutation

Every input is validated before the connector sends any request that publishes
or changes state. A malformed payload never reaches the forge's write API and
never publishes a status. Validation runs before any HTTP request at all in the
GitHub, Gitea and Forgejo connectors. The GitLab connector probes the token's
declared scopes at `/oauth/token/info` before dispatching a write (a best-effort
read, cached per instance for 300 seconds), so on a cold scope cache that probe
can happen before payload validation; validation still runs before any request
to the project API and before any status is published. All four connectors
apply these rules:

- `sha` must be a full Git object id: 40 hex characters (SHA-1) or 64 (SHA-256).
  A short, relative or slash-bearing value is rejected because it is
  interpolated into the request path.
- The repository identifier must be safe for the request path. GitHub, Gitea
  and Forgejo require `owner/name`: exactly two non-empty segments, no
  `.`/`..` traversal segment, no whitespace, and only safe characters. GitLab
  takes `project` (or the alias `repo`) as a non-empty string: a numeric
  project id or a slash-separated project path. It rejects any whitespace,
  backslashes, empty segments (leading, trailing or doubled `/`), `.`/`..`
  segments, and segment characters outside `[A-Za-z0-9._-]`, then
  percent-encodes it as one path segment (`group/sub/project` becomes
  `group%2Fsub%2Fproject`).
- `context` is optional and defaults to `farna-control/verdict`; when supplied
  it must be a non-empty string.
- `state` must be one of `success` or `failure`.
- `branch`, when supplied on a write or required on a query, must be a non-empty
  string. GitHub accepts any non-empty string and percent-encodes it into the
  request path. Gitea, Forgejo and GitLab trim surrounding whitespace and
  validate the branch with the shared `validate_code_source_ref` in
  `backend/src/farna/connectors/base.py`, which rejects a leading `/`, a
  backslash, `?`, `#`, `%`, CR, LF or tab, and empty, `.` or `..` segments.
- `description` and `target_url`, when supplied, must be strings.

Invalid input raises a `ValueError`. Most connector-specific messages name the
forge and the resource; shared ref/branch validation in
`backend/src/farna/connectors/base.py` is generic (its messages begin
`ref must...`).

## Shared result shape

### The enforcement record

`query("branch_protection")` returns one record, and `write("commit_status")`
embeds the same record under `enforcement` when `branch` is supplied:

```json
{
  "context": "farna-control/verdict",
  "branch": "main",
  "connector_type": "github",
  "protected": true,
  "status_checks_required": true,
  "enforced": true,
  "state": "enforced",
  "required_contexts": ["farna-control/verdict", "ci/test"],
  "required_checks": [
    {"context": "farna-control/verdict", "app_id": null},
    {"context": "ci/test", "app_id": null}
  ],
  "reason": "required"
}
```

| Key | Meaning |
|---|---|
| `context` | The context evaluated (default `farna-control/verdict`). |
| `branch` | The branch evaluated. |
| `connector_type` | The connector type id that produced the record: `github`, `gitea`, `forgejo` or `gitlab`. Every record carries it, including the `unknown` / `protection_unreadable` record. A record stored before FAR-2917 may omit it. |
| `protected` | Whether the branch has a protection configuration. |
| `status_checks_required` | Whether required status checks are turned on. `null` only on an unreadable record. |
| `enforced` | `true` only when a plain commit status can satisfy this required context, so the check gates merging. |
| `state` | Display state: `enforced`, `advisory` or `unknown`. |
| `required_contexts` | The configured required contexts, order preserved, de-duplicated. GitHub and GitLab report context names or External Status Check names; Gitea and Forgejo report the configured glob patterns as stored. |
| `required_checks` | One entry per required check. GitHub returns `{context, app_id}` as the forge reports it; the other forges return `{context, app_id: null}` because they have no app pin. |
| `reason` | Why the check is or is not enforced (see the vocabulary below). |

### How the run surface uses `connector_type`

The run detail view reads the enforcement block out of the run's node outputs and
selects its copy from `connector_type`
(`frontend/src/composables/useForgeEnforcement.ts`). `github` uses the GitHub
remediation; `gitea` and `forgejo` name their own forge's branch-protection
step; `gitlab` renders advisory and `required_by_app_only` copy that states a
plain commit status cannot gate merges on GitLab and explains the External
Status Check gap. A record whose `connector_type` is absent (a record stored
before FAR-2917) or unrecognised keeps the legacy GitHub copy. Only `required`
renders as enforced; `required_by_app_only` and `protection_unreadable` render
as their own states; every other reason renders as advisory. The mapping is
pinned by `frontend/src/__tests__/ForgeEnforcement.spec.ts`.

### The published check

`write("commit_status")` returns a `check` object plus, when `branch` was
supplied, an `enforcement` object:

```json
{
  "check": {
    "context": "farna-control/verdict",
    "state": "success",
    "description": "human-readable reason",
    "sha": "0123456789abcdef0123456789abcdef01234567",
    "target_url": "https://control.example/runs/1",
    "status_id": 12345,
    "url": "https://git.example/owner/repo/statuses/12345"
  },
  "enforcement": { "...": "present only when `branch` is supplied" }
}
```

The `check` keys are `context`, `state`, `description`, `sha`, `target_url`,
`status_id` and `url`. `description` is the empty string when omitted,
`target_url` is `null` when omitted, and `status_id` / `url` come from the
forge's status response (`null` when the response omits them or is not a JSON
object). A GitLab commit-status response carries no `web_url` or `url` field,
so `url` is normally `null` there.

## Enforcement states and reasons

The state vocabulary is shared across forges:

| `state` | Meaning |
|---|---|
| `enforced` | `enforced` is `true`: the context is required and a plain commit status satisfies it, so the check gates merging. |
| `advisory` | `enforced` is `false`: the status is published and visible, but protection does not block the merge on it. The `reason` says why. |
| `unknown` | The protection configuration could not be read or interpreted. Fail closed on this; never treat it as advisory. |

| `reason` | `state` | Meaning |
|---|---|---|
| `required` | `enforced` | The context is in the required set (on Gitea/Forgejo, matches a configured required-context glob pattern) and a plain commit status can satisfy it. |
| `not_required` | `advisory` | Protection exists and requires status checks, but not this context. |
| `status_checks_not_required` | `advisory` | The branch or project is configured for protection, but the setting that turns on required status checks is off. |
| `branch_not_protected` | `advisory` | The branch has no protection rule or configuration at all. |
| `required_by_app_only` | `advisory` | The context is required only in a form a plain commit status cannot satisfy: on GitHub a `checks` entry pinned to a GitHub App (`app_id` set), on GitLab an External Status Check of that name (answered per merge request). |
| `protection_unreadable` | `unknown` | A successful protection read whose shape or fields could not be interpreted. `protected` is `true`, `status_checks_required` is `null`, `enforced` is `false`, and `required_contexts` / `required_checks` are empty. |

An unreadable or malformed protection configuration is always
`state: "unknown"` with `reason: "protection_unreadable"`. It is never
downgraded to `advisory`: advisory asserts the check is genuinely not enforced,
whereas an unreadable configuration is unknown. A caller can fail closed on
`unknown`, and must not read it as a clean advisory answer. When a
`commit_status` write supplies `branch`, an unreadable protection response does
not raise: the write still publishes the status and returns the `unknown` record
under `enforcement` (see the read-before-publish invariant above).

## Which reasons each forge can emit

| `reason` | GitHub | Gitea / Forgejo | GitLab |
|---|---|---|---|
| `required` | yes | yes | no |
| `not_required` | yes | yes | yes |
| `status_checks_not_required` | yes | yes | yes |
| `branch_not_protected` | yes | yes | yes |
| `required_by_app_only` | yes | no | yes |
| `protection_unreadable` | yes | yes | yes |

- **GitHub** is the reference implementation and emits every reason, including
  `required_by_app_only` for an app-pinned required check.
- **Gitea and Forgejo** have no app pinning, so a required context is always
  satisfiable by a plain status: they can report `enforced` (`required`) and
  never emit `required_by_app_only`. Each configured `status_check_contexts`
  entry is a Gitea/Forgejo glob pattern matched against the published context
  with no separator mode: exact names match as before; `*` matches any
  characters including `/` (`**` behaves the same), `?` matches one character,
  `[abc]`/`[!abc]` are classes and `a-z` ranges, `{a,b}` alternates (nested),
  `\` escapes, and every other character is literal; the whole context must
  match. A matching pattern yields `required` / enforced and no match yields
  `not_required`. Configured patterns are reported in `required_contexts` as
  stored. On a protected branch with checks enabled, an invalid glob pattern
  reports `protection_unreadable`, never advisory. When
  `enable_status_check` is `false`, `status_check_contexts` is
  ignored whatever its shape (`null` is common) and the read reports
  `status_checks_not_required`. When it is `true`, `null`/missing contexts are
  treated as empty and the read reports `status_checks_required: true` with
  empty `required_contexts` and `not_required` for the requested context (Gitea
  then requires the latest commit status to succeed rather than a named
  context).
- **GitLab** can never report `enforced` and never emits `required`. GitLab's
  status-check gate applies to External Status Checks, which are answered per
  merge request, and a plain commit status cannot satisfy one. It matches a
  branch against its protected-branch rules by exact name or GitLab's `*`-only
  wildcard (`*` matches any characters including `/`; every other character is
  literal, so `release/*` protects `release/1.0`). When the context matches an
  applicable required External Status Check the connector reports `advisory`
  with `required_by_app_only`; otherwise `not_required`. Its paginated
  protection reads fail closed to `protection_unreadable` on a malformed
  `X-Next-Page` header (non-empty and not a non-negative integer), while `0`,
  absent or empty means the last page. See
  [`gitlab-required-status-check.md`](./gitlab-required-status-check.md).

## Per-forge matrix

| Forge | Connector type | Publish commit status | Protection read | Plain-status verdict | Contract doc |
|---|---|---|---|---|---|
| GitHub | `github` | `POST /repos/{owner}/{repo}/statuses/{sha}` | `GET /repos/{owner}/{repo}/branches/{branch}/protection` | Can report `enforced`; all reasons including `required_by_app_only` | [`github-required-status-check.md`](./github-required-status-check.md) |
| Gitea | `gitea` | `POST /api/v1/repos/{owner}/{repo}/statuses/{sha}` | `GET /api/v1/repos/{owner}/{repo}/branches/{branch}` (status-check fields on the Gitea 1.22 Branch object; contexts matched as glob patterns) | Can report `enforced`; never `required_by_app_only` | [`gitea-required-status-check.md`](./gitea-required-status-check.md) |
| Forgejo | `forgejo` | `POST /api/v1/repos/{owner}/{repo}/statuses/{sha}` | `GET /api/v1/repos/{owner}/{repo}/branches/{branch}` (same Gitea-compatible API as Gitea; contexts matched as glob patterns) | Can report `enforced`; never `required_by_app_only` | [`forgejo-required-status-check.md`](./forgejo-required-status-check.md) |
| GitLab | `gitlab` | `POST /projects/{project}/statuses/{sha}` on the API base | Branch existence, protected-branch list (exact or `*` wildcard match), project setting and external-status-check reads (paginated lists) | Never `enforced`; advisory (`required_by_app_only` / `not_required` / etc.) or `unknown` | [`gitlab-required-status-check.md`](./gitlab-required-status-check.md) |

The GitHub publish and protection paths use the GitHub API base
(`https://api.github.com`, or a GHES `base_url`). The Gitea and Forgejo paths
use the instance `base_url` plus `/api/v1`. The GitLab paths are relative to
the API base (`base_url`, default `https://gitlab.com/api/v4`).

## Per-forge contracts

- GitHub: [`github-required-status-check.md`](./github-required-status-check.md) (reference implementation)
- Gitea: [`gitea-required-status-check.md`](./gitea-required-status-check.md)
- Forgejo: [`forgejo-required-status-check.md`](./forgejo-required-status-check.md)
- GitLab: [`gitlab-required-status-check.md`](./gitlab-required-status-check.md)
- Runnable GitHub recipe: [`github-pr-verdict-recipe.md`](./github-pr-verdict-recipe.md)
