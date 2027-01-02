# GitLab required status check (Farna Control verdict)

Farna Control never merges GitLab merge requests. It publishes a delivery
verdict to a GitLab project as a commit status named `farna-control/verdict`,
and reads branch protection to report whether that status is actually
required. This document is the GitLab contract (FAR-2917). The shared contract
for all forges is
[`required-status-check-contract.md`](./required-status-check-contract.md).

GitLab differs from the other forges in one way that shapes every answer this
connector gives: a plain commit status cannot be a required status check on
GitLab. Read **The GitLab gap** below before relying on the enforcement record.

## The GitLab gap

GitLab's "Status checks must succeed" project setting
(`only_allow_merge_if_all_status_checks_passed`, shown in the UI as "Status
checks must succeed") gates **External Status Checks**, not plain commit
statuses. An External Status Check is answered **per merge request** via
`POST /projects/:id/merge_requests/:iid/status_check_responses`. A plain commit
status created with the commit status API and named `farna-control/verdict`
cannot satisfy an External Status Check.

So the GitLab enforcement read is honest and fail-closed:

- It can **never** report `enforced` and never emits the reason `required`.
- When the project requires status checks and `farna-control/verdict` is the
  name of an applicable required External Status Check, it reports `state:
  "advisory"` with `reason: "required_by_app_only"`: the name is required, but
  only through a mechanism a plain commit status cannot satisfy.
- Otherwise it reports `advisory` with `reason: "not_required"` (or the other
  advisory reasons below).
- A protection configuration that cannot be read or interpreted reports
  `state: "unknown"` with `reason: "protection_unreadable"` (see the error
  table below).

What an operator should conclude: the Farna Control verdict is published and
visible on the commit, but **GitLab branch protection does not block merges on
it today**. GitLab enforcement would require the External Status Check response
flow, which this connector does not implement. There is no connector setting or
token scope that changes this.

## Connector setup

- **Connector type:** `gitlab` (`ConnectorType.GITLAB`).
- **Credential:** `token`, a GitLab personal access token.
- **Configuration:** `base_url` is the API root. The default is
  `https://gitlab.com/api/v4`; a self-hosted instance passes its own API root,
  for example `https://gitlab.example.com/api/v4`.
- **Authentication:** requests send `Authorization: Bearer <token>` and
  `Accept: application/json`.

### Project identifier

The project is supplied as `project` or its alias `repo` (exactly one of the
two, never both) as a non-empty string: a slash-separated project path such as
`group/subgroup/project`, or a numeric project id written as a string. The
connector validates the value before percent-encoding it as a single path
segment, so `group/sub/project` becomes `group%2Fsub%2Fproject` in every request
path. Validation rejects any whitespace (including surrounding whitespace),
backslashes, empty segments (a leading, trailing or doubled `/`), `.` or `..`
segments, and any segment character outside `[A-Za-z0-9._-]`.

### Token permissions

GitLab scopes are coarse (`api` covers full read/write API access, `read_api` is
read-only, and `write_repository` covers repository writes):

| Operation | Required scope |
|---|---|
| Publish a commit status (`write("commit_status")`) | `api` |
| Read branch protection, project settings and External Status Checks | `read_api` or `api` |
| Connector operations generally | `api` implies `read_api` and `write_repository` |

The commit-status write requires the `api` scope
(`_WRITE_SCOPE_REQUIREMENTS["commit_status"]` in
`backend/src/farna/connectors/gitlab/__init__.py`). Before a write the connector
probes the token's declared scopes through the instance's
`/oauth/token/info` endpoint and fails fast with a `ValueError` when the scopes
are known and lack `api`. When the declared scopes cannot be determined the
check is skipped and the GitLab API enforces the scope on the request itself.

Reading branch protection, project settings and External Status Checks needs
API read access to the project. External Status Checks are a GitLab feature
available only on plans that offer them; the connector reads
`/projects/{encoded}/external_status_checks` when the project setting is on,
and any HTTP error from that read propagates.

## Publishing the verdict - `write("commit_status")`

```python
ConnectorPayload(
    resource="commit_status",
    data={
        "project": "group/sub/project",               # or the alias "repo"
        "sha": "<full 40- or 64-character commit sha>",
        "state": "success" | "failure",
        "description": "human-readable reason",       # optional
        "context": "farna-control/verdict",            # optional; defaults to the constant
        "target_url": "https://control.example/runs/1",  # optional
        "branch": "main",                              # optional; see below
    },
)
```

It calls, relative to the API base (`base_url`):

```
POST /projects/{encoded}/statuses/{sha}
```

with the JSON body:

```json
{
  "name": "farna-control/verdict",
  "state": "success",
  "description": "Farna Control delivery verdict passed",
  "target_url": "https://control.example/runs/1"
}
```

GitLab calls the check context `name`, so the connector sends `name` = `context`
(default `farna-control/verdict`). GitLab names the failing state `failed`, so a
Farna `state: "failure"` is sent as `"state": "failed"`; the returned `check`
reports Farna's vocabulary (`"state": "failure"`) again. `description` and
`target_url` are sent only when supplied.

The result is:

```json
{
  "check": {
    "context": "farna-control/verdict",
    "state": "success",
    "description": "Farna Control delivery verdict passed",
    "sha": "0123456789abcdef0123456789abcdef01234567",
    "target_url": "https://control.example/runs/1",
    "status_id": 71,
    "url": null
  }
}
```

`status_id` is the response `id`. A GitLab commit-status `POST` response carries
no `web_url` or `url` field, so `url` is normally `null`; the connector reads
`web_url` first and `url` second if a response ever carries either. `description`
is the empty string when omitted and `target_url` is `null` when omitted.

When `branch` is supplied, the write reads that branch's protection **first**
(see the next section) and adds the resulting record under `enforcement`. A
protection read that raises an HTTP error propagates and leaves no status
published. A protection response that cannot be interpreted does not raise: the
status is still published and the `unknown` / `protection_unreadable` record is
returned under `enforcement`:

```json
{
  "check": { "...": "as above" },
  "enforcement": {
    "context": "farna-control/verdict",
    "branch": "main",
    "connector_type": "gitlab",
    "protected": true,
    "status_checks_required": true,
    "enforced": false,
    "state": "advisory",
    "required_contexts": ["farna-control/verdict"],
    "required_checks": [{"context": "farna-control/verdict", "app_id": null}],
    "reason": "required_by_app_only"
  }
}
```

## Reading enforcement - `query("branch_protection")`

```python
ConnectorQuery(
    resource="branch_protection",
    filters={
        "project": "group/sub/project",      # or the alias "repo"
        "branch": "main",
        "context": "farna-control/verdict",  # optional; defaults to the constant
    },
)
```

`project` (or `repo`) and `branch` are required; `context` defaults to
`farna-control/verdict`. It returns one enforcement record.

Both paginated list reads (steps 2 and 4) request `per_page=100`, follow the
response `X-Next-Page` header, and are bounded to 100 pages. `X-Next-Page` is
parsed strictly: surrounding whitespace is trimmed; an absent or empty header,
or `0`, means the last page; any other non-empty value that is not a
non-negative ASCII integer (for example `abc`, `-1` or `1.5`) is malformed and
fails closed to `state: "unknown"`, `reason: "protection_unreadable"`.

The read sequence, relative to the API base:

1. **Branch exists:** `GET /projects/{encoded}/repository/branches/{branch}`
   (branch percent-encoded, so `release/1.0` becomes `release%2F1.0`). A
   missing branch propagates as the connector's API error (a `ValueError`
   wrapping the HTTP status); it is not reported as advisory.
