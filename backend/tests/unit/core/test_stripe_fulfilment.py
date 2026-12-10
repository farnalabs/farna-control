"""Tests for farna.core.stripe_fulfilment — idempotent purchase fulfilment."""

import asyncio
import re
import threading
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from farna.core import license as license_mod
from farna.core.email_service import EmailSendingError
from farna.core.license import (
    _LICENSE_PUBLIC_KEY_HEX,
    REASON_SIGNATURE_MISMATCH,
    RENEWAL_MODE_AUTO,
    RENEWAL_MODE_MANUAL,
    parse_and_verify,
    set_public_key,
)
from farna.core.license_bootstrap import configure_license_trust_anchor
from farna.core.license_signing import LicenseSigningError, _add_months
from farna.core.registry.crypto import generate_keypair
from farna.core.stripe_fulfilment import (
    REASON_LICENCE_EMAIL_FAILED,
    REASON_LICENCE_GENERATION_FAILED,
    REASON_STARTS_AT_IN_PAST,
    REASON_STARTS_AT_MALFORMED,
    REASON_STARTS_AT_TOO_FAR_AHEAD,
    STARTS_AT_GRACE_DAYS,
    STARTS_AT_MAX_AHEAD_DAYS,
    BillingPeriod,
    FulfilmentInProgressError,
    LicenceNotDeliveredError,
    StartsAtRejectedError,
    _leases,
    _licence_email_html,
    _licence_email_text,
    _processed_event_ids,
    email_team_license,
    fulfil_team_purchase,
    resolve_starts_at,
)
from farna.settings import Settings

_VALID_32 = "a" * 32
_KP = generate_keypair()
_TEST_PRIV = _KP["private_key"]
_TEST_PUB = _KP["public_key"]


def _make_settings() -> Settings:
    return Settings(
        database_url="postgresql+asyncpg://localhost/test",
        secret_key=_VALID_32,
        fernet_key=_VALID_32,
        admin_password="testpass",
        license_private_key=_TEST_PRIV,
        redis_url="",
    )


@pytest.fixture(autouse=True)
def _reset_key_and_events() -> Generator[None, None, None]:
    _processed_event_ids.clear()
    _leases.clear()
    set_public_key(_TEST_PUB)
    yield
    _processed_event_ids.clear()
    _leases.clear()
    set_public_key(_LICENSE_PUBLIC_KEY_HEX)


class TestEmailContent:
    def test_html_contains_key_and_instructions(self) -> None:
        html = _licence_email_html("abc.def", _TEST_PUB, "2999-01-01T00:00:00+00:00")
        assert "FARNA_CONTROL_LICENSE_KEY=abc.def" in html
        assert "Farna Control instance" in html
        assert "Modulo instance" not in html
        assert "2999-01-01T00:00:00+00:00" in html
        assert f"FARNA_CONTROL_LICENSE_PUBLIC_KEY={_TEST_PUB}" in html
        assert "This license does not renew automatically." in html
        assert "company number SC902134" in html
        assert "https://farna.dev/control/docs" in html

    def test_text_contains_key_and_instructions(self) -> None:
        text = _licence_email_text("abc.def", _TEST_PUB, "2999-01-01T00:00:00+00:00")
        assert "FARNA_CONTROL_LICENSE_KEY=abc.def" in text
        assert "Farna Control instance" in text
        assert "Modulo instance" not in text
        assert "2999-01-01T00:00:00+00:00" in text
        assert f"FARNA_CONTROL_LICENSE_PUBLIC_KEY={_TEST_PUB}" in text
        assert "This license does not renew automatically." in text
        assert "company number SC902134" in text


class TestEmailTeamLicense:
    async def test_sends_license_email(self) -> None:
        settings = _make_settings()
        with patch("farna.core.stripe_fulfilment.send_email", new=MagicMock(return_value=True)) as mock_send:
            await email_team_license(settings, "bob@acme.com", "abc.def", "2999-01-01T00:00:00+00:00")
        mock_send.assert_called_once()
        args = mock_send.call_args.args
        assert args[1] == ["bob@acme.com"]
        assert args[2] == "Your Farna Control Team License"
        assert "FARNA_CONTROL_LICENSE_KEY=abc.def" in args[3]

    async def test_email_failure_is_logged_not_raised(self, caplog: pytest.LogCaptureFixture) -> None:
        settings = _make_settings()
        with patch("farna.core.stripe_fulfilment.send_email", side_effect=EmailSendingError("smtp down")):
            await email_team_license(settings, "bob@acme.com", "abc.def", "")
        assert "email_failed" in caplog.text


