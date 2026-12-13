#!/usr/bin/env bash
# verify_release_checksums.sh - verify a Farna Control release's file artefacts
# offline: every file matches the SHA256SUMS checksum list, and that list carries
# a valid detached minisign signature under the published key.
#
# Usage:
#   bash scripts/verify_release_checksums.sh <release-dir>
#
# <release-dir> must contain:
#   SHA256SUMS          the checksums of the release file artefacts
#   SHA256SUMS.minisig  the detached minisign signature over SHA256SUMS
#   minisign.pub        the published public key (release/minisign.pub in the repo)
# and the release file artefacts those checksums name.
#
# Exit codes:
#   0  checksums and signature both verified
#   1  a checksum did not match, or the signature did not verify
#   2  usage error, or a required file is missing
#   3  a required tool is not installed
#
# REQUIRES minisign 0.13 or later. The published key is a minisign2 key, and
# minisign 0.12 and earlier CANNOT verify signatures made with it.
set -euo pipefail

if [ "$#" -ne 1 ]; then
  printf 'usage: %s <release-dir>\n' "$0" >&2
  exit 2
fi

dir="$1"
sums="$dir/SHA256SUMS"
sig="$dir/SHA256SUMS.minisig"
pub="$dir/minisign.pub"

for f in "$sums" "$sig" "$pub"; do
  if [ ! -f "$f" ]; then
    printf 'error: missing required file: %s\n' "$f" >&2
    exit 2
  fi
done

if ! command -v sha256sum >/dev/null 2>&1; then
  printf 'error: sha256sum not found (install coreutils)\n' >&2
  exit 3
fi
if ! command -v minisign >/dev/null 2>&1; then
  printf 'error: minisign not found; install minisign 0.13 or later (minisign2 key)\n' >&2
  exit 3
fi

# 1. Every file the checksum list names must match its recorded SHA-256. Run from
#    the release directory so the relative names in SHA256SUMS resolve.
( cd "$dir" && sha256sum --check --strict "SHA256SUMS" )

# 2. The detached signature over SHA256SUMS must verify under the published key.
#    A tampered checksum list, a swapped key or a swapped signature fails here.
minisign -V -p "$pub" -m "$sums" -x "$sig"

printf 'OK: checksums and signature verified.\n'
