"""Unit tests for scripts/pypi_publication_state.py (FAR-3022)."""

from __future__ import annotations

import json

import pypi_publication_state as pps

WHEEL_040 = "farna_control-0.4.0-py3-none-any.whl"
SDIST_040 = "farna_control-0.4.0.tar.gz"


def _simple_html(*filenames: str) -> str:
    anchors = "".join(f'<a href="https://files.pythonhosted.org/packages/aa/{name}#sha256=deadbeef">{name}</a>' for name in filenames)
    return f"<!DOCTYPE html><html><body>{anchors}</body></html>"


def test_json_404_with_simple_present_is_published() -> None:
    calls = {"json": 0, "simple": 0}
    sleeps: list[float] = []

    def fetch_json(package: str, version: str, *, timeout: float) -> pps.EndpointResult:
        calls["json"] += 1
        return pps.EndpointResult(status=404)

    def fetch_simple(package: str, version: str, *, timeout: float) -> pps.EndpointResult:
        calls["simple"] += 1
        return pps.EndpointResult(status=200, files=(WHEEL_040, SDIST_040))

    result = pps.determine_state(
        "farna-control",
        "0.4.0",
        attempts=6,
        delay_seconds=10,
        fetch_json=fetch_json,
        fetch_simple=fetch_simple,
        sleep=sleeps.append,
    )

    assert result.state == "PUBLISHED"
    assert result.exit_code == 0
    assert result.source == "simple"
    assert result.files == (WHEEL_040, SDIST_040)
    assert calls == {"json": 1, "simple": 1}
    assert not sleeps


def test_json_5xx_with_simple_present_is_published_from_simple() -> None:
    def fetch_json(package: str, version: str, *, timeout: float) -> pps.EndpointResult:
        return pps.EndpointResult(status=503)

    def fetch_simple(package: str, version: str, *, timeout: float) -> pps.EndpointResult:
        return pps.EndpointResult(status=200, files=(SDIST_040,))

    result = pps.determine_state(
        "farna-control",
        "0.4.0",
        attempts=3,
        delay_seconds=1,
        fetch_json=fetch_json,
        fetch_simple=fetch_simple,
        sleep=lambda _seconds: None,
    )

    assert result.state == "PUBLISHED"
    assert result.source == "simple"
    assert result.files == (SDIST_040,)


def test_json_200_is_conclusive_and_skips_the_simple_index() -> None:
    def fetch_json(package: str, version: str, *, timeout: float) -> pps.EndpointResult:
        return pps.EndpointResult(status=200, files=(WHEEL_040,))

    def fetch_simple(package: str, version: str, *, timeout: float) -> pps.EndpointResult:
        raise AssertionError("the simple index must not be queried once JSON is conclusive")

    result = pps.determine_state(
        "farna-control",
        "0.4.0",
        attempts=2,
        delay_seconds=0,
        fetch_json=fetch_json,
        fetch_simple=fetch_simple,
    )

    assert result.state == "PUBLISHED"
    assert result.source == "json"
    assert result.files == (WHEEL_040,)


def test_both_endpoints_absent_is_absent() -> None:
    json_calls: list[int] = []
    simple_calls: list[int] = []
    sleeps: list[float] = []

    def fetch_json(package: str, version: str, *, timeout: float) -> pps.EndpointResult:
        json_calls.append(1)
        return pps.EndpointResult(status=404)

    def fetch_simple(package: str, version: str, *, timeout: float) -> pps.EndpointResult:
        simple_calls.append(1)
        return pps.EndpointResult(status=200, files=())

    result = pps.determine_state(
        "farna-control",
        "9.9.9",
        attempts=3,
        delay_seconds=10,
        fetch_json=fetch_json,
        fetch_simple=fetch_simple,
        sleep=sleeps.append,
    )

    assert result.state == "ABSENT"
    assert result.exit_code == 1
    assert len(json_calls) == 3
    assert len(simple_calls) == 3
    # A sleep only happens BETWEEN attempts, with the linear backoff.
    assert sleeps == [10.0, 20.0]


