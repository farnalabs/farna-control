#!/usr/bin/env bash
# verify_release_checksums.sh - verify a Farna Control release's file artefacts
# offline, with no Farna Control service, no network and no login.
#
# Usage:
#   bash scripts/verify_release_checksums.sh <release-dir>
#
# <release-dir> must contain:
#   SHA256SUMS          the checksums of the release file artefacts
#   SHA256SUMS.minisig  the detached minisign signature over SHA256SUMS
#   minisign.pub        the published public key (release/minisign.pub in the
#                       repo, and published as a release asset)
# and the release file artefacts those checksums name.
#
# WHAT IS CHECKED, AND IN WHAT ORDER. The order is load-bearing:
#   1. The detached signature over SHA256SUMS is verified FIRST, so the checksum
#      list is proven authentic before anything trusts it.
#   2. Only then is every file the list names checked against its recorded
#      SHA-256. Running the checksum check first would consume a list an
#      attacker may have rewritten.
#
# PREREQUISITES
#   - minisign 2.0.0 or later. The published key is a minisign2 (SLH-DSA) key,
#     which minisign 0.11 and 0.12 (what most distributions ship) cannot verify:
#     they reject a perfectly good release, and this script's contract would
#     report that as "tampered". The script therefore reads `minisign -v` itself
#     and exits 3, naming the version, instead of misreporting a valid release.
#   - sha256sum, from GNU coreutils. macOS ships `shasum` instead, so a stock
#     Mac needs `brew install coreutils` (or any `sha256sum` on PATH) first.
#
# KEY AUTHENTICITY - the one check this script cannot do for you.
#   The script verifies the signature under whatever minisign.pub it is handed.
#   An attacker who can replace a release's artefacts can also replace
#   minisign.pub and re-sign everything under their own key, and that verifies
#   here: a swapped key is NOT caught by this script.
#   The key's `untrusted comment` line is no defence either - minisign ignores
#   that line, so an attacker can copy the genuine comment onto their own key
#   and it reads as authentic.
#   What does work: compare the KEY ITSELF - the base64 key line, or the
#   16-hex-digit key id this script DERIVES FROM THE KEY BYTES and prints on
#   success - against the value published somewhere OTHER than the key file being
#   validated (for example in docs/offline-verifiable-evidence.md and on the
#   website). Do not compare the comment line: it is attacker-copyable, and the
#   key id is deliberately not read from it.
#
# Exit codes:
#   0  the signature verified and every checksum matched
#   1  the signature did not verify, or a listed file did not match its
#      checksum (this is the "tampered, or not the artefact we published" verdict)
#   2  usage error, or a required file is missing
#   3  a required tool is missing, or minisign is older than 2.0.0
set -euo pipefail

#: The oldest minisign that can verify a minisign2 (SLH-DSA) key. The committed
#: release key is a minisign2 key, so 0.11/0.12 reject every valid signature.
MINISIGN_MIN_MAJOR=2

if [[ "$#" -ne 1 ]]; then
  printf 'usage: %s <release-dir>\n' "$0" >&2
  exit 2
fi

dir="$1"
sums="$dir/SHA256SUMS"
sig="$dir/SHA256SUMS.minisig"
pub="$dir/minisign.pub"

for f in "$sums" "$sig" "$pub"; do
  if [[ ! -f "$f" ]]; then
    printf 'error: missing required file: %s\n' "$f" >&2
    exit 2
  fi
done

if ! command -v sha256sum >/dev/null 2>&1; then
  printf 'error: sha256sum not found (install GNU coreutils; macOS ships shasum instead)\n' >&2
  exit 3
fi
if ! command -v minisign >/dev/null 2>&1; then
  printf 'error: minisign not found; this release needs minisign 2.0.0 or later (the published key is a minisign2 key)\n' >&2
  exit 3
fi

# Check the version BEFORE any verification runs. With minisign 0.11/0.12 a
# valid release fails signature verification, which would surface as exit 1
# ("tampered") - a false tamper report on a good release. Fail with 3 and say
# why instead.
minisign_version="$(minisign -v 2>&1 | head -n 1 | awk '{print $2}')"
case "$minisign_version" in
  [0-9]*)
    ;;
  *)
    printf 'error: could not parse the minisign version (minisign -v printed %s)\n' "$minisign_version" >&2
    exit 3
    ;;
esac
minisign_major="${minisign_version%%.*}"
if [[ "$minisign_major" -lt "$MINISIGN_MIN_MAJOR" ]]; then
  printf 'error: minisign %s is too old; this release needs minisign 2.0.0 or later (the published key is a minisign2 key, which older releases cannot verify).\n' "$minisign_version" >&2
  exit 3
fi

# The key id is derived from the KEY BYTES, never from the `untrusted comment`
# line. A minisign public key's base64 line decodes to: a 2-byte signature
# algorithm identifier ("SL" for a minisign2/SLH-DSA key), then an 8-byte
# little-endian key id, then the public key. Decode the line, take bytes 2..10,
# reverse them (little-endian to the big-endian form minisign prints) and render
# as uppercase hex. Deriving it from the bytes means an attacker cannot change
# the printed id by rewriting the attacker-copyable comment: the id printed is
# always the id of the key actually being validated, which you then compare
# against a value published elsewhere.
key_line="$(awk '!/^untrusted comment:/ && NF {print; exit}' "$pub")"
# GNU coreutils (and modern BSD) base64 decode with -d; older macOS base64 wants
# -D. The script already requires GNU coreutils for sha256sum, so -d is the norm;
# pick whichever this system accepts so an unusual PATH still decodes.
if printf 'AAAA' | base64 -d >/dev/null 2>&1; then
  b64_decode="-d"
else
  b64_decode="-D"
fi
key_id="$(printf '%s' "$key_line" | base64 "$b64_decode" | od -An -tx1 -j2 -N8 | awk '{ for (i = NF; i >= 1; i--) printf "%s", toupper($i) }')"

# 1. Prove the checksum list is ours BEFORE using it.
if ! minisign -V -p "$pub" -m "$sums" -x "$sig" < /dev/null; then
  printf 'error: the signature on %s did not verify under %s\n' "$sums" "$pub" >&2
  exit 1
fi

# 2. Every file the now-authentic list names must match its recorded SHA-256.
#    Run from the release directory so the relative names in SHA256SUMS resolve.
if ! ( cd "$dir" && sha256sum --check --strict "SHA256SUMS" ); then
  printf 'error: at least one file does not match its SHA256SUMS entry\n' >&2
  exit 1
fi

printf 'OK: signature and checksums verified.\n'
if [[ -n "$key_id" ]]; then
  printf 'key id: %s (derived from the key bytes)\n' "$key_id"
  printf 'compare it with the value published somewhere OTHER than this key file\n'
  printf '(e.g. docs/offline-verifiable-evidence.md); the comment line proves nothing.\n'
fi
