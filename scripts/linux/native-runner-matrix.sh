#!/usr/bin/env bash
# native-runner-matrix.sh — FAR-3494 native-install runner matrix proof.
#
# Usage (as a NON-ROOT user, on Linux, with a local Docker engine and bwrap):
#   scripts/linux/native-runner-matrix.sh <farna-control-X.Y.Z-linux-amd64.tar.gz>
#
# RELEASE_MANIFEST.json and RELEASE_MANIFEST.json.sig must sit beside the
# tarball: the install goes through the real `install.sh --from-file` path,
# signed manifest verified against the TRUSTED checked-out installer
# (`scripts/install.sh` from this repo by default; see
# NATIVE_MATRIX_TRUSTED_INSTALLER below) — never an `install.sh` extracted from
# the tarball, because the trust key lives in the installer and a tampered
# tarball would otherwise carry its own trusted key.
#
# What it does, each step failing loudly:
#   1. installs the real bundle into a FRESH home (trusted install.sh
#      --from-file from a cwd the user cannot search — the FAR-2589 shape)
#   2. boots it detached (`farna-control start --detach`) and waits for /healthz
#   3. seeds a fresh admin (`farna-control users add`)
#   4. runs the matrix suite (backend/tests/native/test_native_runner_matrix.py)
#      against the installed app:
#        - frozen/bundled MXC executor resolved from <install_root>/mxc/
#        - the launcher's native default of TWO saq-runs workers (no
#          SAQ_RUNS_WORKER_COUNT override), each splitting the deployment-wide
#          local concurrency total (default 2) to an effective per-worker
#          semaphore of 1 (host total 2)
#        - Matrix A: 4 local MXC nodes over 2 profiles under org cap 2 (a
#          cap-sized admission batch first, then the overflow triggered into
#          the held cap), plus the cap-absent host-capacity proof: five runs
#          with SAQ_WORKER_CONCURRENCY=3 force BOTH two workers to take work
#          (a worker can hold at most 3 SAQ jobs), so the two per-worker
#          semaphores of 1 give a real host peak of 2
#        - Matrix B: a seeded Bundled Runner (Docker) node, a mixed local+Docker
#          pair under cap 2, and the mixed pair binding at cap 1
#   5. stops the launcher
#
# The shared install/start/stop/diagnostics/cleanup driver lives in
# scripts/native-stack-assertions.sh and is sourced by both Linux smokes.
#
# Environment knobs:
#   NATIVE_MATRIX_WORKDIR        work dir (default: a fresh mktemp -d); a
#                                supplied path must not already exist
#   NATIVE_MATRIX_REQUIRE_DOCKER 1 (default) refuses to run without a Docker CLI
#   NATIVE_MATRIX_KEEP_RUNNING   1 skips the final stop (debugging only; keeps the workdir)
#   NATIVE_MATRIX_TRUSTED_INSTALLER  the trusted install.sh that verifies the
#                                signed manifest (default: this checkout's
#                                scripts/install.sh). The override exists for a
#                                local proof against a test-signed bundle with a
#                                scratch trust key; it must still be an installer
#                                trusted by the operator, NEVER one extracted
#                                from the tarball being verified. The production
#                                default is unchanged.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/../.." && pwd)"
ASSERTIONS="${REPO_ROOT}/scripts/native-stack-assertions.sh"
[[ -f "${ASSERTIONS}" ]] || { printf 'missing %s (run from a checkout)\n' "${ASSERTIONS}" >&2; exit 2; }
# Shared native-install driver (FAR-3494): install/start/stop/diagnostics/cleanup.
# shellcheck source=../native-stack-assertions.sh
# shellcheck disable=SC1091
source "${ASSERTIONS}"
TRUSTED_INSTALLER="${NATIVE_MATRIX_TRUSTED_INSTALLER:-${REPO_ROOT}/scripts/install.sh}"

# shellcheck disable=SC2034
NS_LOG_TAG="native-matrix"
# shellcheck disable=SC2034
NS_DIAG_TAIL_LINES=60
log() { ns_log "$*"; }
fail() { ns_fail "$@"; }