2. **Branch protection:** `GET /projects/{encoded}/protected_branches` with
   `per_page=100`, following the response `X-Next-Page` header (bounded to 100
   pages). GitLab returns the protection rule name, which may be a wildcard
   (for example `release/*`) instead of the branch name, so the connector
   matches `branch` against each rule's `name` by exact match or GitLab's
   `*`-only wildcard. In a pattern, `*` matches any characters including `/`;
   every other character, including `?` and `[...]`, is literal. So `release/*`
   protects `release/1.0`, while `release/?` covers only the literal branch
   name `release/?`. When no rule matches, the record is `protected: false`,
   `enforced: false`, `state: "advisory"`, `reason: "branch_not_protected"`. A
   non-list body, a non-object entry, a missing/non-string/empty `name`, invalid
   JSON, a malformed `X-Next-Page` header, or more pages than the bound reports
   `state: "unknown"`, `reason: "protection_unreadable"`. An HTTP error on the
   list propagates.
3. **Project setting:** `GET /projects/{encoded}` and read
   `only_allow_merge_if_all_status_checks_passed`. A non-object body, a missing
   field or a non-boolean value reports `state: "unknown"`,
   `reason: "protection_unreadable"`. `false` reports `protected: true`,
   `status_checks_required: false`, `enforced: false`, `state: "advisory"`,
   `reason: "status_checks_not_required"`.
4. **External Status Checks:** when the setting is `true`, read
   `GET /projects/{encoded}/external_status_checks` with `per_page=100`,
   following the response `X-Next-Page` header (bounded to 100 pages). Each
   page body must be a JSON list. Each entry must be an object with a non-empty
   string `name` and an optional `protected_branches` list (absent or `null` is
   treated as an empty list) whose entries are objects with a string `name`. A
   non-list body on any page, a malformed entry, an `"protected_branches"` that
   is not such a list, a malformed `X-Next-Page` header, or more pages than the
   bound reports `state: "unknown"`, `reason: "protection_unreadable"`. An HTTP
   error on the list propagates.
5. **Applicable checks:** an entry applies to every branch when its
   `protected_branches` is absent or empty, and to a branch when a
   `protected_branches` entry has `name` equal to the branch or matching it
   with GitLab's `*`-only wildcard (`*` matches any characters including `/`;
   every other character is literal, so `release/*` protects `release/1.0`).
   The applicable names, de-duplicated in order, become `required_contexts`;
   `required_checks` is one `{"context": name, "app_id": null}` entry per
   applicable name.
