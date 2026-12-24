#!/usr/bin/env bash
# native-stack-assertions.sh — FAR-2581 post-start stability assertions for a
# RUNNING native install (Linux bundle or macOS app). Shared by the Linux
# first-run gate (scripts/linux/native-firstrun-smoke.sh) and the macOS
# installer smoke (.github/workflows/macos-installer.yml) so both platforms
# assert the same thing.
#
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

set -euo pipefail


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
        pass
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass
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
import signal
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
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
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
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()
if returncode < 0:
    returncode = 128 - returncode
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

NS_START_TIMEOUT_SECONDS="${NS_START_TIMEOUT_SECONDS:-360}"

ns_start_stack() {
  local cli="$1"
  local start_cwd="${2:-}"
  if [[ -n "${start_cwd}" ]]; then
    ( cd -- "${start_cwd}" && ns_with_timeout "${NS_START_TIMEOUT_SECONDS}" "${cli}" start --detach )
  else
    ns_with_timeout "${NS_START_TIMEOUT_SECONDS}" "${cli}" start --detach
  fi
}

ns_scrub_install_env() {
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
  local workdir="${1:-}"
  [[ -n "${workdir}" && -d "${workdir}" ]] || return 0
  if [[ -z "${NS_CLEANUP_TOKEN}" || -z "${NS_CLEANUP_PATH}" ]]; then
    printf '[%s] WARNING: refusing cleanup of unclaimed workdir %s\n' "${NS_LOG_TAG}" "${workdir}" >&2
    return 1
  fi
  local resolved=""
  resolved="$(cd -- "${workdir}" 2>/dev/null && pwd -P)" || {
    printf '[%s] WARNING: could not resolve workdir %s; not deleting\n' "${NS_LOG_TAG}" "${workdir}" >&2
    return 1
  }
  if [[ -z "${resolved}" || "${resolved}" == "/" || "${resolved}" != "${NS_CLEANUP_PATH}" ]]; then
    printf '[%s] WARNING: refusing cleanup of unclaimed workdir %s (claimed %s)\n' \
      "${NS_LOG_TAG}" "${workdir}" "${NS_CLEANUP_PATH}" >&2
    return 1
  fi
  local marker="${resolved}/.ns-workdir-owner"
  local recorded=""
  if [[ ! -f "${marker}" || -L "${marker}" ]]; then
    printf '[%s] WARNING: refusing cleanup of %s: ownership marker is missing\n' "${NS_LOG_TAG}" "${resolved}" >&2
    return 1
  fi
  IFS= read -r recorded < "${marker}" || recorded=""
  if [[ "${recorded}" != "${NS_CLEANUP_TOKEN}" ]]; then
    printf '[%s] WARNING: refusing cleanup of %s: ownership marker does not match this run\n' "${NS_LOG_TAG}" "${resolved}" >&2
    return 1
  fi
  if ! ( cd / && rm -rf -- "${resolved}" ); then
    printf '[%s] WARNING: failed to remove workdir %s\n' "${NS_LOG_TAG}" "${resolved}" >&2
    return 1
  fi
  NS_CLEANUP_TOKEN=""
  NS_CLEANUP_PATH=""
  # shellcheck disable=SC2034
  NS_CLAIMED_WORKDIR=""
}

