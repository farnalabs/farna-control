"""Entrypoint wrapper for the egress mediator.

The wrapper derives a domain-separated egress-token signing key from the
deployment's Fernet master key, replaces FERNET_KEY/FERNET_KEY_OLD with the
derived values, and then execs the mediator. The mediator process therefore
never receives the master credential-encryption key.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping

from farna.core.egress_broker import (
    EGRESS_TOKEN_KEY_ENV,
    EGRESS_TOKEN_KEY_OLD_ENV,
    derive_egress_token_key,
)


def prepare_mediator_env(base: Mapping[str, str]) -> dict[str, str]:
    """Return the mediator environment with only derived token keys."""
    env = dict(base)
    if not env.get(EGRESS_TOKEN_KEY_ENV, "").strip():
        master = env.get("FERNET_KEY", "").strip()
        if master:
            env[EGRESS_TOKEN_KEY_ENV] = derive_egress_token_key(master)
    if not env.get(EGRESS_TOKEN_KEY_OLD_ENV, "").strip():
        old_master = env.get("FERNET_KEY_OLD", "").strip()
        if old_master:
            env[EGRESS_TOKEN_KEY_OLD_ENV] = derive_egress_token_key(old_master)
    env.pop("FERNET_KEY", None)
    env.pop("FERNET_KEY_OLD", None)
    return env


def main() -> None:
    env = prepare_mediator_env(os.environ)
    os.execve(sys.executable, [sys.executable, "-B", "-m", "farna.core.egress_mediator"], env)  # noqa: S606 - replacing the wrapper process with the mediator is the point


if __name__ == "__main__":
    main()
