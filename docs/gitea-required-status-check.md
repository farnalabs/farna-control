# Gitea required status check (Farna Control verdict)

Farna Control does not merge pull requests. It publishes a delivery verdict to
a Gitea repository as a commit status under the stable context
`farna-control/verdict`, and reads branch protection to report whether that
status is actually required. This document is the Gitea contract (FAR-2917).
The shared contract for all forges is
[`required-status-check-contract.md`](./required-status-check-contract.md).

Gitea and Forgejo share the same Gitea-compatible API, so their contracts are
identical apart from the connector type, default instance and error labels. If
you use Forgejo, see
[`forgejo-required-status-check.md`](./forgejo-required-status-check.md); this
page remains the full reference for the shared behaviour.

## Connector setup

- **Connector type:** `gitea` (`ConnectorType.GITEA`).
- **Credential:** `token`, a Gitea personal access token.
- **Configuration:** `base_url` is your Gitea instance root, for example
  `https://gitea.example.com`. The API is served at `/api/v1` relative to it.
  The connector's default `base_url` is `https://codeberg.org`, so set
  `base_url` for your own instance.
- **Authentication:** requests send `Authorization: token <token>` and
  `Accept: application/json`.

### Token permissions

The connector's `REQUIRED_SCOPES` are `read:user`, `read:repository` and
`write:repository`, and its health check reports missing scopes by probing
`/user` and `/repos`. For the required status check:

| Operation | Required token scope |
|---|---|
| Publish a commit status (`write("commit_status")`) | `write:repository` |
| Read branch protection (`query("branch_protection")`, and the `enforcement` block) | `read:repository` |
| Connector health check | `read:user` |

The branch-protection read uses the branch endpoint
(`GET /api/v1/repos/{owner}/{repo}/branches/{branch}`), so `read:repository`
covers it. When a commit-status write supplies `branch`, it reads branch
protection **before** publishing, so a token with `write:repository` but not
`read:repository` fails on the read (an HTTP error that propagates) before any
status is posted.

## Publishing the verdict - `write("commit_status")`

```python
ConnectorPayload(
    resource="commit_status",
    data={
        "repo": "owner/repo",
        "sha": "<full 40- or 64-character commit sha>",
        "state": "success" | "failure",
        "description": "human-readable reason",       # optional
        "context": "farna-control/verdict",            # optional; defaults to the constant
        "target_url": "https://control.example/runs/1",  # optional
        "branch": "main",                              # optional; see below
    },
)
```

It calls:

```
POST /api/v1/repos/{owner}/{repo}/statuses/{sha}
```

with the JSON body:

```json
{
  "state": "success",
  "context": "farna-control/verdict",
  "description": "Farna Control delivery verdict passed",
  "target_url": "https://control.example/runs/1"
}
```

`state` is sent as the Farna verdict (`success` or `failure`), `context`
defaults to `farna-control/verdict`, and `description` and `target_url` are sent
only when supplied. The result is:

```json
{
  "check": {
    "context": "farna-control/verdict",
    "state": "success",
    "description": "Farna Control delivery verdict passed",
    "sha": "0123456789abcdef0123456789abcdef01234567",
    "target_url": "https://control.example/runs/1",
    "status_id": 7,
    "url": "https://gitea.example/owner/repo/statuses/7"
  }
}
```

`status_id` and `url` are read from the status API response (`null` when the
response omits them or is not a JSON object). `description` is the empty string
when omitted and `target_url` is `null` when omitted.

When `branch` is supplied, the write reads that branch's protection **first**
(see the next section) and adds the resulting record under `enforcement`:

```json
{
  "check": { "...": "as above" },
  "enforcement": {
    "context": "farna-control/verdict",
    "branch": "main",
    "connector_type": "gitea",
    "protected": true,
    "status_checks_required": true,
    "enforced": true,
    "state": "enforced",
    "required_contexts": ["farna-control/verdict"],
    "required_checks": [{"context": "farna-control/verdict", "app_id": null}],
    "reason": "required"
  }
}
```

A protection read that raises an HTTP error propagates and leaves no status
published. A protection response that cannot be interpreted does not raise: the
read returns an `unknown` / `protection_unreadable` record and the connector
still publishes the status, returning that record under `enforcement`.

## Reading enforcement - `query("branch_protection")`

```python
ConnectorQuery(
    resource="branch_protection",
    filters={
        "repo": "owner/repo",
        "branch": "main",
        "context": "farna-control/verdict",  # optional; defaults to the constant
    },
)
```

`repo` and `branch` are required; `context` defaults to `farna-control/verdict`.
It returns one enforcement record.

