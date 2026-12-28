"""ADR 072: the native launcher reports database/app release alignment.

``farna.launcher.entry._report_database_alignment`` is the launcher's thin
wrapper around the shared ``farna.db.alignment`` reporter. It must:

* report readable skew and proceed (the guard never refuses on skew, ADR 072
  Decision 1);
* return ``None`` (proceed) when the database is behind or at head;
* fail OPEN when the check itself cannot run.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from farna.db import alignment
from farna.launcher import entry


def test_readable_skew_is_reported_and_the_launcher_proceeds(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def _report(url: str) -> alignment.AlignmentResult:
        calls.append(url)
        return alignment.check_alignment({"0359_new"}, {"0359_new"})

    monkeypatch.setattr(alignment, "database_url_from_env", lambda: "postgresql://example/db")
    monkeypatch.setattr(alignment, "ensure_release_aligned", _report)

    assert entry._report_database_alignment() is None
    assert calls == ["postgresql://example/db"]


def test_aligned_database_proceeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(alignment, "database_url_from_env", lambda: "postgresql://example/db")
    monkeypatch.setattr(alignment, "ensure_release_aligned", lambda _url: alignment.check_alignment({"0001"}, {"0001", "0002"}))

    assert entry._report_database_alignment() is None


def test_unrunnable_check_fails_open(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    def _cannot(_url: str) -> alignment.AlignmentResult:
        raise alignment.AlignmentCheckError("connection refused")

    monkeypatch.setattr(alignment, "database_url_from_env", lambda: "postgresql://example/db")
    monkeypatch.setattr(alignment, "ensure_release_aligned", _cannot)

    with caplog.at_level("WARNING", logger="farna.launcher.entry"):
        assert entry._report_database_alignment() is None
    assert "database_alignment_skipped" in caplog.text


def test_no_database_url_proceeds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(alignment, "database_url_from_env", lambda: None)

    assert entry._report_database_alignment() is None


def test_service_unit_does_not_restart_into_the_legacy_refusal_status(tmp_path: Path) -> None:
    """The systemd unit keeps the retained compatibility exit status listed."""
    from farna.launcher.service import render_unit

    unit = render_unit(tmp_path / "farna-control")
    prevent_line = next(line for line in unit.splitlines() if line.startswith("RestartPreventExitStatus="))
    prevented = {int(value) for value in prevent_line.split("=", 1)[1].split()}

    assert alignment.EXIT_DATABASE_AHEAD in prevented
    assert alignment.EXIT_SCHEMA_PIN_REFUSED in prevented
