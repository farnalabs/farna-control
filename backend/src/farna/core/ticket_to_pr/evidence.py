"""Provenance-labelled ticket-linkage and pull-request evidence (TRK-02).

Every field recorded for the governed ticket-to-PR loop carries one closed
provenance class: ``observed`` (read directly from the bound tracker or source
host response), ``derived`` (computed by Modulo with a named method) or
``unavailable`` (with a named reason, never zero-filled). The classes never
collapse: the record shape is validated by the shared ``ProvenanceRecord``
contract as each record is built.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Final

from farna.core.capability_manifest.provenance import ProvenanceClass, ProvenanceRecord

TICKET_LINKAGE_EVIDENCE_KEY: Final[str] = "ticket_to_pr_ticket_linkage"
PULL_REQUEST_EVIDENCE_KEY: Final[str] = "ticket_to_pr_pull_request_evidence"
DEDUPE_OUTCOME_EVIDENCE_KEY: Final[str] = "ticket_to_pr_dedupe_outcome"

METHOD_BRANCH_NAME: Final[str] = "ticket_to_pr.branch_name"
METHOD_DEDUPE_LOOKUP: Final[str] = "ticket_to_pr.dedupe_lookup"

DEDUPE_OUTCOME_CREATED: Final[str] = "created"
DEDUPE_OUTCOME_DEDUPLICATED: Final[str] = "deduplicated"
DEDUPE_OUTCOME_PENDING: Final[str] = "pending"

_REASON_TICKET_IDENTIFIER = "tracker ticket read omitted the ticket identifier"
_REASON_TICKET_TITLE = "tracker ticket read omitted the ticket title"
_REASON_TICKET_STATUS = "tracker ticket read omitted the ticket status"
_REASON_TICKET_URL = "tracker ticket read omitted the ticket URL"
_REASON_LINK_COMMENT_ID = "tracker link response omitted the comment identifier"
_REASON_LINK_BODY = "tracker link response omitted the linkage comment body"
_REASON_BRANCH_REF = "source host branch response omitted the branch ref"
_REASON_BRANCH_HEAD_SHA = "source host branch response omitted the head commit digest"
_REASON_PULL_REQUEST_URL = "source host pull-request response omitted the pull request URL"
_REASON_PULL_REQUEST_NUMBER = "source host pull-request response omitted the pull request number"
_REASON_PULL_REQUEST_STATE = "source host pull-request response omitted the pull request state"
_REASON_PULL_REQUEST_HEAD = "source host pull-request response omitted the head branch"
_REASON_PULL_REQUEST_BASE = "source host pull-request response omitted the base branch"
_REASON_REPOSITORY_IDENTITY = "source host pull-request response omitted the repository identity"
_REASON_FIRST_RUN = "delivery record carries no originating run"


def _first_text(payload: Mapping[str, Any], keys: Sequence[str]) -> str | None:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _nested_text(payload: Mapping[str, Any], path: Sequence[str]) -> str | None:
    value: Any = payload
    for key in path:
        if not isinstance(value, Mapping):
            return None
        value = value.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _number_text(value: Any) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _observed_text_record(field: str, value: str | None, *, missing_reason: str) -> ProvenanceRecord:
    if value is None:
        return ProvenanceRecord(
            field=field,
            provenance_class=ProvenanceClass.UNAVAILABLE,
            reason=missing_reason,
        )
    return ProvenanceRecord(
        field=field,
        provenance_class=ProvenanceClass.OBSERVED,
        value=value,
    )


def _derived_record(field: str, value: str, *, method: str) -> ProvenanceRecord:
    return ProvenanceRecord(
        field=field,
        provenance_class=ProvenanceClass.DERIVED,
        value=value,
        method=method,
    )


def _serialise(records: Sequence[ProvenanceRecord]) -> list[dict[str, Any]]:
    return [record.model_dump(mode="json", exclude_none=True) for record in records]


def build_ticket_linkage_evidence(
    *,
    kind: str,
    ticket_ref: str,
    ticket: Mapping[str, Any],
    link: Mapping[str, Any],
) -> dict[str, Any]:
    """Build ticket linkage evidence with one provenance record per field."""
    records = (
        _observed_text_record("ticket_identifier", _first_text(ticket, ("identifier", "id")), missing_reason=_REASON_TICKET_IDENTIFIER),
        _observed_text_record("ticket_title", _first_text(ticket, ("title",)), missing_reason=_REASON_TICKET_TITLE),
        _observed_text_record("ticket_status", _first_text(ticket, ("status",)), missing_reason=_REASON_TICKET_STATUS),
        _observed_text_record("ticket_url", _first_text(ticket, ("link", "url")), missing_reason=_REASON_TICKET_URL),
        _observed_text_record("link_comment_id", _first_text(link, ("comment_id", "id")), missing_reason=_REASON_LINK_COMMENT_ID),
        _observed_text_record("link_body", _first_text(link, ("body",)), missing_reason=_REASON_LINK_BODY),
    )
    return {
        "kind": kind,
        "ticket_ref": ticket_ref,
        "provenance": _serialise(records),
    }


def build_pull_request_evidence(
    *,
    repository: str,
    branch_name: str,
    branch: Mapping[str, Any],
    pull_request: Mapping[str, Any],
) -> dict[str, Any]:
    """Build pull-request evidence with one provenance record per field."""
    records = (
        _derived_record("branch_name", branch_name, method=METHOD_BRANCH_NAME),
        _observed_text_record("branch_ref", _first_text(branch, ("ref",)), missing_reason=_REASON_BRANCH_REF),
        _observed_text_record("branch_head_sha", _nested_text(branch, ("object", "sha")), missing_reason=_REASON_BRANCH_HEAD_SHA),
        _observed_text_record("pull_request_url", _first_text(pull_request, ("html_url", "url")), missing_reason=_REASON_PULL_REQUEST_URL),
        _observed_text_record("pull_request_number", _number_text(pull_request.get("number")), missing_reason=_REASON_PULL_REQUEST_NUMBER),
        _observed_text_record("pull_request_state", _first_text(pull_request, ("state",)), missing_reason=_REASON_PULL_REQUEST_STATE),
        _observed_text_record("pull_request_head_branch", _nested_text(pull_request, ("head", "ref")), missing_reason=_REASON_PULL_REQUEST_HEAD),
        _observed_text_record("pull_request_base_branch", _nested_text(pull_request, ("base", "ref")), missing_reason=_REASON_PULL_REQUEST_BASE),
        _observed_text_record("repository", _nested_text(pull_request, ("base", "repo", "full_name")), missing_reason=_REASON_REPOSITORY_IDENTITY),
    )
    return {
        "repository": repository,
        "branch_name": branch_name,
        "provenance": _serialise(records),
    }


def build_dedupe_outcome_evidence(
    *,
    outcome: str,
    ticket_ref: str,
    repository: str,
    branch_name: str,
    delivery_id: str,
    first_run_id: str | None,
    pull_request_url: str | None,
) -> dict[str, Any]:
    """Build the per-trigger dedupe outcome record and its field provenance."""
    records = (
        _derived_record("outcome", outcome, method=METHOD_DEDUPE_LOOKUP),
        _derived_record("ticket_ref", ticket_ref, method=METHOD_DEDUPE_LOOKUP),
        _derived_record("repository", repository, method=METHOD_DEDUPE_LOOKUP),
        _derived_record("branch_name", branch_name, method=METHOD_BRANCH_NAME),
        _observed_text_record("delivery_id", delivery_id, missing_reason="delivery record carries no id"),
        _observed_text_record("first_run_id", first_run_id, missing_reason=_REASON_FIRST_RUN),
        _observed_text_record("pull_request_url", pull_request_url, missing_reason="delivery record carries no pull request URL"),
    )
    return {
        "outcome": outcome,
        "ticket_ref": ticket_ref,
        "repository": repository,
        "branch_name": branch_name,
        "delivery_id": delivery_id,
        "first_run_id": first_run_id,
        "pull_request_url": pull_request_url,
        "provenance": _serialise(records),
    }


__all__ = [
    "DEDUPE_OUTCOME_CREATED",
    "DEDUPE_OUTCOME_DEDUPLICATED",
    "DEDUPE_OUTCOME_EVIDENCE_KEY",
    "DEDUPE_OUTCOME_PENDING",
    "METHOD_BRANCH_NAME",
    "METHOD_DEDUPE_LOOKUP",
    "PULL_REQUEST_EVIDENCE_KEY",
    "TICKET_LINKAGE_EVIDENCE_KEY",
    "build_dedupe_outcome_evidence",
    "build_pull_request_evidence",
    "build_ticket_linkage_evidence",
]