ns_remove_labelled_containers() {
  command -v docker >/dev/null 2>&1 || return 0
  local ids_file="${1:-}"
  [[ -n "${ids_file}" && -f "${ids_file}" ]] || return 0
  local run_id=""
  local listing=""
  local container_id=""
  local failed=0
  while IFS= read -r run_id || [[ -n "${run_id}" ]]; do
    if [[ -z "${run_id}" ]]; then
      continue
    fi
    if ! [[ "${run_id}" =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]]; then
      failed=1
      continue
    fi
    if ! listing="$(ns_with_timeout 30 docker ps -aq --filter "label=${NS_RUN_LABEL_KEY}=${run_id}" 2>/dev/null)"; then
      failed=1
      continue
    fi
    for container_id in ${listing}; do
      if ! ns_with_timeout 60 docker rm -f "${container_id}" >/dev/null 2>&1; then
        failed=1
      fi
    done
  done < "${ids_file}"
  while IFS= read -r run_id || [[ -n "${run_id}" ]]; do
    if [[ -z "${run_id}" ]]; then
      continue
    fi
    if ! [[ "${run_id}" =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]]; then
      failed=1
      continue
    fi
    if ! listing="$(ns_with_timeout 30 docker ps -aq --filter "label=${NS_RUN_LABEL_KEY}=${run_id}" 2>/dev/null)"; then
      failed=1
      continue
    fi
    if [[ -n "${listing}" ]]; then
      failed=1
    fi
  done < "${ids_file}"
  return "${failed}"
}

ns_install_bundle() {
  local installer="$1"
  local tarball="$2"
  local workdir="$3"
  [[ -f "${installer}" ]] || ns_fail "trusted installer not found at ${installer}"
  local install_cwd="${workdir}/inaccessible-install-cwd"
  mkdir -p -- "${install_cwd}"
  ns_log "running trusted installer ${installer} from inaccessible (mode 0000) cwd ${install_cwd}"
  local install_rc=0
  ( cd -- "${install_cwd}" && chmod 0000 . && ns_with_timeout 600 bash "${installer}" --from-file "${tarball}" ) || install_rc=$?
  chmod 0755 -- "${install_cwd}"
  [[ "${install_rc}" -eq 0 ]] || ns_fail "install.sh --from-file (trusted ${installer}, cwd ${install_cwd}) exited ${install_rc}"
}

ns_process_command() {
  local raw=""
  local ps_rc=0
  raw="$(ps -p "$1" -o command= 2>/dev/null)" || ps_rc=$?
  if [[ "${ps_rc}" -ne 0 ]]; then
    if [[ "${ps_rc}" -ne 1 ]]; then
      return 1
    fi
    if [[ -d "/proc/$1" ]] || kill -0 "$1" 2>/dev/null; then
      return 1
    fi
    return 0
  fi
  printf '%s' "${raw}" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//' || return 1
  return 0
}

ns_stop_target_status() {
  local cmd=""
  cmd="$(ns_process_command "$1")" || return 2
  if [[ -n "${cmd}" && "${cmd}" == "$2" ]]; then
    return 0
  fi
  return 1
}

ns_descendant_pids() {
  local ps_table=""
  ps_table="$(ps -A -o pid=,ppid= 2>/dev/null)" || return 1
  printf '%s\n' "${ps_table}" | awk -v roots=" $* " '
    { pid[NR] = $1; ppid[NR] = $2; n = NR }
    END {
      m = split(roots, arr, " ")
      for (i = 1; i <= m; i++) if (arr[i] != "") known[arr[i]] = 1
      do {
        changed = 0
        for (i = 1; i <= n; i++) if (!(pid[i] in known) && (ppid[i] in known)) {
          known[pid[i]] = 1
          print pid[i]
          changed = 1
        }
      } while (changed)
    }' || return 1
  return 0
}

