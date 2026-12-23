#!/usr/bin/env bash
# native-stack-assertions.sh — FAR-2581 post-start stability assertions for a
# RUNNING native install (Linux bundle or macOS app). Shared by the Linux
# first-run gate (scripts/linux/native-firstrun-smoke.sh) and the macOS
# installer smoke (.github/workflows/macos-installer.yml) so both platforms
# assert the same thing.
#
# It is ALSO the shared native-install DRIVER library (FAR-3494): the Linux
# smokes source this file for the shared functions (install from the trusted
# checked-out installer, env scrub, detached start, bounded status/stop,
# diagnostics and workdir cleanup) and never duplicate them. Sourcing defines
# functions only; it runs the assertions below only when executed directly.
#
# Usage (assertions):
#   scripts/native-stack-assertions.sh <farna-control-cli> <scratch-dir> [<data-dir>]
#
# <farna-control-cli>  the installed CLI (Linux shim / macOS app executable)
# <scratch-dir>        writable dir for response bodies (holds no secrets
#                      beyond the throwaway smoke admin's token)
# <data-dir>           optional --data-dir passed to status / users add
#
# Why a settle window: a single /healthz probe right after boot PASSES while a
# crash-looping child (the FAR-2581 saq-system SAQ_AUTH_PASSWORD loop) is
# still under the supervisor's crash cap; the cap trips and degrades the whole
# stack a little later. Asserting after >= 180s catches that.
#
# Asserts, in order:
#   0. first boot reports /healthz/ready 200 within SMOKE_READY_TIMEOUT_SECONDS
#      (default 900; first boot runs initdb + all migrations)
#   a. SMOKE_SETTLE_SECONDS after that (default 180, min 180): `status --json` shows
#      api, postgres, redis, saq-runs and saq-system alive, stack not degraded
#   b. GET /healthz/ready answers 200 (and, when SMOKE_EXPECTED_VERSION is
#      set, its "version" equals it)
#   b2. GET /api/v1/setup/status reports requires_setup=true and
#      setup_allowed=true on this fresh install (zero human accounts, loopback
#      client, native launcher-composed first-run setup flag). Asserted BEFORE
#      the first admin is seeded below, because seeding one flips
#      requires_setup to false.
#   c. `users add <admin> --admin` succeeds and does not land in the orphan org
#   d. POST /api/v1/auth/login answers 200 with a JWT whose org_id is not the
#      nil-UUID orphan org
#   e. an authenticated GET /api/v1/pipelines answers 200
#
# Requires bash (3.2+ is fine), python3, curl, openssl. Bounded commands use
# GNU `timeout` when present (Linux/coreutils containers), else `gtimeout`
# (coreutils on macOS/Homebrew), else a python3 wrapper that kills the child
# on expiry and returns 124 - never an unbounded run while a mechanism exists.
# Exit 0 = all passed.

set -euo pipefail

# ===========================================================================
# Shared native-install driver (sourced by the Linux smokes; FAR-3494)
# ===========================================================================
# Sourcing sets shell options and the NS_* defaults and defines these helpers.
# Callers set NS_LOG_TAG (and optionally NS_DIAG_TAIL_LINES) before using
# them. Long-running commands run through ns_with_timeout (timeout -> gtimeout
# -> python3 wrapper; fails closed only when no bounded mechanism exists); the
# shared stop waits for every PID the stack reported and terminates only those
# still alive.

NS_LOG_TAG="${NS_LOG_TAG:-native}"
NS_DIAG_TAIL_LINES="${NS_DIAG_TAIL_LINES:-60}"
NS_RUN_LABEL_KEY="farna-control.run.id"

ns_log() { printf '[%s %s] %s\n' "${NS_LOG_TAG}" "$(date -u +%H:%M:%S)" "$*"; }

