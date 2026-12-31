# Runner run directory allowlist

The built-in runner works inside host folders that an administrator has
explicitly allowlisted for the organisation. A run can only see and modify the
folder it selects (or its own ephemeral run directory when none is selected) — never
the host filesystem root or sibling folders.

## Default run directory

Each install provides one default host run directory so a local install has
something the runner can use before any manual configuration:

| Install path | Default folder |
|---|---|
| Linux native installer | `~/.farna-control/workspace` |
| macOS native installer | `~/.farna-control/workspace` |
| Windows native installer | `%USERPROFILE%\.farna-control\workspace` |
| Docker Compose (dev stack, `docker-compose.yml`) | `${PWD}/local/workspace` on the host, mounted at `/var/lib/farna/workspace` |
| Docker Compose (local dev, `docker-compose.local.yml`) | `${HOME}/.farna-control/workspace` on the host, mounted at the same path (the host API shares it) |
| Docker Compose (all-in-one bundle) | `${PWD}/local/workspace` on the host, mounted at `/var/lib/farna/workspace` |

Override the folder with `FARNA_CONTROL_LOCAL_WORKSPACE_DIR` (an absolute path;
also accepted as `Settings.local_workspace_dir`). The installers create the
folder idempotently with owner-only permissions where the platform supports
it; an existing folder is never recreated, emptied or overwritten on upgrade.

On first allowlist read for an organisation that has never had a run directory
block, the backend automatically adds the default folder to the
organisation allowlist (deterministic id, labelled "Default run directory"; an
existing stored default entry still named "Default workspace" is normalised to
the new label on read), so it is selectable out of the box. Removing every entry
persists (the block exists with an empty object), so an explicit removal is not
silently undone.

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

The Docker provider translates container-visible bind sources to the host root
`FARNA_CONTROL_LOCAL_WORKSPACE_HOST_DIR`: the seeded default entry (matched by
its deterministic id and canonical path) maps to the host root itself, and any
custom allowlisted folder that lives under the app-visible default run directory
root maps by appending its relative path to the host root. A custom folder
outside that mapped root is refused with `workspace_host_mapping_unavailable`
(fail closed) rather than silently binding a container path on the Docker host.
The mapped value comes exclusively from that server-side setting — a profile,
the API or the allowlist store can never supply a host path. `workspace_path`
in a profile is refused. Native installs leave the host-dir variable empty, so
the default folder path is identical for both runners.

`workspace-init` (a one-shot root service in each Compose file, reusing the
`postgres:16-alpine` image already in the stack) prepares the dedicated default
bind folder: it sets owner to the app user, group to `1001` (the Docker runner
uid/gid), and mode `2770` (setgid, no world access).

| Stack | Owner uid | Group | Mode | Why |
|---|---|---|---|---|
| Dev stack (`docker-compose.yml`) | `10001` (`appuser`) | `1001` | `2770` | app local runner writes as owner; `runner_docker` sandboxes run as `1001:1001` |
| Local dev compose (`docker-compose.local.yml`) | host user (preserved) | `1001` | `2770` | the API runs on the host and the workers in containers; both use the same `~/.farna-control/workspace` path |
| All-in-one prod compose (`deploy/compose/docker-compose.prod.yml`) | `33` (`www-data`) | `1001` | `2770` | app runs as `www-data`; `runner_docker` sandboxes run as `1001:1001` |

`docker-compose.local.yml` is the exception where the API runs on the host: its
workers mount the host's `${HOME}/.farna-control/workspace` at the SAME
absolute path and use the same `FARNA_CONTROL_LOCAL_WORKSPACE_DIR`, so the
shared Postgres allowlist resolves identically in the host API and the worker
containers. `workspace-init` reads the host uid from the mounted `${HOME}` and
keeps it as the folder owner (the container app user joins group `1001`), so
the host user, the app user and `runner_docker` can all write. This requires a
POSIX `HOME`; on Windows use the full `docker-compose.yml` stack or run the API
under WSL2.

