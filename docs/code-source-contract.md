# Code-source contract

The code-source contract is the provider-neutral boundary used when onboarding a
repository or local workspace. It lives in
`backend/src/farna/connectors/code_source.py` and deliberately describes only
the operations onboarding needs; it does not expose a forge-specific API.

## Provider discriminator

A `CodeSource` carries one provider discriminator:

- `github`
- `gitlab`
- `gitea`
- `bitbucket`
- `azure_repos`
- `local`

Remote providers supply a repository plus an owner (the GitLab namespace, the
Bitbucket workspace, or the Azure Repos project). Local is a first-class
provider: it requires a workspace reference and never uses `owner` or
`repository`. Local file reads and listings stay inside the filesystem
connector's chroot and reject path traversal; local is not a bypass around the
connector boundary.

Every source also carries a `ref` (non-empty, default `main`), an optional
credential reference and an optional subfolder.

## Declared capabilities

Capabilities are declared, never inferred from a connector's generic
`read`/`write` grant. The vocabulary is:

`resolve_ref`, `repository_metadata`, `read_file`, `list_files`,
`list_repositories`, `list_branches`, `list_pull_requests`, `get_pull_request`,
`create_branch`, `push_branch`, `create_pull_request`,
`post_pull_request_review`, `tracker_read`.

An operation a provider does not declare raises
`UnsupportedCodeSourceCapabilityError` (fail closed). It never falls back to
another forge's semantics. The matrix in
`docs/code-source-capability-matrix.md` is the declaration of record; tests
parse that table and assert it matches `CODE_SOURCE_CAPABILITIES`.

## Native terminology

`native_terminology(provider)` supplies the nouns the onboarding UI needs so it
does not use GitHub wording for GitLab. GitLab uses `project`, `merge request`
and `approval`; Azure Repos uses `approval` for review decisions; the remaining
forges use `repository`, `pull request` and `review`.

## Bounded onboarding listings

The connector hub exposes provider-neutral listing methods backed by the
connector's existing `query` contract:

- `code_source_repositories` — repositories/projects
- `code_source_branches` — branches for one repository/project
- `code_source_pull_requests` — open pull/merge requests for one repository/project

Each has a limit bounded to 1..100 and a provider cursor. Results are normalised
to a shared item shape and carry the provider's cursor in `next_cursor`.

The REST surface is exposed under the existing connector routes:

- `GET /api/v1/connectors/{connector_id}/code-source`
- `GET /api/v1/connectors/{connector_id}/code-source/repositories`
- `GET /api/v1/connectors/{connector_id}/code-source/branches`
- `GET /api/v1/connectors/{connector_id}/code-source/pull-requests`
- `POST /api/v1/connectors/{connector_id}/code-source/operations` — run one
  declared code-source operation through the same provider-neutral adapter

These routes use the existing connector permission, tenant RLS boundary,
credential decryption and connector ACL. Upstream failures are mapped to typed
provider-neutral errors: `not_found`, `no_access`, `rate_limited`,
`missing_scope`, `unsupported_capability` and a generic `provider_error`.
