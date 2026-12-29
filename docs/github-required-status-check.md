# GitHub required status check (Farna Control verdict)

Farna Control does **not** merge pull requests. It produces a delivery verdict and
publishes it to GitHub as a commit status, so the repository's own branch
protection enforces it. This document is the contract for the GitHub
implementation (FAR-2862), which remains the reference implementation across
forges; the shared contract is
[`required-status-check-contract.md`](./required-status-check-contract.md).

The reason this is more than "post a status": a published check that is **not**
marked required in branch protection blocks nothing. The value of the feature is
the pair of operations –

1. publish the verdict as a status, and
2. read branch protection back to prove the status is a **required** check.

A caller that publishes without the read cannot tell the operator whether the
verdict actually gates merging.

## Other forges

Farna Control publishes the same `farna-control/verdict` context and runs the
same two operations (`write("commit_status")` and `query("branch_protection")`)
on Gitea, Forgejo and GitLab, under the shared contract in
[`required-status-check-contract.md`](./required-status-check-contract.md).
Per-forge contracts:

- [Gitea](./gitea-required-status-check.md)
- [Forgejo](./forgejo-required-status-check.md)
- [GitLab](./gitlab-required-status-check.md)

GitHub is the one forge where every reason in the vocabulary applies, including
`required_by_app_only` for a context pinned to a GitHub App. Gitea and Forgejo
have no app pinning and never report `required_by_app_only`; GitLab can never
report `enforced` (or the reason `required`), because a plain GitLab commit
status cannot satisfy an External Status Check. This document stays the
reference implementation for the record shape, the reason vocabulary and the
enforcement semantics the other forges share.

## The check context (stable, documented)

Farna Control publishes under the commit-status context:

```
farna-control/verdict
```

It is defined once in `backend/src/farna/connectors/required_check.py` as
`REQUIRED_CHECK_CONTEXT` and re-exported by the GitHub connector as
`farna.connectors.github.REQUIRED_CHECK_CONTEXT`; a unit test asserts the
re-export equals the shared constant and scans the GitHub connector module's
source to prove it does not redeclare its own `REQUIRED_CHECK_CONTEXT`
assignment. Treat it as a contract: a
repository's branch-protection rule
stores this exact string, so renaming it silently un-blocks every merge until an
operator updates the rule. Do not change it without a documented migration.

The context is namespaced under `farna-control/` so it cannot collide with a CI
job's check name, and `verdict` names exactly what it publishes – Farna
Control's pass/fail decision, not a build.

## The verdict states

A Farna Control verdict is binary. The `state` field accepts exactly:

| State | Meaning |
|---|---|
| `success` | The delivery passed; the check is satisfied. |
| `failure` | The delivery failed; a required check blocks the merge. |

GitHub's commit-status API also accepts `pending` and `error`, but neither is a
verdict (`pending` is not a decision; `error` is a plumbing/transport failure),
so the connector rejects them before publishing anything.

## Publishing the verdict – `write("commit_status")`

```python
ConnectorPayload(
    resource="commit_status",
    data={
        "repo": "owner/repo",
        "sha": "<commit sha>",
        "state": "success" | "failure",
        "description": "human-readable reason",   # optional
        "context": "farna-control/verdict",        # optional; defaults to the constant
        "target_url": "https://…/runs/<id>",       # optional
        "branch": "main",                          # optional; see below
    },
)
```

It calls `POST /repos/{owner}/{repo}/statuses/{sha}` and returns:

```json
{
  "check": {
    "context": "farna-control/verdict",
    "state": "success",
    "description": "…",
    "sha": "…",
    "target_url": "…",
    "status_id": 12345,
    "url": "https://api.github.com/repos/owner/repo/statuses/12345"
  },
  "enforcement": { "…": "present only when `branch` is supplied" }
}
```

When `branch` is supplied, the write **reads that branch's protection first**,
then publishes the status, and includes the `enforcement` object (below) in the
result. The order matters: a token that may write statuses but not read branch
protection fails on the read *before* any status is posted, so a retry can never
duplicate a real side effect. The branch to evaluate is the branch the merge
would target (usually the PR base branch), not necessarily the branch the commit
was authored on.

Every input is validated before the network call, so a malformed payload never
publishes a status. Two inputs are also shape-checked because they are
interpolated into the request path:

- `repo` must be exactly `owner/name` – two non-empty segments, no leading,
  trailing or doubled slash, no `.`/`..` segment and no whitespace. Anything
  else is rejected with a `ValueError` rather than risking a path that reaches a
  different endpoint.
