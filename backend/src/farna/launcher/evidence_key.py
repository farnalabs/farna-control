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

Container installs (FAR-2911) mint through the same function rather than a
second copy of the key logic. The Compose and Helm entrypoints run
``python -m farna.launcher.evidence_key --key-dir <persistent-dir>`` at boot,
which calls :func:`mint_for_container`; the entrypoint then exports the resolved
path as ``FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE``. Persistence is the caller's
job: the directory must be a mounted volume (a Compose named volume, or the Helm
chart's shared Secret volume), so the key survives a restart and is
shared by every process that signs. A Secret volume is mounted READ-ONLY, so an
existing key there is validated but never rewritten or chmod'ed; a mode that
already denies 'other' access is accepted (see :func:`_tighten_mode`). The
precedence is unchanged: an operator inline key, then an operator file path,
then the minted file. A mint that cannot write fails the boot.

"""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from farna.core.crypto import generate_keypair
from farna.launcher.platform import is_windows, supports_posix_security_bits

_log = logging.getLogger(__name__)

#: Filename of the persisted Ed25519 private key inside the launcher data dir.
EVIDENCE_SIGNING_KEY_FILENAME = "evidence-signing-key.pem"

#: Env name pointing Settings at the key file. The launcher writes it into the
#: 0600 ``config.env``; an operator may set it directly (that always wins).
EVIDENCE_SIGNING_KEY_FILE_ENV = "FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE"

#: Operator-supplied inline key (a PEM private key). When present it wins over
#: every file source and no mint is attempted.
EVIDENCE_SIGNING_KEY_INLINE_ENV = "FARNA_CONTROL_EVIDENCE_SIGNING_KEY"

_PRIVATE_MODE = 0o600
# Adopt-on-EEXIST retries (mirrors farna.launcher.secrets_file): a concurrent
# first-boot winner is between open() and write() for only microseconds, but a
# bounded retry closes the window instead of parsing a half-written key.
_ADOPT_ATTEMPTS = 20
_ADOPT_RETRY_DELAY_SECONDS = 0.05

__all__ = [
    "EVIDENCE_SIGNING_KEY_FILENAME",
    "EVIDENCE_SIGNING_KEY_FILE_ENV",
    "EVIDENCE_SIGNING_KEY_INLINE_ENV",
    "EvidenceKeyError",
    "load_or_create_evidence_signing_key",
    "main",
    "mint_for_container",
]


class EvidenceKeyError(RuntimeError):
    """Raised when the evidence signing key cannot be minted, written or read."""


def _tighten_mode(path: Path) -> None:
    """Enforce owner-only mode on an existing key (POSIX only).

    A key can arrive on a READ-ONLY mount: the Helm chart delivers it as a
    Kubernetes Secret volume, which is mounted read-only and cannot be
    chmod'ed. A writable file with a widened mode is still tightened to 0600, as
    before. When the mode cannot be tightened, the key is accepted only if it
    already denies every 'other' permission (no world read/write/execute) AND
    denies group write/execute - a Secret volume's ``0440``/``0640`` is safe to
    read and cannot be widened by this process, so refusing it would only break
    the boot. A widened mode on a mount that cannot be tightened (e.g. a
    world-readable or group-writable/executable file) still fails closed rather
    than being used.
    """
    if not supports_posix_security_bits():
        return
    try:
        mode = path.stat().st_mode & 0o777
    except OSError as exc:  # pragma: no cover - defensive: stat on an odd fs
        raise EvidenceKeyError(f"could not read the mode of the evidence signing key {path}: {exc}") from exc
    if mode == _PRIVATE_MODE:
        return
    tightened = False
    try:
        path.chmod(_PRIVATE_MODE)
        tightened = (path.stat().st_mode & 0o777) == _PRIVATE_MODE
    except OSError:
        # A read-only mount refuses chmod; fall through to the safety check.
        tightened = False
    if tightened:
        _log.warning("launcher.evidence_signing_key_mode_tightened path=%s", path)
        return
    if mode & (0o007 | 0o030):
        # Any access for 'other' is unsafe, and so is group write/execute; the
        # mode cannot be tightened here, so fail closed rather than accept it.
        raise EvidenceKeyError(f"the evidence signing key {path} is accessible to other users or group-writable/executable (mode {oct(mode)}) and its mode cannot be tightened; refusing to use it")
    # Read-only mount: the mode denies 'other' access and group write/execute,
    # so it is safe to read even though it is not 0600. Say so; never silently
    # accept a widened mode.
    _log.warning("launcher.evidence_signing_key_mode_read_only path=%s mode=%s", path, oct(mode))


def _verify_windows_acl(path: Path) -> None:
    """Fail closed when an existing key's Windows DACL is not owner-only.

    0600 bits are a no-op on Windows, so an inherited DACL would let any local
    principal that can read the data dir read the private key and forge evidence
    packs. A widened DACL is refused rather than silently re-tightened.
    """
    from farna.launcher import win_acl

    try:
        win_acl.verify_owner_only(path)
    except win_acl.WindowsAclError as exc:
        raise EvidenceKeyError(f"the evidence signing key {path} has an unsafe Windows ACL: {exc}") from exc


def _apply_windows_acl(path: Path) -> None:
    """Apply (and verify) an owner-only, non-inherited DACL to a freshly minted key."""
    from farna.launcher import win_acl

    try:
        win_acl.harden_owner_only(path)
    except win_acl.WindowsAclError as exc:
        raise EvidenceKeyError(f"could not enforce an owner-only Windows ACL on the evidence signing key {path}: {exc}") from exc


# S8707 taint note: every path below derives from the operator-chosen local key
# directory (``--key-dir`` on the boot CLI, or the launcher data dir) - never from
# HTTP input or a model. The process runs as the same operator that chose the path,
# so writing there crosses no privilege boundary and the taint flow from argparse
# argv is a false positive (same reasoning as the trusted ``--data-dir`` path in
# farna.launcher.upgrade and the ``--out`` path in farna.support.bundle).
def _validate_existing(path: Path) -> None:
    """Fail closed when an existing key file is not a usable Ed25519 private key."""
    # FAR-3028: import the lightweight leaf module, not
    # farna.core.evidence_pack.signing, whose package __init__ drags in the
    # heavy evidence_pack build chain (~7s at boot, measured on failover).
    from farna.core.crypto import public_key_pem_from_private

    try:
        pem = path.read_text(encoding="utf-8")  # NOSONAR pythonsecurity:S8707 - operator-chosen local key dir, not HTTP/model input
    except OSError as exc:
        raise EvidenceKeyError(f"could not read the evidence signing key {path}: {exc}") from exc
    try:
        public_key_pem_from_private(pem)
    except Exception as exc:  # any parse failure is a hard refusal
        raise EvidenceKeyError(f"the evidence signing key {path} is not a usable Ed25519 private key: {exc}") from exc
    if is_windows():
        _verify_windows_acl(path)
    else:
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
        fd = os.open(str(path), flags, _PRIVATE_MODE)  # NOSONAR pythonsecurity:S8707 - operator-chosen local key dir, not HTTP/model input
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
        elif is_windows():
            # 0600 is a no-op on Windows: replace the inherited DACL with a real
            # owner-only, inheritance-disabled one and verify it.
            _apply_windows_acl(path)
    except (OSError, EvidenceKeyError):
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)  # NOSONAR pythonsecurity:S8707 - operator-chosen local key dir, not HTTP/model input
        raise


def load_or_create_evidence_signing_key(data_dir: Path) -> Path:
    """Return the data dir's Ed25519 signing key, minting it on first boot.

    Idempotent: an existing key is validated and returned unchanged (never
    regenerated - that would invalidate every pack already published under it).
    Minting uses the shared Ed25519 generator. Any failure raises
    :class:`EvidenceKeyError` or the underlying ``OSError`` so the boot fails
    closed rather than starting without a signing key.
    """
    data_dir.mkdir(parents=True, exist_ok=True)  # NOSONAR pythonsecurity:S8707 - operator-chosen local key dir, not HTTP/model input
    path = data_dir / EVIDENCE_SIGNING_KEY_FILENAME
    if path.exists():
        _validate_existing(path)
        return path
    private_pem, _public_pem = generate_keypair()
    _write_new_key(path, private_pem.encode("utf-8"))
    _log.info("launcher.evidence_signing_key_generated path=%s", path)
    return path


def _inline_key_configured() -> bool:
    """True when an operator supplied ``FARNA_CONTROL_EVIDENCE_SIGNING_KEY`` inline.

    An inline key always wins over every file source, so it is the one supported
    configuration where :func:`mint_for_container` correctly returns ``None``
    even though signing already works. :func:`main` uses this to tell that
    success apart from "no key at all", which is the only case that may fail the
    boot.
    """
    return bool(os.environ.get(EVIDENCE_SIGNING_KEY_INLINE_ENV))


def mint_for_container(data_dir: Path | None) -> Path | None:
    """Resolve the signing-key FILE a container boot should export.

    Container installs (Compose, Helm, and a Fly deployment that mounts a
    persistent volume) reuse :func:`load_or_create_evidence_signing_key`, so a
    first boot mints a key and every later boot reuses it unchanged.

    Precedence is the same as :func:`farna.core.evidence_pack.signing.resolve_signing_key_pem`:

    * an operator inline ``FARNA_CONTROL_EVIDENCE_SIGNING_KEY`` wins and nothing
      is minted - return ``None`` so the caller exports no file path (the inline
      value already reaches Settings);
    * an operator ``FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE`` wins - return that
      path unchanged, minting nothing;
    * otherwise mint into ``data_dir`` and return the file path. ``data_dir`` is
      ``None`` when the caller has no persistent directory to write to (the Fly
      app machine with no mounted volume), in which case nothing is minted and
      ``None`` is returned so the caller can decide whether that is tolerated.

    A mint that cannot write raises (:class:`EvidenceKeyError` or the underlying
    ``OSError``); callers must treat that as a boot failure so the container
    never starts unable to sign. Never returns or logs key material.
    """
    if _inline_key_configured():
        _log.info("launcher.evidence_signing_key_operator_inline")
        return None
    operator_file = os.environ.get(EVIDENCE_SIGNING_KEY_FILE_ENV)
    if operator_file:
        _log.info("launcher.evidence_signing_key_operator_file path=%s", operator_file)
        return Path(operator_file)
    if data_dir is None:
        return None
    return load_or_create_evidence_signing_key(data_dir)


def main(argv: Sequence[str] | None = None) -> int:
    """Container-boot CLI: prepare the key and print its path, or fail closed.

    Used by the container entrypoints as
    ``python -m farna.launcher.evidence_key --key-dir <dir>``. On success the
    resolved file path is the ONLY thing written to stdout (never key material),
    so the entrypoint can capture and export it. When an operator inline
    ``FARNA_CONTROL_EVIDENCE_SIGNING_KEY`` is configured, no path is written and
    the CLI exits 0: the inline key already reaches Settings, so signing works
    and there is nothing for the entrypoint to export. ``--optional`` tolerates
    the absence of any key (no operator key and no key dir) with a warning; it
    never tolerates a mint WRITE failure, which always exits non-zero. Returning
    non-zero is the fail-closed signal ``set -e`` turns into a stopped container.
    """
    parser = argparse.ArgumentParser(
        prog="python -m farna.launcher.evidence_key",
        description="Prepare the Ed25519 evidence signing key for a container boot.",
    )
    parser.add_argument(
        "--key-dir",
        default="",
        help="Directory to mint or read the key in. Empty means no mint attempt.",
    )
    parser.add_argument(
        "--optional",
        action="store_true",
        help="Exit 0 with a warning when no key is available, instead of failing the boot.",
    )
    args = parser.parse_args(argv)
    key_dir = Path(args.key_dir) if args.key_dir else None
    try:
        path = mint_for_container(key_dir)
    except (EvidenceKeyError, OSError) as exc:
        sys.stderr.write(f"FATAL: could not prepare the evidence signing key: {exc}\n")
        return 1
    if path is None:
        # ``None`` is ambiguous: it means EITHER an operator inline key is
        # configured (signing already works, there is no file path to export, so
        # this is success) OR there is no key at all (fatal unless ``--optional``).
        if _inline_key_configured():
            return 0
        if args.optional:
            sys.stderr.write(f"WARNING: no evidence signing key is configured and no key directory was supplied, so signed evidence export will fail closed (HTTP 503) until {EVIDENCE_SIGNING_KEY_INLINE_ENV} is set or a persistent key directory is provided.\n")
            return 0
        sys.stderr.write("FATAL: no evidence signing key is configured and no key directory was supplied; refusing to start unable to sign evidence.\n")
        return 2
    sys.stdout.write(f"{path}\n")
    return 0


if __name__ == "__main__":  # pragma: no cover - thin CLI shell
    raise SystemExit(main())