class TestFulfilTeamPurchase:
    async def test_generates_and_emails_license(self) -> None:
        settings = _make_settings()
        with patch("farna.core.stripe_fulfilment.send_email", new=MagicMock(return_value=True)) as mock_send:
            license_key = await fulfil_team_purchase(
                settings,
                event_id="evt_1",
                customer_email="bob@acme.com",
                org_name="Acme",
            )
        assert license_key is not None
        validation = parse_and_verify(license_key)
        assert validation.valid is True
        assert validation.license_data is not None
        assert validation.license_data.tier == "team"
        assert not validation.license_data.org_id
        mock_send.assert_called_once()

    async def test_duplicate_event_is_skipped(self) -> None:
        settings = _make_settings()
        with patch("farna.core.stripe_fulfilment.send_email", new=MagicMock(return_value=True)) as mock_send:
            first = await fulfil_team_purchase(
                settings,
                event_id="evt_dup",
                customer_email="bob@acme.com",
                org_name="Acme",
            )
            second = await fulfil_team_purchase(
                settings,
                event_id="evt_dup",
                customer_email="bob@acme.com",
                org_name="Acme",
            )
        assert first is not None
        assert second is None
        assert mock_send.call_count == 1

    async def test_email_failure_leaves_event_unclaimed_for_retry(self) -> None:
        """Transient SMTP failure must NOT claim the event (FAR-180): the key is
        only emailed, never persisted, so a claimed-but-unemailed event would be
        permanently lost. A failed send raises with the event unclaimed
        (FAR-2864), and a later Stripe retry re-attempts it successfully."""
        settings = _make_settings()
        with (
            patch(
                "farna.core.stripe_fulfilment.send_email",
                new=MagicMock(side_effect=EmailSendingError("smtp down")),
            ) as mock_fail,
            pytest.raises(LicenceNotDeliveredError) as raised,
        ):
            await fulfil_team_purchase(
                settings,
                event_id="evt_retry",
                customer_email="bob@acme.com",
                org_name="Acme",
            )
        assert raised.value.reason == REASON_LICENCE_EMAIL_FAILED
        assert mock_fail.call_count == 1
        # Event NOT claimed — a Stripe retry must be able to re-attempt.
        assert "evt_retry" not in _processed_event_ids

        with patch(
            "farna.core.stripe_fulfilment.send_email",
            new=MagicMock(return_value=True),
        ) as mock_ok:
            second = await fulfil_team_purchase(
                settings,
                event_id="evt_retry",
                customer_email="bob@acme.com",
                org_name="Acme",
            )
        assert second is not None
        assert mock_ok.call_count == 1
        validation = parse_and_verify(second)
        assert validation.valid is True

    async def test_license_generation_failure_raises_and_does_not_claim(self) -> None:
        settings = _make_settings()
        with (
            patch(
                "farna.core.stripe_fulfilment.generate_team_license",
                side_effect=LicenseSigningError("no key"),
            ),
            patch("farna.core.stripe_fulfilment.send_email", new=MagicMock()) as mock_send,
            pytest.raises(LicenceNotDeliveredError) as raised,
        ):
            await fulfil_team_purchase(
                settings,
                event_id="evt_3",
                customer_email="bob@acme.com",
                org_name="Acme",
            )
        assert raised.value.reason == REASON_LICENCE_GENERATION_FAILED
        mock_send.assert_not_called()
        # Event NOT claimed — a Stripe retry can still fulfil it later.
        assert "evt_3" not in _processed_event_ids

    async def test_unverifiable_generated_key_is_not_emailed_or_claimed(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A generated key that fails verification against our own public key
        must NOT be emailed, and must leave the event unclaimed.

        Reproduces the misconfigured-keypair deployment state: the licence is
        signed with the configured private key while the effective public key
        is a different authority, so ``parse_and_verify`` rejects it. Emailing
        such a key would deliver a licence the product rejects on upload, and
        claiming the event would tell Stripe the purchase was fulfilled — so the
        failure path must fail CLOSED (raise, no email, no claim) and let
        Stripe re-attempt once the deployment is corrected.
        """
        settings = _make_settings()
        other = generate_keypair()
        set_public_key(other["public_key"])
        try:
            with (
                patch(
                    "farna.core.stripe_fulfilment.send_email",
                    new=MagicMock(return_value=True),
                ) as mock_send,
                caplog.at_level("ERROR", logger="farna.core.stripe_fulfilment"),
                pytest.raises(LicenceNotDeliveredError),
            ):
                await fulfil_team_purchase(
                    settings,
                    event_id="evt_unverifiable",
                    customer_email="bob@acme.com",
                    org_name="Acme",
                )
        finally:
            set_public_key(_TEST_PUB)
        mock_send.assert_not_called()
        assert "evt_unverifiable" not in _processed_event_ids
        # FAR-2099: the misconfigured-keypair warning carries the SAME
        # structured classification the install surfaces return, so the
        # operator can tell a signature/anchor mismatch from a corrupt key.
        assert f"reason={REASON_SIGNATURE_MISMATCH}" in caplog.text
        assert "FARNA_CONTROL_LICENSE_PUBLIC_KEY" in caplog.text

    async def test_fulfilment_without_email(self) -> None:
        settings = _make_settings()
        with patch("farna.core.stripe_fulfilment.send_email", new=MagicMock()) as mock_send:
            license_key = await fulfil_team_purchase(
                settings,
                event_id="evt_4",
                customer_email="bob@acme.com",
                org_name="Acme",
                send_key_email=False,
            )
        assert license_key is not None
        mock_send.assert_not_called()

    async def test_claim_race_after_email_returns_none(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A concurrent delivery can win the post-email claim after this
        delivery's pre-email duplicate check passed. The losing delivery must
        not report success: it returns ``None`` (the winner owns fulfilment)
        and logs the duplicate, while the email has already been sent once."""
        settings = _make_settings()
        with (
            patch("farna.core.stripe_fulfilment.send_email", new=MagicMock(return_value=True)) as mock_send,
            patch("farna.core.stripe_fulfilment._is_event_claimed", new=AsyncMock(return_value=False)),
            patch("farna.core.stripe_fulfilment._claim_event_id", new=AsyncMock(return_value=False)),
            caplog.at_level("INFO", logger="farna.core.stripe_fulfilment"),
        ):
            result = await fulfil_team_purchase(
                settings,
                event_id="evt_claim_race",
                customer_email="bob@acme.com",
                org_name="Acme",
            )
        assert result is None
        mock_send.assert_called_once()
        assert "duplicate_event" in caplog.text
        assert "evt_claim_race" in caplog.text

    async def test_subscription_purchase_mints_auto_renewal(self) -> None:
        """FAR-2136: a subscription purchase's key says ``auto``, so the shell's
        renewal notice states the renewal date and offers no purchase path."""
        settings = _make_settings()
        with patch("farna.core.stripe_fulfilment.send_email", new=MagicMock(return_value=True)):
            license_key = await fulfil_team_purchase(
                settings,
                event_id="evt_sub_auto",
                customer_email="bob@acme.com",
                org_name="Acme",
                renewal_mode=RENEWAL_MODE_AUTO,
            )
        assert license_key is not None
        validation = parse_and_verify(license_key)
        assert validation.license_data is not None
        assert validation.license_data.renewal_mode == RENEWAL_MODE_AUTO

    async def test_default_fulfilment_mints_manual_renewal(self) -> None:
        """A caller that does not state the mode can never promise a renewal."""
        settings = _make_settings()
        with patch("farna.core.stripe_fulfilment.send_email", new=MagicMock(return_value=True)):
            license_key = await fulfil_team_purchase(
                settings,
                event_id="evt_default_manual",
                customer_email="bob@acme.com",
                org_name="Acme",
            )
        assert license_key is not None
        validation = parse_and_verify(license_key)
        assert validation.license_data is not None
        assert validation.license_data.renewal_mode == RENEWAL_MODE_MANUAL


# ---------------------------------------------------------------------------
# FAR-2146 — the customer-chosen licence start
# ---------------------------------------------------------------------------

_NOW = datetime(2026, 10, 25, 12, 0, 0, tzinfo=UTC)


class TestResolveStartsAt:
    """The boundary rules: future-only, at most 90 days out, and never clamped."""

    def test_absent_metadata_means_start_now(self) -> None:
        assert resolve_starts_at(None) is None
        assert resolve_starts_at("") is None
        assert resolve_starts_at("   ") is None

    def test_a_bare_date_is_interpreted_at_midnight_utc(self) -> None:
        # ``now`` is pinned so the assertion does not drift out of the 90-day
        # horizon as the real clock moves.
        now = datetime(2027, 1, 15, tzinfo=UTC)

        assert resolve_starts_at("2027-03-12", now=now) == datetime(2027, 3, 12, tzinfo=UTC)

    def test_today_is_accepted_for_the_whole_day(self) -> None:
        """A date-only choice is a calendar day, not the instant of UTC midnight."""
        late_today = datetime(2026, 10, 25, 23, 0, 0, tzinfo=UTC)

        assert resolve_starts_at("2026-10-25", now=late_today) == datetime(2026, 10, 25, tzinfo=UTC)

    def test_utc_yesterday_is_accepted_within_the_one_day_tolerance(self) -> None:
        """FAR-2876: a buyer whose local today is still UTC yesterday is not refused."""
        assert resolve_starts_at("2026-10-24", now=_NOW) == datetime(2026, 10, 24, tzinfo=UTC)

    def test_two_days_ago_is_rejected_as_in_the_past(self) -> None:
        with pytest.raises(StartsAtRejectedError) as raised:
            resolve_starts_at("2026-10-23", now=_NOW)

        assert raised.value.reason == REASON_STARTS_AT_IN_PAST
        assert raised.value.value == "2026-10-23"
        assert "already passed" in raised.value.detail

    def test_a_full_datetime_two_days_ago_is_rejected(self) -> None:
        with pytest.raises(StartsAtRejectedError) as raised:
            resolve_starts_at("2026-10-23T11:59:59+00:00", now=_NOW)

        assert raised.value.reason == REASON_STARTS_AT_IN_PAST

    def test_ninety_days_ahead_is_allowed(self) -> None:
        latest = (_NOW + timedelta(days=STARTS_AT_MAX_AHEAD_DAYS)).date()

        assert resolve_starts_at(latest.isoformat(), now=_NOW) == datetime(latest.year, latest.month, latest.day, tzinfo=UTC)

    def test_ninety_one_days_ahead_is_allowed_as_the_one_day_tolerance(self) -> None:
        latest = (_NOW + timedelta(days=STARTS_AT_MAX_AHEAD_DAYS + STARTS_AT_GRACE_DAYS)).date()

        assert resolve_starts_at(latest.isoformat(), now=_NOW) == datetime(latest.year, latest.month, latest.day, tzinfo=UTC)

    def test_ninety_two_days_ahead_is_rejected(self) -> None:
        # _NOW (UTC) plus the 90-day horizon and its one-day tolerance is 24 January.
        with pytest.raises(StartsAtRejectedError) as raised:
            resolve_starts_at("2027-01-25", now=_NOW)

        assert raised.value.reason == REASON_STARTS_AT_TOO_FAR_AHEAD
        assert "90 days ahead" in raised.value.detail

    def test_a_full_datetime_beyond_the_horizon_is_rejected(self) -> None:
        too_far = (_NOW + timedelta(days=STARTS_AT_MAX_AHEAD_DAYS + STARTS_AT_GRACE_DAYS + 1)).isoformat()

        with pytest.raises(StartsAtRejectedError) as raised:
            resolve_starts_at(too_far, now=_NOW)

        assert raised.value.reason == REASON_STARTS_AT_TOO_FAR_AHEAD

    def test_a_full_datetime_within_the_horizon_is_allowed(self) -> None:
        within = (_NOW + timedelta(days=10)).isoformat()

        assert resolve_starts_at(within, now=_NOW) == datetime.fromisoformat(within)

    @pytest.mark.parametrize("value", ["not-a-date", "2027-13-01", "next tuesday"])
    def test_an_unparseable_value_is_rejected_as_malformed(self, value: str) -> None:
        with pytest.raises(StartsAtRejectedError) as raised:
            resolve_starts_at(value, now=_NOW)

        assert raised.value.reason == REASON_STARTS_AT_MALFORMED
        assert value in raised.value.detail

    def test_an_unknown_on_past_mode_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="on_past"):
            resolve_starts_at("2026-10-25", now=_NOW, on_past="bogus")  # type: ignore[arg-type]


