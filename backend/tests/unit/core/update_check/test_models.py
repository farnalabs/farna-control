"""FAR-3137 — the pure update-check domain models (version compare, serialisation)."""

from __future__ import annotations

import pytest

from farna.core.update_check.models import (
    AdvisoryView,
    PersistedCheckResult,
    UpdateCheckConfig,
    UpdateCheckStatus,
    compare_versions,
    is_affected,
    parse_version,
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0.4.7", (0, 4, 7)),
        ("v0.4.7", (0, 4, 7)),
        ("bundle-v1.2.3", (1, 2, 3)),
        ("1.0", (1, 0)),
        ("", None),
        ("v", None),
        ("0.4.7-rc1", None),
        ("not-a-version", None),
    ],
    ids=["plain", "v-prefix", "bundle-prefix", "two-part", "empty", "prefix-only", "rc-suffix", "garbage"],
)
def test_parse_version(raw: str, expected: tuple[int, ...] | None) -> None:
    assert parse_version(raw) == expected


def test_parse_version_rejects_non_string() -> None:
    assert parse_version(42) is None  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("left", "right", "expected"),
    [
        ("0.4.6", "0.4.7", -1),
        ("0.4.7", "0.4.7", 0),
        ("0.5.0", "0.4.9", 1),
        ("1.0", "1.0.0", 0),
    ],
)
def test_compare_versions_orders(left: str, right: str, expected: int) -> None:
    assert compare_versions(left, right) == expected


def test_compare_versions_uncomparable_is_none() -> None:
    assert compare_versions("0.4.7-rc1", "0.4.7") is None


def test_is_affected_true_when_running_predates_fixed_in() -> None:
    assert is_affected("0.4.6", "0.4.8") is True


def test_is_affected_false_when_running_reaches_fixed_in() -> None:
    assert is_affected("0.4.8", "0.4.8") is False
    assert is_affected("0.5.0", "0.4.8") is False


def test_is_affected_true_when_uncomparable() -> None:
    """An uncomparable advisory stays AFFECTED — never silently cleared."""
    assert is_affected("0.4.7-rc1", "0.4.8") is True


def test_config_round_trips() -> None:
    config = UpdateCheckConfig(auto_check_enabled=True, feed_url="https://mirror.example/feed", interval_seconds=7200)
    assert UpdateCheckConfig.from_dict(config.to_dict()) == config


@pytest.mark.parametrize("raw", [None, "not-a-dict", 42])
def test_config_from_dict_non_dict_is_default_off(raw: object) -> None:
    assert UpdateCheckConfig.from_dict(raw) == UpdateCheckConfig()


def test_config_from_dict_rejects_a_bad_interval() -> None:
    config = UpdateCheckConfig.from_dict({"auto_check_enabled": True, "feed_url": "https://x.test/feed", "interval_seconds": 0})
    assert config.interval_seconds == 86400
    assert config.auto_check_enabled is True


def test_advisory_view_to_dict_carries_affected() -> None:
    view = AdvisoryView(identifier="CVE-1", severity="high", fixed_in="0.4.8", summary="s", url="u", affected=True)
    assert view.to_dict() == {"identifier": "CVE-1", "severity": "high", "fixed_in": "0.4.8", "summary": "s", "url": "u", "affected": True}


def test_status_to_dict_includes_all_fields() -> None:
    status = UpdateCheckStatus(
        running_version="0.4.6",
        egress_allowed=False,
        auto_check_enabled=False,
        feed_url="",
        interval_seconds=86400,
        last_check_at=None,
        last_check_result="never",
        last_check_error=None,
        latest_version=None,
        update_available=None,
        state="disabled",
        message="Update check disabled: outbound egress is not allowed (FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED is false), latest unknown",
    )
    payload = status.to_dict()
    assert payload["state"] == "disabled"
    assert payload["egress_allowed"] is False
    assert payload["auto_check_enabled"] is False
    assert payload["latest_version"] is None
    assert not payload["advisories"]


def test_persisted_result_round_trips() -> None:
    result = PersistedCheckResult(
        fetched_at="2026-12-10T12:00:00+00:00",
        ok=True,
        source="file",
        latest_version="0.4.7",
        channel="stable",
        minimum_upgrade_from="0.4.6",
        release_date="2026-12-10",
        notes_url="https://example.test/releases",
        advisories=[{"identifier": "CVE-1", "severity": "high", "fixed_in": "0.4.8", "summary": "s", "url": "u"}],
    )
    restored = PersistedCheckResult.from_dict(result.to_dict())
    assert restored == result


@pytest.mark.parametrize("raw", [None, "not-a-dict", {"ok": True}])
def test_persisted_result_from_dict_missing_fetch_time_is_none(raw: object) -> None:
    assert PersistedCheckResult.from_dict(raw) is None


def test_persisted_result_from_dict_ignores_bad_field_types() -> None:
    result = PersistedCheckResult.from_dict(
        {
            "fetched_at": "2026-12-10T12:00:00+00:00",
            "ok": True,
            "source": "email",
            "latest_version": 42,
            "advisories": "not-a-list",
        }
    )
    assert result is not None
    assert result.source == "feed"
    assert result.latest_version is None
    assert not result.advisories
