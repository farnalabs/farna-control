"""Windows selector event-loop policy for async psycopg; see FAR-2346.

psycopg's async mode (used by the LangGraph checkpointer) cannot run on
Windows' default ``ProactorEventLoop``; it requires a selector loop. Every
process that creates an event loop therefore installs
``WindowsSelectorEventLoopPolicy`` before the loop is created. On POSIX this
is a no-op so behaviour there is unchanged.
"""

from __future__ import annotations

import asyncio
import sys


def _is_windows() -> bool:
    """Platform seam (patched in tests) — True only on Windows."""
    return sys.platform == "win32"


def install_windows_selector_event_loop_policy() -> None:
    """Install the Windows selector event-loop policy (no-op off Windows).

    Must run before any event loop is created in the process. Idempotent:
    re-installing a fresh selector policy has the same effect as once.
    """
    if not _is_windows():
        return
    policy_cls = getattr(asyncio, "WindowsSelectorEventLoopPolicy", None)
    if policy_cls is None:
        return
    asyncio.set_event_loop_policy(policy_cls())
