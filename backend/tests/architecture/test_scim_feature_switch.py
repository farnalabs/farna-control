"""Architecture test: the SCIM 2.0 surface is an explicit, default-off switch.

FAR-2956. SCIM provisioning is built, tested and shipped in code, but it is not
ready to advertise: no shipped front door routes ``/scim`` and the feature is
planned for Beta. Publishing the ``/scim/v2/...`` paths in the OpenAPI document
(or mounting the router) advertises a capability that does not answer in the
shipped deployment, so the surface is gated behind ``FARNA_CONTROL_SCIM_ENABLED``
(``Settings.scim_enabled``) and defaults OFF.

The two inclusion tests run a CLEAN interpreter (``farna.api.main`` only, no
pytest conftest), because the test suite's own ``tests/conftest.py`` mounts SCIM
so the feature's suites can drive its routes — which makes the shared app in this
process an unreliable witness for the DEFAULT. One child runs with the variable
absent (the production default) and one with it set to ``true``.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
BACKEND_ROOT = REPO_ROOT / "backend"

# Importing ``farna.api.main`` (and constructing ``Settings`` in-process) needs
# the same template environment the schema-freshness job supplies.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://localhost/test")
os.environ.setdefault("SECRET_KEY", "a" * 32)
os.environ.setdefault("FERNET_KEY", "A" * 43 + "=")
os.environ.setdefault("FARNA_CONTROL_CSRF_ENABLED", "false")

#: The dump runs inside the child because the switch is read when ``farna.api.main``
#: is imported; the JSON goes to a file so boot logging on stdout cannot corrupt it.
#: The published OpenAPI document is the observable surface: a mounted router that
#: is enabled always contributes its paths there, so its absence proves the router
#: is not included (the app nests included routers, so a flat ``app.routes`` scan
#: would be vacuous).
_DUMP_SCRIPT = """
import json
import sys

from farna.api.main import app
from farna.settings import get_settings

destination = sys.argv[1]
scim_paths = sorted(path for path in app.openapi()["paths"] if path.startswith("/scim/"))
with open(destination, "w", encoding="utf-8") as handle:
    json.dump({"enabled": get_settings().scim_enabled, "paths": scim_paths}, handle)
"""


def _clean_child_env(scim_enabled: str | None) -> dict[str, str]:
    """The ambient environment with the SCIM knobs removed, then optionally set."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("FARNA_CONTROL_SCIM_")}
    env.update(
        {
            "DATABASE_URL": "postgresql+asyncpg://localhost/test",
            "SECRET_KEY": "a" * 32,
            "FERNET_KEY": "A" * 43 + "=",
            "FARNA_CONTROL_CSRF_ENABLED": "false",
        }
    )
    if scim_enabled is not None:
        env["FARNA_CONTROL_SCIM_ENABLED"] = scim_enabled
    return env


def _dump_app(scim_enabled: str | None) -> dict[str, object]:
    """Import the app in a clean interpreter and report its SCIM surface."""
    with tempfile.TemporaryDirectory() as directory:
        destination = Path(directory) / "scim-surface.json"
        completed = subprocess.run(  # noqa: S603 - fixed argv; the current interpreter, no shell
            [sys.executable, "-c", _DUMP_SCRIPT, str(destination)],
            cwd=str(BACKEND_ROOT),
            env=_clean_child_env(scim_enabled),
            capture_output=True,
            text=True,
            check=False,
            timeout=900,
        )
        assert completed.returncode == 0, f"importing farna.api.main in a clean interpreter failed:\nstdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
        return json.loads(destination.read_text(encoding="utf-8"))


def test_scim_switch_reads_its_canonical_alias(monkeypatch: pytest.MonkeyPatch) -> None:
    """The knob is the canonical ``FARNA_CONTROL_SCIM_ENABLED`` and reads both ways."""
    from farna.settings import Settings

    monkeypatch.setenv("FARNA_CONTROL_SCIM_ENABLED", "false")
    assert Settings().scim_enabled is False

    monkeypatch.setenv("FARNA_CONTROL_SCIM_ENABLED", "true")
    assert Settings().scim_enabled is True


def test_scim_router_and_paths_are_absent_by_default() -> None:
    """A clean interpreter mounts no SCIM router and publishes no SCIM path.

    This is the production default: no ``FARNA_CONTROL_SCIM_ENABLED`` in the
    environment. Before FAR-2956 the router was included unconditionally, so
    ``/openapi.json`` listed the SCIM paths and this test fails.
    """
    dumped = _dump_app(scim_enabled=None)

    assert dumped["enabled"] is False
    assert not dumped["paths"], f"the SCIM router must not be mounted and /scim/v2 must not be published by default, got {dumped['paths']}"


def test_scim_router_and_paths_are_present_when_enabled() -> None:
    """Setting ``FARNA_CONTROL_SCIM_ENABLED=true`` mounts and publishes the surface."""
    dumped = _dump_app(scim_enabled="true")

    assert dumped["enabled"] is True
    assert "/scim/v2/Users" in dumped["paths"]
    assert "/scim/v2/ServiceProviderConfig" in dumped["paths"]
