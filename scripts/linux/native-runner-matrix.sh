#!/usr/bin/env bash

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "${SCRIPT_DIR}/../.." && pwd)"
ASSERTIONS="${REPO_ROOT}/scripts/native-stack-assertions.sh"
[[ -f "${ASSERTIONS}" ]] || { printf 'missing %s (run from a checkout)\n' "${ASSERTIONS}" >&2; exit 2; }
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
for tool in python3 openssl curl tar gzip sha256sum jq bwrap ps uv; do
  command -v "${tool}" >/dev/null 2>&1 || { printf 'required tool missing: %s\n' "${tool}" >&2; exit 2; }
done
if [[ "${NATIVE_MATRIX_REQUIRE_DOCKER:-1}" == "1" ]]; then
  command -v docker >/dev/null 2>&1 || { printf 'required tool missing: docker (the native runner matrix requires a local Docker engine)\n' >&2; exit 2; }
fi

ns_claim_workdir "${NATIVE_MATRIX_WORKDIR:-}" || \
  { printf '[native-matrix] could not claim a fresh workdir (refusing pre-existing NATIVE_MATRIX_WORKDIR)\n' >&2; exit 2; }
WORKDIR="${NS_CLAIMED_WORKDIR}"
cd -- "${WORKDIR}"
export HOME="${WORKDIR}/home"
mkdir -p -- "${HOME}"
ns_scrub_install_env
unset SAQ_RUNS_WORKER_COUNT SAQ_RUNS_WORKER_INDEX
export SAQ_WORKER_CONCURRENCY=3
export SAQ_REENQUEUE_WINDOW=5
export SAQ_RUN_RETRIES=20

CLI="${HOME}/.local/bin/farna-control"
INSTALL_ROOT="${HOME}/.local/opt/farna-control"
DATA_DIR="${HOME}/.local/share/farna-control/data"
STARTED=0
ADMIN_EMAIL="matrix-admin@farna.test"
ADMIN_PASSWORD="$(openssl rand -hex 16)"
RUN_IDS_FILE="${WORKDIR}/matrix-run-ids"

cleanup() {
  local rc=$?
  local stop_failed=0
  trap - EXIT
  if [[ "${STARTED}" -eq 1 && "${NATIVE_MATRIX_KEEP_RUNNING:-0}" != "1" ]]; then
    if ! ns_stop_stack "${CLI}"; then
      printf '[native-matrix] ERROR: could not verify/stop every recorded stack process\n' >&2
      stop_failed=1
      if [ "${rc}" -eq 0 ]; then rc=1; fi
    fi
  fi
  if [[ "${NATIVE_MATRIX_KEEP_RUNNING:-0}" == "1" ]]; then
    printf '[native-matrix] NATIVE_MATRIX_KEEP_RUNNING=1: leaving the stack (if started) and workdir %s in place (debugging only)\n' "${WORKDIR}" >&2
  else
    if ! ns_remove_labelled_containers "${RUN_IDS_FILE}"; then
      printf '[native-matrix] ERROR: could not remove every workspace container created by this run\n' >&2
      if [ "${rc}" -eq 0 ]; then rc=1; fi
    fi
    if [[ "${stop_failed}" -ne 0 ]]; then
      printf '[native-matrix] ERROR: retaining workdir %s for diagnosis because the stack could not be verified stopped\n' "${WORKDIR}" >&2
    elif ! ns_cleanup_workdir "${WORKDIR}"; then
      if [ "${rc}" -eq 0 ]; then rc=1; fi
    fi
  fi
  unset ADMIN_PASSWORD FARNA_NATIVE_MATRIX_ADMIN_PASSWORD 2>/dev/null || true
  exit "${rc}"
}
trap cleanup EXIT

log "workdir=${WORKDIR} user=$(id -un) tarball=${TARBALL}"

log "step 1: install.sh --from-file (trusted ${TRUSTED_INSTALLER}; FAR-2589 inaccessible cwd)"
ns_install_bundle "${TRUSTED_INSTALLER}" "${TARBALL}" "${WORKDIR}"
[[ -x "${CLI}" ]] || fail "install did not create the shim ${CLI}"
[[ -d "${INSTALL_ROOT}" ]] || fail "install did not lay the bundle out at ${INSTALL_ROOT}"

log "step 2: farna-control start --detach"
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

log "step 3: farna-control users add"
ns_users_add_with_password "${CLI}" "${ADMIN_EMAIL}" "${ADMIN_PASSWORD}" 90 || fail "users add failed"

log "step 4: native runner matrix suite"
export FARNA_NATIVE_MATRIX_BASE_URL="${BASE}"
export FARNA_NATIVE_MATRIX_DATA_DIR="${DATA_DIR}"
export FARNA_NATIVE_MATRIX_INSTALL_ROOT="${INSTALL_ROOT}"
export FARNA_NATIVE_MATRIX_ADMIN_EMAIL="${ADMIN_EMAIL}"
export FARNA_NATIVE_MATRIX_ADMIN_PASSWORD="${ADMIN_PASSWORD}"
export FARNA_NATIVE_MATRIX_CLI="${CLI}"
export FARNA_NATIVE_MATRIX_RUN_IDS_FILE="${RUN_IDS_FILE}"
export FARNA_NATIVE_MATRIX_REQUIRED=1
(
  cd -- "${REPO_ROOT}/backend"
  uv run --no-build --no-sync pytest tests/native/test_native_runner_matrix.py --tb=short -q --timeout=900 -o log_cli=true --log-cli-level=INFO -W error::pytest.PytestUnraisableExceptionWarning --disable-warnings
) || fail "native runner matrix suite failed"

if [[ "${NATIVE_MATRIX_KEEP_RUNNING:-0}" == "1" ]]; then
  log "step 5: skipped stop (NATIVE_MATRIX_KEEP_RUNNING=1)"
else
  log "step 5: farna-control stop"
  ns_stop_stack "${CLI}" || fail "stop could not confirm the launcher stopped"
  STARTED=0
fi

log "PASS: native runner matrix"
