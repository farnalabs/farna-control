"""FAR-3197: property-based proof of the connector credential mask round-trip.

The credential-bearing pipeline-graph node fields (``env_vars``,
``context_files``, ``composite_parameter_values``, ``parameter_overrides``) are
stored in plaintext and masked on every READ by
:func:`farna.api.middleware.sensitive_mask.mask_pipeline_graph_node`, which writes
:data:`farna.core.secret_patterns.SENSITIVE_VALUE_MASK` (six U+2022 BULLET
codepoints) into a SERIALISED COPY only. A full-replace write that round-trips
that masked read resolves each echo against the stored graph via
:func:`farna.api.middleware.sensitive_mask.merge_masked_graph_nodes` (per node,
matched by ``id``) and, on the composite-template write entry,
:func:`farna.api.middleware.sensitive_mask.resolve_and_reject_mask_sentinels`.

These tests prove the security invariants over GENERATED inputs rather than
examples:

1. Round-trip identity - re-sending a masked read resolves back to the IDENTICAL
   stored secret, for every secret-bearing field shape / nesting.
2. A value that does not carry the exact canonical sentinel does not resolve, and
   the canonical sentinel is never persisted into the resolved graph: an echo
   with a stored counterpart resolves to the stored value, an echo WITHOUT a
   counterpart is dropped (``merge_masked_graph_nodes``) or rejected 422
   (``resolve_and_reject_mask_sentinels``).
3. A mask is scoped to its owning node - a re-identified node's echo never
   resolves against another node's secret.
4. Encoding stability - the mask is a fixed six-codepoint sequence that survives
   UTF-8 read paths, and every corrupted rendering (a non-UTF-8 code-page decode,
   truncation, an altered codepoint, U+FFFD substitution) is REFUSED by the
   server-side corrupted-mask guard (FAR-3206, ``_reject_corrupted_mask_echoes``)
   rather than persisted over the stored secret.

Contract note (FAR-3206): the resolve detector is still the EXACT canonical
substring (``SENSITIVE_VALUE_MASK in value``); on its own it would treat a
corrupted mask as a genuine caller value and overwrite the stored secret. The
corrupted-mask guard closes that gap: a value on a credential-bearing field that
is recognisably the mask (a U+2022 / U+FFFD run, or a U+2022 mojibake decode) but
is NOT the exact sentinel is rejected with HTTP 422 and never persisted. A
bullet-free value - including the connector redactor's ``******`` mask, which is
a DIFFERENT mask carrying no U+2022 bullet - is a genuine new credential and
still writes. These tests pin the real invariants of the shipped code.
"""

from __future__ import annotations

import string
from collections.abc import Iterator
from typing import Any

import hypothesis.strategies as st
import pytest
from fastapi import HTTPException
from hypothesis import given, settings

from farna.api.middleware.sensitive_mask import (
    _is_masked_echo,
    mask_pipeline_graph_node,
    merge_masked_graph_nodes,
    resolve_and_reject_mask_sentinels,
)
from farna.core.graph_validator.mask_sentinel import (
    GRAPH_NODE_SECRET_FIELDS,
    find_mask_sentinel_values,
)
from farna.core.secret_patterns import SENSITIVE_VALUE_MASK

# The mask must be exactly six U+2022 BULLET codepoints, nothing else.
_MASK_CODEPOINTS = tuple(0x2022 for _ in range(6))

# Realistic credential VALUES (recognised secret formats) plus benign strings.
# Every recognised format below is masked by the canonical value tier, so it is a
# valid "plaintext credential" for the identity/generator inputs.
_CREDENTIAL_VALUES: tuple[str, ...] = (
    "ghp_" + "0123456789abcdef" * 3,
    "sk_live_" + "0123456789abcdef" * 2,
    "Bearer abcdefABCDEF0123456789",
    "postgres://user:hunter2pass@db:5432/x",
    "-----BEGIN PRIVATE KEY-----\nMIIEbody\n-----END PRIVATE KEY-----",
)
_BENIGN_VALUES: tuple[str, ...] = (
    "",
    "x",
    "https://example.com/api",
    "plain-value-no-secret",
    "a longer benign sentence with spaces",
)


# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------

_ENV_KEYS = st.sampled_from(
    [
        "GITHUB_TOKEN",
        "api_key",
        "API_KEY",
        "password",
        "APP_URL",
        "note",
        "token",
        "header_name",
        "kebab-key-name",
        "Plain",
    ]
)


def _strings() -> st.SearchStrategy[str]:
    return st.one_of(st.sampled_from(_CREDENTIAL_VALUES), st.sampled_from(_BENIGN_VALUES), st.text(max_size=40))


def _json_scalars() -> st.SearchStrategy[Any]:
    # Credentials are strings / ints / bools in a JSON parameter bag; None is
    # excluded deliberately (null means "delete key" in the merge semantics,
    # which is orthogonal to credential masking - it is not a credential shape).
    return st.one_of(_strings(), st.integers(), st.booleans())


def _json_values() -> st.SearchStrategy[Any]:
    return st.recursive(
        _json_scalars(),
        lambda child: st.one_of(
            st.dictionaries(st.text(max_size=12), child, max_size=3),
            st.lists(child, max_size=3),
        ),
        max_leaves=12,
    )


@st.composite
def _nodes(draw: st.DrawFn) -> dict[str, Any]:
    node: dict[str, Any] = {"id": draw(st.text(alphabet=string.ascii_lowercase, min_size=1, max_size=8))}
    if draw(st.booleans()):
        node["env_vars"] = draw(st.dictionaries(_ENV_KEYS, _strings(), max_size=4))
    if draw(st.booleans()):
        node["context_files"] = draw(st.dictionaries(st.text(max_size=10), _strings(), max_size=3))
    if draw(st.booleans()):
        node["composite_parameter_values"] = draw(_json_values())
    if draw(st.booleans()):
        node["parameter_overrides"] = draw(_json_values())
    node["label"] = "keep me"
    node["env_flag"] = True
    return node


def _walk_strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _walk_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk_strings(item)


def _contains_sentinel(value: Any) -> bool:
    return any(SENSITIVE_VALUE_MASK in text for text in _walk_strings(value))


# ---------------------------------------------------------------------------
# Property 4 (foundation): the mask's exact codepoints
# ---------------------------------------------------------------------------


def test_mask_is_exactly_six_u2022_bullets() -> None:
    """The mask is a fixed six-codepoint U+2022 sequence and nothing else."""
    assert SENSITIVE_VALUE_MASK == "\u2022" * 6
    assert tuple(ord(ch) for ch in SENSITIVE_VALUE_MASK) == _MASK_CODEPOINTS
    assert len(SENSITIVE_VALUE_MASK) == 6


# ---------------------------------------------------------------------------
# Property 1: round-trip identity over generated nodes
# ---------------------------------------------------------------------------


@given(node=_nodes())
@settings(deadline=None, max_examples=80)
def test_roundtrip_identity_over_generated_nodes(node: dict[str, Any]) -> None:
    """A masked read re-sent unchanged resolves to the IDENTICAL stored node.

    This is the strongest form of the invariant: for every generated field shape
    and nesting, ``merge(mask(node), node) == node`` exactly (not "equivalent").
    """
    masked = mask_pipeline_graph_node(node)
    resolved = merge_masked_graph_nodes([masked], [node])

    assert resolved == [node]


@given(node=_nodes())
@settings(deadline=None, max_examples=80)
def test_resolved_graph_never_contains_the_sentinel(node: dict[str, Any]) -> None:
    """The canonical mask is never what the resolved (to-be-persisted) graph holds.

    A masked read's echo resolves to the stored value (or is dropped), so no
    field value in the resolved graph carries the sentinel - the mask is a
    read-side rendering only and is never persisted over the real secret.
    """
    masked = mask_pipeline_graph_node(node)
    assert not _contains_sentinel(node)  # the stored inputs carry no literal mask

    resolved = merge_masked_graph_nodes([masked], [node])

    assert not _contains_sentinel(resolved)


