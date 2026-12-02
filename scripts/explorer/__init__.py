"""Nightly read-only explorer (FAR-2707).

``drive.mjs`` captures raw evidence, ``safety.py`` decides what may be clicked,
``evidence.py`` is the intake contract and findings store, ``triage.py`` builds
the run summary and issue body, and ``main.py`` wires them together.
"""

from __future__ import annotations

__all__ = ["evidence", "safety", "triage"]
