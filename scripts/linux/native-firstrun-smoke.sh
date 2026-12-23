#!/usr/bin/env bash
# native-firstrun-smoke.sh — FAR-2581 regression gate for the native bundle.
#
# Usage (as a NON-ROOT user, on a clean Linux host/container):
#   scripts/linux/native-firstrun-smoke.sh <farna-control-X.Y.Z-linux-ARCH.tar.gz>
#
# RELEASE_MANIFEST.json and RELEASE_MANIFEST.json.sig must sit beside the
# tarball: the install goes through the real `install.sh --from-file` path,
# signature verification included. The installer is the TRUSTED checked-out
# `scripts/install.sh` from this repo (never a copy extracted from the tarball,
# whose trust key would then be attacker-controlled).
#
# What it proves, in order (each step fails the run loudly):
#   1. install.sh --from-file installs the bundle into a FRESH home, run from
#      a cwd the smoke user cannot search (FAR-2589: GNU find used to abort
#      with "Failed to restore initial working directory" there)
#   2. `farna-control start --detach` boots
#   3-7 run scripts/native-stack-assertions.sh (shared with the macOS smoke):
#   3. after a >= SMOKE_SETTLE_SECONDS (default 180) settle window, `status
#      --json` shows api, postgres, redis, saq-runs and saq-system alive and
#      the stack is NOT degraded (a crash-looping child trips the crash cap
#      and degrades the stack well inside that window)
#   4. GET /healthz/ready answers 200 and reports the bundle's version, and
#      GET /api/v1/setup/status advertises the fresh-install browser setup
#      screen (requires_setup=true, setup_allowed=true) before any admin exists
#   5. `farna-control users add` creates an admin, and the admin's org is
#      not the orphan "Orphan (unattributed errors)" sentinel org
#   6. POST /api/v1/auth/login answers 200 with an access token whose org_id
#      claim is not the nil-UUID orphan org
#   7. an authenticated GET /api/v1/pipelines answers 200
#   8. `farna-control --version` names farna-control and the bundle's version
#   9. `farna-control stop` stops the stack
#
# Cleanup always stops a started stack, bounds every wait, and removes the
# generated workdir (it holds config.env secrets and the admin database).
#
# Requirements: bash, python3, openssl (>= 3.0), curl, tar, gzip, sha256sum, timeout.
# Environment knobs:
#   SMOKE_WORKDIR          work dir (default: a fresh mktemp -d); a supplied
#                          path must not already exist. The fresh HOME, install
#                          root and data dir all live under it
#   SMOKE_SETTLE_SECONDS   settle window before asserting (default 180, min 180)
#   SMOKE_KEEP_RUNNING=1   skip the final stop (debugging only; keeps the workdir)
#   SMOKE_START_CWD        run `start --detach` from this directory (e.g. one
#                          the smoke user can enter but neither read nor
#                          write) — proves the launcher never depends on its
#                          cwd (Redis used to write into it)

set -euo pipefail

MIN_SETTLE_SECONDS=180

SCRIPT_DIR="$(cd "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/../.." && pwd)"
ASSERTIONS="${REPO_ROOT}/scripts/native-stack-assertions.sh"
[[ -f "${ASSERTIONS}" ]] || { printf 'missing %s (run from a checkout)\n' "${ASSERTIONS}" >&2; exit 2; }
# Shared native-install driver (FAR-3494): install/start/stop/diagnostics/cleanup.
# shellcheck source=../native-stack-assertions.sh
# shellcheck disable=SC1091
source "${ASSERTIONS}"
TRUSTED_INSTALLER="${REPO_ROOT}/scripts/install.sh"

# shellcheck disable=SC2034
NS_LOG_TAG="smoke"
# shellcheck disable=SC2034
NS_DIAG_TAIL_LINES=40
log() { ns_log "$*"; }
fail() { ns_fail "$@"; }

