# Runner workspace folder allowlist

The built-in runner works inside host folders that an administrator has
explicitly allowlisted for the organisation. A run can only see and modify the
folder it selects (or its own ephemeral workspace when none is selected) — never
the host filesystem root or sibling folders.

## Default workspace folder

Each install provides one default host workspace folder so a local install has
something the runner can use before any manual configuration:

| Install path | Default folder |
|---|---|
| Linux native installer | `~/.farna-control/workspace` |
| macOS native installer | `~/.farna-control/workspace` |
| Windows native installer | `%USERPROFILE%\.farna-control\workspace` |
| Docker Compose (dev stack) | `${PWD}/local/workspace` on the host, mounted at `/var/lib/farna/workspace` |
| Docker Compose (all-in-one bundle) | `${PWD}/local/workspace` on the host, mounted at `/var/lib/farna/workspace` |

Override the folder with `FARNA_CONTROL_LOCAL_WORKSPACE_DIR` (an absolute path;
also accepted as `Settings.local_workspace_dir`). The installers create the
folder idempotently with owner-only permissions where the platform supports
it; an existing folder is never recreated, emptied or overwritten on upgrade.

On first allowlist read for an organisation that has never had a workspace
folder block, the backend automatically adds the default folder to the
organisation allowlist (deterministic id, labelled "Default workspace"), so it
is selectable out of the box. Removing every entry persists (the block exists
with an empty object), so an explicit removal is not silently undone.

### Compose: host/container path mapping and ownership

Inside Compose `/var/lib/farna/workspace` is a path in the app container, while
the Docker runner's bind source is resolved by the Docker daemon on the HOST.
Each Compose stack therefore passes BOTH paths for the default folder:

- `FARNA_CONTROL_LOCAL_WORKSPACE_DIR=/var/lib/farna/workspace` — the
  app-visible path used by the local (OS-sandboxed) runner and stored in the
  seeded default allowlist entry.
- `FARNA_CONTROL_LOCAL_WORKSPACE_HOST_DIR=${PWD}/local/workspace` — the
  Docker-daemon-visible host path, and the SAME host path the app services
  mount. The source expression is shared between the app mounts, the
  `workspace-init` mount and the environment value so they cannot disagree. Set
  the variable explicitly if Compose is invoked from a directory other than the
  stack root, or on a platform without `PWD`.

The Docker provider translates the default folder's bind source to
`FARNA_CONTROL_LOCAL_WORKSPACE_HOST_DIR` only when the selected entry is the
seeded default (matched by its deterministic id and canonical path) and the
mapped value comes exclusively from that server-side setting — a profile, the
API or the allowlist store can never supply a host path. `workspace_path` in a
profile is refused. Native installs leave the host-dir variable empty, so the
default folder path is identical for both runners.

`workspace-init` (a one-shot root service in each Compose file, reusing the
`postgres:16-alpine` image already in the stack) runs before the app services
(`condition: service_completed_successfully`) and creates the bind folder if
missing, then sets ownership and mode:

| Stack | Owner | Group | Mode | Why |
|---|---|---|---|---|
| Dev stack (`docker-compose.yml`) | `10001` (`appuser`) | `1001` (Docker runner uid/gid) | `0770` | app local runner writes as owner; `runner_docker` workspaces run as `1001:1001` |
| Local dev compose (`docker-compose.local.yml`) | `10001` | `1001` | `0770` | same users as the dev stack workers |
| All-in-one prod compose (`deploy/compose/docker-compose.prod.yml`) | `33` (`www-data`) | `1001` | `0770` | app runs as `www-data`; `runner_docker` workspaces run as `1001:1001` |

No world access is granted, and container privileges are unchanged. On Docker
Desktop hosts the bind mount's ownership may be virtualised by the host file
sharing layer; the ownership above is what the Linux engine enforces.

## Selecting a folder for a run

Selection is explicit in the environment profile's `config_json`:

```yaml
config_json:
  workspace_folder_id: "<uuid of an allowlisted folder>"
```

- `workspace_folder_id` is validated server-side at dispatch, against the
  organisation's CURRENT allowlist, immediately before workspace creation
  (route resolution does not resolve it early). A missing, removed or
  de-selected folder fails closed with a typed `SandboxDispatchUnboundError`
  subclass (`WorkspaceFolderRefusedError`, codes
  `workspace_folder_not_allowlisted`, `workspace_folder_unavailable`,
  `workspace_folder_id_invalid`).
- A raw `config_json.workspace_path` is refused (`workspace_path_not_allowed`):
  a profile may never name an arbitrary host path.
- Host workspace selection is supported only on `local` and `runner_docker`
  profiles. A profile on any other provider (E2B, Kubernetes) that carries
  `workspace_folder_id` or `workspace_path` is refused at dispatch with
  `workspace_selection_unsupported` rather than silently running in an
  ephemeral workspace with no mount or audit record.
- No selection keeps the provider's default ephemeral workspace.

### Mount model and read-only support

- **Local (OS-sandboxed) runner**: the selected host folder itself is the run
  workspace. The raw selection is carried from route resolution to
  `LocalRuntimeProvider.create_workspace`, which re-reads/revalidates the
  current allowlist immediately before mounting. Writes are live on the host
  folder (no copy-back; nothing is lost). Teardown detaches the workspace and
  **never deletes** the host folder.
