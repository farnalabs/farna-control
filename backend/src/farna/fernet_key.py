"""Shared Fernet-key canonicalisation and validation.

A Fernet key must base64-decode to exactly 32 bytes, but the encoding of those
bytes is not unique. ``openssl rand -base64 32`` (the command our docs
recommend) emits STANDARD base64, whose ``+`` and ``/`` characters are not in
the urlsafe alphabet; a key can also carry non-canonical padding. Older
``cryptography`` releases accepted all of these because they decoded leniently,
while ``cryptography>=51`` validates the key strictly as urlsafe base64 and
rejects them — a key that worked for years would fail at ``Fernet()`` after a
dependency bump.

Every seam that turns an operator-supplied key string into a ``Fernet`` must
route it through :func:`canonicalise_fernet_key` (or
:func:`validate_fernet_key` when the value is untrusted and must be rejected
synchronously). Re-encoding into the canonical urlsafe form keeps the decoded
bytes identical, so already-encrypted ciphertext still decrypts.
"""

from __future__ import annotations

import base64
import binascii

from cryptography.fernet import Fernet


def canonicalise_fernet_key(value: str) -> str:
    """Return a Fernet key in canonical urlsafe base64, or ``value`` unchanged.

    Re-encode any value that decodes to 32 bytes into the canonical urlsafe form
    so every dialect of a valid key is accepted identically on every
    ``cryptography`` version. A value that is not 32 base64-decoded bytes is
    returned untouched (it is not a key this normalisation understands; the
    downstream consumer surfaces its own error, exactly as before).
    """
    try:
        raw = base64.b64decode(value, altchars=b"-_", validate=False)
    except (binascii.Error, ValueError):
        return value
    if len(raw) != 32:
        return value
    return base64.urlsafe_b64encode(raw).decode("ascii")


def validate_fernet_key(value: str) -> str:
    """Return the canonical form of *value*, or raise ``ValueError`` if invalid.

    Use this at an untrusted boundary (an operator-supplied request field) so an
    unconstructable key is rejected synchronously instead of failing later at
    ``Fernet()`` after work has been accepted.
    """
    canonical = canonicalise_fernet_key(value)
    try:
        Fernet(canonical.encode())
    except (binascii.Error, ValueError) as exc:
        raise ValueError(f"not a valid Fernet key: {exc}") from exc
    return canonical