ns_with_timeout() {
  local seconds="$1"
  shift
  local rc=0
  if command -v timeout >/dev/null 2>&1; then
    timeout --kill-after=10 "${seconds}" "$@" || rc=$?
    return "${rc}"
  fi
  if command -v gtimeout >/dev/null 2>&1; then
    gtimeout --kill-after=10 "${seconds}" "$@" || rc=$?
    return "${rc}"
  fi
  if command -v python3 >/dev/null 2>&1; then
    # macOS hosts (including GitHub macOS runners) have no coreutils `timeout`.
    # This wrapper keeps the GNU semantics the callers rely on: the child runs
    # in its own process group, expiry sends SIGTERM then SIGKILL after 10s
    # (`--kill-after=10`), and expiry returns 124. It never runs unbounded.
    # The script is passed with -c (not stdin) so the child keeps the caller's
    # stdin untouched.
    local wrapper=""
    IFS= read -r -d '' wrapper <<'PY' || true
import os
import signal
import subprocess
import sys

seconds = float(sys.argv[1])
command = sys.argv[2:]
if not command:
    print("ns_with_timeout: no command given", file=sys.stderr)
    sys.exit(2)
try:
    child = subprocess.Popen(command, start_new_session=True)
except OSError as exc:
    print(f"ns_with_timeout: could not start {command[0]!r}: {exc}", file=sys.stderr)
    sys.exit(127)
try:
    status = child.wait(timeout=seconds)
except subprocess.TimeoutExpired:
    try:
        os.killpg(child.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        child.wait()
    sys.exit(124)
if status < 0:
    sys.exit(128 - status)
sys.exit(status)
PY
    python3 -c "${wrapper}" "${seconds}" "$@" || rc=$?
    return "${rc}"
  fi
  printf '[%s] ERROR: no timeout mechanism is available (need timeout, gtimeout or python3 on PATH) for bounded commands\n' "${NS_LOG_TAG}" >&2
  return 127
}

ns_users_add_with_password() {
  # Usage: ns_users_add_with_password <cli> <email> <password> <seconds>
  # Creates the first admin without putting the password on argv or in an
  # environment variable: the CLI's hidden double prompt (click getpass, which
  # FLUSHES buffered type-ahead) is driven through a real pty, answering only
  # after each prompt has been printed. The password arrives on this function's
  # stdin pipe and stays in memory. Exit code is the CLI's own.
  local cli="$1"
  local email="$2"
  local password="$3"
  local seconds="$4"
  local driver=""
  local output=""
  local rc=0
  driver=$(cat <<'PY'
import os
import pty
import select
import subprocess
import sys
import time

cli, email, seconds_text = sys.argv[1], sys.argv[2], sys.argv[3]
try:
    seconds = float(seconds_text)
except ValueError:
    print("ns_users_add_with_password: invalid timeout", file=sys.stderr)
    sys.exit(2)
lines = sys.stdin.read().splitlines()
if len(lines) < 2:
    print("ns_users_add_with_password: expected password and confirmation on stdin", file=sys.stderr)
    sys.exit(2)
password, confirmation = lines[0], lines[1]
master, slave = pty.openpty()
proc = subprocess.Popen(
    [cli, "users", "add", email, "--admin"],
    stdin=slave,
    stdout=slave,
    stderr=slave,
    close_fds=True,
    start_new_session=True,
)
os.close(slave)
buffer = b""
sent = 0
deadline = time.monotonic() + max(1.0, seconds - 5.0)
returncode = 1
try:
    while True:
        if time.monotonic() > deadline:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            print("ns_users_add_with_password: timed out waiting for the CLI prompts", file=sys.stderr)
            sys.exit(124)
        ready, _, _ = select.select([master], [], [], 0.2)
        if ready:
            try:
                chunk = os.read(master, 4096)
            except OSError:
                chunk = b""
            if chunk:
                sys.stdout.buffer.write(chunk)
                sys.stdout.buffer.flush()
                buffer += chunk
                lowered = buffer.lower()
                if sent == 0 and b"password:" in lowered:
                    os.write(master, (password + "\n").encode())
                    sent = 1
                elif sent == 1 and (b"repeat" in lowered or lowered.count(b"password:") >= 2):
                    os.write(master, (confirmation + "\n").encode())
                    sent = 2
            elif proc.poll() is not None:
                break
        elif proc.poll() is not None:
            break
    returncode = proc.wait(timeout=5)
finally:
    os.close(master)
    if proc.poll() is None:
        proc.kill()
        proc.wait()
sys.exit(returncode)
PY
)
  output="$(printf '%s\n%s\n' "${password}" "${password}" | ns_with_timeout "${seconds}" python3 -c "${driver}" "${cli}" "${email}" "${seconds}" 2>&1)" || rc=$?
  if [[ "${rc}" -ne 0 ]]; then
    printf '%s\n' "${output}" >&2
    return "${rc}"
  fi
  return 0
}

# The CLI's own detached handshake waits up to 300s
# (backend/src/farna/launcher/entry.py _DETACH_HANDSHAKE_TIMEOUT_SECONDS = 300.0)
# and a first boot runs initdb + every migration before signalling readiness.
# The outer bound must sit comfortably ABOVE the CLI's own handshake: a wrapper
# timeout below 300s would kill a legitimate first boot with exit 124 (the CLI
# reports its own stall diagnostic first when a boot genuinely hangs). The
# shared readiness wait in native_stack_assertions_main stays 900s.
NS_START_TIMEOUT_SECONDS="${NS_START_TIMEOUT_SECONDS:-360}"

ns_start_stack() {
  # Usage: ns_start_stack <cli> [<cwd>]
  # Starts the native stack detached, bounded ABOVE the CLI's 300s handshake.
  # When <cwd> is given, start runs from that directory (the FAR-2589
  # unwritable-cwd proof).
  local cli="$1"
  local start_cwd="${2:-}"
  if [[ -n "${start_cwd}" ]]; then
    ( cd -- "${start_cwd}" && ns_with_timeout "${NS_START_TIMEOUT_SECONDS}" "${cli}" start --detach )
  else
    ns_with_timeout "${NS_START_TIMEOUT_SECONDS}" "${cli}" start --detach
  fi
}

ns_scrub_install_env() {
  # Scrub provider/install overrides so a proof exercises the shipped defaults.
  unset XDG_DATA_HOME FARNA_CONTROL_INSTALL_ROOT FARNA_CONTROL_BIN_DIR FARNA_CONTROL_DATA_DIR \
    FARNA_CONTROL_MXC_EXECUTOR FARNA_CONTROL_DOCKER_HOST DOCKER_HOST \
    FARNA_CONTROL_MAX_LOCAL_CONCURRENCY RUNNER_CAPACITY_GATE_ENABLED \
    DATABASE_URL REDIS_URL SECRET_KEY FERNET_KEY \
    SAQ_AUTH_USERNAME SAQ_AUTH_PASSWORD
}

ns_dump_diagnostics() {
  if [[ -n "${CLI:-}" && -x "${CLI:-/nonexistent}" ]]; then
    printf '[%s] ---- diagnostics: farna-control status ----\n' "${NS_LOG_TAG}" >&2
    ns_with_timeout 30 "${CLI}" status 2>&1 | sed "s/^/[${NS_LOG_TAG}]   /" >&2 || true
  fi
  if [[ -n "${DATA_DIR:-}" && -d "${DATA_DIR}" ]]; then
    local f
    while IFS= read -r f; do
      printf '[%s] ---- tail %s ----\n' "${NS_LOG_TAG}" "${f}" >&2
      tail -n "${NS_DIAG_TAIL_LINES}" -- "${f}" 2>/dev/null | sed "s/^/[${NS_LOG_TAG}]   /" >&2 || true
    done < <(find "${DATA_DIR}" -maxdepth 3 -type f -name '*.log' 2>/dev/null)
  fi
  if command -v docker >/dev/null 2>&1; then
    printf '[%s] ---- docker containers labelled %s ----\n' "${NS_LOG_TAG}" "${NS_RUN_LABEL_KEY}" >&2
    ns_with_timeout 30 docker ps -a --filter "label=${NS_RUN_LABEL_KEY}" 2>&1 | sed "s/^/[${NS_LOG_TAG}]   /" >&2 || true
  fi
}

ns_fail() {
  printf '[%s] FAIL: %s\n' "${NS_LOG_TAG}" "$*" >&2
  ns_dump_diagnostics
  exit 1
}

NS_CLEANUP_TOKEN=""
NS_CLEANUP_PATH=""
NS_CLAIMED_WORKDIR=""

ns_claim_workdir() {
  # Create and claim a FRESH workdir for this run and record it in
  # NS_CLAIMED_WORKDIR. A caller-supplied path must not already exist (or be a
  # symlink), so a typo or attacker-controlled env value can never point
  # cleanup at an existing tree. ns_cleanup_workdir refuses to delete any
  # directory not carrying this run's ownership marker.
  local requested="${1:-}"
  local created=""
  if [[ -z "${requested}" ]]; then
    created="$(mktemp -d)" || return 1
  else
    if [[ -e "${requested}" || -L "${requested}" ]]; then
      printf '[%s] refusing pre-existing workdir: %s\n' "${NS_LOG_TAG}" "${requested}" >&2
      return 1
    fi
    mkdir -- "${requested}" || return 1
    created="${requested}"
  fi
  local resolved=""
  resolved="$(cd -- "${created}" 2>/dev/null && pwd -P)" || return 1
  local token=""
  token="$(openssl rand -hex 16 2>/dev/null)" || return 1
  [[ "${token}" =~ ^[0-9a-f]{32}$ ]] || return 1
  ( set -C; printf '%s\n' "${token}" > "${resolved}/.ns-workdir-owner" ) || return 1
  NS_CLEANUP_TOKEN="${token}"
  NS_CLEANUP_PATH="${resolved}"
  NS_CLAIMED_WORKDIR="${resolved}"
}

ns_cleanup_workdir() {
  # Remove ONLY the fresh workdir claimed by ns_claim_workdir in this process:
  # it holds config.env (SECRET_KEY, FERNET_KEY, DATABASE_ADMIN_URL) and the
  # admin database, so it must not be left behind, but an unclaimed or swapped
  # path must never be recursively deleted.
  local workdir="${1:-}"
  [[ -n "${workdir}" && -d "${workdir}" ]] || return 0
  if [[ -z "${NS_CLEANUP_TOKEN}" || -z "${NS_CLEANUP_PATH}" ]]; then
    printf '[%s] WARNING: refusing cleanup of unclaimed workdir %s\n' "${NS_LOG_TAG}" "${workdir}" >&2
    return 0
  fi
  local resolved=""
  resolved="$(cd -- "${workdir}" 2>/dev/null && pwd -P)" || {
    printf '[%s] WARNING: could not resolve workdir %s; not deleting\n' "${NS_LOG_TAG}" "${workdir}" >&2
    return 0
  }
  if [[ -z "${resolved}" || "${resolved}" == "/" || "${resolved}" != "${NS_CLEANUP_PATH}" ]]; then
    printf '[%s] WARNING: refusing cleanup of unclaimed workdir %s (claimed %s)\n' \
      "${NS_LOG_TAG}" "${workdir}" "${NS_CLEANUP_PATH}" >&2
    return 0
  fi
  local marker="${resolved}/.ns-workdir-owner"
  local recorded=""
  if [[ ! -f "${marker}" || -L "${marker}" ]]; then
    printf '[%s] WARNING: refusing cleanup of %s: ownership marker is missing\n' "${NS_LOG_TAG}" "${resolved}" >&2
    return 0
  fi
  IFS= read -r recorded < "${marker}" || recorded=""
  if [[ "${recorded}" != "${NS_CLEANUP_TOKEN}" ]]; then
    printf '[%s] WARNING: refusing cleanup of %s: ownership marker does not match this run\n' "${NS_LOG_TAG}" "${resolved}" >&2
    return 0
  fi
  if ! ( cd / && rm -rf -- "${resolved}" ); then
    printf '[%s] WARNING: failed to remove workdir %s\n' "${NS_LOG_TAG}" "${resolved}" >&2
    return 1
  fi
  NS_CLEANUP_TOKEN=""
  NS_CLEANUP_PATH=""
  # Read by the sourced callers (scripts/linux/native-runner-matrix.sh), which
  # the linter does not see when analysing this file standalone.
  # shellcheck disable=SC2034
  NS_CLAIMED_WORKDIR=""
}

ns_list_labelled_containers() {
  command -v docker >/dev/null 2>&1 || return 0
  ns_with_timeout 30 docker ps -aq --filter "label=${NS_RUN_LABEL_KEY}" 2>/dev/null || true
}

ns_remove_labelled_containers() {
  # Usage: ns_remove_labelled_containers [<baseline-ids>]
  # Removes workspace containers labelled for this run that were NOT present in
  # the caller's pre-run baseline, so another deployment sharing the Docker
  # engine keeps its workspaces. Returns non-zero when any non-baseline
  # labelled container remains. Safe when docker is absent.
  command -v docker >/dev/null 2>&1 || return 0
  local baseline="${1:-}"
  local id=""
  local all_ids=""
  local remaining_ids=""
  all_ids="$(ns_list_labelled_containers)"
  for id in ${all_ids}; do
    case $'\n'"${baseline}"$'\n' in
      *$'\n'"${id}"$'\n'*) continue ;;
    esac
    ns_with_timeout 60 docker rm -f "${id}" >/dev/null 2>&1 || true
  done
  remaining_ids="$(ns_list_labelled_containers)"
  for id in ${remaining_ids}; do
    case $'\n'"${baseline}"$'\n' in
      *$'\n'"${id}"$'\n'*) continue ;;
    esac
    return 1
  done
  return 0
}

