#!/usr/bin/env bash
# FAR-3115 diagnostic: when the native release smoke / canary fails, capture who
# holds 127.0.0.1:8081 and under which HOME / data dir, so the next failure names
# the stack that owns the holder.
#
# Why this exists: `farna-control stop --data-dir <dir>` found 127.0.0.1:8081
# held by a python3 PID it could not reap, and that holder was NOT in the data
# dir's runtime manifest - so a DIFFERENT stack (another HOME and data dir)
# spawned it. This step runs only after a failure (`if: failure()` in the
# workflow) and gathers the holder's provenance.
#
# It is EVIDENCE, never a gate: `set +e` throughout and a final `exit 0`, so it
# cannot change how the job fails.
#
# SECRETS: a process environment can carry credentials (database URLs, API
# keys). This script never prints an environment VALUE unless its key is on the
# allowlist below; every other value is printed as `<redacted len=N>`. The
# allowlist holds only keys confirmed non-secret in the launcher source:
#   HOME, PWD                        - filesystem paths
#   FARNA_CONTROL_SUPERVISED_PARENT  - a PID (launcher/parent_liveness.py)
#   FARNA_CONTROL_DATA_DIR           - a filesystem path (launcher/env_contract.py)
set +e

# One definition for the Actions log-group terminator, so the literal is not
# duplicated five times (shell:S1192).
ENDGROUP='::endgroup::'

echo "::notice::FAR-3115 diagnostic: a previous step failed - capturing who holds 127.0.0.1:8081 and under which HOME/data dir. Evidence only; this step never fails the job."

ss_8081() { sudo -n ss -ltnp 2>/dev/null || ss -ltnp 2>/dev/null; }
lsof_8081() { sudo -n lsof -nP -iTCP:8081 -sTCP:LISTEN 2>/dev/null || lsof -nP -iTCP:8081 -sTCP:LISTEN 2>/dev/null; }

echo "::group::FAR-3115 listeners on 127.0.0.1:8081"
ss_8081 | grep -E '127\.0\.0\.1:8081|:8081[[:space:]]' || echo "(ss: no listener on 8081)"
lsof_8081 || echo "(lsof: no listener on 8081)"
echo "$ENDGROUP"

# Collect the holder PIDs into an array so every expansion is quoted (SC2086).
holder_pids=()
read -ra holder_pids <<< "$( { ss_8081 | grep -oE 'pid=[0-9]+' | cut -d= -f2; lsof_8081 | awk 'NR > 1 {print $2}'; } | grep -E '^[0-9]+$' | sort -u | tr '\n' ' ' )"

echo "::group::FAR-3115 holder process detail (pids: ${holder_pids[*]:-none resolved})"
python3 - "${holder_pids[@]}" <<'PY'
import os
import sys

# Only these keys may print their value; every other matched value is redacted.
# Each is confirmed non-secret in the launcher source (see the script header).
ALLOWLIST = frozenset(
    {
        "HOME",
        "PWD",
        "FARNA_CONTROL_SUPERVISED_PARENT",
        "FARNA_CONTROL_DATA_DIR",
    }
)
PREFIXES = (
    "HOME=",
    "FARNA_CONTROL_",
    "PWD=",
    "DATA_DIR=",
    "XDG_DATA_HOME=",
    "XDG_CONFIG_HOME=",
    "XDG_STATE_HOME=",
    "RUNNER_TEMP=",
)


def read(path: str) -> bytes | None:
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        return None


def render_env_entry(entry: str) -> str:
    """Render one env entry: the value only for allowlisted keys, else redacted."""
    key, sep, value = entry.partition("=")
    if not sep:
        return entry
    if key in ALLOWLIST:
        return f"{key}={value}"
    return f"{key}=<redacted len={len(value)}>"


