"""Unit test pinning the generated frontend API schema to the route docs.

The committed ``frontend/src/lib/api/schema.ts`` is generated from the backend
OpenAPI schema. This guards the assistant append-message description that
drifted after the route docstring changed.
"""

from __future__ import annotations

from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[4]
_SCHEMA_TS = _REPO_ROOT / "frontend" / "src" / "lib" / "api" / "schema.ts"


def test_schema_ts_includes_append_message_storage_only_description() -> None:
    schema = _SCHEMA_TS.read_text(encoding="utf-8")
    assert "Persist a transcript message only; it does not run a model turn." in schema
