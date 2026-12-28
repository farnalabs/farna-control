"""The shared workspace directory prefix lives on the runtime_provider package."""

from farna.core import runtime_provider
from farna.core.runtime_provider import WORKSPACE_DIR_PREFIX, docker, local


def test_workspace_dir_prefix_is_shared_by_local_and_docker_tiers() -> None:
    assert runtime_provider.WORKSPACE_DIR_PREFIX == WORKSPACE_DIR_PREFIX
    assert local.WORKSPACE_DIR_PREFIX == WORKSPACE_DIR_PREFIX
    assert docker.WORKSPACE_DIR_PREFIX == WORKSPACE_DIR_PREFIX
    assert WORKSPACE_DIR_PREFIX.endswith("-workspace-")
