"""Minimal report entry point for the release-stop record (FAR-3154).

This is not the full upgrade preflight (FAR-3138). It exists so the record is
exercised end to end and an operator can print the answer for a real pair.

Run from the repository root::

    uv run --project backend python -m farna.schema_release.report --current v0.3.328 --target v0.4.0
"""

from __future__ import annotations

import argparse

from .model import ReleaseStop
from .query import check_upgrade
from .record import RELEASE_STOPS

DEFAULT_CURRENT = "v0.3.328"
DEFAULT_TARGET = "v0.4.0"


def _details_for(version: str) -> tuple[ReleaseStop, ...]:
    return tuple(stop for stop in RELEASE_STOPS if stop.version == version)


def render_report(current: str, target: str) -> str:
    """Render the answer plus the migrations behind every step-through."""
    answer = check_upgrade(current, target)
    lines = [f"{answer.current} -> {answer.target}"]
    if answer.supported:
        lines.append(f"supported: {answer.reason}")
        return "\n".join(lines)

    lines.append(f"not supported: {answer.reason}")
    if not answer.steps:
        return "\n".join(lines)

    lines.append("step through: " + " -> ".join(answer.steps))
    for version in answer.steps:
        lines.extend(f"  {version} {stop.migration}: {stop.kind} - {stop.summary} (minimum upgrade from {stop.minimum_upgrade_from})" for stop in _details_for(version))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    parser = argparse.ArgumentParser(description="Report whether a release-to-release upgrade is supported.")
    parser.add_argument("--current", default=DEFAULT_CURRENT, help=f"currently installed release (default: {DEFAULT_CURRENT})")
    parser.add_argument("--target", default=DEFAULT_TARGET, help=f"target release (default: {DEFAULT_TARGET})")
    args = parser.parse_args(argv)
    print(render_report(args.current, args.target))  # noqa: T201 - this module is the report CLI
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