class TestRedeliveryAfterARedisOutage:
    async def test_a_key_delivered_during_an_outage_is_not_emailed_again_after_recovery(self) -> None:
        """FAR-2878: the only record of the delivery is this process's own."""
        settings = _make_settings().model_copy(update={"redis_url": "redis://localhost:6379/0"})
        client = MagicMock()
        client.exists = AsyncMock(side_effect=ConnectionError("down"))
        client.set = AsyncMock(side_effect=ConnectionError("down"))
        client.eval = AsyncMock(side_effect=ConnectionError("down"))
        client.aclose = AsyncMock()
        with (
            patch("farna.core.event_dedup.Redis.from_url", new=MagicMock(return_value=client)),
            patch("farna.core.stripe_fulfilment.send_email", new=MagicMock(return_value=True)) as mock_send,
        ):
            first = await fulfil_team_purchase(settings, event_id="evt_outage", customer_email="bob@acme.com", org_name="Acme")
            client.exists = AsyncMock(return_value=0)
            client.set = AsyncMock(return_value=True)
            client.eval = AsyncMock(return_value=1)
            second = await fulfil_team_purchase(settings, event_id="evt_outage", customer_email="bob@acme.com", org_name="Acme")

        assert first is not None
        assert second is None
        mock_send.assert_called_once()


