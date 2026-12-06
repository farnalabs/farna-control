"""Export a signed release-evidence manifest as JSON bytes (FAR-2936).

The export is the envelope verbatim (manifest + signature + published key). It is
serialised with sorted keys and indentation for a human reader; the verifier
re-canonicalises the manifest itself, so file formatting is not security-relevant.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

__all__ = ["encode_release_evidence"]


def encode_release_evidence(envelope: Mapping[str, Any]) -> bytes:
    """Serialise the release-evidence envelope to UTF-8 JSON for export."""
    return (json.dumps(envelope, indent=2, sort_keys=True, ensure_ascii=False) + "\n").encode("utf-8")
