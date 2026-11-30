"""First-boot Ed25519 evidence signing key file (FAR-2903).

A default install must be able to sign and export one run's offline-verifiable
evidence pack with no manual key handling, so the native launcher mints an
Ed25519 signing key on first boot and persists it beside ``secrets.json`` in the
data dir. The key is a real Ed25519 keypair (generated with the shared
:func:`farna.core.crypto.generate_keypair`), NOT a value derived from the state
HMAC key, because the offline verifier needs the matching public key.

Storage contract:

* the file lives at ``<data_dir>/evidence-signing-key.pem`` (a PEM PKCS#8 private
  key), so it is a single, copyable artefact for a backup;
* it is created with owner-only permissions (``0o600``) via an exclusive create
  (``O_CREAT|O_EXCL``, plus ``O_NOFOLLOW`` where available), exactly like
  :mod:`farna.launcher.secrets_file` - two concurrent first boots cannot both
  "win", the loser adopts the winner's key;
* the PRIVATE KEY IS NEVER LOGGED. Only the path or the "generated" event is.
* fail closed: if the file cannot be created (for example a read-only
  filesystem) or an existing file is not a usable Ed25519 private key, this
  raises rather than booting with no signing key. The evidence export already
  fails closed (HTTP 503) when no key is configured; the launcher must not hide a
  mint failure behind that.

The launcher's config resolver points ``FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE``
at this file; :mod:`farna.settings` and
:func:`farna.core.evidence_pack.signing.resolve_signing_key_pem` read it.
An operator can still supply an inline ``FARNA_CONTROL_EVIDENCE_SIGNING_KEY`` or
an explicit ``FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE``; those win.
"""

from __future__ import annotations

import contextlib
import logging
import os
import time
from pathlib import Path

from farna.core.crypto import generate_keypair
from farna.launcher.platform import supports_posix_security_bits

_log = logging.getLogger(__name__)

#: Filename of the persisted Ed25519 private key inside the launcher data dir.
EVIDENCE_SIGNING_KEY_FILENAME = "evidence-signing-key.pem"

#: Env name pointing Settings at the key file. The launcher writes it into the
#: 0600 ``config.env``; an operator may set it directly (that always wins).
EVIDENCE_SIGNING_KEY_FILE_ENV = "FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE"

_PRIVATE_MODE = 0o600
# Adopt-on-EEXIST retries (mirrors farna.launcher.secrets_file): a concurrent
# first-boot winner is between open() and write() for only microseconds, but a
# bounded retry closes the window instead of parsing a half-written key.
_ADOPT_ATTEMPTS = 20
_ADOPT_RETRY_DELAY_SECONDS = 0.05

__all__ = [
    "EVIDENCE_SIGNING_KEY_FILENAME",
    "EVIDENCE_SIGNING_KEY_FILE_ENV",
    "EvidenceKeyError",
    "load_or_create_evidence_signing_key",
]


class EvidenceKeyError(RuntimeError):
    """Raised when the evidence signing key cannot be minted, written or read."""


def _tighten_mode(path: Path) -> None:
    """Best-effort owner-only mode on an existing key (POSIX only)."""
    if not supports_posix_security_bits():
        return
    try:
        if (path.stat().st_mode & 0o777) != _PRIVATE_MODE:
            _log.warning("launcher.evidence_signing_key_mode_tightened path=%s", path)
            path.chmod(_PRIVATE_MODE)
    except OSError as exc:  # pragma: no cover - defensive: chmod on an odd fs
        raise EvidenceKeyError(f"could not enforce 0600 on the evidence signing key {path}: {exc}") from exc


def _validate_existing(path: Path) -> None:
    """Fail closed when an existing key file is not a usable Ed25519 private key."""
    from farna.core.evidence_pack.signing import public_key_pem_from_private

    try:
        pem = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise EvidenceKeyError(f"could not read the evidence signing key {path}: {exc}") from exc
    try:
        public_key_pem_from_private(pem)
    except Exception as exc:  # any parse failure is a hard refusal
        raise EvidenceKeyError(f"the evidence signing key {path} is not a usable Ed25519 private key: {exc}") from exc
    _tighten_mode(path)


def _adopt_existing(path: Path) -> None:
    """Validate a key file created by a concurrent boot, retrying the write race.

    The winner is between ``os.open()`` and ``os.write()`` for only microseconds,
    so a parse failure here may just mean the file is not yet complete. Retry
    briefly (as ``secrets_file._adopt_existing`` does) before refusing, so the
    loser always ends up trusting the winner's key instead of failing the boot.
    """
    last_error: EvidenceKeyError | None = None
    for _ in range(_ADOPT_ATTEMPTS):
        try:
            _validate_existing(path)
            return
        except EvidenceKeyError as exc:
            last_error = exc
            time.sleep(_ADOPT_RETRY_DELAY_SECONDS)
    assert last_error is not None
    raise EvidenceKeyError(f"could not adopt existing evidence signing key after {_ADOPT_ATTEMPTS} attempts: {last_error}") from last_error


def _write_new_key(path: Path, private_pem: bytes) -> None:
    """Exclusively create the 0600 key file; adopt an existing one on a race."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if supports_posix_security_bits():
        flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(path), flags, _PRIVATE_MODE)
    except FileExistsError:
        # A concurrent first boot won the create: use its key, never orphan ours.
        _adopt_existing(path)
        return
    try:
        try:
            os.write(fd, private_pem)
            os.fsync(fd)
        finally:
            os.close(fd)
        if supports_posix_security_bits():
            path.chmod(_PRIVATE_MODE)
            mode = path.stat().st_mode & 0o777
            if mode != _PRIVATE_MODE:
                raise EvidenceKeyError(f"evidence signing key mode could not be pinned to 0600 (got {oct(mode)})")
    except (OSError, EvidenceKeyError):
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        raise


def load_or_create_evidence_signing_key(data_dir: Path) -> Path:
    """Return the data dir's Ed25519 signing key, minting it on first boot.

    Idempotent: an existing key is validated and returned unchanged (never
    regenerated - that would invalidate every pack already published under it).
    Minting uses the shared Ed25519 generator. Any failure raises
    :class:`EvidenceKeyError` or the underlying ``OSError`` so the boot fails
    closed rather than starting without a signing key.
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / EVIDENCE_SIGNING_KEY_FILENAME
    if path.exists():
        _validate_existing(path)
        return path
    private_pem, _public_pem = generate_keypair()
    _write_new_key(path, private_pem.encode("utf-8"))
    _log.info("launcher.evidence_signing_key_generated path=%s", path)
    return path
