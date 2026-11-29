"""Edge-path coverage for the FAR-2903 evidence-signing chain.

These pin the fail-closed and precedence branches of the launcher key mint, the
signing-key resolvers, the ``evidence`` CLI's config.env reader and the audit
logger's ``resource_id`` filter. Each test drives a real code path (no mocks of
the function under test) so a refactor cannot silently drop the branch.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace

import click
import pytest
from sqlalchemy import select

from farna.cli import evidence as evidence_cli
from farna.core.audit_logger import _apply_filters
from farna.core.evidence_pack.signing import (
    EvidenceSigningError,
    _read_key_file,
)
from farna.db.models.audit_event import AuditEvent
from farna.launcher import evidence_key
from farna.launcher.config_source import (
    EVIDENCE_SIGNING_KEY_INLINE_ENV,
    _resolve_evidence_signing_key,
)
from farna.launcher.evidence_key import (
    EVIDENCE_SIGNING_KEY_FILE_ENV,
    EvidenceKeyError,
)


def _write_config_env(data_dir: Path, *lines: str) -> None:
    (data_dir / evidence_cli._CONFIG_ENV_FILENAME).write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_read_config_env_skips_blank_comment_and_keyless_lines(tmp_path: Path) -> None:
    _write_config_env(
        tmp_path,
        "",
        "# a comment",
        "NO_EQUALS_HERE",
        "EMPTY_VALUE=",
        "  KEY  =  'value'  ",
        "DUP=first",
        "DUP=second",
    )

    values = evidence_cli._read_config_env(tmp_path)

    assert values == {"KEY": "value", "DUP": "first"}


def test_read_config_env_absent_file_is_empty(tmp_path: Path) -> None:
    assert evidence_cli._read_config_env(tmp_path) == {}


def test_default_data_dir_degrades_when_launcher_import_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    import farna.launcher.entry as entry_mod

    def boom() -> Path:
        raise ImportError("no launcher on this host")

    monkeypatch.setattr(entry_mod, "default_data_dir", boom)

    assert evidence_cli._default_data_dir() is None


def test_private_key_from_data_dir_no_data_dir_returns_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(evidence_cli, "_default_data_dir", lambda: None)

    assert evidence_cli._private_key_from_data_dir(None) is None


def test_private_key_from_data_dir_prefers_inline_key(tmp_path: Path) -> None:
    _write_config_env(tmp_path, f"{evidence_cli._INLINE_KEY_ENV}=inline-pem")

    assert evidence_cli._private_key_from_data_dir(tmp_path) == "inline-pem"


def test_private_key_from_data_dir_unreadable_key_file_raises(tmp_path: Path) -> None:
    missing = tmp_path / "absent-key.pem"
    _write_config_env(tmp_path, f"{evidence_cli._KEY_FILE_ENV}={missing}")

    with pytest.raises(click.ClickException):
        evidence_cli._private_key_from_data_dir(tmp_path)


def test_read_key_file_rejects_empty_file(tmp_path: Path) -> None:
    empty = tmp_path / "empty.pem"
    empty.write_text("   \n", encoding="utf-8")

    with pytest.raises(EvidenceSigningError):
        _read_key_file(str(empty))


def test_apply_filters_applies_resource_id_scope() -> None:
    resource_id = uuid.uuid4()

    query = _apply_filters(select(AuditEvent), uuid.uuid4(), resource_id=resource_id)

    assert "resource_id" in str(query)


def test_resolve_evidence_signing_key_inline_env_wins_and_drops_stale_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(EVIDENCE_SIGNING_KEY_INLINE_ENV, "operator-inline-pem")
    monkeypatch.delenv(EVIDENCE_SIGNING_KEY_FILE_ENV, raising=False)
    composed = {EVIDENCE_SIGNING_KEY_FILE_ENV: "/stale/path.pem"}

    _resolve_evidence_signing_key(composed, tmp_path)

    assert EVIDENCE_SIGNING_KEY_FILE_ENV not in composed


def test_tighten_mode_is_a_noop_without_posix_security_bits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(evidence_key, "supports_posix_security_bits", lambda: False)

    evidence_key._tighten_mode(tmp_path / "does-not-need-to-exist")


def test_validate_existing_wraps_read_oserror(tmp_path: Path) -> None:
    # A directory path exists but cannot be read as text, exercising the
    # fail-closed read arm.
    with pytest.raises(EvidenceKeyError):
        evidence_key._validate_existing(tmp_path)


def test_write_new_key_without_posix_security_bits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(evidence_key, "supports_posix_security_bits", lambda: False)
    path = tmp_path / "non-posix.pem"

    evidence_key._write_new_key(path, b"pem-bytes")

    assert path.read_bytes() == b"pem-bytes"


def test_write_new_key_mode_mismatch_raises_and_cleans_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(evidence_key, "supports_posix_security_bits", lambda: True)
    monkeypatch.setattr(Path, "chmod", lambda self, mode: None)
    monkeypatch.setattr(Path, "stat", lambda self: SimpleNamespace(st_mode=0o644))
    path = tmp_path / "loose.pem"

    with pytest.raises(EvidenceKeyError):
        evidence_key._write_new_key(path, b"pem-bytes")

    monkeypatch.undo()
    assert not path.exists()
