# Forgejo required status check (Farna Control verdict)

Farna Control does not merge pull requests. It publishes a delivery verdict to a
Forgejo repository as a commit status under the stable context
`farna-control/verdict`, and reads branch protection to report whether that
status is actually required. This document is the Forgejo contract (FAR-2917).
The shared contract for all forges is
[`required-status-check-contract.md`](./required-status-check-contract.md).

`ForgejoConnector` is a thin subclass of the Gitea connector: Forgejo exposes
the same Gitea-compatible `/api/v1` API (the connector documents compatibility
with the Gitea 1.22 API), so it inherits every query and write resource,
including `query("branch_protection")` and `write("commit_status")`. Resource
names, request paths, fields, validation, record shape and enforcement
semantics are identical to Gitea. The full behaviour reference is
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
`target_url`, `status_id`, `url`). When `branch` is supplied, the write reads
protection first and adds `enforcement` to the result; a read failure leaves no
status published.

### Reading enforcement

1. `GET /api/v1/repos/{owner}/{repo}/branches/{branch}` (branch percent-encoded;
   a missing repository or branch is an error, not advisory).
2. `protected` must be a boolean; an unreadable body reports `unknown` /
   `protection_unreadable`.
3. `protected: false` reports `advisory` / `branch_not_protected`.
4. When protected, read `enable_status_check` and `status_check_contexts` from
   the branch object, or from
   `GET /api/v1/repos/{owner}/{repo}/branch_protections/{name}` when the
   branch's `effective_branch_protection_name` names a rule (the name
   percent-encoded). A missing rule after the branch said protected, a
   non-object/invalid JSON body, or missing/wrongly typed fields reports
   `unknown` / `protection_unreadable`.
5. `enable_status_check: false` reports `advisory` /
   `status_checks_not_required`. `enable_status_check: true` reports `enforced`
   / `required` when `context` is in `status_check_contexts`, otherwise
   `advisory` / `not_required`.

The record keys are `context`, `branch`, `protected`, `status_checks_required`,
`enforced`, `state`, `required_contexts`, `required_checks` and `reason`.
`required_checks` is one `{"context": name, "app_id": null}` entry per required
context.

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
context string, so keep the published `context` unchanged.

After the rule is saved, `query("branch_protection")` (and a commit-status write
that supplies `branch`) returns `state: "enforced"` and `reason: "required"`.
