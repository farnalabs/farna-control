"""Boot-time runner network wiring (FAR-3369).

The existing boot-order test records ``entry._ensure_runner_workspace_network``
as a seam; this pins that the seam now ensures BOTH the workspace bridge and
the internal mediated job network.
"""

from __future__ import annotations

import pytest

from farna.launcher import entry as entry_module


def test_boot_ensure_delegates_to_both_runner_network_ensures(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.core.bundled_runner.workspace_network as workspace_network_module

    calls: list[str] = []
    monkeypatch.setattr(
        workspace_network_module,
        "ensure_workspace_network_at_boot",
        lambda: calls.append("ensure"),
    )
    monkeypatch.setattr(
        workspace_network_module,
        "ensure_mediated_network_at_boot",
        lambda: calls.append("ensure-mediated"),
    )

    entry_module._ensure_runner_workspace_network()

    assert calls == ["ensure", "ensure-mediated"]