- **Read-only folders work on the Docker runner only.** The Docker provider
  bind-mounts the selected folder at `/workspace` with `:ro` when the folder is
  marked read-only (`/home/user` stays a writable tmpfs for runner control
  files, so the agent still writes its prompt/output). The OS-sandboxed local
  runner grants its workspace read-write and cannot enforce a read-only mount;
  dispatching a read-only folder on a `local` profile is refused with
  `workspace_read_only_unsupported` before any workspace is created, and the
  Runners UI disables the read-only option when no Docker engine is configured.
- **Docker runner**: only the selected folder is bind-mounted at `/workspace`
  inside the workspace container (`rw`, or `ro`). `FARNA_CONTROL_WORKSPACE_DIR=/workspace`
  is exported in the container and the working directory is `/workspace`. No
  host root or sibling folder is mounted.

### Platform notes

- **Linux native installs**: the native default is created owner-only (`0700`)
  for the local OS-sandboxed runner. If the Docker runner is enabled on the same
  host, grant uid/gid `1001:1001` the required access to the selected folder
  (for example `chgrp 1001 <folder>` and `chmod 0770 <folder>`, or select a
  folder already accessible to that uid); dispatch refuses a visible folder
  whose mode does not grant the Docker runner user the required bits with
  `workspace_folder_not_accessible_to_runner`. Native installs do not set
  `FARNA_CONTROL_LOCAL_WORKSPACE_HOST_DIR`; the Docker runner uses the same
  canonical path because the app and daemon share the host filesystem.
- **Docker Desktop (macOS/Windows)**: the selected folder must be inside the
  Docker Desktop file-sharing allowlist. The provider normalises host paths to
  forward-slash form for the bind spec. In Compose, the host path is mounted
  into the app at `/var/lib/farna/workspace` and passed as
  `FARNA_CONTROL_LOCAL_WORKSPACE_HOST_DIR`; the management API validates paths
  inside the app container, so a custom folder must be mounted into the app (or
  use the seeded default, which is translated automatically). A host-only
  unmounted path is refused by the app path validator.
- **WSL2 engine**: use the Linux-visible path (`/mnt/c/...`) for a custom
  mounted folder, which is the path the Docker daemon sees.
- **SELinux hosts**: bind mounts use plain `rw`/`ro`; on an enforcing SELinux
  host the folder may need an appropriate context/relabel outside Farna Control.

## Path rules

Every addition and every dispatch re-validates the path:

- must be a non-empty string without NUL/control characters;
- must not contain a `..` traversal component;
- must not be a filesystem root (POSIX `/`, Windows drive root, UNC root) —
  before or after symlink resolution;
- must be absolute after `~` expansion;
- must exist and be a directory;
- symlinks are resolved (`realpath` semantics) and the canonical resolved path
  is stored; a stored path that no longer resolves to itself (for example a
  retargeted symlink) is refused at dispatch;
- allowlist entries are roots: selecting an entry mounts exactly that directory.
  A subfolder is not implicitly selectable through an allowed root — add it as
  its own entry. A symlink inside an allowlisted folder that points outside it
  is not mounted by the bind itself; the sandbox file-I/O path resolver
  (`_resolve_workspace_path` for the local runner) resolves each path through
  the shared `validate_path_within_root` containment predicate and rejects an
  escaping symlink.

An organisation may allowlist at most **20** folders. `POST /api/v1/runners/workspaces`
enforces the cap atomically with the uniqueness check (both run under the
organisation row lock in the same transaction as the write) and returns a
typed `workspace_folder_limit_reached` conflict when full. Legacy/corrupted
blocks with more entries are truncated deterministically at read time (the
default entry is kept first) so list and dispatch responses stay bounded.

## API and UI

| Method | Path | Permission | Purpose |
|---|---|---|---|
| `GET` | `/api/v1/runners/workspaces` | `runners.status` (admin) | List allowlisted folders (resolved absolute path) + runner capability status |
| `GET` | `/api/v1/runners/workspaces/capability` | `environment_profile.test` (operator) | Non-sensitive runner readiness, default-folder existence and supported mounts — never a host path |
| `POST` | `/api/v1/runners/workspaces` | `runners.status` (admin) | Add an allowlisted folder (`path`, optional `name`, `read_only`) |
| `DELETE` | `/api/v1/runners/workspaces/{folder_id}` | `runners.status` (admin) | Remove an allowlist entry (never deletes the host folder) |

Adding/removing entries writes `runner_workspace_folder_added` /
`runner_workspace_folder_removed` audit events carrying the folder id (the
audit `resource_id`), display name and flags — never a host path. Each dispatch
writes `runner_workspace_mounted` (only after the workspace was successfully
created) or `runner_workspace_mount_refused` with the folder id, default /
read-only flags, provider type, outcome code and run/node/profile identifiers —
never a host path or path-bearing exception text. The allowlist management
response is the only place a resolved path is returned.

The Runners page (Admin > Runners > Profiles) shows a "Workspace folders" panel
where an admin can add a host folder by path, see the canonical resolved path
and read-only/default badges, and remove entries after an inline confirmation
(the removal never deletes the folder or its files). Rejected paths and the
allowlist cap show the typed error message inline.

## Storage

The allowlist lives in the existing organisation configuration store,
`organisations.settings_json["runner_workspace_folders"]`, keyed by folder id.
Add/remove lock the organisation row (`SELECT ... FOR UPDATE`) for the
transaction before reading the allowlist and write via the atomic settings
patch helper (`nested_patch` / `nested_delete`), so concurrent adds of one
canonical path cannot both succeed and concurrent add/remove operations cannot
drop each other's changes. No new table or migration is required.