ns_install_bundle() {
  # Usage: ns_install_bundle <trusted-installer> <tarball> <workdir>
  # The installer MUST be the trusted checked-out copy (repo scripts/install.sh),
  # never one extracted from the tarball being verified: the trust key lives in
  # the installer, so running a copy from the tarball would let a tampered
  # tarball carry its own trusted key.
  local installer="$1"
  local tarball="$2"
  local workdir="$3"
  [[ -f "${installer}" ]] || ns_fail "trusted installer not found at ${installer}"
  # FAR-2589: run the installer from a cwd the user cannot search (mode 0000,
  # entered before the chmod - the shape of `sudo -u` from another user's 0700
  # home): GNU find aborted there with "Failed to restore initial working
  # directory" until the installer stopped depending on its cwd. An enter-only
  # (0311) cwd does not reproduce it.
  local install_cwd="${workdir}/inaccessible-install-cwd"
  mkdir -p -- "${install_cwd}"
  ns_log "running trusted installer ${installer} from inaccessible (mode 0000) cwd ${install_cwd}"
  local install_rc=0
  ( cd -- "${install_cwd}" && chmod 0000 . && ns_with_timeout 600 bash "${installer}" --from-file "${tarball}" ) || install_rc=$?
  chmod 0755 -- "${install_cwd}"
  [[ "${install_rc}" -eq 0 ]] || ns_fail "install.sh --from-file (trusted ${installer}, cwd ${install_cwd}) exited ${install_rc}"
}

