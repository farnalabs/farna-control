"""Per-account sidebar feature-visibility preferences.

Design: ``docs/design/feature-enablement.md`` sections 1, 3 and 4. Personal
visibility is the L5 layer in the enablement model: whether a feature appears
in ONE person's sidebar. It is stored on the ACCOUNT (``accounts.preferences``
under the ``feature_visibility`` key), not on the org membership, so a
preference follows the account across organisations:

    {"feature_visibility": {"<flag_name>": "hide" | "show"}}

An absent entry means ``inherit`` (the client falls back to the organisation
default). The personal layer NEVER changes whether a feature is allowed, only
whether the person sees it, so a preference recorded while a feature is off or
disallowed is remembered and stays inert until the feature becomes available.

Personal preferences are deliberately NOT written into the org-keyed
feature-flag cache (design section 9): that cache is keyed by organisation,
never by account.

``normalize_feature_visibility_preferences`` is the single parser for the
stored block, shared by the API read view and write response so both agree
mechanically.
"""

from __future__ import annotations

from typing import Any

from farna.core.feature_flags import RETIRED_INTERNAL_FLAGS, FeatureFlagRegistry
from farna.db.crud.account import FEATURE_VISIBILITY_PREFERENCE_KEY

VISIBILITY_HIDE = "hide"
VISIBILITY_SHOW = "show"
#: API-input-only value: clears the stored entry. It is never persisted —
#: absence of an entry is the stored representation of inherit.
VISIBILITY_INHERIT = "inherit"

#: The values that may be persisted in the stored map.
STORED_VISIBILITY_VALUES: frozenset[str] = frozenset({VISIBILITY_HIDE, VISIBILITY_SHOW})

#: Known feature-flag names a person may set a visibility preference for. A
#: retired internal flag is not a live feature and is answered as unknown.
_KNOWN_FLAG_NAMES: frozenset[str] = frozenset(flag.name for flag in FeatureFlagRegistry().list_flags() if flag.name not in RETIRED_INTERNAL_FLAGS)


def is_known_feature_flag(flag_name: str) -> bool:
    """Whether *flag_name* is a live flag in the feature-flag registry."""
    return flag_name in _KNOWN_FLAG_NAMES


def normalize_feature_visibility_preferences(preferences: Any) -> dict[str, str]:
    """Parse the stored ``feature_visibility`` block into the API shape.

    Returns only valid entries: a known flag name mapped to ``"hide"`` or
    ``"show"``. Anything absent, non-dict or malformed resolves to ``{}``
    (every entry reads as inherit).
    """
    if not isinstance(preferences, dict):
        return {}
    block = preferences.get(FEATURE_VISIBILITY_PREFERENCE_KEY)
    if not isinstance(block, dict):
        return {}
    return {flag_name: value for flag_name, value in block.items() if isinstance(flag_name, str) and flag_name in _KNOWN_FLAG_NAMES and isinstance(value, str) and value in STORED_VISIBILITY_VALUES}