6. **Verdict:** a plain commit status can never satisfy an External Status
   Check, so the record is always `enforced: false`, `state: "advisory"`. When
   `context` is in `required_contexts`, `reason` is `required_by_app_only`;
   otherwise `reason` is `not_required`. The read never returns `enforced` or
   `required`.

Every enforcement record carries `context`, `branch`, `connector_type`
(`"gitlab"` for this connector), `protected`, `status_checks_required`,
`enforced`, `state`, `required_contexts`, `required_checks` and `reason`. The
`connector_type` key is present on the unreadable record too.

Example advisory record:

```json
{
  "context": "farna-control/verdict",
  "branch": "main",
  "connector_type": "gitlab",
  "protected": true,
  "status_checks_required": true,
  "enforced": false,
  "state": "advisory",
  "required_contexts": ["farna-control/verdict"],
  "required_checks": [{"context": "farna-control/verdict", "app_id": null}],
  "reason": "required_by_app_only"
}
```

## What is required, and what is not

The verdict is published under the `farna-control/verdict` name and appears on
the commit status list for the SHA. GitLab does not block merges on a plain
commit status, so there is no branch-protection step that makes this check
enforced. The only GitLab mechanism in this area is External Status Checks,
answered per merge request through the response API; this connector does not
implement that flow and does not claim enforcement.

## Filters and data reference

`query("branch_protection")` filters:

| Filter | Required | Rule |
|---|---|---|
| `project` or `repo` | exactly one | Non-empty string: a numeric project id or a slash-separated project path. No whitespace or backslash; each segment must be `[A-Za-z0-9._-]+` with no empty, `.` or `..` segment. Never both keys. Percent-encoded as one path segment. |
| `branch` | yes | Non-empty string, a safe ref with no traversal or query characters. Whitespace is trimmed. |
| `context` | no | Defaults to `farna-control/verdict`; must be a non-empty string when supplied. |

`write("commit_status")` data:

| Key | Required | Rule |
|---|---|---|
| `project` or `repo` | exactly one | Same rules as the query filter. |
| `sha` | yes | Full 40- or 64-character hex Git object id. |
| `state` | yes | `success` or `failure` (sent to GitLab as `success` or `failed`). |
| `context` | no | Defaults to `farna-control/verdict`; must be a non-empty string. |
| `description` | no | Must be a string. |
| `target_url` | no | Must be a string. |
| `branch` | no | Non-empty safe ref; whitespace is trimmed. When supplied, reads protection before publishing and returns `enforcement`. |

A `query` input is validated before any request. A `write` input is validated
after the token-scope probe described above and before any request to the
project API, so a malformed payload never publishes a status. Every invalid
input raises a `ValueError`; most connector-specific messages name GitLab and
the resource, while shared ref/branch validation from
`backend/src/farna/connectors/base.py` is generic (its messages begin
`ref must...`).

## Error semantics

| Situation | Behaviour |
|---|---|
| Branch missing | The read fails with the HTTP status (via the connector's API error); never advisory. |
| Malformed `X-Next-Page` header on either paginated list read (non-empty, not a non-negative integer) | `state: "unknown"`, `reason: "protection_unreadable"`; `0`, absent or empty is the last page. |
| Branch exists but no protected-branch rule matches it (exact name or `*` wildcard) | `protected: false`, `state: "advisory"`, `reason: "branch_not_protected"`. |
| Protected-branch list malformed (non-list body, non-object entry, missing/non-string/empty `name`, invalid JSON), malformed `X-Next-Page` header, or more pages than the 100-page bound | `state: "unknown"`, `reason: "protection_unreadable"`. |
| Project setting missing, non-boolean, or project body unreadable | `state: "unknown"`, `reason: "protection_unreadable"`. |
| External Status Checks response malformed (non-list page, bad entry, bad `protected_branches`), invalid JSON, malformed `X-Next-Page` header, or more pages than the 100-page bound | `state: "unknown"`, `reason: "protection_unreadable"`. |
| HTTP error on any read (for example `403` on the protected-branch list, project settings or external status checks) | Propagates as the connector's API error. |
| Commit-status write with `branch` and a protection read that raises an HTTP error | The read fails first and no status is published. |
| Commit-status write with `branch` and a protection response that cannot be interpreted | The read returns `state: "unknown"`, `reason: "protection_unreadable"` without raising; the status is still published and the `unknown` record is returned under `enforcement`. |
| Token declared scopes known and missing `api` for a commit-status write | `ValueError` before any request to the project API (the write first probes `/oauth/token/info` to read the token's declared scopes). |
| Invalid query input | `ValueError` before any request. |
| Invalid write input | `ValueError` after the token-scope probe and before any project API request; a malformed payload never publishes a status. |

Treat `unknown` as not enforced; it is deliberately distinct from `advisory`.
The full shared state and reason table is in
[`required-status-check-contract.md`](./required-status-check-contract.md).