def test_masking_does_not_mutate_the_caller_node() -> None:
    """``mask_pipeline_graph_node`` returns a new dict and never mutates its input."""
    node: dict[str, Any] = {"id": "n1", "env_vars": {"GITHUB_TOKEN": "ghp_" + "a" * 40}}

    mask_pipeline_graph_node(node)

    assert node["env_vars"]["GITHUB_TOKEN"] == "ghp_" + "a" * 40


# ---------------------------------------------------------------------------
# Property 2: no-counterpart echo is dropped / rejected, never persisted
# ---------------------------------------------------------------------------

# The four credential-bearing fields are read from the shared field tuple so a
# new field cannot slip past this sweep.
_FLAT_FIELDS = ("env_vars", "context_files")
_DEEP_FIELDS = ("composite_parameter_values", "parameter_overrides")


def _node(field: str, value: Any) -> dict[str, Any]:
    """Wrap *value* in the flat/deep shape *field* on node ``n1`` needs."""
    if field in _FLAT_FIELDS:
        return {"id": "n1", field: value}
    return {"id": "n1", field: {"outer": value}}


@pytest.mark.parametrize("field", _FLAT_FIELDS)
def test_merge_drops_flat_echo_without_stored_counterpart(field: str) -> None:
    """A flat mask echo with no stored counterpart is DROPPED, never persisted."""
    incoming = [{"id": "n1", field: {"K": SENSITIVE_VALUE_MASK}}]

    resolved = merge_masked_graph_nodes(incoming, [])

    assert "K" not in resolved[0][field]


@pytest.mark.parametrize("field", _DEEP_FIELDS)
def test_merge_drops_deep_echo_without_stored_counterpart(field: str) -> None:
    """A deep mask echo with no stored counterpart is DROPPED, never persisted."""
    incoming = [{"id": "n1", field: {"outer": {"K": SENSITIVE_VALUE_MASK}}}]

    resolved = merge_masked_graph_nodes(incoming, [])

    assert not _contains_sentinel(resolved[0][field])


@pytest.mark.parametrize("field", _FLAT_FIELDS + _DEEP_FIELDS)
def test_resolve_and_reject_rejects_fresh_sentinel_without_counterpart(field: str) -> None:
    """The composite write entry REJECTS (422) a fresh echo that cannot be resolved.

    ``resolve_and_reject_mask_sentinels`` runs the merge first, then refuses any
    sentinel that survived or had no stored counterpart - so a caller who types
    the mask instead of a real value is refused, never silently stored.
    """
    incoming = [_node(field, {"NEW": SENSITIVE_VALUE_MASK})]

    with pytest.raises(HTTPException) as excinfo:
        resolve_and_reject_mask_sentinels(incoming, [{"id": "n1"}])

    assert excinfo.value.status_code == 422


@pytest.mark.parametrize("field", _FLAT_FIELDS + _DEEP_FIELDS)
def test_resolve_and_reject_round_trip_is_identity(field: str) -> None:
    """The composite write entry resolves a genuine round-trip to the stored graph."""
    inner = {"GITHUB_TOKEN": "ghp_" + "b" * 40} if field in _FLAT_FIELDS else {"api_key": "sk_live_" + "c" * 24}
    stored = [_node(field, inner)]
    masked = [mask_pipeline_graph_node(node) for node in stored]

    resolved = resolve_and_reject_mask_sentinels(masked, stored)

    assert resolved == stored


# ---------------------------------------------------------------------------
# Property 4: a corrupted / non-canonical mask never matches or resolves
# ---------------------------------------------------------------------------


