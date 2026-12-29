"""Unit tests: segregation of duties on a release sign-off."""

from __future__ import annotations

import uuid

import pytest

from farna.core.release_evidence.range import ReleaseRange, build_release_range
from farna.core.release_evidence.signoff import (
    POLICY_REFUSE_AUTHOR,
    POLICY_SECOND_APPROVER,
    Approver,
    ResolvedMember,
    SignoffDecision,
    evaluate_signoff,
)

_AT = "2026-12-06T10:00:00+00:00"


def _range(**overrides: str) -> ReleaseRange:
    commit = {"sha": "a" * 40, "subject": "feat: x", "author_email": "Author@Example.com", "committer_email": "committer@example.com", "message": "feat: x\n\nCo-authored-by: Pair <pair@example.com>\n"}
    return build_release_range("a", "b", [{**commit, **overrides}])


def _member(email: str, *aliases: str, account_id: uuid.UUID | None = None) -> ResolvedMember:
    return ResolvedMember(account_id=account_id or uuid.uuid4(), email=email, display_name=email, known_emails=frozenset({email, *aliases}))


def _approver(email: str, *aliases: str) -> Approver:
    return Approver(identity=email.split("@", maxsplit=1)[0], emails=(email,), members=(_member(email, *aliases),))


def _decide(signer: Approver, second: Approver | None = None, policy: str = POLICY_REFUSE_AUTHOR, range_: ReleaseRange | None = None) -> SignoffDecision:
    return evaluate_signoff(policy=policy, range_=range_ or _range(), signer=signer, second=second, signed_at=_AT)


class TestSigner:
    def test_an_independent_member_is_accepted(self) -> None:
        decision = _decide(_approver("rae@example.com"))

        assert decision.accepted is True
        assert decision.reason_code is None
        assert decision.signoff.policy == POLICY_REFUSE_AUTHOR
        assert decision.signer_account_id is not None
        assert decision.signoff.to_json()["identity_assurance"] == "operator_declared"

    @pytest.mark.parametrize("email", ["author@example.com", "AUTHOR@EXAMPLE.COM", "committer@example.com", "pair@example.com"])
    def test_an_author_committer_or_co_author_is_refused(self, email: str) -> None:
        decision = _decide(_approver(email.lower()))

        assert decision.accepted is False
        assert decision.reason_code == "signer_is_author"

    def test_the_account_email_counts_even_when_an_alias_is_declared(self) -> None:
        signer = Approver(identity="A", emails=("alias@example.com",), members=(_member("author@example.com"),))

        assert _decide(signer).reason_code == "signer_is_author"

    def test_a_directory_alias_counts_as_authorship(self) -> None:
        assert _decide(_approver("rae@example.com", "pair@example.com")).reason_code == "signer_is_author"

    @pytest.mark.parametrize(
        ("signer", "reason"),
        [
            (Approver(identity="x", emails=()), "signer_email_missing"),
            (Approver(identity="x", emails=("  ",)), "signer_email_missing"),
            (Approver(identity="x", emails=("who@example.com",)), "signer_not_member"),
            (Approver(identity="x", emails=("a@x.com", "b@x.com"), members=(_member("a@x.com"), _member("b@x.com"))), "signer_ambiguous"),
        ],
    )
    def test_an_unidentifiable_signer_is_refused(self, signer: Approver, reason: str) -> None:
        decision = _decide(signer)

        assert decision.accepted is False
        assert decision.reason_code == reason
        assert decision.signer_account_id is None

    def test_a_commit_without_an_author_email_refuses(self) -> None:
        decision = _decide(_approver("rae@example.com"), range_=_range(author_email=""))

        assert decision.reason_code == "authorship_unverifiable"


class TestSecondApprover:
    def test_the_default_policy_refuses_an_author_even_with_a_second_approver(self) -> None:
        decision = _decide(_approver("author@example.com"), _approver("sam@example.com"))

        assert decision.reason_code == "signer_is_author"

    def test_an_author_needs_a_second_approver(self) -> None:
        decision = _decide(_approver("author@example.com"), policy=POLICY_SECOND_APPROVER)

        assert decision.reason_code == "second_approver_required"

    def test_an_independent_second_approver_allows_an_author(self) -> None:
        decision = _decide(_approver("author@example.com"), _approver("sam@example.com"), POLICY_SECOND_APPROVER)

        assert decision.accepted is True
        assert decision.signoff.authored_in_window is True
        assert decision.signoff.second_approver == {"identity": "sam", "emails": ["sam@example.com"]}

    @pytest.mark.parametrize(
        ("second", "reason"),
        [
            (Approver(identity="s", emails=()), "second_approver_email_missing"),
            (Approver(identity="s", emails=("who@example.com",)), "second_approver_not_member"),
            (_approver("pair@example.com"), "second_approver_is_author"),
            (_approver("author@example.com"), "second_approver_not_independent"),
            (_approver("other@example.com", "author@example.com"), "second_approver_not_independent"),
        ],
    )
    def test_an_unacceptable_second_approver_is_refused(self, second: Approver, reason: str) -> None:
        decision = _decide(_approver("author@example.com"), second, POLICY_SECOND_APPROVER)

        assert decision.accepted is False
        assert decision.reason_code == reason

    def test_the_same_account_under_another_email_is_not_independent(self) -> None:
        account = uuid.uuid4()
        signer = Approver(identity="a", emails=("author@example.com",), members=(_member("author@example.com", account_id=account),))
        second = Approver(identity="b", emails=("second@example.com",), members=(_member("second@example.com", account_id=account),))

        assert _decide(signer, second, POLICY_SECOND_APPROVER).reason_code == "second_approver_not_independent"

    def test_a_declared_second_approver_is_checked_even_when_not_needed(self) -> None:
        decision = _decide(_approver("rae@example.com"), _approver("pair@example.com"), POLICY_SECOND_APPROVER)

        assert decision.reason_code == "second_approver_is_author"