File-level read/write works both ways: the setgid directory makes every new file
inherit group `1001`, each app service joins group `1001` (`group_add: ["1001"]`)
and runs with `umask 0002`, and the Docker runner container sets `HostConfig.Umask`
to the integer `2` (octal `0002`). `HostConfig.Umask` is honoured only by engines
that implement it: it is absent from the Docker Engine API through v28.5.1, so
those daemons ignore the unknown JSON field and the container's umask stays at
the daemon default (`0022`, files created `0644` rather than group-writable). It
is supported on Docker 29.x (observed 29.9.0). Where the umask applies, files
either side creates are mode `0664` (owner rw, group rw) — the other side is in
group `1001` and can edit them. No world access is granted, and container
privileges are unchanged.

`workspace-init` is **non-blocking and best-effort**: no app service depends on
it (`depends_on` does not reference it), and the script logs a visible
`workspace-init: WARNING ...` line and exits `0` when it cannot prepare the
folder — a read-only bind mount, NFS root-squash, a rootless Docker daemon, or
an SELinux label mismatch can never stop the rest of the stack from starting.
It only creates/chowns/chmods the **dedicated default** folder. When
`FARNA_CONTROL_LOCAL_WORKSPACE_HOST_DIR` points at a custom folder it logs that
ownership/mode were left untouched; prepare that folder yourself with the same
owner/group/mode (`chown <app-uid>:1001`, `chmod 2770`) and ensure both writers
use umask `0002`. On an enforcing SELinux host the bind mount may need an
appropriate context/relabel outside Farna Control. On Docker Desktop hosts the
bind mount's ownership may be virtualised by the host file sharing layer; the
ownership above is what the Linux engine enforces.

## Selecting a folder for a run

Selection is explicit in the environment profile's `config_json`:

```yaml
config_json:
  workspace_folder_id: "<uuid of an allowlisted folder>"
```

- `workspace_folder_id` is validated server-side when the environment profile
  is created or updated (`validate_profile_workspace_selection` in
  `backend/src/farna/core/workspace_selection.py`, called from the create/update
  routes) and again at dispatch against the organisation's CURRENT allowlist,
  immediately before workspace creation (route resolution does not resolve it
  early). Save-time refusals are a typed 422 problem carrying a path-free
  `code` (`workspace_selection_unsupported`, `workspace_path_not_allowed`,
  `workspace_folder_id_invalid`, `workspace_folder_not_allowlisted`,
  `workspace_folder_unavailable`, `workspace_read_only_unsupported`,
  `workspace_allowlist_unavailable`) and never echo a host path. A missing,
  removed or de-selected folder fails closed at dispatch with a typed
  `SandboxDispatchUnboundError` subclass (`WorkspaceFolderRefusedError`, codes
  `workspace_folder_not_allowlisted`, `workspace_folder_unavailable`,
  `workspace_folder_id_invalid`, and for a containerised `runner_docker`
  deployment `workspace_host_mapping_unavailable` / `_mismatch` / `_invalid`
  when the folder cannot be mapped to the Docker host root).
- A raw `config_json.workspace_path` is refused (`workspace_path_not_allowed`):
  a profile may never name an arbitrary host path.
- Host run directory selection is supported only on `local` and `runner_docker`
  profiles. A profile on any other provider (E2B, Kubernetes, `local_docker`)
  that carries `workspace_folder_id` or `workspace_path` is refused at dispatch
  with `workspace_selection_unsupported` rather than silently running in an
  ephemeral run directory with no mount or audit record. That refusal is recorded
  as a path-free `runner_workspace_mount_refused` audit event at route
  resolution (it carries the profile id and outcome code, not run/node ids).
- No selection keeps the provider's default ephemeral run directory.
- **Read-only is a property of the allowlisted folder entry, not of a task,
  run or node.** Every dispatch that selects a read-only folder gets the same
  read-only mode; there is no per-run override, and the same canonical path
  cannot be allowlisted twice (so the same folder cannot be both a read-only
  and a read-write entry). To switch the mode, remove the entry and re-add it.

### Mount model and read-only support

Host-backed runs use the same workspace/control split on both the local and
Docker runners (`backend/src/farna/core/runtime_provider/workspace_layout.py`):

- `/workspace` is the selected host folder — the code workspace. It is the
  working directory and the only host folder the agent operates on.
- `/home/user` is a private per-run control directory holding the runner's
  control artefacts (prompt, input, output.json, agent.log, provisioned
  schemas, loop-intercept bridge files and runner bootstrap files). It is
  never repository content and is removed at teardown. Ephemeral (non-host
  backed) workspaces keep the historical layout where `/home/user` is the
  workspace root itself.

