"""The SCIM limiter and boot guard are bound to the REAL app (FAR-3233 / FAR-3234).

The SCIM rate-limiter suite drives a purpose-built FastAPI instance, which
proves the middleware logic but not that it is registered on the application
that actually serves requests, nor that a real ``/scim`` request is refused. The
boot guard has the same gap: its unit test calls the function directly, so a
main.py that stopped calling it would stay green.

These tests close both gaps:

* the real ``farna.api.main.app`` carries ``ScimRateLimitMiddleware``;
* a real ``/scim/v2/Users`` request driven through the real app reaches a 429
  once the failed-auth lockout trips;
* importing the real app is always safe, but starting it with a weak configured
  token fails in the lifespan, while a strong token starts cleanly (the control).

The boot guard runs in the app lifespan (not at import, so importing the module
can never raise), so the boot-guard tests import the app and then drive its
startup in a clean interpreter. The registration check runs in-process.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from farna.api.main import app
from farna.api.middleware.correlation_id import CorrelationIdMiddleware
from farna.api.middleware.rate_limiter import ScimRateLimitMiddleware, ScimTokenOverrideMiddleware
from farna.api.scim.refusal_audit import ScimRefusalAuditMiddleware
from farna.api.scim.rejected_writes import ScimRejectedWriteMiddleware

BACKEND_ROOT = Path(__file__).resolve().parents[4]

#: A token that clears the FAR-3233 strength bar (used in every new real-app fixture).
_STRONG_TOKEN = "scim-strong-7d41c9a2f0b84e63a15c7d90e2b64f18"

_DRIVE_SCRIPT = """
import json
import sys

from fastapi.testclient import TestClient

from farna.api.main import app
from farna.api.middleware.rate_limiter import ScimRateLimitMiddleware
from farna.core.audit_coverage import audit_session


class _EmptyResult:
    def scalar_one_or_none(self):
        return None


class _EmptyBegin:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *_exc):
        return False


class _EmptySession:
    info = {}

    def begin(self):
        return _EmptyBegin()

    async def execute(self, *_args, **_kwargs):
        return _EmptyResult()

    async def flush(self):
        return None


async def _empty_audit_session():
    yield _EmptySession()


# The SCIM token-override middleware read the durable token override from the
# database before authentication; this clean interpreter has no database, so
# override the audit session dependency with a no-persisted-override double.
app.dependency_overrides[audit_session] = _empty_audit_session
destination = sys.argv[1]
registered = any(entry.cls is ScimRateLimitMiddleware for entry in app.user_middleware)
# No ``with`` block: the request path does not need the startup lifespan, and
# the shared request ceiling / failed-auth lockout both live in middleware.
client = TestClient(app)
statuses = [client.get("/scim/v2/Users", headers={"Authorization": "Bearer definitely-wrong"}).status_code for _ in range(3)]
with open(destination, "w", encoding="utf-8") as handle:
    json.dump({"registered": registered, "statuses": statuses}, handle)
"""

_IMPORT_SCRIPT = """
import farna.api.main  # noqa: F401
print("IMPORTED_OK")
"""

#: Importing the app is always safe; driving the lifespan is what the boot guard
#: gates. The weak-token case must fail HERE, not at import.
_STARTUP_SCRIPT = """
import asyncio

from farna.api.main import app


async def _start() -> None:
    async with app.router.lifespan_context(app):
        pass


asyncio.run(_start())
print("STARTED_OK")
"""


def _clean_child_env(*, scim_token: str | None = None) -> dict[str, str]:
    """The ambient environment stripped of every SCIM knob, then set explicitly."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("FARNA_CONTROL_SCIM_")}
    env.update(
        {
            "DATABASE_URL": "postgresql+asyncpg://localhost/test",
            "SECRET_KEY": "a" * 32,
            "FERNET_KEY": "A" * 43 + "=",
            "FARNA_CONTROL_CSRF_ENABLED": "false",
            # Force the noop registry: the shared request ceiling is then
            # disabled and only the failed-auth lockout can produce the 429.
            "REDIS_URL": "",
            "FARNA_CONTROL_SCIM_ENABLED": "true",
            "FARNA_CONTROL_SCIM_AUTH_MAX_FAILURES": "2",
        }
    )
    if scim_token is not None:
        env["FARNA_CONTROL_SCIM_TOKEN"] = scim_token
    return env