ns_process_command() {
  ps -p "$1" -o command= 2>/dev/null | sed 's/^[[:space:]]*//;s/[[:space:]]*$//' || true
}

ns_stop_stack() {
  # Usage: ns_stop_stack <cli>
  # Stops the launcher (bounded) and waits (bounded) for every PID the stack
  # reported, terminating only those still alive AND still carrying the command
  # line it had before stop (a reused PID is never signalled). Returns the stop
  # exit code.
  #
  # Reads `status --json` BEFORE `stop` (after `stop` the PIDs are gone). The
  # parse uses python3, which the bundle's minimal ubuntu:22.04 smoke image and
  # the macOS host both carry; jq is NOT installed in that smoke image, so a
  # jq parse silently yielded an empty PID list there. A status that genuinely
  # produced no output is tolerated with a warning (the bounded stop still
  # runs); a malformed status is NOT silently swallowed: it reports an error
  # and returns non-zero after still attempting the bounded stop.
  local cli="$1"
  if ! command -v ps >/dev/null 2>&1; then
    printf '[%s] ERROR: ps is required to verify stack process identity before signalling\n' "${NS_LOG_TAG}" >&2
    return 1
  fi
  local status_json="" pid="" remaining=0 stop_rc=0 parse_rc=0 pid_list=""
  local idx=0 expected="" now=""
  local pids=()
  local pid_cmds=()
  status_json="$(ns_with_timeout 30 "${cli}" status --json 2>/dev/null || true)"
  if [[ -z "${status_json}" ]]; then
    printf '[%s] WARNING: status --json produced no output before stop; the PID wait is skipped (the bounded stop below is still attempted)\n' "${NS_LOG_TAG}" >&2
  else
    pid_list="$(printf '%s' "${status_json}" | python3 -c '
import json
import sys

payload = json.load(sys.stdin)
pids = []
launcher = payload.get("launcher") or {}
if isinstance(launcher, dict) and isinstance(launcher.get("pid"), int):
    pids.append(str(launcher["pid"]))
for component in (payload.get("components") or {}).values():
    if not isinstance(component, dict):
        continue
    if isinstance(component.get("pid"), int):
        pids.append(str(component["pid"]))
    component_pids = component.get("pids")
    if isinstance(component_pids, dict):
        for child_pid in component_pids.values():
            if isinstance(child_pid, int):
                pids.append(str(child_pid))
print("\n".join(pids))
')" || parse_rc=$?
    if [[ "${parse_rc}" -ne 0 ]]; then
      printf '[%s] ERROR: status --json could not be parsed for stack PIDs (python3 exit %s); the PID wait is skipped\n' "${NS_LOG_TAG}" "${parse_rc}" >&2
    else
      while IFS= read -r pid; do
        if [[ "${pid}" =~ ^[0-9]+$ ]]; then
          pids+=("${pid}")
          pid_cmds+=("$(ns_process_command "${pid}")")
        fi
      done <<< "${pid_list}"
    fi
  fi
  ns_with_timeout 150 "${cli}" stop >/dev/null 2>&1 || stop_rc=$?
  if [[ "${#pids[@]}" -gt 0 ]]; then
    local _
    for _ in $(seq 1 30); do
      remaining=0
      idx=0
      for pid in ${pids[@]+"${pids[@]}"}; do
        expected="${pid_cmds[$idx]:-}"
        if [[ -n "${expected}" ]]; then
          now="$(ns_process_command "${pid}")"
          if [[ -n "${now}" && "${now}" == "${expected}" ]]; then
            remaining=1
          fi
        fi
        idx=$((idx + 1))
      done
      if [[ "${remaining}" -eq 0 ]]; then
        break
      fi
      sleep 1
    done
    if [[ "${remaining}" -ne 0 ]]; then
      idx=0
      for pid in ${pids[@]+"${pids[@]}"}; do
        expected="${pid_cmds[$idx]:-}"
        if [[ -n "${expected}" && "$(ns_process_command "${pid}")" == "${expected}" ]]; then
          kill -TERM "${pid}" 2>/dev/null || true
        fi
        idx=$((idx + 1))
      done
      sleep 2
      idx=0
      for pid in ${pids[@]+"${pids[@]}"}; do
        expected="${pid_cmds[$idx]:-}"
        if [[ -n "${expected}" && "$(ns_process_command "${pid}")" == "${expected}" ]]; then
          kill -KILL "${pid}" 2>/dev/null || true
        fi
        idx=$((idx + 1))
      done
    fi
  fi
  if [[ "${parse_rc}" -ne 0 ]]; then
    return "${parse_rc}"
  fi
  return "${stop_rc}"
}

