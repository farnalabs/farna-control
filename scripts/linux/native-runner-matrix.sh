#!/usr/bin/env bash
# native-runner-matrix.sh — FAR-3494 native-install runner matrix proof.
#
# Usage (as a NON-ROOT user, on Linux, with a local Docker engine and bwrap):
#   scripts/linux/native-runner-matrix.sh <farna-control-X.Y.Z-linux-amd64.tar.gz>
#
# RELEASE_MANIFEST.json and RELEASE_MANIFEST.json.sig must sit beside the tarball:
# the install goes through the real `install.sh --from-file` path (signed manifest
# verified), exactly like native-firstrun-smoke.sh.
#
# What it does, each step failing loudly:
#   1. installs the real bundle into a FRESH home (install.sh --from-file)
#   2. boots it detached (`farna-control start --detach`) and waits for /healthz
#   3. seeds a fresh admin (`farna-control users add`)
#   4. runs the matrix suite (backend/tests/native/test_native_runner_matrix.py)
#      against the installed app:
#        - frozen/bundled MXC executor resolved from <install_root>/mxc/
#        - Matrix A: 4 concurrent local MXC nodes over 2 profiles under org cap 2
#          (plus the cap-absent semaphore behaviour)
#        - Matrix B: a seeded Bundled Runner (Docker) node, a mixed local+Docker
#          pair under cap 2, and the mixed pair binding at cap 1
#   5. stops the launcher
#
# Environment knobs:
#   NATIVE_MATRIX_WORKDIR        work dir (default: a fresh mktemp -d)
#   NATIVE_MATRIX_TEST_COMMAND   the command run from backend/ to execute the suite
#   NATIVE_MATRIX_REQUIRE_DOCKER 1 (default) refuses to run without a Docker CLI
#   NATIVE_MATRIX_KEEP_RUNNING   1 skips the final stop (debugging only)

set -euo pipefail

log() { printf '[native-matrix %s] %s\n' "$(date -u +%H:%M:%S)" "$*"; }
fail() {
  printf '[native-matrix] FAIL: %s\n' "$*" >&2
  dump_diagnostics
  exit 1
}

dump_diagnostics() {
  [[ -n "${CLI:-}" && -x "${CLI:-/nonexistent}" ]] || return 0
  printf '[native-matrix] ---- diagnostics: farna-control status ----\n' >&2
  "${CLI}" status 2>&1 | sed 's/^/[native-matrix]   /' >&2 || true
  if [[ -n "${DATA_DIR:-}" && -d "${DATA_DIR}" ]]; then
    local f
    while IFS= read -r -d '' f; do
      printf '[native-matrix] ---- tail %s ----\n' "${f}" >&2
      tail -n 60 -- "${f}" 2>/dev/null | sed 's/^/[native-matrix]   /' >&2 || true
    done < <(find "${DATA_DIR}" -maxdepth 3 -type f -name '*.log' -print0 2>/dev/null)
  fi
  if command -v docker >/dev/null 2>&1; then
    printf '[native-matrix] ---- docker containers labelled farna-control.run.id ----\n' >&2
    docker ps -a --filter "label=farna-control.run.id" 2>&1 | sed 's/^/[native-matrix]   /' >&2 || true
  fi
}