def _run(script: str, destination: Path | None, *, scim_token: str | None) -> subprocess.CompletedProcess[str]:
    argv = [sys.executable, "-c", script]
    if destination is not None:
        argv.append(str(destination))
    return subprocess.run(  # noqa: S603 - fixed argv; the current interpreter, no shell
        argv,
        cwd=str(BACKEND_ROOT),
        env=_clean_child_env(scim_token=scim_token),
        capture_output=True,
        text=True,
        check=False,
        timeout=900,
    )


def test_real_app_registers_the_scim_rate_limit_middleware() -> None:
    """The limiter is on the application that actually serves requests."""
    assert any(entry.cls is ScimRateLimitMiddleware for entry in app.user_middleware)


def test_real_app_orders_refusal_audit_outside_the_scim_limiter() -> None:
    """FAR-3661: an authenticated 429 from the SCIM limiter still reaches refusal auditing.

    ``app.user_middleware`` lists the outermost middleware first. The refusal
    audit (and the request correlation id) must sit outside the SCIM limiter
    and rejected-write recorder, so the limiter's 429 travels through them.
    The token-override refresh sits inside the refusal audit (its post-response
    audit sees the refreshed store) and outside the rejected-write recorder and
    the limiter (both see a rotated token).
    """
    order = [middleware.cls for middleware in app.user_middleware]

    assert order.index(CorrelationIdMiddleware) < order.index(ScimRefusalAuditMiddleware)
    assert order.index(ScimRefusalAuditMiddleware) < order.index(ScimTokenOverrideMiddleware)
    assert order.index(ScimTokenOverrideMiddleware) < order.index(ScimRejectedWriteMiddleware)
    assert order.index(ScimRejectedWriteMiddleware) < order.index(ScimRateLimitMiddleware)


def test_real_scim_request_reaches_a_429_once_the_lockout_trips() -> None:
    """A real /scim request driven through the real app is refused after the failures."""
    with tempfile.TemporaryDirectory() as directory:
        destination = Path(directory) / "scim-drive.json"
        completed = _run(_DRIVE_SCRIPT, destination, scim_token=_STRONG_TOKEN)
        assert completed.returncode == 0, f"driving the real app failed:\nstdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
        dumped = json.loads(destination.read_text(encoding="utf-8"))

    assert dumped["registered"] is True
    # With FARNA_CONTROL_SCIM_AUTH_MAX_FAILURES=2, the first two wrong-token
    # requests are 401 and the third is refused before the route runs.
    assert dumped["statuses"] == [401, 401, 429]


def test_a_weak_configured_token_fails_app_startup_not_import() -> None:
    """Importing is safe; an enabled SCIM surface behind a weak bearer refuses to start."""
    imported = _run(_IMPORT_SCRIPT, None, scim_token="z" * 40)
    assert imported.returncode == 0, f"importing the real app must never raise:\nstderr:\n{imported.stderr}"
    assert "IMPORTED_OK" in imported.stdout

    started = _run(_STARTUP_SCRIPT, None, scim_token="z" * 40)
    assert started.returncode != 0
    assert "SCIM boot config assertion FAILED" in started.stderr
    assert "too weak" in started.stderr


def test_a_strong_configured_token_imports_the_real_app() -> None:
    """Control: the same import with a strong token succeeds."""
    completed = _run(_IMPORT_SCRIPT, None, scim_token=_STRONG_TOKEN)
    assert completed.returncode == 0, f"importing the real app failed:\nstdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
    assert "IMPORTED_OK" in completed.stdout