The read is built against the Gitea 1.22 Branch object, which carries the
effective protection and status-check fields directly. `enable_status_check`
must be present and boolean. When it is `false`, `status_check_contexts` is
ignored whatever its shape (Gitea stores a nil slice and returns `null` there).
When it is `true`, a `null` or missing `status_check_contexts` is treated as an
empty list, while a non-array or an array with a non-string or empty entry
reports `state: "unknown"` with `reason: "protection_unreadable"`; it is never
downgraded to advisory.

The read sequence is:

1. `GET /api/v1/repos/{owner}/{repo}/branches/{branch}` (the branch name is
   percent-encoded, so `release/1.0` becomes `release%2F1.0`). A missing
   repository or branch returns an HTTP error that propagates; it is an error,
   not an advisory answer.
2. The branch object must be a JSON object with a boolean `protected` field.
   A non-object or missing/non-boolean `protected` reports
   `state: "unknown"`, `reason: "protection_unreadable"`.
3. If `protected` is `false`, the record is `protected: false`, `enforced: false`,
   `state: "advisory"`, `reason: "branch_not_protected"`.
4. If `protected` is `true`, the connector reads `enable_status_check` and
   `status_check_contexts` directly from the branch object (no separate
   branch-protection rule fetch). `enable_status_check` must be a boolean;
   missing or non-boolean reports `state: "unknown"`,
   `reason: "protection_unreadable"`.
5. If `enable_status_check` is `false`, `status_check_contexts` is ignored
   whatever its shape (Gitea stores a nil slice and returns `null` there). The
   record is `protected: true`, `status_checks_required: false`,
   `enforced: false`, `state: "advisory"`,
   `reason: "status_checks_not_required"`, with empty `required_contexts` and
   `required_checks`.
6. If `enable_status_check` is `true`, `status_check_contexts` may be `null` or
   absent (treated as an empty list) or an array of non-empty strings. A
   non-array, or an array with a non-string or empty entry, reports
   `state: "unknown"`, `reason: "protection_unreadable"`. Contexts are
   de-duplicated in order and are glob patterns, not exact names; step 7
   describes matching.