#: The owner-approved window reference: 31 December 2026, late evening UTC.
_WINDOW_NOW = datetime(2026, 12, 31, 23, 30, tzinfo=UTC)
_WINDOW_TODAY = _WINDOW_NOW.date()
_WINDOW_EARLIEST = _WINDOW_TODAY - timedelta(days=STARTS_AT_GRACE_DAYS)
_WINDOW_LATEST = _WINDOW_TODAY + timedelta(days=STARTS_AT_MAX_AHEAD_DAYS + STARTS_AT_GRACE_DAYS)


class TestUtcStartWindow:
    """FAR-2876: one UTC calendar with a one-day tolerance at each end.

    The window is ``[UTC_today - 1 day, UTC_today + 91 days]``. The tolerance
    is what stops a buyer in the westernmost time zone (local today still UTC
    yesterday) or the easternmost one (local today already UTC tomorrow) being
    refused a date the other end accepted.
    """

    @pytest.mark.parametrize("chosen", [_WINDOW_TODAY.isoformat(), _WINDOW_EARLIEST.isoformat()])
    def test_today_and_utc_yesterday_are_accepted(self, chosen: str) -> None:
        assert resolve_starts_at(chosen, now=_WINDOW_NOW) == datetime.fromisoformat(f"{chosen}T00:00:00+00:00")

    def test_two_days_ago_is_rejected(self) -> None:
        with pytest.raises(StartsAtRejectedError) as raised:
            resolve_starts_at("2026-12-29", now=_WINDOW_NOW)

        assert raised.value.reason == REASON_STARTS_AT_IN_PAST

    def test_the_upper_edge_is_accepted_and_the_next_day_is_rejected(self) -> None:
        assert resolve_starts_at(_WINDOW_LATEST.isoformat(), now=_WINDOW_NOW) == datetime.fromisoformat(f"{_WINDOW_LATEST}T00:00:00+00:00")
        day_after = (_WINDOW_LATEST + timedelta(days=1)).isoformat()
        with pytest.raises(StartsAtRejectedError) as raised:
            resolve_starts_at(day_after, now=_WINDOW_NOW)
        assert raised.value.reason == REASON_STARTS_AT_TOO_FAR_AHEAD

    @pytest.mark.parametrize(
        ("value", "accepted"),
        [
            # Late in the chosen UTC day is still that UTC date.
            ("2026-12-30T23:59:59+00:00", True),
            # The grace day in a +13:00 offset still lands on 30 December in UTC.
            ("2026-12-31T00:30:00+13:00", True),
            # 23:59 on 29 December UTC is one day outside the tolerated window.
            ("2026-12-29T23:59:59+00:00", False),
            # The last day is judged by its UTC date, not its local one.
            ("2027-04-01T23:59:59+00:00", True),
            ("2027-04-02T00:00:00+00:00", False),
        ],
    )
    def test_a_full_datetime_is_judged_by_its_utc_date(self, value: str, accepted: bool) -> None:
        if accepted:
            assert resolve_starts_at(value, now=_WINDOW_NOW) == _as_aware_for_test(value)
        else:
            with pytest.raises(StartsAtRejectedError) as raised:
                resolve_starts_at(value, now=_WINDOW_NOW)
            assert raised.value.reason in {REASON_STARTS_AT_IN_PAST, REASON_STARTS_AT_TOO_FAR_AHEAD}

    def test_every_date_in_the_offered_window_is_accepted(self) -> None:
        width = (_WINDOW_LATEST - _WINDOW_EARLIEST).days + 1

        accepted = [_WINDOW_EARLIEST + timedelta(days=offset) for offset in range(width)]

        assert len(accepted) == 93
        for chosen in accepted:
            assert resolve_starts_at(chosen.isoformat(), now=_WINDOW_NOW) is not None


