# Code-source capability and validation matrix

This matrix is the declaration of record for the provider-neutral code-source
contract (`backend/src/farna/connectors/code_source.py`). A provider declares
only operations it implements. Any operation outside its declared set raises
`UnsupportedCodeSourceCapabilityError`; there is no implicit fallback to
another forge.

`tests/unit/connectors/test_code_source_capability_matrix.py` parses the
Declared capabilities column below and fails if it differs from
`CODE_SOURCE_CAPABILITIES`.

## Declared capabilities

| Provider | Declared capabilities | Unsupported |
|---|---|---|
| `github` | `resolve_ref`, `repository_metadata`, `read_file`, `list_files`, `list_repositories`, `list_branches`, `list_pull_requests`, `get_pull_request`, `create_branch`, `push_branch`, `create_pull_request`, `post_pull_request_review`, `tracker_read` | — |
| `gitlab` | `resolve_ref`, `repository_metadata`, `read_file`, `list_files`, `list_repositories`, `list_branches`, `list_pull_requests`, `get_pull_request`, `create_branch`, `push_branch`, `create_pull_request`, `post_pull_request_review`, `tracker_read` | — |
| `gitea` | `resolve_ref`, `repository_metadata`, `read_file`, `list_files`, `list_repositories`, `list_branches`, `list_pull_requests`, `get_pull_request`, `create_branch`, `push_branch`, `create_pull_request`, `post_pull_request_review`, `tracker_read` | — |
| `forgejo` | `resolve_ref`, `repository_metadata`, `read_file`, `list_files`, `list_repositories`, `list_branches`, `list_pull_requests`, `get_pull_request`, `create_branch`, `push_branch`, `create_pull_request`, `post_pull_request_review`, `tracker_read` | — |
| `bitbucket` | `resolve_ref`, `repository_metadata`, `read_file`, `list_files`, `list_repositories`, `list_branches`, `list_pull_requests`, `get_pull_request`, `create_branch`, `push_branch`, `create_pull_request`, `post_pull_request_review`, `tracker_read` | — |
| `azure_repos` | `resolve_ref`, `repository_metadata`, `read_file`, `list_files`, `list_repositories`, `list_branches`, `list_pull_requests`, `get_pull_request`, `create_branch`, `push_branch`, `create_pull_request` | `post_pull_request_review`, `tracker_read` |
| `local` | `read_file`, `list_files` | `resolve_ref`, `repository_metadata`, `list_repositories`, `list_branches`, `list_pull_requests`, `get_pull_request`, `create_branch`, `push_branch`, `create_pull_request`, `post_pull_request_review`, `tracker_read` |

## Capability semantics

`resolve_ref` resolves branches for every forge that declares it. GitHub
additionally resolves tags and commit SHAs; GitLab, Gitea, Bitbucket and Azure
Repos resolve branches only through their branch endpoint in this release;
Forgejo does the same through the shared Gitea arm.

## Native terminology

| Provider | Repository noun | Pull request noun | Review noun |
|---|---|---|---|
| `github` | repository | pull request | review |
| `gitlab` | project | merge request | approval |
| `gitea` | repository | pull request | review |
| `forgejo` | repository | pull request | review |
| `bitbucket` | repository | pull request | review |
| `azure_repos` | repository | pull request | approval |
| `local` | repository | pull request | review |

## Validation evidence

| Provider | Mocked connector proof (no live network) |
|---|---|
| `github` | `backend/tests/unit/connectors/test_code_source_providers.py::test_github_operations_and_bounded_listing` |
| `gitlab` | `backend/tests/unit/connectors/test_code_source_providers.py::test_gitlab_operations_and_bounded_listing` |
| `gitea` | `backend/tests/unit/connectors/test_code_source_providers.py::test_gitea_operations_and_bounded_listing` |
| `forgejo` | `backend/tests/unit/connectors/test_gitlab_required_check.py::test_shared_code_source_adapter_handles_forgejo_branches` (branch listing, pull-request creation and review through the shared Gitea arm) |
| `bitbucket` | `backend/tests/unit/connectors/test_code_source_providers.py::test_bitbucket_operations_and_bounded_listing` |
| `azure_repos` | `backend/tests/unit/connectors/test_code_source_providers.py::test_azure_repos_operations_and_bounded_listing` |
| `local` | `backend/tests/unit/connectors/test_code_source_providers.py::test_local_operations_respect_workspace_policy` |

Negative capability refusals are proven in
`backend/tests/unit/connectors/test_code_source_capability_matrix.py` and typed
upstream errors in
`backend/tests/unit/connectors/test_code_source_errors.py`.