7. Each configured context is a Gitea/Forgejo glob pattern matched against the
   published `context`. Gitea and Forgejo compile patterns with glob syntax and
   no separator mode: an exact name matches as before; `*` matches any
   characters including `/` (`**` behaves the same), `?` matches one character,
   `[abc]`/`[a-z]`/`[!abc]` are character classes and ranges, `{a,b}` alternates
   (nesting is allowed), `\` escapes the next character, every other character
   is literal, and the whole context must match the whole pattern. A pattern
   that matches yields `enforced: true`, `state: "enforced"`,
   `reason: "required"`; no matching pattern yields `enforced: false`,
   `state: "advisory"`, `reason: "not_required"`. `required_contexts` reports
   the configured patterns as stored, de-duplicated in order, and
   `required_checks` is one `{"context": pattern, "app_id": null}` entry per
   pattern. An invalid glob pattern (for example an unclosed `[` or `{`, an
   empty class, a reversed range or a trailing `\`) makes the configuration
   unreadable: `state: "unknown"`, `reason: "protection_unreadable"`, never
   advisory. With an empty, `null` or missing contexts list (with checks
   enabled), `required_contexts` is empty and the read reports
   `status_checks_required: true`, `enforced: false`, `state: "advisory"`,
   `reason: "not_required"` for the requested context; Gitea then requires the
   latest commit status to succeed rather than a named context.

Every enforcement record carries `context`, `branch`, `connector_type`
(`"gitea"` for this connector), `protected`, `status_checks_required`,
`enforced`, `state`, `required_contexts`, `required_checks` and `reason`. The
`connector_type` key is present on the unreadable record too.

Gitea has no app-pinned required checks, so a required context is always
satisfiable by a plain commit status and the read never reports
`required_by_app_only`.

The enforcement read is a point-in-time read of the protection rule for the
named `branch`. A published status is attached to the `sha` in the write; if the
branch moves to a new head commit the earlier status belongs to the old commit,
so publish a new verdict for the new SHA.

Example enforced record:

```json
{
  "context": "farna-control/verdict",
  "branch": "main",
  "connector_type": "gitea",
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

Gitea enforces status checks from the branch protection rule for the merge
target branch:

- **UI:** repository **Settings → Branches**, add or edit the protection rule
  for the target branch, enable the rule's status check requirement ("Require
  status checks to pass"), and add `farna-control/verdict` (or a glob pattern
  that matches it) to the rule's status check contexts. Save the rule.
- **API:** create or update the branch protection rule with
  `enable_status_check: true` and `status_check_contexts` containing
  `"farna-control/verdict"` or a glob pattern that matches it.

Each stored context is matched as a glob pattern, so `farna-control/verdict`
matches exactly and a pattern such as `farna-control/*` also covers the
published context. Keep the published `context` as `farna-control/verdict` (or
make sure an added pattern matches it). After the rule is saved, the enforcement
read returns `state: "enforced"` and `reason: "required"`.

The branch to protect and evaluate is the branch the merge would target
(usually `main`), not the branch the commit was authored on.

### Administrator bypass caveat

Gitea 1.22 has no enforce-admins setting on branch protection (it has no
`apply_to_admins` equivalent). Repository administrators can still bypass branch
protection by force-merging: the web interface's **Force merge** action, or the
merge API with `force_merge: true`. A required `farna-control/verdict` check
therefore cannot be enforced against repository administrators on Gitea 1.22.
The `branch_protection` read reports the branch's status-check configuration
(`enable_status_check` and `status_check_contexts`), not whether an administrator
can bypass it.

## Filters and data reference

`query("branch_protection")` filters:

| Filter | Required | Rule |
|---|---|---|
| `repo` | yes | Exactly `owner/name`: two non-empty, non-traversal segments, no whitespace, safe characters only. |
| `branch` | yes | Non-empty string, a safe ref with no traversal or query characters. Whitespace is trimmed. |
| `context` | no | Defaults to `farna-control/verdict`; must be a non-empty string when supplied. |

`write("commit_status")` data:

| Key | Required | Rule |
|---|---|---|
| `repo` | yes | Exactly `owner/name`; same rules as the query filter. |
| `sha` | yes | Full 40- or 64-character hex Git object id. |
| `state` | yes | `success` or `failure`. |
| `context` | no | Defaults to `farna-control/verdict`; must be a non-empty string. |
| `description` | no | Must be a string. |
| `target_url` | no | Must be a string. |
| `branch` | no | Non-empty safe ref; whitespace is trimmed. When supplied, reads protection before publishing and returns `enforcement`. |

Validation raises a `ValueError` before any network call. Most
connector-specific messages name Gitea and the resource (for example
`Gitea commit_status 'state' must be ...`), while shared branch/ref validation
from `backend/src/farna/connectors/base.py` is generic (its messages begin
`ref must...`).

## Error semantics

| Situation | Behaviour |
|---|---|
| Branch exists but is not protected | `protected: false`, `state: "advisory"`, `reason: "branch_not_protected"`; not an error. |
| Repository or branch missing | The HTTP status error propagates; never reported as advisory. |
| Branch response is not a JSON object, or `protected` is missing/non-boolean | `state: "unknown"`, `reason: "protection_unreadable"`. |
| `enable_status_check` is missing or not a boolean (including an older instance that does not return it) | `state: "unknown"`, `reason: "protection_unreadable"`. |
| `enable_status_check` is `false` | `status_check_contexts` is ignored whatever its shape (including `null`/missing); record is `advisory` / `status_checks_not_required`. |
| `enable_status_check` is `true` and `status_check_contexts` is a non-array, or contains a non-string or empty entry | `state: "unknown"`, `reason: "protection_unreadable"`. |
| `enable_status_check` is `true` and `status_check_contexts` is `null` or missing | Treated as an empty list: `status_checks_required: true`, `enforced: false`, `state: "advisory"`, empty `required_contexts`, `reason: "not_required"`. |
| Enabled checks on a protected branch and a configured context is not a valid glob pattern | `state: "unknown"`, `reason: "protection_unreadable"`. |
| Enabled checks, a configured glob pattern matches the requested context | `enforced: true`, `state: "enforced"`, `reason: "required"`. |
| Enabled checks, no configured glob pattern matches the requested context | `state: "advisory"`, `reason: "not_required"`. |
| Other HTTP error on a protection read (4xx/5xx) | Propagates as the underlying error. |
| Commit-status write with `branch` and a protection read that raises an HTTP error | The read fails first and no status is published. |
| Commit-status write with `branch` and a protection response that cannot be interpreted | The read returns `state: "unknown"`, `reason: "protection_unreadable"` without raising; the status is still published and the `unknown` record is returned under `enforcement`. |
| Invalid write or query input | `ValueError` before any request. |

Treat `unknown` as not enforced and fix the read; it is deliberately distinct
from `advisory`. The full shared state and reason table is in
[`required-status-check-contract.md`](./required-status-check-contract.md).
