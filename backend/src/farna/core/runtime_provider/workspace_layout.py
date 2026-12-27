"""Shared workspace/control path contract for host-backed runner workspaces.

When a run is backed by a selected allowlisted host folder, the runner
separates two logical roots:

- ``CONTROL_HOME`` (``/home/user``): private per-run control artefacts
  (prompt, input, output.json, agent.log, provisioned schemas, loop-intercept
  bridge files, runner bootstrap files). Never repository content.
- ``WORKSPACE_MOUNT`` (``/workspace``): the selected host folder — the code
  workspace the agent works in. On Docker the host folder is bind-mounted
  there; on the OS-sandboxed local runner it is the sandbox workspace/cwd and
  the command wrapper rewrites logical references to it.

Ephemeral (non-host-backed) workspaces keep the historical container-shaped
layout where ``/home/user`` is the workspace root; only host-backed runs use
this split. Both the Docker and local providers import these constants so the
contract cannot drift between tiers.
"""

from __future__ import annotations

#: Private per-run control root on host-backed runs.
CONTROL_HOME = "/home/user"
#: Selected host folder exposed as the code workspace on host-backed runs.
WORKSPACE_MOUNT = "/workspace"
#: Environment variable naming the workspace root inside the run environment.
WORKSPACE_DIR_ENV = "FARNA_CONTROL_WORKSPACE_DIR"

__all__ = ["CONTROL_HOME", "WORKSPACE_DIR_ENV", "WORKSPACE_MOUNT"]
