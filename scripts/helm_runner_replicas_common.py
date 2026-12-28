#!/usr/bin/env python3

from __future__ import annotations

APP_NAMESPACE = "farna-helm-runners"
MACHINE_ID = "helm-replica-proof"


class HarnessError(RuntimeError):
    pass
