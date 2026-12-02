#!/usr/bin/env bash
# Assert origin/main has not moved past the release candidate (FAR-2831).
#
# A cut tags the release candidate at the version-bump merge commit, and
# `promote` safety 4 refuses to promote unless origin/main is still exactly that
# commit. The exact-commit schema proof between the bump merge and the tag can
# run for up to an hour, so anything merged in that window makes the RC
# unpromotable - and the failure otherwise surfaces much later as a promote
# refusal, after the whole publication chain has run.
#
# Called before freezing main at the RC commit and again before tagging it, this
# fails closed and names both commits.
#
# Usage: scripts/release-assert-main-at-rc.sh <rc-commit-sha>
set -euo pipefail

RC_SHA="${1:-}"
if [[ -z "$RC_SHA" ]]; then
  echo "::error::release-assert-main-at-rc.sh: no release candidate commit supplied; refusing to treat an unknown commit as the RC."
  exit 1
fi

# Fetch live so a commit landing after checkout is caught - the same read that
# `promote` safety 4 performs.
git fetch --quiet origin main
MAIN_SHA="$(git rev-parse origin/main)"
if [[ "$MAIN_SHA" != "$RC_SHA" ]]; then
  echo "::error::origin/main has moved past the release candidate: RC commit is ${RC_SHA}, current origin/main is ${MAIN_SHA}. Refusing to freeze or tag an RC that main has already advanced past, because promote safety 4 requires origin/main to equal the validated RC commit. Re-cut from the current main instead."
  exit 1
fi

echo "origin/main still equals the release candidate ${RC_SHA}."
