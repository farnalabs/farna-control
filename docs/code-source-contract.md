# Code-source contract

The code-source contract is the provider-neutral boundary used when onboarding a
repository or local run directory. It lives in
`backend/src/farna/connectors/code_source.py` and deliberately describes only
the operations onboarding needs; it does not expose a forge-specific API.

## Provider discriminator

A `CodeSource` carries one provider discriminator:

- `github`
- `gitlab`
- `gitea`
- `forgejo`
- `bitbucket`
- `azure_repos`
- `local`

Remote providers supply a repository plus an owner (the GitHub/Gitea/Forgejo
owner, the Bitbucket workspace, or the Azure Repos project). GitLab also
accepts a namespace-qualified repository path without a separate owner. Local
is a first-class provider: it requires a workspace reference and never uses
`owner` or `repository`. Local file reads and listings stay inside the filesystem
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

`resolve_ref` resolves branches for every forge that declares it. GitHub also
resolves tags and commit SHAs; GitLab, Gitea, Forgejo, Bitbucket and Azure Repos
resolve branches only in this release.

An operation a provider does not declare raises
`UnsupportedCodeSourceCapabilityError` (fail closed). It never falls back to
another forge's semantics. The matrix in
`docs/code-source-capability-matrix.md` is the declaration of record; tests
parse that table and assert it matches `CODE_SOURCE_CAPABILITIES`.

Pull-request review reads use the declared `get_pull_request` capability:
`get_pull_request_diff`, `list_pull_request_files`, `list_checks` and
`list_pull_request_reviews` accept pull number, repository/owner and bounded
listing parameters and normalise each provider's response through the existing
`pr_diff`, `pr_files`, `checks` and `pull_reviews` query resources. Azure Repos
does not expose a raw pull-request diff endpoint, so its diff is built from the
changed files read at the target and source refs; a pull request carrying no
source or target ref fails closed with a validation error rather than falling
back to `main`. Provider check normalisation preserves a structured check name
such as Azure Repos `context.name` and its `targetUrl`. Review posting uses
`post_pull_request_review`; GitHub, GitLab, Gitea, Forgejo and Bitbucket accept
`approve`, `request_changes` and `comment` (GitLab posts a comment as a
merge-request note and Bitbucket also posts the review body as a comment so
the findings and retry marker are visible), while Azure Repos has no
review-posting capability and fails closed.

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

Each has a limit bounded to 1..100 and an opaque provider cursor. Results are
normalised to a shared item shape. `next_cursor` carries the upstream next-page
cursor when the provider supplies one (GitHub Link URL, GitLab `X-Next-Page`,
Gitea and Forgejo page number, Bitbucket `next` URL) and is `null` when there
is no next page or the provider has no next-page token; pass a returned cursor
back unchanged to fetch the next page. Azure Repos listings are sliced
client-side to the requested `limit` and return a numeric offset cursor for the
remainder.

The REST surface is exposed under the existing connector routes:

- `GET /api/v1/connectors/{connector_id}/code-source`
- `GET /api/v1/connectors/{connector_id}/code-source/repositories`
- `GET /api/v1/connectors/{connector_id}/code-source/branches`
- `GET /api/v1/connectors/{connector_id}/code-source/pull-requests`
- `POST /api/v1/connectors/{connector_id}/code-source/operations` — run one
  declared code-source operation through the same provider-neutral adapter

The read/listing routes require `connector.list` (viewer). The operations route
can read files and perform writes with the connector's stored credentials, so
it requires `connector.update` (operator). Both use the tenant RLS boundary,
credential decryption and connector ACL. Upstream failures are mapped to typed
provider-neutral errors: `not_found`, `no_access`, `rate_limited`,
`missing_scope`, `unsupported_capability`, `validation_failed` and a generic
`provider_error`.
