"""Segregation of duties for a release sign-off.

The rule: nobody who authored a change in the release window may sign the release
off alone. Under the default ``refuse_author`` policy such a sign-off is refused;
under ``second_approver`` it needs a second, different organisation member who
did not author anything in the window. The policy comes from server
configuration (``FARNA_CONTROL_RELEASE_SIGNOFF_POLICY``), never from the signer.

Everything here fails closed: a signer whose email is missing, unknown,
deactivated or ambiguous cannot be shown not to be an author, so is refused.

The limits are recorded on the manifest (``identity_assurance``): the build
command authenticates nobody, so the named identities are operator-declared, and
authorship is a match on commit email addresses.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, replace
from typing import Final

from farna.core.release_evidence.model import SignOff, build_signoff
from farna.core.release_evidence.range import ReleaseRange

__all__ = [
    "POLICY_REFUSE_AUTHOR",
    "POLICY_SECOND_APPROVER",
    "Approver",
    "ResolvedMember",
    "SignoffDecision",
    "evaluate_signoff",
]

POLICY_REFUSE_AUTHOR: Final[str] = "refuse_author"
POLICY_SECOND_APPROVER: Final[str] = "second_approver"


@dataclass(frozen=True)
class ResolvedMember:
    """An active organisation member matched from a declared email."""

    account_id: uuid.UUID
    email: str
    display_name: str
    #: Every address the directory holds for the member (account + SCIM), lower-cased.
    known_emails: frozenset[str]


@dataclass(frozen=True)
class Approver:
    """A declared signer or second approver and the members their emails matched."""

    identity: str
    emails: tuple[str, ...]
    members: tuple[ResolvedMember, ...] = ()

    def all_emails(self) -> tuple[str, ...]:
        """Declared addresses plus everything the directory knows for the member."""
        known = {address for member in self.members for address in member.known_emails}
        declared = {address.strip().lower() for address in self.emails if address.strip()}
        return tuple(sorted(declared | known))


@dataclass(frozen=True)
class SignoffDecision:
    """Whether the sign-off is allowed, and the sign-off record either way."""

    accepted: bool
    reason_code: str | None
    detail: str
    signoff: SignOff
    signer_account_id: uuid.UUID | None


def _identity_refusal(role: str, approver: Approver) -> tuple[str, str] | None:
    if not any(address.strip() for address in approver.emails):
        return f"{role}_email_missing", f"no email was supplied for the {role.replace('_', ' ')}, so authorship cannot be ruled out"
    if not approver.members:
        return f"{role}_not_member", f"no active organisation member has any email supplied for the {role.replace('_', ' ')}"
    if len({member.account_id for member in approver.members}) > 1:
        return f"{role}_ambiguous", f"the emails supplied for the {role.replace('_', ' ')} match more than one member"
    return None


def _second_refusal(signer: Approver, second: Approver, range_: ReleaseRange, signed_at: str) -> tuple[str, str] | None:
    refusal = _identity_refusal("second_approver", second)
    if refusal is not None:
        return refusal
    same_account = second.members[0].account_id == signer.members[0].account_id
    if same_account or set(second.all_emails()) & set(signer.all_emails()):
        return "second_approver_not_independent", "the second approver is the same person as the signer"
    authored = build_signoff(signer_identity=second.identity, signer_emails=second.all_emails(), range_=range_, signed_at=signed_at)
    if authored.authored_in_window:
        return "second_approver_is_author", "the second approver authored a change in the release window"
    return None


def _refusal(policy: str, range_: ReleaseRange, signer: Approver, second: Approver | None, signoff: SignOff) -> tuple[str, str] | None:
    refusal = _identity_refusal("signer", signer)
    if refusal is not None:
        return refusal
    unattributed: Sequence[str] = [commit.sha for commit in range_.commits if not commit.author_email.strip()]
    if unattributed:
        return "authorship_unverifiable", "commits without an author email: " + ", ".join(unattributed[:5])
    if signoff.authored_in_window:
        if policy != POLICY_SECOND_APPROVER:
            return "signer_is_author", "the signer authored a change in the release window"
        if second is None:
            return "second_approver_required", "the signer authored a change in the window; an independent second approver is required"
    if second is not None:
        return _second_refusal(signer, second, range_, signoff.signed_at)
    return None


def evaluate_signoff(*, policy: str, range_: ReleaseRange, signer: Approver, second: Approver | None, signed_at: str) -> SignoffDecision:
    """Decide whether *signer* (with optional *second*) may sign off *range_*."""
    signoff = build_signoff(signer_identity=signer.identity, signer_emails=signer.all_emails(), range_=range_, signed_at=signed_at)
    refusal = _refusal(policy, range_, signer, second, signoff)
    second_json = None
    if second is not None:
        second_json = {"identity": second.identity.strip(), "emails": list(second.all_emails())}
    signoff = replace(signoff, policy=policy, second_approver=second_json)
    account_id = signer.members[0].account_id if len({member.account_id for member in signer.members}) == 1 else None
    reason_code, detail = refusal if refusal is not None else (None, "sign-off accepted")
    return SignoffDecision(accepted=refusal is None, reason_code=reason_code, detail=detail, signoff=signoff, signer_account_id=account_id)
