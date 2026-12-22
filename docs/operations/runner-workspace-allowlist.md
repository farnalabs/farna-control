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
| Docker Compose (dev stack) | `./local/workspace` on the host, mounted at `/var/lib/farna/workspace` |
| Docker Compose (all-in-one bundle) | `./local/workspace` beside the compose file, mounted at `/var/lib/farna/workspace` |

Override the path with `FARNA_CONTROL_LOCAL_WORKSPACE_DIR` (an absolute path;
also accepted as `Settings.local_workspace_dir`). The installers and Compose
create the folder idempotently with owner-only permissions where the platform
supports it; an existing folder is never recreated, emptied or overwritten on
upgrade.

On first allowlist read for an organisation that has never had a workspace
folder block, the backend automatically adds the default folder to the
organisation allowlist (deterministic id, labelled "Default workspace"), so it
is selectable out of the box. Removing every entry persists (the block exists
with an empty object), so an explicit removal is not silently undone.

### Compose permission note

The dev-stack app services run as `appuser` (uid 10001); the all-in-one
production image runs as `www-data`. A host bind folder Docker creates on
demand is root-owned and not writable by either. Before `docker compose up`,
create the folder (`local/` is gitignored) and grant the relevant runtime user
write access, for example:

```bash
mkdir -p local/workspace
chown 10001:10001 local/workspace   # dev stack (backend image appuser)
# or: chown 33:33 local/workspace   # all-in-one bundle (www-data)
```

Docker Runner workspace containers run as uid `1001:1001`, so a selected host
folder bind-mounted into one of them must also be readable/writable by that uid
on a Linux engine (or the container user adjusted via the profile's
`allow_root_user` only when the image genuinely requires it).

Within Compose, `/var/lib/farna/workspace` is a path INSIDE the app container.
For the in-container `local` provider it is the host folder directly. For the
`runner_docker` provider the bind source is interpreted by the Docker daemon on
the host, so allowlist and select a host-visible path (the resolved host path
of that bind mount), not the container path.

## Selecting a folder for a run

Selection is explicit in the environment profile's `config_json`:

```yaml
config_json:
  workspace_folder_id: "<uuid of an allowlisted folder>"
```

- `workspace_folder_id` is validated server-side at dispatch against the
  organisation's current allowlist. A missing, removed or de-selected folder
  fails closed with a typed `SandboxDispatchUnboundError` subclass
  (`WorkspaceFolderRefusedError`, codes `workspace_folder_not_allowlisted`,
  `workspace_folder_unavailable`, `workspace_folder_id_invalid`).
- A raw `config_json.workspace_path` is refused (`workspace_path_not_allowed`):
  a profile may never name an arbitrary host path.
- No selection keeps the provider's default ephemeral workspace.

### Mount model

- **Local (OS-sandboxed) runner**: the selected host folder itself is the run
  workspace. The dispatch route resolver (`resolve_sandbox_dispatch_route`)
  validates the profile selection and attaches it to the dispatch provider;
  `LocalRuntimeProvider.create_workspace` consumes it. Writes are live on the
  host folder (no copy-back; nothing is lost). Teardown detaches the workspace
  and **never deletes** the host folder. Read-only selection is refused on this
  tier (the OS sandbox grants the workspace read-write).
- **Docker runner**: only the selected folder is bind-mounted at `/workspace`
  inside the workspace container (`rw`, or `ro` when the folder is marked
  read-only). `/home/user` remains a writable tmpfs for runner control files, so
  a read-only selection still lets the runner write its prompt/output files.
  `FARNA_CONTROL_WORKSPACE_DIR=/workspace` is exported in the container and the
  working directory is `/workspace`. No host root or sibling folder is mounted.

### Platform notes

- **Docker Desktop (macOS/Windows)**: the selected folder must be inside the
  Docker Desktop file-sharing allowlist. The provider normalises host paths to
  forward-slash form for the bind spec. The bind source is the host path the
  Docker daemon sees; inside Compose, allowlist the host path rather than the
  container mount path.
- **WSL2 engine**: use the Linux-visible path (`/mnt/c/...`), which is the
  path the Docker daemon sees.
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
  (`_resolve_workspace_path` for the local runner) rejects an escaping symlink
  when it resolves a workspace path. `validate_path_within_root` is the shared
  containment predicate for callers that expose a subpath.

## API and UI

| Method | Path | Permission | Purpose |
|---|---|---|---|
| `GET` | `/api/v1/runners/workspaces` | `environment_profile.test` (operator) | List allowlisted folders (resolved absolute path) + runner capability/readiness |
| `GET` | `/api/v1/runners/workspaces/capability` | `environment_profile.test` (operator) | Runner readiness, default workspace path/existence, supported mounts |
| `POST` | `/api/v1/runners/workspaces` | `runners.status` (admin) | Add an allowlisted folder (`path`, optional `name`, `read_only`) |
| `DELETE` | `/api/v1/runners/workspaces/{folder_id}` | `runners.status` (admin) | Remove an allowlist entry (never deletes the host folder) |

Adding/removing entries writes `runner_workspace_folder_added` /
`runner_workspace_folder_removed` audit events. Each dispatch writes
`runner_workspace_mounted` or `runner_workspace_mount_refused` (folder id,
canonical path, read-only flag, run/node ids).

The Runners page (Admin > Runners > Profiles) shows a "Workspace folders" panel
where an admin can add a host folder by path, see the canonical resolved path
and read-only/default badges, and remove entries; rejected paths show the
typed error message inline.

## Storage

The allowlist lives in the existing organisation configuration store,
`organisations.settings_json["runner_workspace_folders"]`, keyed by folder id.
Writes use the atomic settings patch helper (`nested_patch` / `nested_delete`),
so concurrent add/remove operations on different folders cannot drop each
other's changes. No new table or migration is required.