[[ $# -eq 1 ]] || { printf 'usage: %s <bundle.tar.gz>\n' "$0" >&2; exit 2; }
[[ "$(id -u)" -ne 0 ]] || { printf 'refusing to run as root: the gate proves a NON-ROOT first run\n' >&2; exit 2; }

[[ -f "${TRUSTED_INSTALLER}" ]] || { printf 'missing trusted installer %s (run from a checkout)\n' "${TRUSTED_INSTALLER}" >&2; exit 2; }
TARBALL="$(cd "$(dirname -- "$1")" && pwd)/$(basename -- "$1")"
[[ -f "${TARBALL}" ]] || { printf 'no such tarball: %s\n' "$1" >&2; exit 2; }
TARBALL_DIR="$(dirname -- "${TARBALL}")"
for required in RELEASE_MANIFEST.json RELEASE_MANIFEST.json.sig; do
  [[ -f "${TARBALL_DIR}/${required}" ]] || { printf 'missing %s beside the tarball\n' "${required}" >&2; exit 2; }
done
for tool in python3 openssl curl tar gzip sha256sum timeout; do
  command -v "${tool}" >/dev/null 2>&1 || { printf 'required tool missing: %s\n' "${tool}" >&2; exit 2; }
done

SETTLE="${SMOKE_SETTLE_SECONDS:-${MIN_SETTLE_SECONDS}}"
[[ "${SETTLE}" =~ ^[0-9]+$ ]] || { printf 'SMOKE_SETTLE_SECONDS must be an integer\n' >&2; exit 2; }
(( SETTLE >= MIN_SETTLE_SECONDS )) || { printf 'SMOKE_SETTLE_SECONDS must be >= %s\n' "${MIN_SETTLE_SECONDS}" >&2; exit 2; }

ns_claim_workdir "${SMOKE_WORKDIR:-}" || \
  { printf '[smoke] could not claim a fresh workdir (refusing pre-existing SMOKE_WORKDIR)\n' >&2; exit 2; }
WORKDIR="${NS_CLAIMED_WORKDIR}"
# Everything this script does itself runs from the work dir; only the
# installer (an inaccessible cwd, see ns_install_bundle) and `start`
# (SMOKE_START_CWD when given) run elsewhere.
cd -- "${WORKDIR}"
# A FRESH home: install root, bin dir and data dir all derive from it, so no
# earlier install, config.env or data dir on this machine can leak in.
export HOME="${WORKDIR}/home"
mkdir -p -- "${HOME}"
ns_scrub_install_env
CLI="${HOME}/.local/bin/farna-control"
# shellcheck disable=SC2034
DATA_DIR="${HOME}/.local/share/farna-control/data"
STARTED=0

cleanup() {
  local rc=$?
  trap - EXIT
  if [[ "${STARTED}" -eq 1 && "${SMOKE_KEEP_RUNNING:-0}" != "1" ]]; then
    if ! ns_stop_stack "${CLI}"; then
      printf '[smoke] ERROR: could not verify/stop every recorded stack process\n' >&2
      if [ "${rc}" -eq 0 ]; then rc=1; fi
    fi
  fi
  if [[ "${SMOKE_KEEP_RUNNING:-0}" == "1" ]]; then
    printf '[smoke] SMOKE_KEEP_RUNNING=1: leaving the stack (if started) and workdir %s in place (debugging only)\n' "${WORKDIR}" >&2
  else
    if ! ns_cleanup_workdir "${WORKDIR}"; then
      if [ "${rc}" -eq 0 ]; then rc=1; fi
    fi
  fi
  exit "${rc}"
}
trap cleanup EXIT

log "workdir=${WORKDIR} user=$(id -un) tarball=${TARBALL}"

# --- 1. install ---------------------------------------------------------------
log "step 1: install.sh --from-file (trusted ${TRUSTED_INSTALLER}; FAR-2589 inaccessible cwd)"
ns_install_bundle "${TRUSTED_INSTALLER}" "${TARBALL}" "${WORKDIR}"
[[ -x "${CLI}" ]] || fail "install did not create the shim ${CLI}"

# --- 2. start -------------------------------------------------------------------
# Bound ABOVE the CLI's own 300s detached handshake (the first boot runs initdb
# plus every migration); the shared ns_start_stack owns the bound and holds a
# comment explaining why it must not sit below 300s.
log "step 2: farna-control start --detach"
# Mark started BEFORE the call: a start that exits non-zero may still have
# spawned a booting stack, so cleanup must always attempt the bounded stop.
STARTED=1
if [[ -n "${SMOKE_START_CWD:-}" ]]; then
  log "  starting from cwd ${SMOKE_START_CWD}"
  ns_start_stack "${CLI}" "${SMOKE_START_CWD}" || fail "start --detach (cwd ${SMOKE_START_CWD}) exited non-zero"
else
  ns_start_stack "${CLI}" || fail "start --detach exited non-zero"
fi

# --- 3-7. shared post-start stability assertions -------------------------------
# settle >= 180s, all 5 components alive + not degraded, /healthz/ready 200,
# users add (not the orphan org), login 200 (token org != orphan), an
# authenticated GET 200. Shared with the macOS installer smoke.
log "steps 3-7: scripts/native-stack-assertions.sh"
expected_version="$(basename -- "${TARBALL}" | sed -nE 's/^farna-control-([0-9]+\.[0-9]+\.[0-9]+)-linux-[a-z0-9]+\.tar\.gz$/\1/p')"
SMOKE_SETTLE_SECONDS="${SETTLE}" SMOKE_EXPECTED_VERSION="${expected_version}" \
  bash "${ASSERTIONS}" "${CLI}" "${WORKDIR}/assertions" || fail "post-start assertions failed"

# --- 8. version ------------------------------------------------------------------
log "step 8: farna-control --version"
version_out="$(ns_with_timeout 30 "${CLI}" --version)" || fail "--version exited non-zero"
log "  ${version_out}"
[[ "${version_out}" == "farna-control ${expected_version}" ]] || \
  fail "--version printed '${version_out}', expected 'farna-control ${expected_version}'"

# --- 9. stop ---------------------------------------------------------------------
if [[ "${SMOKE_KEEP_RUNNING:-0}" == "1" ]]; then
  log "step 9: skipped (SMOKE_KEEP_RUNNING=1)"
else
  log "step 9: farna-control stop"
  # `stop` itself polls (up to 120s) for the ordered teardown to release the
  # data-dir lock and exits 0 only once the launcher is gone (FAR-2581).
  ns_stop_stack "${CLI}" || fail "stop could not confirm the launcher stopped"
  log "  launcher stopped"
  STARTED=0
fi

log "PASS: native first run is healthy"