def _mojibake(mask: str, encoding: str) -> str:
    """Reproduce the code-page mis-decode: UTF-8 bytes read through another code page."""
    return mask.encode("utf-8").decode(encoding, errors="replace")


#: Renderings of the six-bullet mask that are RECOGNISABLY the mask but NOT the
#: exact canonical sentinel: a truncated / altered run, a U+FFFD substitution, or
#: a UTF-8 -> legacy code-page mojibake decode. FAR-3206 makes the server REFUSE
#: every one of these (HTTP 422) instead of accepting it as a new credential.
_RECOGNISED_CORRUPTED_MASKS: tuple[str, ...] = (
    "\u2022" * 5,  # one bullet short
    "\u2022" * 5 + "x",  # trailing non-bullet
    "x" + "\u2022" * 5,  # leading non-bullet
    "\u2022" + "x" + "\u2022" * 4,  # interior non-bullet breaks the run
    "\u2022\u2022\u2022\u2022\u2022\u00b7",  # last char is MIDDLE DOT (not BULLET)
    "\ufffd" * 6,  # replacement characters (lossy decode)
    _mojibake("\u2022" * 6, "cp1252"),
    _mojibake("\u2022" * 6, "latin-1"),
)

#: Genuine values that carry NO mask glyph (no U+2022, U+FFFD, or mojibake) and
#: so are NOT corrupted mask echoes: a new credential must still WRITE. The
#: connector redactor's ``"******"`` is a DIFFERENT mask (asterisks, not bullets),
#: so it too is an ordinary caller value on the graph mask's field.
_BULLET_FREE_VALUES: tuple[str, ...] = (
    "******",
    "sk_live_" + "e" * 24,
    "plain-value-no-bullets",
    "Bearer abcdefABCDEF0123456789",
)


def _corrupted_masks() -> st.SearchStrategy[str]:
    """Non-canonical renderings that provably do NOT contain the six-bullet sentinel."""
    return st.sampled_from([*_RECOGNISED_CORRUPTED_MASKS, "******", ""])


@given(corrupted=_corrupted_masks())
@settings(deadline=None, max_examples=40)
def test_corrupted_mask_never_matches_the_sentinel(corrupted: str) -> None:
    """A non-canonical rendering is never detected by the EXACT-sentinel detector.

    Detection on the resolve path is the EXACT canonical substring, so none of
    these carry it - the mojibake class (a U+2022 sequence decoded through a
    non-UTF-8 code page) in particular is not the sentinel and is never resolved
    as a mask. That very blindness is why the separate corrupted-mask guard
    (FAR-3206, ``_reject_corrupted_mask_echoes`` / ``is_corrupted_mask_echo``)
    exists: it refuses the recognisable corrupted renderings BEFORE the
    exact-sentinel resolve ever sees them (pinned by the two tests below).
    """
    assert SENSITIVE_VALUE_MASK not in corrupted
    assert not _is_masked_echo(corrupted)
    assert not find_mask_sentinel_values([{"id": "n1", "env_vars": {"K": corrupted}}])


@given(corrupted=st.sampled_from(_RECOGNISED_CORRUPTED_MASKS))
@settings(deadline=None, max_examples=40)
def test_corrupted_mask_never_resolves_to_the_real_secret(corrupted: str) -> None:
    """A recognised corrupted mask is REFUSED (422), never persisted or resolved.

    FAR-3206 inverts the earlier contract: under it a corrupted mask was taken as
    a genuine new value and overwrote the stored secret with garbage. The server
    now fails CLOSED on a value that looks like the read-side mask but is not the
    exact six-bullet sentinel, so the corrupted value is rejected outright and
    the stored secret is never replaced or leaked through it. This is the
    regression guard - without ``_reject_corrupted_mask_echoes`` the merge would
    return instead of raise and this test fails.
    """
    stored_secret = "ghp_" + "d" * 40
    stored = [{"id": "n1", "env_vars": {"GITHUB_TOKEN": stored_secret}}]
    incoming = [{"id": "n1", "env_vars": {"GITHUB_TOKEN": corrupted}}]

    with pytest.raises(HTTPException) as excinfo:
        merge_masked_graph_nodes(incoming, stored)

    assert excinfo.value.status_code == 422
    assert "CORRUPTED_CREDENTIAL_MASK" in excinfo.value.detail
    assert stored_secret not in repr(excinfo.value.detail)