ns_stop_stack() {
  local cli="$1"
  if ! command -v ps >/dev/null 2>&1; then
    printf '[%s] ERROR: ps is required to verify stack process identity before signalling\n' "${NS_LOG_TAG}" >&2
    return 1
  fi
  local status_json="" pid="" remaining=0 stop_rc=0 parse_rc=0 pid_list="" verification_rc=0 inspect_failed=0
  local status_rc=0
  local idx=0 expected="" cmd="" status=0 seen=" "
  local pids=()
  local pid_cmds=()
  status_json="$(ns_with_timeout 30 "${cli}" status --json 2>/dev/null)" || status_rc=$?
  if [[ -z "${status_json}" ]]; then
    printf '[%s] ERROR: status --json produced no output or failed before stop (exit %s); cannot verify recorded stack processes (the bounded stop below is still attempted)\n' "${NS_LOG_TAG}" "${status_rc}" >&2
    verification_rc=1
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
          if ! cmd="$(ns_process_command "${pid}")"; then
            printf '[%s] ERROR: could not inspect recorded stack process %s\n' "${NS_LOG_TAG}" "${pid}" >&2
            inspect_failed=1
            cmd=""
          fi
          pid_cmds+=("${cmd}")
        fi
      done <<< "${pid_list}"
      if [[ "${#pids[@]}" -eq 0 ]]; then
        printf '[%s] ERROR: status --json reported no stack PIDs; cannot verify recorded stack processes (the bounded stop below is still attempted)\n' "${NS_LOG_TAG}" >&2
        verification_rc=1
      fi
    fi
  fi
  if [[ -n "${status_json}" && "${status_rc}" -ne 0 ]]; then
    printf '[%s] ERROR: status --json exited %s before stop; treating the recorded stack process list as unverified\n' "${NS_LOG_TAG}" "${status_rc}" >&2
    verification_rc=1
  fi
  if [[ "${#pids[@]}" -gt 0 ]]; then
    local launcher_pid="" data_dir="" parent="" launcher_check=""
    launcher_pid="$(printf '%s' "${status_json}" | python3 -c '
import json
import sys

launcher = json.load(sys.stdin).get("launcher") or {}
pid = launcher.get("pid") if isinstance(launcher, dict) else None
print(pid if isinstance(pid, int) else "")
' 2>/dev/null || true)"
    data_dir="$(printf '%s' "${status_json}" | python3 -c '
import json
import sys

data_dir = json.load(sys.stdin).get("data_dir")
print(data_dir if isinstance(data_dir, str) else "")
' 2>/dev/null || true)"
    if [[ -n "${launcher_pid}" && -n "${data_dir}" ]]; then
      launcher_check="$(python3 - "${launcher_pid}" "${data_dir}" <<'PY' 2>&1
import json
import sys
from pathlib import Path

pid = int(sys.argv[1])
data = Path(sys.argv[2])
lock = data.parent / (data.name + ".lock")
try:
    holder = json.loads(lock.read_text(encoding="utf-8"))
except (OSError, ValueError) as exc:
    print(f"launcher lock {lock} unreadable: {exc}")
    sys.exit(1)
if not isinstance(holder, dict) or holder.get("pid") != pid or not isinstance(holder.get("starttime"), int):
    print(f"launcher lock {lock} does not identify launcher pid {pid}")
    sys.exit(1)
try:
    raw = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    ticks = int(raw.rpartition(")")[2].split()[19])
except (OSError, ValueError, IndexError) as exc:
    print(f"cannot read launcher {pid} start time: {exc}")
    sys.exit(1)
if ticks != holder["starttime"]:
    print(f"launcher pid {pid} start time does not match the lock holder")
    sys.exit(1)
PY
)" || {
        printf '[%s] ERROR: launcher identity could not be verified: %s\n' "${NS_LOG_TAG}" "${launcher_check}" >&2
        verification_rc=1
      }
    else
      printf '[%s] ERROR: status --json did not identify a verifiable launcher pid\n' "${NS_LOG_TAG}" >&2
      verification_rc=1
    fi
    if [[ "${verification_rc}" -ne 0 ]]; then
      pids=()
      pid_cmds=()
    else
      local verified_pids=()
      local verified_cmds=()
      idx=0
      for pid in ${pids[@]+"${pids[@]}"}; do
        expected="${pid_cmds[$idx]:-}"
        idx=$((idx + 1))
        if [[ -z "${expected}" ]]; then
          continue
        fi
        case "${seen}" in *" ${pid} "*) continue ;; esac
        if [[ "${pid}" != "${launcher_pid}" ]]; then
          if ! parent="$(ps -p "${pid}" -o ppid= 2>/dev/null)"; then
            printf '[%s] ERROR: could not read the parent of recorded stack process %s\n' "${NS_LOG_TAG}" "${pid}" >&2
            inspect_failed=1
            continue
          fi
          parent="$(printf '%s' "${parent}" | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
          if [[ "${parent}" != "${launcher_pid}" ]]; then
            printf '[%s] ERROR: recorded stack process %s is not a child of launcher %s\n' "${NS_LOG_TAG}" "${pid}" "${launcher_pid}" >&2
            inspect_failed=1
            continue
          fi
        fi
        seen="${seen}${pid} "
        verified_pids+=("${pid}")
        verified_cmds+=("${expected}")
      done
      pids=()
      pid_cmds=()
      idx=0
      for pid in ${verified_pids[@]+"${verified_pids[@]}"}; do
        pids+=("${pid}")
        pid_cmds+=("${verified_cmds[$idx]:-}")
        idx=$((idx + 1))
      done
    fi
  fi
  if [[ "${#pids[@]}" -gt 0 ]]; then
    local desc=""
    if ! desc="$(ns_descendant_pids ${pids[@]+"${pids[@]}"})"; then
      printf '[%s] ERROR: could not enumerate descendant stack processes\n' "${NS_LOG_TAG}" >&2
      inspect_failed=1
      desc=""
    fi
    for pid in ${desc}; do
      if [[ "${pid}" =~ ^[0-9]+$ ]]; then
        case "${seen}" in *" ${pid} "*) continue ;; esac
        seen="${seen}${pid} "
        pids+=("${pid}")
        if ! cmd="$(ns_process_command "${pid}")"; then
          printf '[%s] ERROR: could not inspect descendant stack process %s\n' "${NS_LOG_TAG}" "${pid}" >&2
          inspect_failed=1
          cmd=""
        fi
        pid_cmds+=("${cmd}")
      fi
    done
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
          status=0
          ns_stop_target_status "${pid}" "${expected}" || status=$?
          if [[ "${status}" -eq 2 ]]; then
            printf '[%s] ERROR: could not inspect recorded stack process %s\n' "${NS_LOG_TAG}" "${pid}" >&2
            inspect_failed=1
            remaining=1
          elif [[ "${status}" -eq 0 ]]; then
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
      local desc2=""
      local live_roots=()
      idx=0
      for pid in ${pids[@]+"${pids[@]}"}; do
        expected="${pid_cmds[$idx]:-}"
        idx=$((idx + 1))
        if [[ -n "${expected}" ]]; then
          status=0
          ns_stop_target_status "${pid}" "${expected}" || status=$?
          if [[ "${status}" -eq 0 ]]; then
            live_roots+=("${pid}")
          fi
        fi
      done
      if [[ "${#live_roots[@]}" -gt 0 ]] && ! desc2="$(ns_descendant_pids ${live_roots[@]+"${live_roots[@]}"})"; then
        printf '[%s] ERROR: could not enumerate descendant stack processes\n' "${NS_LOG_TAG}" >&2
        inspect_failed=1
        desc2=""
      fi
      for pid in ${desc2}; do
        if [[ "${pid}" =~ ^[0-9]+$ ]]; then
          case "${seen}" in *" ${pid} "*) continue ;; esac
          seen="${seen}${pid} "
          pids+=("${pid}")
          if ! cmd="$(ns_process_command "${pid}")"; then
            printf '[%s] ERROR: could not inspect descendant stack process %s\n' "${NS_LOG_TAG}" "${pid}" >&2
            inspect_failed=1
            cmd=""
          fi
          pid_cmds+=("${cmd}")
        fi
      done
      idx=0
      for pid in ${pids[@]+"${pids[@]}"}; do
        expected="${pid_cmds[$idx]:-}"
        if [[ -n "${expected}" ]]; then
          status=0
          ns_stop_target_status "${pid}" "${expected}" || status=$?
          if [[ "${status}" -eq 2 ]]; then
            printf '[%s] ERROR: could not inspect recorded stack process %s\n' "${NS_LOG_TAG}" "${pid}" >&2
            inspect_failed=1
          elif [[ "${status}" -eq 0 ]]; then
            kill -TERM "${pid}" 2>/dev/null || true
          fi
        fi
        idx=$((idx + 1))
      done
      sleep 2
      idx=0
      for pid in ${pids[@]+"${pids[@]}"}; do
        expected="${pid_cmds[$idx]:-}"
        if [[ -n "${expected}" ]]; then
          status=0
          ns_stop_target_status "${pid}" "${expected}" || status=$?
          if [[ "${status}" -eq 2 ]]; then
            printf '[%s] ERROR: could not inspect recorded stack process %s\n' "${NS_LOG_TAG}" "${pid}" >&2
            inspect_failed=1
          elif [[ "${status}" -eq 0 ]]; then
            kill -KILL "${pid}" 2>/dev/null || true
          fi
        fi
        idx=$((idx + 1))
      done
      local survivor=0
      for _ in $(seq 1 10); do
        remaining=0
        survivor=0
        idx=0
        for pid in ${pids[@]+"${pids[@]}"}; do
          expected="${pid_cmds[$idx]:-}"
          if [[ -n "${expected}" ]]; then
            status=0
            ns_stop_target_status "${pid}" "${expected}" || status=$?
            if [[ "${status}" -eq 2 ]]; then
              printf '[%s] ERROR: could not inspect recorded stack process %s\n' "${NS_LOG_TAG}" "${pid}" >&2
              inspect_failed=1
              remaining=1
            elif [[ "${status}" -eq 0 ]]; then
              survivor=1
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
      if [[ "${survivor}" -ne 0 ]]; then
        printf '[%s] ERROR: a recorded stack process survived SIGKILL verification\n' "${NS_LOG_TAG}" >&2
      fi
    fi
  fi
  if [[ "${parse_rc}" -ne 0 ]]; then
    return "${parse_rc}"
  fi
  if [[ "${verification_rc}" -ne 0 ]]; then
    return 1
  fi
  if [[ "${inspect_failed}" -ne 0 ]]; then
    return 1
  fi
  if [[ "${remaining}" -ne 0 ]]; then
    return 1
  fi
  return "${stop_rc}"
}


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

  log "b: GET ${BASE}/healthz/ready"
  ready_meta="$(curl -sS -o "${SCRATCH}/ready.json" -w '%{http_code} %{time_total}' --max-time 60 "${BASE}/healthz/ready")" || \
    fail "/healthz/ready request failed"
  ready_code="${ready_meta%% *}"
  log "  /healthz/ready -> ${ready_code} in ${ready_meta#* }s $(head -c 400 "${SCRATCH}/ready.json")"
  [[ "${ready_code}" == "200" ]] || fail "/healthz/ready answered ${ready_code}, expected 200"
  if [[ -n "${SMOKE_EXPECTED_VERSION:-}" ]]; then
    reported_version="$(python3 -c 'import json,sys; v=json.load(open(sys.argv[1], encoding="utf-8")).get("version"); print(v if isinstance(v, str) else "")' "${SCRATCH}/ready.json" 2>/dev/null || true)"
    log "  /healthz/ready version=${reported_version:-<none>} expected=${SMOKE_EXPECTED_VERSION}"
    [[ "${reported_version}" == "${SMOKE_EXPECTED_VERSION}" ]] || \
      fail "/healthz/ready reports version '${reported_version}', expected the build version '${SMOKE_EXPECTED_VERSION}'"
  fi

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

  log "c: users add (first admin)"
  admin_email="smoke-admin@example.com"
  admin_password="$(openssl rand -hex 24)Aa1-"
  add_out="$(ns_with_timeout 60 "${CLI}" users add "${admin_email}" --admin --password "${admin_password}" ${DATA_DIR_ARGS[@]+"${DATA_DIR_ARGS[@]}"} 2>&1)" || \
    fail "users add exited non-zero: ${add_out}"
  log "  ${add_out}"
  [[ "${add_out}" != *"${ORPHAN_ORG_NAME}"* ]] || fail "the first admin landed in the orphan org: ${add_out}"
  [[ "${add_out}" == *"admin in organisation"* ]] || fail "users add did not report an admin membership: ${add_out}"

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