def test_both_endpoints_404_is_absent_for_a_never_published_package() -> None:
    """FAR-3548: a brand-new project returns a clean 404 from both endpoints."""
    json_calls: list[int] = []
    simple_calls: list[int] = []
    sleeps: list[float] = []

    def fetch_json(package: str, version: str, *, timeout: float) -> pps.EndpointResult:
        json_calls.append(1)
        return pps.EndpointResult(status=404)

    def fetch_simple(package: str, version: str, *, timeout: float) -> pps.EndpointResult:
        simple_calls.append(1)
        return pps.EndpointResult(status=404)

    result = pps.determine_state(
        "farna-verifier",
        "1.2.0",
        attempts=3,
        delay_seconds=10,
        fetch_json=fetch_json,
        fetch_simple=fetch_simple,
        sleep=sleeps.append,
    )

    assert result.state == "ABSENT"
    assert result.exit_code == 1
    assert len(json_calls) == 3
    assert len(simple_calls) == 3
    assert sleeps == [10.0, 20.0]


def test_main_prints_the_absent_marker_when_both_endpoints_return_404(monkeypatch, capsys) -> None:
    def both_404(package: str, version: str, *, timeout: float) -> pps.EndpointResult:
        return pps.EndpointResult(status=404)

    original = pps.determine_state

    def state(*args, **kwargs):
        return original(*args, **kwargs, fetch_json=both_404, fetch_simple=both_404, sleep=lambda _seconds: None)

    monkeypatch.setattr(pps, "determine_state", state)

    rc = pps.main(["--package", "farna-verifier", "--version", "1.2.0", "--attempts", "2", "--delay-seconds", "0"])

    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == f"{pps.ABSENT_MARKER}\n"
    assert pps.ABSENT_MARKER == "ABSENT"
    assert "is ABSENT from both the JSON API and the simple index" in captured.err


def test_json_404_with_simple_404_but_a_recorded_error_is_unknown() -> None:
    """A status code with an error message is not a clean 404."""
    result = pps.determine_state(
        "farna-verifier",
        "1.2.0",
        attempts=1,
        delay_seconds=0,
        fetch_json=lambda package, version, *, timeout: pps.EndpointResult(status=404, error="malformed"),
        fetch_simple=lambda package, version, *, timeout: pps.EndpointResult(status=404),
    )

    assert result.state == "UNKNOWN"
    assert result.exit_code == 2
    assert result.errors


def test_json_404_with_simple_transport_error_is_unknown() -> None:
    result = pps.determine_state(
        "farna-verifier",
        "1.2.0",
        attempts=1,
        delay_seconds=0,
        fetch_json=lambda package, version, *, timeout: pps.EndpointResult(status=404),
        fetch_simple=lambda package, version, *, timeout: pps.EndpointResult(status=None, error="connection refused"),
    )

    assert result.state == "UNKNOWN"
    assert result.exit_code == 2
    assert result.errors


def test_json_5xx_with_simple_404_is_unknown() -> None:
    """A mixed answer (one endpoint errored, the other 404s) is not absence."""
    result = pps.determine_state(
        "farna-verifier",
        "1.2.0",
        attempts=1,
        delay_seconds=0,
        fetch_json=lambda package, version, *, timeout: pps.EndpointResult(status=503),
        fetch_simple=lambda package, version, *, timeout: pps.EndpointResult(status=404),
    )

    assert result.state == "UNKNOWN"
    assert result.exit_code == 2
    assert result.errors


def test_5xx_on_both_endpoints_is_unknown() -> None:
    def fetch_json(package: str, version: str, *, timeout: float) -> pps.EndpointResult:
        return pps.EndpointResult(status=503)

    def fetch_simple(package: str, version: str, *, timeout: float) -> pps.EndpointResult:
        return pps.EndpointResult(status=502)

    result = pps.determine_state(
        "farna-control",
        "0.4.0",
        attempts=2,
        delay_seconds=1,
        fetch_json=fetch_json,
        fetch_simple=fetch_simple,
        sleep=lambda _seconds: None,
    )

    assert result.state == "UNKNOWN"
    assert result.exit_code == 2
    assert result.errors


def test_network_error_on_both_endpoints_is_unknown() -> None:
    def fetch_json(package: str, version: str, *, timeout: float) -> pps.EndpointResult:
        return pps.EndpointResult(status=None, error="connection refused")

    def fetch_simple(package: str, version: str, *, timeout: float) -> pps.EndpointResult:
        return pps.EndpointResult(status=None, error="connection refused")

    result = pps.determine_state(
        "farna-control",
        "0.4.0",
        attempts=2,
        delay_seconds=1,
        fetch_json=fetch_json,
        fetch_simple=fetch_simple,
        sleep=lambda _seconds: None,
    )

    assert result.state == "UNKNOWN"
    assert result.exit_code == 2
    assert result.errors


