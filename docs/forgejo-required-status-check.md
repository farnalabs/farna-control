# Forgejo required status check (Farna Control verdict)

Farna Control does not merge pull requests. It publishes a delivery verdict to a
Forgejo repository as a commit status under the stable context
`farna-control/verdict`, and reads branch protection to report whether that
status is actually required. This document is the Forgejo contract (FAR-2917).
The shared contract for all forges is
[`required-status-check-contract.md`](./required-status-check-contract.md).

`ForgejoConnector` is a thin subclass of the Gitea connector, so it inherits
every query and write resource, including `query("branch_protection")` and
`write("commit_status")`. The Forgejo connector targets the same Gitea-compatible
`/api/v1` API as Gitea 1.22 (the Forgejo connector's docstring states this
compatibility), and the required-check read uses the Gitea 1.22 Branch object
fields directly. Resource names, request paths, fields, validation, record shape
and enforcement semantics are identical to Gitea. The full behaviour reference is
[`gitea-required-status-check.md`](./gitea-required-status-check.md); this page
records the Forgejo-specific setup and points to the shared detail.

## Connector setup

- **Connector type:** `forgejo` (`ConnectorType.FORGEJO`).
- **Credential:** `token`, a Forgejo personal access token.
- **Configuration:** `base_url` is the Forgejo instance root. The default is
  `https://codeberg.org`; a self-hosted instance passes its own root, for
  example `https://forgejo.example.com`. The API is served at `/api/v1`
  relative to it.
- **Authentication:** requests send `Authorization: token <token>` and
  `Accept: application/json`. Validation errors name Forgejo as the forge.

### Token permissions

Forgejo follows the same Gitea scope model. The connector's `REQUIRED_SCOPES`
are `read:user`, `read:repository` and `write:repository`. For the required
status check the token needs `write:repository` to publish a commit status and
`read:repository` to read branch protection; the connector health check also
expects `read:user`. When a commit-status write supplies `branch`, protection is
read before publishing, so a token missing `read:repository` fails before any
status is posted.

## Operations

Both operations use the same shapes as Gitea:

- `write("commit_status")` data keys: `repo` (`owner/name`), `sha` (full 40- or
  64-character hex), `state` (`success` or `failure`), optional `context`
  (default `farna-control/verdict`), optional `description`, optional
  `target_url`, optional `branch`.
- `query("branch_protection")` filters: `repo` (required, `owner/name`),
  `branch` (required, non-empty safe ref), optional `context` (default
  `farna-control/verdict`).

Every input is validated before any network call; invalid input raises a
`ValueError` naming Forgejo.

### Publishing the verdict

```
POST /api/v1/repos/{owner}/{repo}/statuses/{sha}
```

JSON body: `state`, `context`, and optionally `description` and `target_url`.
The result carries `check` (`context`, `state`, `description`, `sha`,
`target_url`, `status_id`, `url`; `status_id` and `url` are `null` when the
response omits them or is not a JSON object). When `branch` is supplied, the
write reads protection first and adds `enforcement` to the result. A protection
read that raises an HTTP error propagates and leaves no status published; a
protection response that cannot be interpreted does not raise, and the status is
still published with that `unknown` record under `enforcement`.

### Reading enforcement

1. `GET /api/v1/repos/{owner}/{repo}/branches/{branch}` (branch percent-encoded;
   a missing repository or branch is an error, not advisory).
2. `protected` must be a boolean; an unreadable body reports `unknown` /
   `protection_unreadable`.
3. `protected: false` reports `advisory` / `branch_not_protected`.
4. When protected, read `enable_status_check` and `status_check_contexts`
   directly from the branch object (no separate branch-protection rule fetch).
   Missing fields, wrong types or a non-string context entry report `unknown` /
   `protection_unreadable`.
5. `enable_status_check: false` reports `advisory` /
   `status_checks_not_required`. `enable_status_check: true` reports `enforced`
   / `required` when `context` is in `status_check_contexts`, otherwise
   `advisory` / `not_required`.

The read is built against the Gitea 1.22-compatible Branch object Forgejo
exposes. On a version whose branch response omits `enable_status_check` /
`status_check_contexts`, or returns them in an unexpected shape, the record is
`state: "unknown"` with `reason: "protection_unreadable"`; it is never
downgraded to advisory. The full error table is in
[`gitea-required-status-check.md`](./gitea-required-status-check.md).

The record keys are `context`, `branch`, `connector_type` (`"forgejo"` for this
connector; present on the unreadable record too), `protected`,
`status_checks_required`, `enforced`, `state`, `required_contexts`,
`required_checks` and `reason`. `required_checks` is one
`{"context": name, "app_id": null}` entry per required context.

Forgejo has no app-pinned required checks, so the read never reports
`required_by_app_only`. It can report `enforced` (`required`), `advisory`
(`not_required`, `status_checks_not_required`, `branch_not_protected`) and
`unknown` (`protection_unreadable`). The complete reason table is in
[`required-status-check-contract.md`](./required-status-check-contract.md).

Example record:

```json
{
  "context": "farna-control/verdict",
  "branch": "main",
  "connector_type": "forgejo",
  "protected": true,
  "status_checks_required": true,
  "enforced": true,
  "state": "enforced",
  "required_contexts": ["farna-control/verdict"],
  "required_checks": [{"context": "farna-control/verdict", "app_id": null}],
  "reason": "required"
}
```

## Making the check required

In the Forgejo repository, open **Settings → Branches**, add or edit the branch
protection rule for the target branch (usually `main`), enable the rule's
status-check requirement ("Require status checks to pass"), and add
`farna-control/verdict` to the rule's status check contexts. Through the API,
set `enable_status_check: true` and include `"farna-control/verdict"` in
`status_check_contexts` on the branch protection rule. The rule stores the exact
context string, so keep the published `context` unchanged. To bind repository
administrators too, enable **Apply to admins** (`apply_to_admins: true`) on the
rule; instance administrators can still bypass it (see the caveat below).

After the rule is saved, `query("branch_protection")` (and a commit-status write
that supplies `branch`) returns `state: "enforced"` and `reason: "required"`.

### Administrator bypass caveat

Forgejo branch protection has an `apply_to_admins` option (default `false`; the
UI label is **Apply to admins**; also settable through the branch protection
API). Repository administrators can bypass branch protection unless
`apply_to_admins` is enabled on the rule, and instance administrators can bypass
branch protection even when it is enabled. The connector's Forgejo read uses the
shared Gitea Branch fields (`enable_status_check` and `status_check_contexts`)
and does not read `apply_to_admins`, so it reports the branch's status-check
configuration, not admin bypass behaviour.