- **Local (OS-sandboxed) runner**: the selected host folder itself is the run
  workspace (the sandbox cwd and the `/workspace` logical root). The raw
  selection is carried from route resolution to
  `LocalRuntimeProvider.create_workspace`, which re-reads/revalidates the
  current allowlist immediately before mounting. A private per-run control
  directory (`0700`, created outside the selected folder) is granted
  read-write alongside the workspace; logical `/home/user/...` references and
  the agent log map there, while relative and `/workspace/...` references map
  to the selected host folder. Agent-visible paths are mapped to those host
  locations too: schema paths injected into the prompt, the runner manifest
  `prompt_path` / `FARNA_AGENT_PROMPT_PATH`, the command text (including the
  loop-intercept bridge and runner-bundle command files) and the command
  environment carry the mapped host paths, and an `output.json` written either
  at the mapped absolute control path or relative to the workspace cwd is read
  from (and claimed into) the private control directory; the output harvest is
  best-effort, logging a failure without discarding the command result.
  Managed workspace-input destinations are canonicalised with the save-time
  rules (whitespace trimmed, relative destinations resolved under
  `/home/user`, dot segments normalised) before mapping, so a relative or
  non-canonical destination still clones and registers under the same logical
  key. Reserved control artefact names (`prompt.md`, `input.json`,
  `output.json`, `agent.log`, `schemas`, `.farna`, `.git`, `.gitconfig`,
  `.git-policy`, `.ssh`, `agent_command.sh`, the loop-intercept bridge files
  and the runner-bundle manifest/command files) are rejected as workspace-input
  destinations, and the `/home/user` control mapping always takes precedence
  over registered input roots, so an input destination cannot shadow a control
  path. Inputs configured under `/home/user/...` are cloned under
  `/workspace/...` in the selected host folder and survive teardown there;
  environment values and command or prompt references to a registered input
  destination map to that selected-folder subdirectory, after normalising the
  logical path (so `/home/user/repo/../x` maps like `/home/user/x`, matching
  the Docker layout).
  Writes to the workspace are live on the host folder (no copy-back; nothing
  is lost). Teardown removes only the private control directory and **never
  deletes** the host folder.
- **Read-only folders work on the Docker runner only.** Read-only is stored on
  the allowlist folder entry (per-folder, not per-task/run — every selection of
  that folder gets the same mode). The Docker provider bind-mounts the selected
  folder at `/workspace` with `:ro` when the folder is marked read-only. The
  `/home/user` control tmpfs is private to the container run (`0700`, owned by
  the runner uid/gid), so the agent still writes its prompt/output without
  touching the selected folder. The OS-sandboxed local runner grants its
  run directory read-write and cannot enforce a read-only mount; dispatching a
  read-only folder on a `local` profile is refused with
  `workspace_read_only_unsupported` before any sandbox is created, and the
  Runners UI disables the read-only option when no Docker engine (or capable
  local runner) is configured.
- **Docker runner**: only the selected folder is bind-mounted at `/workspace`
  inside the sandbox container (`rw`, or `ro`). `FARNA_CONTROL_WORKSPACE_DIR=/workspace`
  is exported in the container and the working directory is `/workspace`. No
  host root or sibling folder is mounted; `/home/user` is the container's
  private per-run control tmpfs, never a bind mount. A cwd-relative
  `output.json` newly written under `/workspace` is moved into
  `/home/user/output.json` after a command execution (a pre-existing file and
  a symlink are left untouched), matching the local runner's output contract
  so the control artefact never lingers in the selected host folder. The
  harvest runs only around agent/command executions: internal file primitives
  (`read_file`, `write_file`, `list_files`, `get_info`) execute through a path
  that neither probes for nor harvests `output.json`, so watchdog log reads
  cannot claim an in-progress output file. On a host-backed run managed
  workspace-input destinations under `/home/user/...` are canonicalised and
  cloned under `/workspace/...` in the selected host folder (surviving
  teardown there), and references to those registered destinations in the
  prompt, environment and command text map to the matching `/workspace/...`
  path; reserved control artefact names are rejected as destinations and the
  `/home/user` control root always takes precedence over registered input
  roots, so an input destination cannot shadow a control path. A
  destination-prefixed reference that normalises outside its destination (for
  example `/home/user/repo/../other.txt`) is normalised and maps to the control
  path (`/home/user/other.txt`), matching the local runner. Ephemeral
  containers keep `/home/user/...` as the workspace root.