[[ $# -eq 1 ]] || { printf 'usage: %s <bundle.tar.gz>\n' "$0" >&2; exit 2; }
[[ "$(id -u)" -ne 0 ]] || { printf 'refusing to run as root\n' >&2; exit 2; }

[[ -f "${TRUSTED_INSTALLER}" ]] || { printf 'missing trusted installer %s (run from a checkout)\n' "${TRUSTED_INSTALLER}" >&2; exit 2; }
TARBALL="$(cd "$(dirname -- "$1")" && pwd)/$(basename -- "$1")"
[[ -f "${TARBALL}" ]] || { printf 'no such tarball: %s\n' "$1" >&2; exit 2; }
TARBALL_DIR="$(dirname -- "${TARBALL}")"
for required in RELEASE_MANIFEST.json RELEASE_MANIFEST.json.sig; do
  [[ -f "${TARBALL_DIR}/${required}" ]] || { printf 'missing %s beside the tarball\n' "${required}" >&2; exit 2; }
done
for tool in python3 openssl curl tar gzip sha256sum jq bwrap timeout script; do
  command -v "${tool}" >/dev/null 2>&1 || { printf 'required tool missing: %s\n' "${tool}" >&2; exit 2; }
done
if [[ "${NATIVE_MATRIX_REQUIRE_DOCKER:-1}" == "1" ]]; then
  command -v docker >/dev/null 2>&1 || { printf 'required tool missing: docker (the native runner matrix requires a local Docker engine)\n' >&2; exit 2; }
fi

ns_claim_workdir "${NATIVE_MATRIX_WORKDIR:-}" || \
  { printf '[native-matrix] could not claim a fresh workdir (refusing pre-existing NATIVE_MATRIX_WORKDIR)\n' >&2; exit 2; }
WORKDIR="${NS_CLAIMED_WORKDIR}"
cd -- "${WORKDIR}"
# A FRESH home: install root, bin dir and data dir all derive from it, so no
# earlier install, config.env or data dir on this machine can leak in.
export HOME="${WORKDIR}/home"
mkdir -p -- "${HOME}"
# Scrub provider/install overrides so the proof exercises the shipped defaults:
# the launcher discovers the local Docker engine itself, the MXC executor resolves
# from <install_root>/mxc/, and the org cap is whatever the test sets via the API.
ns_scrub_install_env
# The runs-worker count is the NATIVE DEFAULT (2, SAQ_RUNS_WORKER_COUNT unset):
# the launcher composes the count/index pair per child and the local
# concurrency total (FARNA_CONTROL_MAX_LOCAL_CONCURRENCY default 2) splits to
# one per worker, host total 2. Clear any inherited override so the default is
# what is proved.
unset SAQ_RUNS_WORKER_COUNT SAQ_RUNS_WORKER_INDEX
# SAQ job concurrency per worker is pinned to 3 for the proof (an operator
# setting, default 5). With two workers that is 6 SAQ job slots, so the
# cap-absent five-run scenario still admits all five live dispatch markers
# (6 >= 5) while NO single worker can hold all five runs (max 3 each) - the
# pigeonhole guarantee that both workers take work, making the two-worker
# host peak of 2 (one per worker semaphore) deterministic instead of a
# scheduling race.
export SAQ_WORKER_CONCURRENCY=3
# Shorten the pending re-enqueue/retry knobs for the proof. The capacity-parked
# runs are re-dispatched by the installed app's shipped dispatcher_reconcile
# cron (60s tick) once the finished SAQ job record for the denied attempt has
# expired (SAQ_RUN_TTL=300s, finish-origin) and the reconcile predicates pass;
# the test observes the recovery, not the cron invocation itself.
export SAQ_REENQUEUE_WINDOW=5
export SAQ_RUN_RETRIES=20

CLI="${HOME}/.local/bin/farna-control"
# Derived ONCE: the per-user install root every launcher layout uses, also
# handed to the matrix suite for the bundled-executor precondition.
INSTALL_ROOT="${HOME}/.local/opt/farna-control"
DATA_DIR="${HOME}/.local/share/farna-control/data"
STARTED=0
ADMIN_EMAIL="matrix-admin@farna.test"
ADMIN_PASSWORD="$(openssl rand -hex 16)"
PREEXISTING_RUN_CONTAINERS="$(ns_list_labelled_containers)"

cleanup() {
  local rc=$?
  trap - EXIT
  if [[ "${STARTED}" -eq 1 && "${NATIVE_MATRIX_KEEP_RUNNING:-0}" != "1" ]]; then
    if ! ns_stop_stack "${CLI}"; then
      printf '[native-matrix] ERROR: could not verify/stop every recorded stack process\n' >&2
      if [ "${rc}" -eq 0 ]; then rc=1; fi
    fi
  fi
  if [[ "${NATIVE_MATRIX_KEEP_RUNNING:-0}" == "1" ]]; then
    printf '[native-matrix] NATIVE_MATRIX_KEEP_RUNNING=1: leaving the stack (if started) and workdir %s in place (debugging only)\n' "${WORKDIR}" >&2
  else
    # Remove any workspace container carrying the run label so a failure does
    # not leak containers; the workflow inventory fails if any still remain.
    ns_remove_labelled_containers "${PREEXISTING_RUN_CONTAINERS}" || true
    # The generated workdir holds config.env (SECRET_KEY/FERNET_KEY/
    # DATABASE_ADMIN_URL) and the admin database, so it must not be left behind.
    if ! ns_cleanup_workdir "${WORKDIR}"; then
      if [ "${rc}" -eq 0 ]; then rc=1; fi
    fi
  fi
  unset ADMIN_PASSWORD FARNA_NATIVE_MATRIX_ADMIN_PASSWORD 2>/dev/null || true
  exit "${rc}"
}
trap cleanup EXIT

log "workdir=${WORKDIR} user=$(id -un) tarball=${TARBALL}"

# --- 1. install the real signed bundle ---------------------------------------
log "step 1: install.sh --from-file (trusted ${TRUSTED_INSTALLER}; FAR-2589 inaccessible cwd)"
ns_install_bundle "${TRUSTED_INSTALLER}" "${TARBALL}" "${WORKDIR}"
[[ -x "${CLI}" ]] || fail "install did not create the shim ${CLI}"
[[ -d "${INSTALL_ROOT}" ]] || fail "install did not lay the bundle out at ${INSTALL_ROOT}"

# --- 2. start detached -------------------------------------------------------
# Bound ABOVE the CLI's own 300s detached handshake (the first boot runs initdb
# plus every migration); ns_start_stack owns that bound and its rationale.
log "step 2: farna-control start --detach"
# Mark started BEFORE the call: a start that exits non-zero may still have
# spawned a booting stack, so cleanup must always attempt the bounded stop.
STARTED=1
ns_start_stack "${CLI}" || fail "start --detach exited non-zero"

api_port=""
for _ in $(seq 1 30); do
  api_port="$(ns_with_timeout 20 "${CLI}" status --json 2>/dev/null | jq -r '.api_port // empty' || true)"
  [[ -n "${api_port}" ]] && break
  sleep 2
done
[[ -n "${api_port}" ]] || fail "'farna-control status --json' published no api_port"
status_json="$(ns_with_timeout 30 "${CLI}" status --json)" || fail "status --json exited non-zero"
DATA_DIR="$(printf '%s' "${status_json}" | jq -r '.data_dir // empty')"
[[ -n "${DATA_DIR}" ]] || fail "'farna-control status --json' published no data_dir"
BASE="http://127.0.0.1:${api_port}"
curl -fsS --connect-timeout 5 --max-time 20 --retry 30 --retry-connrefused --retry-max-time 60 "${BASE}/healthz" >/dev/null || fail "healthz did not answer 200"
log "stack ready api=${BASE} data_dir=${DATA_DIR} install_root=${INSTALL_ROOT}"

# --- 3. seed an admin --------------------------------------------------------
log "step 3: farna-control users add"
# The generated password is never passed on argv: a pty driver answers the
# CLI's hidden confirmation prompt only after each prompt is printed (getpass
# flushes type-ahead, so pre-buffered pty input would be discarded).
ns_users_add_with_password "${CLI}" "${ADMIN_EMAIL}" "${ADMIN_PASSWORD}" 90 || fail "users add failed"

# --- 4. run the matrix suite against the installed app -----------------------
log "step 4: native runner matrix suite"
export FARNA_NATIVE_MATRIX_BASE_URL="${BASE}"
export FARNA_NATIVE_MATRIX_DATA_DIR="${DATA_DIR}"
export FARNA_NATIVE_MATRIX_INSTALL_ROOT="${INSTALL_ROOT}"
export FARNA_NATIVE_MATRIX_ADMIN_EMAIL="${ADMIN_EMAIL}"
export FARNA_NATIVE_MATRIX_ADMIN_PASSWORD="${ADMIN_PASSWORD}"
# The installed CLI's status read is the product surface the suite asserts the
# worker launch topology (two runs workers, one pid each) from.
export FARNA_NATIVE_MATRIX_CLI="${CLI}"
(
  cd -- "${REPO_ROOT}/backend"
  uv run --no-build --no-sync pytest tests/native/test_native_runner_matrix.py --tb=short -q --timeout=900 -o log_cli=true --log-cli-level=INFO -W error::pytest.PytestUnraisableExceptionWarning --disable-warnings
) || fail "native runner matrix suite failed"

# --- 5. stop -----------------------------------------------------------------
if [[ "${NATIVE_MATRIX_KEEP_RUNNING:-0}" == "1" ]]; then
  log "step 5: skipped stop (NATIVE_MATRIX_KEEP_RUNNING=1)"
else
  log "step 5: farna-control stop"
  ns_stop_stack "${CLI}" || fail "stop could not confirm the launcher stopped"
  STARTED=0
fi

log "PASS: native runner matrix"