# ===========================================================================
# Post-start assertions (run when this file is executed directly)
# ===========================================================================

native_stack_assertions_main() {
  ORPHAN_ORG_ID="00000000-0000-0000-0000-000000000000"
  ORPHAN_ORG_NAME="Orphan (unattributed errors)"
  MIN_SETTLE_SECONDS=180

  log() { printf '[assert %s] %s\n' "$(date -u +%H:%M:%S)" "$*"; }

  [[ $# -ge 2 && $# -le 3 ]] || { printf 'usage: %s <cli> <scratch-dir> [<data-dir>]\n' "$0" >&2; exit 2; }
  CLI="$1"
  SCRATCH="$2"
  DATA_DIR_ARGS=()
  if [[ $# -eq 3 ]]; then
    DATA_DIR_ARGS=(--data-dir "$3")
  fi
  [[ -x "${CLI}" ]] || { printf 'not an executable CLI: %s\n' "${CLI}" >&2; exit 2; }
  mkdir -p -- "${SCRATCH}"
  SETTLE="${SMOKE_SETTLE_SECONDS:-${MIN_SETTLE_SECONDS}}"
  [[ "${SETTLE}" =~ ^[0-9]+$ ]] || { printf 'SMOKE_SETTLE_SECONDS must be an integer\n' >&2; exit 2; }
  (( SETTLE >= MIN_SETTLE_SECONDS )) || { printf 'SMOKE_SETTLE_SECONDS must be >= %s\n' "${MIN_SETTLE_SECONDS}" >&2; exit 2; }

  fail() {
    printf '[assert] FAIL: %s\n' "$*" >&2
    printf '[assert] ---- diagnostics: status ----\n' >&2
    ns_with_timeout 30 "${CLI}" status ${DATA_DIR_ARGS[@]+"${DATA_DIR_ARGS[@]}"} 2>&1 | sed 's/^/[assert]   /' >&2 || true
    exit 1
  }

  # --- 0. first boot finishes: /healthz/ready answers 200 -----------------------
  # First boot runs initdb + every migration before the SAQ workers may start
  # (they are gated on migration head), and /healthz/ready only answers 200 once
  # the SAQ system worker's reconcile has run. On a slow host that takes
  # minutes, so the settle window below starts AFTER the stack first reports
  # ready: the crash-cap check is "still healthy >= SETTLE seconds after it came
  # up", not "healthy SETTLE seconds after start". A stack that never becomes
  # ready (the FAR-2581 saq-system crash loop) fails here.
  READY_TIMEOUT="${SMOKE_READY_TIMEOUT_SECONDS:-900}"
  [[ "${READY_TIMEOUT}" =~ ^[0-9]+$ ]] || { printf 'SMOKE_READY_TIMEOUT_SECONDS must be an integer\n' >&2; exit 2; }
  log "0: waiting up to ${READY_TIMEOUT}s for first boot to report /healthz/ready 200"
  ready_deadline=$(( $(date +%s) + READY_TIMEOUT ))
  first_ready=""
  while (( $(date +%s) < ready_deadline )); do
    boot_port="$(ns_with_timeout 30 "${CLI}" status ${DATA_DIR_ARGS[@]+"${DATA_DIR_ARGS[@]}"} --json 2>/dev/null \
      | python3 -c 'import json,sys; print((json.load(sys.stdin).get("components", {}).get("api") or {}).get("port") or "")' 2>/dev/null || true)"
    if [[ "${boot_port}" =~ ^[0-9]+$ ]] && \
      [[ "$(curl -s -o /dev/null -w '%{http_code}' --max-time 20 "http://127.0.0.1:${boot_port}/healthz/ready" 2>/dev/null || true)" == "200" ]]; then
      first_ready="$(date -u +%H:%M:%S)"
      break
    fi
    sleep 5
  done
  [[ -n "${first_ready}" ]] || fail "the stack never reported /healthz/ready 200 within ${READY_TIMEOUT}s"
  log "  first /healthz/ready 200 at ${first_ready}"

  # --- a. settle, then every component alive and not degraded -------------------
  log "a: settling ${SETTLE}s after first readiness before asserting component health"
  sleep "${SETTLE}"
  ns_with_timeout 30 "${CLI}" status ${DATA_DIR_ARGS[@]+"${DATA_DIR_ARGS[@]}"} --json > "${SCRATCH}/status.json" || fail "status --json exited non-zero"
  python3 - "${SCRATCH}/status.json" <<'PY' || fail "component health assertion failed (see above)"
import json
import sys

REQUIRED = ("api", "postgres", "redis", "saq-runs", "saq-system")
payload = json.load(open(sys.argv[1], encoding="utf-8"))
problems = []
if payload.get("degraded"):
    problems.append(f"stack is DEGRADED: {payload['degraded']}")
if payload.get("error"):
    problems.append(f"status error: {payload['error']}")
components = payload.get("components") or {}
for name in REQUIRED:
    component = components.get(name)
    if not isinstance(component, dict):
        problems.append(f"component {name} missing from status")
        continue
    print(f"[assert]   {name:<11} pid={component.get('pid')} port={component.get('port')} alive={component.get('alive')}")
    if not component.get("alive"):
        problems.append(f"component {name} not alive")
for problem in problems:
    print(f"[assert]   PROBLEM: {problem}", file=sys.stderr)
sys.exit(1 if problems else 0)
PY
  api_port="$(python3 -c 'import json,sys; print((json.load(open(sys.argv[1]))["components"].get("api") or {}).get("port") or "")' "${SCRATCH}/status.json")"
  [[ "${api_port}" =~ ^[0-9]+$ ]] || fail "could not read the api port from status (got '${api_port}')"
  BASE="http://127.0.0.1:${api_port}"

  # --- b. readiness ---------------------------------------------------------------
  log "b: GET ${BASE}/healthz/ready"
  ready_meta="$(curl -sS -o "${SCRATCH}/ready.json" -w '%{http_code} %{time_total}' --max-time 60 "${BASE}/healthz/ready")" || \
    fail "/healthz/ready request failed"
  ready_code="${ready_meta%% *}"
  log "  /healthz/ready -> ${ready_code} in ${ready_meta#* }s $(head -c 400 "${SCRATCH}/ready.json")"
  [[ "${ready_code}" == "200" ]] || fail "/healthz/ready answered ${ready_code}, expected 200"
  # FAR-2589: when the caller knows the build version, the running app must
  # report it (the macOS app reported "0.0.0-dev" while the Linux bundle carried
  # its VERSION stamp).
  if [[ -n "${SMOKE_EXPECTED_VERSION:-}" ]]; then
    reported_version="$(python3 -c 'import json,sys; v=json.load(open(sys.argv[1], encoding="utf-8")).get("version"); print(v if isinstance(v, str) else "")' "${SCRATCH}/ready.json" 2>/dev/null || true)"
    log "  /healthz/ready version=${reported_version:-<none>} expected=${SMOKE_EXPECTED_VERSION}"
    [[ "${reported_version}" == "${SMOKE_EXPECTED_VERSION}" ]] || \
      fail "/healthz/ready reports version '${reported_version}', expected the build version '${SMOKE_EXPECTED_VERSION}'"
  fi

  # --- b2. first-run setup is advertised on a fresh install ---------------------
  # A native single-user install boots with zero human accounts, and the bundled
  # launcher opts the browser setup screen in by composing
  # FARNA_CONTROL_FIRST_RUN_SETUP=1 into the config it writes. The SPA decides
  # whether to route the operator to /setup from this public flag. Assert it
  # BEFORE the first admin is seeded below: seeding a human account flips
  # requires_setup to false. A regression that closes the screen strands a fresh
  # install with no way in, which is exactly what this gate must catch.
  log "b2: GET ${BASE}/api/v1/setup/status (fresh install, no human account)"
  setup_code="$(curl -sS -o "${SCRATCH}/setup-status.json" -w '%{http_code}' --max-time 60 "${BASE}/api/v1/setup/status")" || \
    fail "/api/v1/setup/status request failed"
  log "  /api/v1/setup/status -> ${setup_code} $(head -c 400 "${SCRATCH}/setup-status.json")"
  [[ "${setup_code}" == "200" ]] || fail "/api/v1/setup/status answered ${setup_code}, expected 200"
  python3 - "${SCRATCH}/setup-status.json" <<'PY' || fail "the first-run setup screen is not advertised on a fresh install (requires_setup and setup_allowed must both be true)"
import json
import sys

payload = json.load(open(sys.argv[1], encoding="utf-8"))
problems = []
if payload.get("requires_setup") is not True:
    problems.append(f"requires_setup is {payload.get('requires_setup')!r}, expected true on a fresh install")
if payload.get("setup_allowed") is not True:
    problems.append(f"setup_allowed is {payload.get('setup_allowed')!r}, expected true for this loopback client with the bundled first-run flag on")
for problem in problems:
    print(f"[assert]   PROBLEM: {problem}", file=sys.stderr)
sys.exit(1 if problems else 0)
PY
  log "  requires_setup=true setup_allowed=true"

  # --- c. first admin -------------------------------------------------------------
  log "c: users add (first admin)"
  admin_email="smoke-admin@example.com"
  admin_password="$(openssl rand -hex 24)Aa1-"
  add_out="$(ns_with_timeout 60 "${CLI}" users add "${admin_email}" --admin --password "${admin_password}" ${DATA_DIR_ARGS[@]+"${DATA_DIR_ARGS[@]}"} 2>&1)" || \
    fail "users add exited non-zero: ${add_out}"
  log "  ${add_out}"
  [[ "${add_out}" != *"${ORPHAN_ORG_NAME}"* ]] || fail "the first admin landed in the orphan org: ${add_out}"
  [[ "${add_out}" == *"admin in organisation"* ]] || fail "users add did not report an admin membership: ${add_out}"

  # --- d. login -------------------------------------------------------------------
  log "d: POST ${BASE}/api/v1/auth/login"
  python3 -c 'import json,sys; print(json.dumps({"email": sys.argv[1], "password": sys.argv[2]}))' \
    "${admin_email}" "${admin_password}" > "${SCRATCH}/login-body.json"
  login_code="$(curl -sS -o "${SCRATCH}/login.json" -w '%{http_code}' --max-time 60 \
    -H 'Content-Type: application/json' --data-binary "@${SCRATCH}/login-body.json" "${BASE}/api/v1/auth/login")" || \
    fail "login request failed"
  rm -f -- "${SCRATCH}/login-body.json"
  log "  login -> ${login_code}"
  [[ "${login_code}" == "200" ]] || fail "login answered ${login_code}: $(head -c 400 "${SCRATCH}/login.json")"
  token_org="$(python3 - "${SCRATCH}/login.json" <<'PY'
import base64
import json
import sys

token = json.load(open(sys.argv[1], encoding="utf-8")).get("access_token") or ""
parts = token.split(".")
if len(parts) != 3:
    raise SystemExit("no JWT access_token in the login response")
body = parts[1] + "=" * (-len(parts[1]) % 4)
print(json.loads(base64.urlsafe_b64decode(body)).get("org_id") or "")
PY
  )" || fail "login response carried no usable access token"
  log "  token org_id=${token_org}"
  [[ -n "${token_org}" ]] || fail "access token has no org_id claim"
  [[ "${token_org}" != "${ORPHAN_ORG_ID}" ]] || fail "the admin's token is scoped to the orphan org"
  token="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["access_token"])' "${SCRATCH}/login.json")"

  # --- e. authenticated read ------------------------------------------------------
  log "e: GET ${BASE}/api/v1/pipelines (authenticated)"
  pipelines_code="$(curl -sS -o "${SCRATCH}/pipelines.json" -w '%{http_code}' --max-time 60 \
    -H "Authorization: Bearer ${token}" "${BASE}/api/v1/pipelines")" || fail "pipelines request failed"
  log "  /api/v1/pipelines -> ${pipelines_code}"
  [[ "${pipelines_code}" == "200" ]] || fail "authenticated GET answered ${pipelines_code}: $(head -c 400 "${SCRATCH}/pipelines.json")"

  log "PASS: stack stable, first admin can log in and read"
}

if [[ "${BASH_SOURCE[0]}" == "${0}" ]]; then
  native_stack_assertions_main "$@"
fi