def _as_aware_for_test(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


#: A payment made days after the chosen start: the same class of event FAR-2876 fixes.
_LATE_PAYMENT_NOW = datetime(2027, 1, 3, 9, 15, tzinfo=UTC)


class TestLatePayment:
    """FAR-2876: a payment made after the chosen start is never refused."""

    def test_start_now_resolves_a_past_choice_to_the_payment_instant(self) -> None:
        assert resolve_starts_at("2026-12-30", now=_LATE_PAYMENT_NOW, on_past="start_now") == _LATE_PAYMENT_NOW

    def test_keep_returns_the_parsed_start_unchanged(self) -> None:
        assert resolve_starts_at("2026-12-30", now=_WINDOW_NOW, on_past="keep") == datetime(2026, 12, 30, tzinfo=UTC)

    def test_start_now_still_rejects_a_start_beyond_the_horizon(self) -> None:
        too_far = (_LATE_PAYMENT_NOW.date() + timedelta(days=STARTS_AT_MAX_AHEAD_DAYS + STARTS_AT_GRACE_DAYS + 1)).isoformat()

        with pytest.raises(StartsAtRejectedError) as raised:
            resolve_starts_at(too_far, now=_LATE_PAYMENT_NOW, on_past="start_now")

        assert raised.value.reason == REASON_STARTS_AT_TOO_FAR_AHEAD


class TestFulfilmentWithChosenStart:
    async def test_a_chosen_start_mints_a_key_that_verifies_with_the_claim(self) -> None:
        settings = _make_settings()
        start = datetime.now(UTC) + timedelta(days=60)

        license_key = await fulfil_team_purchase(
            settings,
            event_id="evt_future_start",
            customer_email="bob@acme.com",
            org_name="Acme",
            send_key_email=False,
            starts_at=start.date().isoformat(),
        )

        assert license_key is not None
        data = parse_and_verify(license_key).license_data
        assert data is not None
        # A bare date resolves to midnight UTC, and the term runs from THERE
        # (not from the mint time).
        expected_start = datetime(start.year, start.month, start.day, tzinfo=UTC)
        assert data.starts_at == expected_start.isoformat()
        assert datetime.fromisoformat(data.expires_at) == _add_months(expected_start, 12)
        assert datetime.fromisoformat(data.issued_at or "") < expected_start

    async def test_a_past_start_is_rejected_and_nothing_is_minted_or_claimed(self) -> None:
        settings = _make_settings()
        past = (datetime.now(UTC) - timedelta(days=2)).date().isoformat()
        with (
            patch("farna.core.stripe_fulfilment.send_email", new=MagicMock()) as mock_send,
            pytest.raises(StartsAtRejectedError) as raised,
        ):
            await fulfil_team_purchase(
                settings,
                event_id="evt_past_start",
                customer_email="bob@acme.com",
                org_name="Acme",
                starts_at=past,
            )

        assert raised.value.reason == REASON_STARTS_AT_IN_PAST
        mock_send.assert_not_called()
        # Unclaimed, so a corrected event can still be fulfilled.
        assert "evt_past_start" not in _processed_event_ids

    async def test_a_start_beyond_the_horizon_is_rejected(self) -> None:
        settings = _make_settings()
        too_far = (datetime.now(UTC) + timedelta(days=120)).date().isoformat()

        with pytest.raises(StartsAtRejectedError) as raised:
            await fulfil_team_purchase(
                settings,
                event_id="evt_far_start",
                customer_email="bob@acme.com",
                org_name="Acme",
                starts_at=too_far,
            )

        assert raised.value.reason == REASON_STARTS_AT_TOO_FAR_AHEAD
        assert "evt_far_start" not in _processed_event_ids

    async def test_absent_start_mints_exactly_as_before(self) -> None:
        settings = _make_settings()

        license_key = await fulfil_team_purchase(
            settings,
            event_id="evt_no_start",
            customer_email="bob@acme.com",
            org_name="Acme",
            send_key_email=False,
        )

        assert license_key is not None
        data = parse_and_verify(license_key).license_data
        assert data is not None
        assert data.starts_at is None

    async def test_the_email_states_when_the_licence_becomes_active(self) -> None:
        settings = _make_settings()
        start = (datetime.now(UTC) + timedelta(days=45)).date().isoformat()

        with patch("farna.core.stripe_fulfilment.send_email", new=MagicMock(return_value=True)) as mock_send:
            await fulfil_team_purchase(
                settings,
                event_id="evt_email_start",
                customer_email="bob@acme.com",
                org_name="Acme",
                starts_at=start,
            )

        html_body = mock_send.call_args.args[3]
        text_body = mock_send.call_args.args[4]
        assert start in html_body
        assert "It becomes active on" in html_body
        assert f"It becomes active on {start}" in text_body

    async def test_a_late_payment_starts_now_and_the_email_says_active_now(self) -> None:
        settings = _make_settings()
        paid_at = datetime.now(UTC) - timedelta(days=5)
        paid_at = paid_at.replace(microsecond=0)

        with patch("farna.core.stripe_fulfilment.send_email", new=MagicMock(return_value=True)) as mock_send:
            key = await fulfil_team_purchase(
                settings,
                event_id="evt_late_payment",
                customer_email="bob@acme.com",
                org_name="Acme",
                starts_at=(paid_at - timedelta(days=3)).date().isoformat(),
                purchased_at=paid_at,
                on_past="start_now",
            )

        assert key is not None
        data = parse_and_verify(key).license_data
        assert data is not None
        assert data.starts_at == paid_at.isoformat()
        html_body = mock_send.call_args.args[3]
        text_body = mock_send.call_args.args[4]
        assert "active now" in html_body
        assert "It is active now." in text_body
        assert paid_at.date().isoformat() not in text_body


# ---------------------------------------------------------------------------
# FAR-2863 / FAR-2864 — renewal periods, leases and redelivery
# ---------------------------------------------------------------------------


async def _fulfil(event_id: str, **kwargs: object) -> str | None:
    return await fulfil_team_purchase(
        _make_settings(),
        event_id=event_id,
        customer_email="bob@acme.com",
        org_name="Acme",
        **kwargs,
    )


_SEND = "farna.core.stripe_fulfilment.send_email"


class TestRenewalPeriod:
    async def test_the_key_covers_exactly_the_billed_period(self) -> None:
        start = datetime.now(UTC) - timedelta(days=1)
        end = start + timedelta(days=366)

        with patch(_SEND, new=MagicMock(return_value=True)) as mock_send:
            key = await _fulfil(
                "evt_period",
                billing_period=BillingPeriod(start=start, end=end),
                starts_at="2000-01-01",
            )

        assert key is not None
        data = parse_and_verify(key).license_data
        assert data is not None
        assert data.starts_at == start.isoformat()
        assert data.expires_at == end.isoformat()
        assert data.term == 12
        assert "It becomes active on" not in mock_send.call_args.args[4]

    def test_a_short_period_is_never_rounded_down_to_a_zero_term(self) -> None:
        start = datetime(2027, 1, 1, tzinfo=UTC)

        assert BillingPeriod(start=start, end=start + timedelta(days=3)).months == 1


class TestRedeliveryAndConcurrency:
    async def test_a_start_valid_when_paid_is_still_valid_on_a_later_retry(self) -> None:
        paid_at = datetime.now(UTC) - timedelta(days=2)

        key = await _fulfil("evt_late", starts_at=paid_at.date().isoformat(), purchased_at=paid_at, send_key_email=False)

        assert key is not None

    async def test_repeat_mints_for_one_event_share_a_licence_id(self) -> None:
        """An at-least-once repeat is recognisably the same licence."""
        first = await _fulfil("evt_same", send_key_email=False)
        _processed_event_ids.clear()
        second = await _fulfil("evt_same", send_key_email=False)
        other = await _fulfil("evt_other_id", send_key_email=False)

        assert first is not None
        assert second is not None
        assert other is not None
        ids = [parse_and_verify(key).license_data.licence_id for key in (first, second, other)]
        assert ids[0] == ids[1]
        assert ids[0] != ids[2]

    async def test_a_concurrent_delivery_neither_sends_nor_reports_delivery(self) -> None:
        sending = threading.Event()
        finish = threading.Event()

        def _slow_send(*_args: object) -> bool:
            sending.set()
            return finish.wait(timeout=30)

        with patch(_SEND, new=MagicMock(side_effect=_slow_send)) as mock_send:
            first = asyncio.create_task(_fulfil("evt_concurrent"))
            try:
                assert await asyncio.to_thread(sending.wait, 30)
                with pytest.raises(FulfilmentInProgressError):
                    await _fulfil("evt_concurrent")
                assert "evt_concurrent" not in _processed_event_ids
            finally:
                finish.set()
            assert await first is not None
            assert await _fulfil("evt_concurrent") is None

        assert mock_send.call_count == 1

    @pytest.mark.parametrize("failure", [EmailSendingError("smtp down"), RuntimeError("boom"), asyncio.CancelledError()])
    async def test_the_lease_is_released_however_the_attempt_ends(self, failure: BaseException) -> None:
        with (
            patch("farna.core.stripe_fulfilment.email_team_license", new=AsyncMock(side_effect=failure)),
            pytest.raises(type(failure)),
        ):
            await _fulfil("evt_release")

        assert "evt_release" not in _leases
        assert "evt_release" not in _processed_event_ids

    async def test_a_lease_abandoned_by_a_crash_expires(self) -> None:
        _leases["evt_crashed"] = ("dead-holder", 0.0)

        assert await _fulfil("evt_crashed", send_key_email=False) is not None

    async def test_delivery_by_the_previous_holder_is_seen_under_the_lease(self) -> None:
        with (
            patch("farna.core.stripe_fulfilment._is_event_claimed", new=AsyncMock(side_effect=[False, True])),
            patch(_SEND, new=MagicMock()) as mock_send,
        ):
            assert await _fulfil("evt_handover") is None

        mock_send.assert_not_called()
        assert "evt_handover" not in _leases


_AUTO_NOTE = "Your subscription renews every 12 months at the price you agreed at checkout until you cancel. To cancel, email admin@farnalabs.com before the renewal date."
_MANUAL_NOTE = "This license does not renew automatically."
_COMPANY_NOTE = "Farna Labs Ltd, registered in Scotland, company number SC902134. Registered office: Farna Labs, Clyde Offices, 48 West George Street, Glasgow, G2 1BP."


def _emailed_value(body: str, name: str) -> str:
    match = re.search(rf"{name}=([^\s<]+)", body)
    assert match is not None, f"the email carried no {name}"
    return match.group(1)


async def _fulfil_and_capture(event_id: str, **kwargs: str) -> tuple[str, str]:
    """Run a real fulfilment and return the (html, text) bodies handed to SMTP."""
    with patch("farna.core.stripe_fulfilment.send_email", return_value=True) as mock_send:
        await fulfil_team_purchase(
            _make_settings(),
            event_id=event_id,
            customer_email="bob@acme.com",
            org_name="Acme",
            **kwargs,
        )
    return mock_send.call_args.args[3], mock_send.call_args.args[4]


class TestEmailActivatesAnInstance:
    @pytest.mark.parametrize("body_index", [0, 1], ids=["html", "text"])
    async def test_emailed_pair_verifies_with_debug_off(self, monkeypatch: pytest.MonkeyPatch, body_index: int) -> None:
        body = (await _fulfil_and_capture(f"evt_activate_{body_index}"))[body_index]
        license_key = _emailed_value(body, "FARNA_CONTROL_LICENSE_KEY")
        public_key = _emailed_value(body, "FARNA_CONTROL_LICENSE_PUBLIC_KEY")
        # A fresh customer instance knows nothing but what the email says.
        monkeypatch.setattr(license_mod, "_configured_public_key_hex", None)
        # Debug-off startup rewrites this process global; restore it afterwards.
        monkeypatch.setattr(license_mod, "_dev_anchor_trusted", False)
        configure_license_trust_anchor(SimpleNamespace(debug=False, license_key=license_key, license_public_key=public_key))
        result = parse_and_verify(license_key)

        assert result.valid is True
        assert public_key == _TEST_PUB
        assert _TEST_PRIV not in body

    async def test_text_variable_lines_are_not_indented(self) -> None:
        """A pasted line must start at the variable name."""
        _, text_body = await _fulfil_and_capture("evt_no_indent")
        lines = text_body.splitlines()
        assert sum(line.startswith("FARNA_CONTROL_LICENSE_KEY=") for line in lines) == 1
        assert sum(line.startswith("FARNA_CONTROL_LICENSE_PUBLIC_KEY=") for line in lines) == 1

    async def test_email_names_both_processes_and_the_company(self) -> None:
        html_body, text_body = await _fulfil_and_capture("evt_steps")
        for body in (html_body, text_body):
            assert "Set both of these variables on the API and worker processes" in body
            assert _COMPANY_NOTE in body


class TestEmailRenewalWording:
    async def test_auto_licence_states_the_agreed_price_and_how_to_cancel(self) -> None:
        for body in await _fulfil_and_capture("evt_auto", renewal_mode=RENEWAL_MODE_AUTO):
            assert _AUTO_NOTE in body
            assert _MANUAL_NOTE not in body
            assert "list price" not in body

    async def test_manual_licence_states_it_does_not_renew(self) -> None:
        for body in await _fulfil_and_capture("evt_manual", renewal_mode=RENEWAL_MODE_MANUAL):
            assert _MANUAL_NOTE in body
            assert _AUTO_NOTE not in body


class TestPublicKeyDerivationFailure:
    async def test_unusable_signing_key_sends_nothing(self) -> None:
        settings = _make_settings().model_copy(update={"license_private_key": "not-hex"})
        with patch("farna.core.stripe_fulfilment.send_email") as mock_send:
            sent = await email_team_license(settings, "bob@acme.com", "abc.def", "")

        assert sent is False
        mock_send.assert_not_called()

    async def test_fulfilment_reports_not_delivered_and_stays_retryable(self) -> None:
        with (
            patch("farna.core.stripe_fulfilment.public_key_for_signing_key", side_effect=LicenseSigningError("boom")),
            pytest.raises(LicenceNotDeliveredError) as raised,
        ):
            await _fulfil_and_capture("evt_derive")

        assert raised.value.reason == REASON_LICENCE_EMAIL_FAILED
        _, text_body = await _fulfil_and_capture("evt_derive")
        assert "FARNA_CONTROL_LICENSE_PUBLIC_KEY=" in text_body


class TestLicenceEmailStartSentence:
    """The start-sentence seam is a three-way choice: active now, starts later, or absent."""

    @pytest.mark.parametrize(
        ("active_now", "starts_at", "expected"),
        [
            (True, None, "It is active now."),
            (True, "2026-06-01", "It is active now."),
            (False, "2026-06-01", "It becomes active on 2026-06-01."),
            (False, None, None),
        ],
    )
    def test_start_sentence_variants(self, active_now: bool, starts_at: str | None, expected: str | None) -> None:
        text = _licence_email_text("KEY", "PUB", "2027-01-01", starts_at, active_now=active_now)

        if expected is None:
            assert "It is active now." not in text
            assert "It becomes active on" not in text
        else:
            assert expected in text