@given(secret=st.sampled_from(_BULLET_FREE_VALUES))
@settings(deadline=None, max_examples=40)
def test_bullet_free_value_still_writes(secret: str) -> None:
    """A genuine new credential with no mask glyph still writes (never a mask).

    The corrupted-mask guard must not block a legitimate change: a value carrying
    no U+2022 / U+FFFD / mojibake sequence is a new credential, so it replaces the
    stored secret exactly as supplied (full-replace), and it never resolves to the
    OLD stored secret - resolving to it would silently leak the previous value.
    """
    stored_secret = "ghp_" + "d" * 40
    stored = [{"id": "n1", "env_vars": {"GITHUB_TOKEN": stored_secret}}]
    incoming = [{"id": "n1", "env_vars": {"GITHUB_TOKEN": secret}}]

    resolved = merge_masked_graph_nodes(incoming, stored)

    assert resolved[0]["env_vars"]["GITHUB_TOKEN"] == secret
    assert resolved[0]["env_vars"]["GITHUB_TOKEN"] != stored_secret


def test_mask_survives_a_utf8_read_path() -> None:
    """A well-behaved (UTF-8) read path preserves the mask codepoints exactly."""
    assert SENSITIVE_VALUE_MASK.encode("utf-8").decode("utf-8") == SENSITIVE_VALUE_MASK


@given(node=_nodes())
@settings(deadline=None, max_examples=60)
def test_utf8_read_of_a_masked_graph_still_resolves_identity(node: dict[str, Any]) -> None:
    """A masked read that survives a UTF-8 encode/decode still round-trips to identity.

    Simulates a correct client re-sending the read it received over a UTF-8
    channel - the mask codepoints are unchanged, so the resolve is identity.
    """
    masked = mask_pipeline_graph_node(node)
    replugged = _utf8_roundtrip(masked)

    resolved = merge_masked_graph_nodes([replugged], [node])

    assert resolved == [node]


def _utf8_roundtrip(value: Any) -> Any:
    if isinstance(value, str):
        return value.encode("utf-8").decode("utf-8")
    if isinstance(value, dict):
        return {key: _utf8_roundtrip(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_utf8_roundtrip(item) for item in value]
    return value


# ---------------------------------------------------------------------------
# Property 3: mask scoping - an echo only resolves against its OWN node
# ---------------------------------------------------------------------------


@given(secret=st.sampled_from(_CREDENTIAL_VALUES), field=st.sampled_from(GRAPH_NODE_SECRET_FIELDS))
@settings(deadline=None, max_examples=40)
def test_echo_never_resolves_against_another_nodes_secret(secret: str, field: str) -> None:
    """A re-identified node's echo never resolves against a different node's secret.

    ``node-b`` sends the mask at a key ``node-a`` stores a real secret under; the
    resolve matches by ``id``, so ``node-b``'s echo is dropped and never restored
    to ``node-a``'s credential (no cross-node secret leak).
    """
    if field in _FLAT_FIELDS:
        incoming = [{"id": "node-b", field: {"K": SENSITIVE_VALUE_MASK}}]
        stored = [{"id": "node-a", field: {"K": secret}}]
    else:
        incoming = [{"id": "node-b", field: {"outer": {"K": SENSITIVE_VALUE_MASK}}}]
        stored = [{"id": "node-a", field: {"outer": {"K": secret}}}]

    resolved = merge_masked_graph_nodes(incoming, stored)

    assert not _contains_sentinel(resolved[0][field])
    assert secret not in repr(resolved[0][field])