def test_json_404_with_simple_5xx_is_unknown_not_absent() -> None:
    """A cache 404 plus an unreachable simple index is not proof of absence."""

    def fetch_json(package: str, version: str, *, timeout: float) -> pps.EndpointResult:
        return pps.EndpointResult(status=404)

    def fetch_simple(package: str, version: str, *, timeout: float) -> pps.EndpointResult:
        return pps.EndpointResult(status=503)

    result = pps.determine_state(
        "farna-control",
        "0.4.0",
        attempts=2,
        delay_seconds=0,
        fetch_json=fetch_json,
        fetch_simple=fetch_simple,
    )

    assert result.state == "UNKNOWN"
    assert result.exit_code == 2


def test_files_for_version_parses_wheel_and_sdist() -> None:
    html = _simple_html(WHEEL_040, SDIST_040, "farna_control-0.3.0-py3-none-any.whl")

    assert pps.files_for_version(html, "farna-control", "0.4.0") == (WHEEL_040, SDIST_040)


def test_files_for_version_accepts_dash_named_sdist() -> None:
    html = _simple_html("farna-control-0.4.0.tar.gz")

    assert pps.files_for_version(html, "farna-control", "0.4.0") == ("farna-control-0.4.0.tar.gz",)


def test_files_for_version_ignores_other_versions() -> None:
    html = _simple_html("farna_control-0.3.0-py3-none-any.whl")

    assert not pps.files_for_version(html, "farna-control", "0.4.0")


def test_backoff_grows_then_caps() -> None:
    assert pps._backoff_seconds(1, 10) == 10
    assert pps._backoff_seconds(2, 10) == 20
    assert pps._backoff_seconds(4, 10) == 40
    assert pps._backoff_seconds(9, 10) == 40
    assert pps._backoff_seconds(3, 0) == 0


def test_main_prints_published_files_and_exits_zero(monkeypatch, capsys) -> None:
    result = pps.PublicationResult("PUBLISHED", (WHEEL_040,), "json", 1, ())
    monkeypatch.setattr(pps, "determine_state", lambda *args, **kwargs: result)

    rc = pps.main(["--package", "farna-control", "--version", "0.4.0"])

    captured = capsys.readouterr()
    assert rc == 0
    assert captured.out == f"{WHEEL_040}\n"


def test_main_exits_one_for_absent_and_prints_the_explicit_marker(monkeypatch, capsys) -> None:
    result = pps.PublicationResult("ABSENT", (), None, 2, ())
    monkeypatch.setattr(pps, "determine_state", lambda *args, **kwargs: result)

    rc = pps.main(["--package", "farna-control", "--version", "9.9.9", "--attempts", "2", "--delay-seconds", "0"])

    captured = capsys.readouterr()
    assert rc == 1
    # The explicit marker lets a caller tell a conclusive ABSENT from a crash
    # that merely exited non-zero.
    assert captured.out == f"{pps.ABSENT_MARKER}\n"
    assert pps.ABSENT_MARKER == "ABSENT"


def test_an_unexpected_helper_exception_maps_to_unknown_not_absent(monkeypatch, capsys) -> None:
    def explode(*args, **kwargs):
        raise RuntimeError("helper bug")

    monkeypatch.setattr(pps, "determine_state", explode)

    rc = pps.main(["--package", "farna-control", "--version", "0.4.0"])

    captured = capsys.readouterr()
    assert rc == 2
    assert not captured.out
    assert "UNKNOWN" in captured.err
    assert "helper bug" in captured.err


def test_main_exits_two_for_unknown(monkeypatch, capsys) -> None:
    result = pps.PublicationResult("UNKNOWN", (), None, 2, ("boom",))
    monkeypatch.setattr(pps, "determine_state", lambda *args, **kwargs: result)

    rc = pps.main(["--package", "farna-control", "--version", "0.4.0"])

    captured = capsys.readouterr()
    assert rc == 2
    assert not captured.out
    assert "UNKNOWN" in captured.err


def test_main_json_flag_emits_a_machine_readable_object(monkeypatch, capsys) -> None:
    result = pps.PublicationResult("PUBLISHED", (WHEEL_040,), "simple", 3, ())
    monkeypatch.setattr(pps, "determine_state", lambda *args, **kwargs: result)

    rc = pps.main(["--package", "farna-control", "--version", "0.4.0", "--json"])

    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["state"] == "PUBLISHED"
    assert payload["source"] == "simple"
    assert payload["files"] == [WHEEL_040]
    assert payload["attempts"] == 3