### Platform notes

- **Linux native installs**: the native default is created owner-only (`0700`)
  for the local OS-sandboxed runner. If the Docker runner is enabled on the same
  host, grant uid/gid `1001:1001` the required access to the selected folder
  (for example `chgrp 1001 <folder>`, `chmod 2770 <folder>` and umask `002`
  for group-writable files, or select a folder already accessible to that uid);
  dispatch refuses a visible folder whose mode does not grant the Docker runner
  user the required bits with `workspace_folder_not_accessible_to_runner`. Native installs do not set
  `FARNA_CONTROL_LOCAL_WORKSPACE_HOST_DIR`; the Docker runner uses the same
  canonical path because the app and daemon share the host filesystem.
- **Docker Desktop (macOS/Windows)**: the selected folder must be inside the
  Docker Desktop file-sharing allowlist. The provider normalises host paths to
  forward-slash form for the bind spec. In Compose, the host path is mounted
  into the app at `/var/lib/farna/workspace` and passed as
  `FARNA_CONTROL_LOCAL_WORKSPACE_HOST_DIR`; the management API validates paths
  inside the app container. Use the seeded default folder or a subfolder inside
  it (both are translated automatically to the host root); a custom folder
  outside the mapped default root is refused with
  `workspace_host_mapping_unavailable` rather than binding a wrong host path. A
  host-only unmounted path is refused by the app path validator.
- **WSL2 engine**: use the Linux-visible path (`/mnt/c/...`) for a custom
  folder under the default root, which is the path the Docker daemon sees.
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
  the shared `validate_path_within_root` containment predicate against its own
  logical root (the host run directory or the private control directory) and
  rejects an escaping symlink. The local runner's control-directory cleanup
  removes only the private per-run directory (mode `0700`), refuses any path
  that overlaps the selected host folder, and unlinks — never follows — a
  control path that was replaced by a symlink.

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
| `GET` | `/api/v1/runners/workspaces/capability` | `environment_profile.test` (operator) | Non-sensitive runner readiness, default-folder existence, supported mounts and path-free allowlist folder summaries (`id`, `name`, `read_only`, `is_default`, `exists_on_disk`) so an operator can select a folder and see a missing-on-disk entry before save/run — never a host path |
| `POST` | `/api/v1/runners/workspaces` | `runners.status` (admin) | Add an allowlisted folder (`path`, optional `name`, `read_only`) |
| `DELETE` | `/api/v1/runners/workspaces/{folder_id}` | `runners.status` (admin) | Remove an allowlist entry (never deletes the host folder) |

Adding/removing entries writes `runner_workspace_folder_added` /
`runner_workspace_folder_removed` audit events carrying the folder id (the
audit `resource_id`), display name and flags — never a host path. A dispatch
that selects a folder writes `runner_workspace_mounted` (only after the
sandbox was successfully created) or `runner_workspace_mount_refused` with
the folder id, default / read-only flags, provider type, outcome code and
run/node/profile identifiers — never a host path or path-bearing exception
text. A refusal raised before a run/node exists (the unsupported-provider
`workspace_selection_unsupported` refusal at route resolution, and the
environment-profile sandbox test endpoint) writes the same path-free
`runner_workspace_mount_refused` event with the profile id and outcome code but
without run/node ids. A dispatch with no run directory selection writes neither
event. The allowlist management response is the only place a resolved path is
returned.

The Runners page (Admin > Runners > Profiles) shows a "Run directories" panel
where an admin can add a host folder by path, see the canonical resolved path
and read-only/default badges, and remove entries after an inline confirmation
(the removal never deletes the folder or its files). Rejected paths and the
allowlist cap show the typed error message inline.

## Storage

The allowlist lives in the existing organisation configuration store,
`organisations.settings_json["runner_workspace_folders"]`, keyed by folder id.
Add/remove lock the organisation row (`SELECT settings_json ... FOR UPDATE`,
reading the scalar column fresh so an identity-mapped `Organisation` in the
request session cannot serve pre-lock data) for the transaction before reading
the allowlist, and write via the atomic settings patch helper (`nested_patch` /
`nested_delete`), so concurrent adds of one canonical path cannot both succeed
and concurrent add/remove operations cannot drop each other's changes. No new
table or migration is required.
