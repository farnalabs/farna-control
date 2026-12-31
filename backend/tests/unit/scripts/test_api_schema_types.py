from __future__ import annotations

from pathlib import Path

_SCHEMA_TS = Path(__file__).resolve().parents[4] / "frontend" / "src" / "lib" / "api" / "schema.ts"


def test_schema_ts_includes_append_message_storage_only_description() -> None:
    assert "Persist a transcript message only; it does not run a model turn." in _SCHEMA_TS.read_text(encoding="utf-8")