def main() -> None:
    pids = [pid for pid in sys.argv[1:] if pid.isdigit()]
    if not pids:
        print("(no holder PID resolved from ss/lsof - nothing to inspect)")
    for pid in pids:
        print(f"== PID {pid}")
        cmdline = read(f"/proc/{pid}/cmdline")
        print("-- cmdline --")
        print("(unreadable)" if cmdline is None else cmdline.replace(b"\x00", b" ").decode("utf-8", "replace").strip())
        print("-- cwd --")
        try:
            print(os.readlink(f"/proc/{pid}/cwd"))
        except OSError as exc:
            print(f"(unreadable: {exc})")
        print("-- env (keys + redacted values; only allowlisted keys show a value) --")
        environ = read(f"/proc/{pid}/environ")
        if environ is None:
            print("(unreadable)")
        else:
            matched = [
                render_env_entry(entry.decode("utf-8", "replace"))
                for entry in environ.split(b"\x00")
                if entry and entry.decode("utf-8", "replace").startswith(PREFIXES)
            ]
            print("\n".join(matched) if matched else "(no matching variables)")
        print("-- stat + ppid chain (up to 8 hops) --")
        current = pid
        for hop in range(8):
            stat = read(f"/proc/{current}/stat")
            if stat is None:
                print(f"  hop {hop}: pid {current}: stat unreadable")
                break
            _head, sep, tail = stat.decode("utf-8", "replace").rpartition(") ")
            if not sep:
                print(f"  hop {hop}: pid {current}: unexpected stat format")
                break
            fields = tail.split()
            state = fields[0] if fields else "?"
            ppid = fields[1] if len(fields) > 1 else "?"
            starttime = fields[19] if len(fields) > 19 else "?"
            print(f"  hop {hop}: pid={current} state={state} ppid={ppid} starttime={starttime}")
            if not ppid.isdigit() or ppid == "0":
                break
            current = ppid
        print("-- status (VmRSS / Threads) --")
        status = read(f"/proc/{pid}/status")
        if status is None:
            print("(unreadable)")
        else:
            lines = [
                line
                for line in status.decode("utf-8", "replace").splitlines()
                if line.startswith(("VmRSS:", "Threads:"))
            ]
            print("\n".join(lines) if lines else "(no VmRSS/Threads lines)")


if __name__ == "__main__":
    main()
PY
echo "$ENDGROUP"

echo "::group::FAR-3115 runtime manifests (launcher data dirs this job used)"
dirs_file="$(mktemp)"
: > "${dirs_file}"
[[ -n "${DATA_DIR:-}" ]] && printf '%s\n' "${DATA_DIR}" >> "${dirs_file}"
# The launcher's manifest is runtime.json (supervisor.RUNTIME_FILENAME). The
# canary's N-1 leg installs a previous release under a separate HOME at
# ${RUNNER_TEMP}/n1-home, so its runtime.json is discovered from there (and from
# any other HOME under RUNNER_TEMP) rather than from a hardcoded data-dir path.
n1_home="${RUNNER_TEMP:-}/n1-home"
for root in "${RUNNER_TEMP:-}" "${n1_home}"; do
  [[ -n "${root}" && -d "${root}" ]] || continue
  find "${root}" -maxdepth 8 -name runtime.json -print 2>/dev/null | head -n 20 | while IFS= read -r manifest; do
    dirname "${manifest}"
  done >> "${dirs_file}"
done
for pid in "${holder_pids[@]}"; do
  holder_cwd="$(readlink "/proc/${pid}/cwd" 2>/dev/null)"
  if [[ -n "${holder_cwd}" && -f "${holder_cwd}/runtime.json" ]]; then
    printf '%s\n' "${holder_cwd}" >> "${dirs_file}"
  fi
done
sort -u "${dirs_file}" | while IFS= read -r d; do
  [[ -n "${d}" ]] || continue
  echo "== ${d}"
  if [[ -f "${d}/runtime.json" ]]; then
    head -c 2000 "${d}/runtime.json"; echo
    python3 - "${d}/runtime.json" <<'PY_JSON'
import json
import sys


def walk(node: object, path: str = "") -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            child = f"{path}.{key}" if path else str(key)
            if "pid" in str(key).lower() or "port" in str(key).lower():
                print(f"  {child} = {value}")
            elif isinstance(value, (dict, list)):
                walk(value, child)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            walk(value, f"{path}[{index}]")


try:
    with open(sys.argv[1], encoding="utf-8") as handle:
        walk(json.load(handle))
except (OSError, ValueError) as exc:
    print(f"(could not parse manifest: {exc})")
PY_JSON
  else
    echo "(no ${d}/runtime.json)"
  fi
done
rm -f "${dirs_file}"
echo "$ENDGROUP"

echo "::group::FAR-3115 python3 processes (a stack under another HOME is visible here)"
pgrep -af 'python3' || echo "(no python3 process)"
echo "$ENDGROUP"

echo "::group::FAR-3115 bundle-path processes"
pgrep -af '\.local/opt/farna-control' || echo "(no bundle-path process)"
echo "$ENDGROUP"

echo "::notice::FAR-3115 diagnostic complete: the 8081 holder, its HOME/data-dir env, its ppid chain and the runtime manifests are in the groups above."
exit 0