[[ $# -eq 1 ]] || { printf 'usage: %s <bundle.tar.gz>\n' "$0" >&2; exit 2; }
[[ "$(id -u)" -ne 0 ]] || { printf 'refusing to run as root\n' >&2; exit 2; }

REPO_ROOT="$(cd "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd)"
TARBALL="$(cd "$(dirname -- "$1")" && pwd)/$(basename -- "$1")"
[[ -f "${TARBALL}" ]] || { printf 'no such tarball: %s\n' "$1" >&2; exit 2; }
TARBALL_DIR="$(dirname -- "${TARBALL}")"
for required in RELEASE_MANIFEST.json RELEASE_MANIFEST.json.sig; do
  [[ -f "${TARBALL_DIR}/${required}" ]] || { printf 'missing %s beside the tarball\n' "${required}" >&2; exit 2; }
done
for tool in openssl curl tar gzip sha256sum jq bwrap; do
  command -v "${tool}" >/dev/null 2>&1 || { printf 'required tool missing: %s\n' "${tool}" >&2; exit 2; }
done
if [[ "${NATIVE_MATRIX_REQUIRE_DOCKER:-1}" == "1" ]]; then
  command -v docker >/dev/null 2>&1 || { printf 'required tool missing: docker (the native runner matrix requires a local Docker engine)\n' >&2; exit 2; }
fi

WORKDIR="${NATIVE_MATRIX_WORKDIR:-$(mktemp -d)}"
mkdir -p -- "${WORKDIR}"
cd -- "${WORKDIR}"
# A FRESH home: install root, bin dir and data dir all derive from it, so no
# earlier install, config.env or data dir on this machine can leak in.
export HOME="${WORKDIR}/home"
mkdir -p -- "${HOME}"
# Scrub provider/install overrides so the proof exercises the shipped defaults:
# the launcher discovers the local Docker engine itself, the MXC executor resolves
# from <install_root>/mxc/, and the org cap is whatever the test sets via the API.
unset XDG_DATA_HOME FARNA_CONTROL_INSTALL_ROOT FARNA_CONTROL_BIN_DIR FARNA_CONTROL_DATA_DIR \
  FARNA_CONTROL_MXC_EXECUTOR FARNA_CONTROL_DOCKER_HOST DOCKER_HOST \
  FARNA_CONTROL_MAX_LOCAL_CONCURRENCY RUNNER_CAPACITY_GATE_ENABLED \
  DATABASE_URL REDIS_URL SECRET_KEY FERNET_KEY \
  SAQ_AUTH_USERNAME SAQ_AUTH_PASSWORD
# Shorten the re-enqueue age window so that once the finished SAQ job record
# expires the next shipped dispatcher_reconcile tick (every 60s) can
# re-dispatch a capacity-parked run immediately. The finished job record's own
# 300s TTL still bounds recovery, exactly as it does in production.
export SAQ_REENQUEUE_WINDOW=5
export SAQ_RUN_RETRIES=20

CLI="${HOME}/.local/bin/farna-control"
DATA_DIR="${HOME}/.local/share/farna-control/data"
STARTED=0
ADMIN_EMAIL="matrix-admin@farna.test"
ADMIN_PASSWORD="$(openssl rand -hex 16)"

cleanup() {
  local rc=$?
  if [[ "${STARTED}" -eq 1 && "${NATIVE_MATRIX_KEEP_RUNNING:-0}" != "1" ]]; then
    local status_json="" pid="" remaining=0
    local pids=()
    status_json="$("${CLI}" status --json 2>/dev/null || true)"
    if [[ -n "${status_json}" ]]; then
      while IFS= read -r pid; do
        [[ "${pid}" =~ ^[0-9]+$ ]] && pids+=("${pid}")
      done < <(printf '%s' "${status_json}" | jq -r '(.launcher.pid // empty), (.components[]?.pid // empty)' 2>/dev/null || true)
    fi
    "${CLI}" stop >/dev/null 2>&1 || true
    # `stop` can return while the launcher or a child worker is still exiting;
    # wait (bounded) for every PID this stack reported so none outlives this
    # script, then terminate only those still alive by PID.
    if [[ "${#pids[@]}" -gt 0 ]]; then
      local _
      for _ in $(seq 1 30); do
        remaining=0
        for pid in "${pids[@]}"; do
          if kill -0 "${pid}" 2>/dev/null; then
            remaining=1
          fi
        done
        if [[ "${remaining}" -eq 0 ]]; then
          break
        fi
        sleep 1
      done
      if [[ "${remaining}" -ne 0 ]]; then
        for pid in "${pids[@]}"; do
          kill -TERM "${pid}" 2>/dev/null || true
        done
        sleep 2
        for pid in "${pids[@]}"; do
          kill -KILL "${pid}" 2>/dev/null || true
        done
      fi
    fi
  fi
  exit "${rc}"
}
trap cleanup EXIT

log "workdir=${WORKDIR} user=$(id -un) tarball=${TARBALL}"

# --- 1. install the real signed bundle ---------------------------------------
log "step 1: install.sh --from-file"
installer_dir="${WORKDIR}/installer"
mkdir -p -- "${installer_dir}"
tar -xzf "${TARBALL}" -C "${installer_dir}" --wildcards '*/install.sh'
installer="$(find "${installer_dir}" -name install.sh -type f | head -n 1)"
[[ -n "${installer}" ]] || fail "the tarball does not ship install.sh"
bash "${installer}" --from-file "${TARBALL}" || fail "install.sh --from-file exited non-zero"
[[ -x "${CLI}" ]] || fail "install did not create the shim ${CLI}"

# --- 2. start detached -------------------------------------------------------
log "step 2: farna-control start --detach"
"${CLI}" start --detach || fail "start --detach exited non-zero"
STARTED=1

api_port=""
for _ in $(seq 1 30); do
  api_port="$("${CLI}" status --json 2>/dev/null | jq -r '.api_port // empty' || true)"
  [[ -n "${api_port}" ]] && break
  sleep 2
done
[[ -n "${api_port}" ]] || fail "'farna-control status --json' published no api_port"
status_json="$("${CLI}" status --json)" || fail "status --json exited non-zero"
DATA_DIR="$(printf '%s' "${status_json}" | jq -r '.data_dir // empty')"
[[ -n "${DATA_DIR}" ]] || fail "'farna-control status --json' published no data_dir"
BASE="http://127.0.0.1:${api_port}"
curl -fsS --retry 30 --retry-connrefused --retry-max-time 60 "${BASE}/healthz" >/dev/null || fail "healthz did not answer 200"
log "stack ready api=${BASE} data_dir=${DATA_DIR} install_root=$(dirname "$(dirname "${CLI}")")/opt/farna-control"

# --- 3. seed an admin --------------------------------------------------------
log "step 3: farna-control users add"
"${CLI}" users add "${ADMIN_EMAIL}" --admin --password "${ADMIN_PASSWORD}" >/dev/null || fail "users add failed"

# --- 4. run the matrix suite against the installed app -----------------------
log "step 4: native runner matrix suite"
export FARNA_NATIVE_MATRIX_BASE_URL="${BASE}"
export FARNA_NATIVE_MATRIX_DATA_DIR="${DATA_DIR}"
export FARNA_NATIVE_MATRIX_INSTALL_ROOT="${HOME}/.local/opt/farna-control"
export FARNA_NATIVE_MATRIX_ADMIN_EMAIL="${ADMIN_EMAIL}"
export FARNA_NATIVE_MATRIX_ADMIN_PASSWORD="${ADMIN_PASSWORD}"
DEFAULT_TEST_COMMAND="uv run --no-build --no-sync pytest tests/native/test_native_runner_matrix.py --tb=short -q --timeout=900 -o log_cli=true --log-cli-level=INFO -W error::pytest.PytestUnraisableExceptionWarning --disable-warnings"
TEST_COMMAND="${NATIVE_MATRIX_TEST_COMMAND:-${DEFAULT_TEST_COMMAND}}"
(
  cd -- "${REPO_ROOT}/backend"
  # The command is an operator-supplied string (default: the documented pytest
  # invocation); eval is how a single env-provided command with flags is run.
  # shellcheck disable=SC2294
  eval "${TEST_COMMAND}"
) || fail "native runner matrix suite failed"

# --- 5. stop -----------------------------------------------------------------
if [[ "${NATIVE_MATRIX_KEEP_RUNNING:-0}" == "1" ]]; then
  log "step 5: skipped stop (NATIVE_MATRIX_KEEP_RUNNING=1)"
else
  log "step 5: farna-control stop"
  "${CLI}" stop || fail "stop could not confirm the launcher stopped"
  STARTED=0
fi

log "PASS: native runner matrix"