- `sha` must be a **full** Git object id: 40 hex characters (SHA-1) or 64
  (SHA-256). A short, relative or slash-bearing value is rejected.

## Reading enforcement – `query("branch_protection")`

```python
ConnectorQuery(
    resource="branch_protection",
    filters={"repo": "owner/repo", "branch": "main", "context": "farna-control/verdict"},
)
```

`branch` is required; `context` defaults to `REQUIRED_CHECK_CONTEXT`. It calls
`GET /repos/{owner}/{repo}/branches/{branch}/protection` (the branch name is
URL-encoded, so `release/1.0` becomes `release%2F1.0`) and returns one record:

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
  "required_checks": [{"context": "farna-control/verdict", "app_id": null}],
  "reason": "required"
}
```

GitHub reports required status checks in two shapes: the legacy `contexts`
list and the newer `checks` list of `{context, app_id}` entries. A context is
*required* when it appears in either; `required_contexts` is the full required
set and `required_checks` is returned so an operator can see each entry's
`app_id`.

A context counts as **enforced** only when a plain commit status can satisfy it:
it appears in the legacy `contexts` list **or** in a `checks` entry whose
`app_id` is null, **and** it is not pinned to a GitHub App. The pin decides:
real GitHub lists an app-pinned context in *both* the legacy `contexts` array
and an app-pinned `checks` entry, so legacy presence must not be read as
satisfiable. Farna Control publishes a plain commit status. A check pinned
to a specific GitHub App (`app_id` set) is still required by the branch, but a
plain status can never satisfy it – reporting it enforced would be a fail-open
false positive, exactly the failure this feature exists to prevent. Such a
context is reported with `enforced: false` and the distinct reason
`required_by_app_only`.

`state` is the display form: `enforced` when the context is satisfied, otherwise
`advisory`; an unreadable configuration is `unknown` (see below). `reason` names
why it is not enforced:

| `reason` | Meaning |
|---|---|
| `required` | The check is in the required set and gates merging. |
| `required_by_app_only` | The context is pinned to a GitHub App (a `checks` entry with `app_id` set), which a plain commit status cannot satisfy – not enforced, even when the legacy `contexts` list also names it. |
| `not_required` | Branch protection exists and requires status checks, but not this context – the verdict is advisory. |
| `status_checks_not_required` | The branch is protected but "Require status checks to pass" is off – advisory. |
| `branch_not_protected` | The branch has no protection rule at all – advisory. |
| `protection_unreadable` | A `200` response whose configuration could not be interpreted – `state` is `unknown`, not advisory (see below). |

## What happens when the check is not required

The status still appears on the commit and in the pull request's checks list,
but branch protection does not wait for it and does not block the merge. It is
**advisory**: a human sees a red `farna-control/verdict` check but GitHub will
let the merge through. This is exactly the state the enforcement read exists to
surface.

## How a customer marks the check required

GitHub enforces required status checks from the branch protection rule for the
target branch.

- **UI:** repository **Settings → Branches →** the rule for the branch (or
  **Add branch protection rule**) → enable **Require status checks to pass
  before merging** → search for `farna-control/verdict` → select it → save.
- **API:** `PATCH /repos/{owner}/{repo}/branches/{branch}/protection/required_status_checks`
  with `{"strict": <bool>, "contexts": [..., "farna-control/verdict"]}`.

The context only appears in the picker once Farna Control has published at least
one status for a commit on that repository. After the rule is saved, the
enforcement read returns `"state": "enforced"`.

## Required token permissions

The connector authenticates with a single token (the GitHub connector's `token`
credential). Two distinct permissions are involved:

| Operation | Classic PAT scope | Fine-grained PAT permission |
|---|---|---|
| Publish a commit status (`commit_status`) | `repo` (or `public_repo` for a public repo) | **Commit statuses:** read and write |
| Read branch protection (`branch_protection`, and the `enforcement` block) | `repo`, and the token's user must have **admin** access to the repository | **Administration:** read, and admin access to the repository |

Notes:

- GitHub's branch-protection read endpoint requires admin rights on the
  repository. A token with only code/status permissions will get HTTP 403.
- On GitHub's free plan, branch protection on a **private** repository is not
  available, so the read may return 403 regardless of token scope.
- The `commit_status` write only publishes a status. It reads branch protection
  only when you pass `branch`, and then it reads **before** publishing (see
  above), so a token missing the read permission fails before any status is
  posted. The combined one-call result requires **both** permissions.

## When the configuration cannot be read

A successful (`200`) protection read whose shape cannot be interpreted is
**unknown**, never advisory:

- the response body is not a JSON object, or
- `required_status_checks` is present but is neither an object nor `null`.

In that case the record reports `state: "unknown"`, `reason:
"protection_unreadable"`, `enforced: false`, `protected: true`, and
`status_checks_required: null` (we cannot claim it is either on or off). Advisory
would assert the check is genuinely not enforced; an unreadable configuration is
unknown, so a caller must be able to fail closed on this state. The read does
not raise for an unreadable body, so a commit-status write that supplied
`branch` still publishes the status and returns this `unknown` record under
`enforcement`.

## Error semantics

The enforcement read must never be mistaken for a positive result when it could
not actually read the configuration:

| Situation | Behaviour |
|---|---|
| Branch exists but is not protected | GitHub returns `404 {"message": "Branch not protected"}`; the connector reports `protected: false`, `enforced: false` – a legitimate advisory answer, not an error. |
| Repository or branch genuinely missing | Any other `404` propagates as `GitHubNotFoundError` – never silently reported as advisory. |
| Protection response is unreadable | A `200` whose body or `required_status_checks` shape cannot be interpreted reports `state: "unknown"`, `reason: "protection_unreadable"` (never advisory). The read does not raise, so a commit-status write with `branch` still publishes the status and returns the `unknown` record under `enforcement`. |
| Token lacks permissions (status write or branch-protection read) | `403` propagates as `GitHubAuthError` (`error_code="insufficient_scope"`). When `branch` is supplied the read runs first, so this fails before any status is published. |
| Rate limited / transient upstream failure | The connector's existing retry + circuit-breaker machinery applies; a terminal failure surfaces a structured `GitHubError`. |

Failing loudly on an unreadable configuration is deliberate: reporting
"advisory" when the token simply could not read the rule would hide exactly the
misconfiguration this feature exists to expose.

## Runnable pull-request recipe

For a complete declarative pipeline that receives GitHub pull-request webhooks,
runs a verdict gate, publishes `farna-control/verdict` against the pull-request
head SHA, and reads enforcement from the merge-target branch, see
[`github-pr-verdict-recipe.md`](./github-pr-verdict-recipe.md). The recipe also
explains why the existing `pipeline_template` library materialiser cannot yet
carry connector bindings, conditional expressions, or triggers, so the
`farna-control apply` form is the runnable form today.

## Where the state appears

The connector result is not the only place an operator meets the enforcement
state. The run detail view (`/runs/:id`, `frontend/src/views/RunDetailView.vue`)
reads the `enforcement` block out of the run's node outputs — the
`branch_protection` query node, or a publish result that supplied `branch` — and
shows it above the execution trace (`frontend/src/components/runs/ForgeEnforcementNotice.vue`).

The notice is forge-aware: it selects its copy from the record's
`connector_type` (`frontend/src/composables/useForgeEnforcement.ts`). A record
whose `connector_type` is absent (a record stored before FAR-2917) or
unrecognised keeps the GitHub copy described here.

- **Enforced** — a green "Required forge check enforced" notice names the merge
  target branch the check is required on.
- **Advisory** — a warning names the reason in plain words (`not_required`,
  `status_checks_not_required`, `branch_not_protected`) and states the exact fix:
  mark the `farna-control/verdict` status check as required on the merge target
  branch, and enable `enforce_admins` so repository owners cannot bypass it.
- **`required_by_app_only`** — its own "pinned to another app" state, never
  flattened into advisory: the context is required only through a GitHub App
  pin that a plain commit status cannot satisfy.
- **`protection_unreadable`** — its own "could not be read" state, never
  flattened into advisory: the branch protection could not be interpreted until
  the token can read it.

For the other forges the states and reasons are the same with forge-specific
remediation: Gitea and Forgejo records name their own forge's branch-protection
step (they have no app pin, so `required_by_app_only` does not arise); GitLab
records render advisory and `required_by_app_only` copy that states a plain
commit status cannot gate merges on GitLab and explains the External Status
Check gap. The mapping from each connector `reason` to the displayed state is
pinned for every reason value by
`frontend/src/__tests__/ForgeEnforcement.spec.ts`.

## Scope

- This document covers GitHub, the reference implementation. Gitea, Forgejo and
  GitLab are covered by the shared contract
  ([`required-status-check-contract.md`](./required-status-check-contract.md))
  and their per-forge docs.
- No merge is performed or invoked. The connector's merge resource is untouched.
- This document is the read/publish contract; the run detail view displays the
  resulting enforcement state (see "Where the state appears" above).
