#!/usr/bin/env bash
# verify-evidence-airgapped.sh - prove offline evidence verification with no network (FAR-2966).
#
# WHAT THIS PROVES
#   That an already-exported evidence pack verifies against a pre-published
#   Ed25519 public key while the verifying process has NO network at all - so
#   "offline verification" is an observation, not an assertion. It proves
#   integrity and authorship (and the embedded audit chain), NOT that the
#   recorded facts are true.
#
# HOW
#   The process is re-executed inside a fresh Linux network namespace that has
#   no interfaces and no routes (only a DOWN loopback), so every outbound
#   connect fails with no route. Before verifying, it attempts a real TCP
#   connect to a routable address and REQUIRES that attempt to fail; only then
#   does it run the real CLI:
#
#       farna-control evidence verify <pack.json> --public-key <key.pem>
#
#   (that signature is defined in backend/src/farna/cli/evidence.py -
#    @evidence.command("verify"), the `pack` argument plus the required
#    `--public-key` option. The command's exit code follows its verification
#    outcome: 0 verified, 1 tampered, 2 unchecked, 3 unsigned, 4 not verified;
#    a Click usage error also exits 2, before verification runs. This script
#    requires 0 and treats any other code as a failed run.)
#
# USAGE
#   scripts/verify-evidence-airgapped.sh <pack.json> <verification-key.pem>
#
#   Runbook: docs/offline-verifiable-evidence.md#air-gapped-verification-runbook
#
# REQUIREMENTS
#   Linux, bash, coreutils (sha256sum/shasum, awk, head), and ONE of:
#     * unprivileged user namespaces (unshare --map-root-user --net, i.e.
#       `unshare -rn`) - default;
#     * passwordless sudo (sudo -n unshare --net);
#     * a user-scoped systemd (systemd-run --user --property=PrivateNetwork=yes).
#   The CLI must be an INSTALLED `farna-control` on PATH (or set
#   FARNA_CONTROL_BIN). Do NOT use `uv run` for this: uv may resolve packages
#   over the network, which would defeat the point.
#
# SAFETY
#   Read-only with respect to its inputs: the pack and the key are only read.
#   The pack's SHA-256 is recorded before and after the run and must not change.
#   Safe to run repeatedly.
#
# EXIT CODES (the script's own; the CLI's outcome codes are collapsed to 1)
#   0  the pack verified with no network, and the pack was not modified
#   1  the pack did not verify, the network was reachable, or the pack changed
#   2  usage error
#   3  no usable isolation mechanism, or a prerequisite is missing
#   4  the farna-control CLI could not be found

set -Eeuo pipefail

#: A routable literal address, so the probe needs no DNS. Only reachability of
#: the prospect of connecting matters - nothing is sent.
#: These overrides exist ONLY so the proof logic can be exercised by the unit
#: tests without a live namespace; production and the runbook never set them.
PROBE_ADDRESS="${FARNA_AIRGAP_TEST_PROBE_ADDRESS:-1.1.1.1}"
PROBE_PORT="${FARNA_AIRGAP_TEST_PROBE_PORT:-443}"
PROBE_TIMEOUT_SECONDS="${FARNA_AIRGAP_TEST_PROBE_TIMEOUT:-5}"
#: The interfaces visible in THIS network namespace. /proc/net/dev is
#: per-namespace; /sys/class/net on an inherited /sys mount can still show the
#: host's interfaces inside an unprivileged namespace (the FAR-2966 defect this
#: replaced). The override is test-only, as above.
NET_DEV_FILE="${FARNA_AIRGAP_TEST_NET_DEV:-/proc/net/dev}"

usage() {
    cat <<'EOF'
usage: verify-evidence-airgapped.sh <pack.json> <verification-key.pem>

Verifies an exported evidence pack against a pre-published Ed25519 public key
inside a network namespace with no interfaces, after proving from inside that
no outbound connection is possible.

Environment:
  FARNA_CONTROL_BIN   the farna-control CLI to run (default: farna-control on PATH)

Exit codes:
  0 valid and unmodified | 1 did not verify / network present / pack changed
  2 usage | 3 isolation or prerequisite unavailable | 4 CLI not found
EOF
}

die() {
    local code="$1"
    shift
    printf 'FAIL: %s\n' "$*" >&2
    exit "$code"
}

# Resolve a path to an absolute one without requiring GNU readlink -f.
# Returns non-zero when the path cannot be resolved (caller decides how to report).
abspath() {
    local path="$1" resolved="" dir="" base=""
    if resolved="$(readlink -f -- "$path" 2>/dev/null)" && [[ -n "$resolved" ]]; then
        printf '%s\n' "$resolved"
        return 0
    fi
    dir="$(dirname -- "$path")"
    base="$(basename -- "$path")"
    ( cd -- "$dir" 2>/dev/null && printf '%s/%s\n' "$(pwd -P)" "$base" ) || return 1
}

# Print the lowercase hex SHA-256 of a file, using whichever tool is present.
file_sha256() {
    local path="$1"
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum -- "$path" | awk '{print $1}'
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$path" | awk '{print $1}'
    elif command -v openssl >/dev/null 2>&1; then
        openssl dgst -sha256 "$path" | awk '{print $NF}'
    else
        die 3 "no sha256 tool found (need sha256sum, shasum or openssl)"
    fi
}

# ---------------------------------------------------------------------------
# Network-absence proof (runs INSIDE the namespace)
# ---------------------------------------------------------------------------

# Attempt a real TCP connection to a routable address.
# Returns 0 when the connection SUCCEEDS (network present), non-zero when it fails.
tcp_probe() {
    local address="$1" port="$2" rc=0 probe_error=""

    if command -v python3 >/dev/null 2>&1; then
        PROBE_MECHANISM="python3 socket.create_connection"
        python3 - "$address" "$port" "$PROBE_TIMEOUT_SECONDS" <<'PY' || rc=$?
import socket
import sys

address = sys.argv[1]
port = int(sys.argv[2])
timeout = float(sys.argv[3])
try:
    socket.create_connection((address, port), timeout=timeout).close()
except OSError:
    raise SystemExit(1)
raise SystemExit(0)
PY
        return "$rc"
    fi

    if command -v curl >/dev/null 2>&1; then
        PROBE_MECHANISM="curl --connect-timeout"
        # We only care whether a TCP connection can be made; nothing is sent.
        # NOSONAR shell:S5332: the http:// scheme here is deliberate and safe.
        # This is a throwaway TCP-reachability probe to a hard-coded literal,
        # never an HTTP request, so no payload exists for TLS to protect. An
        # https:// probe would additionally need a TLS handshake, and a
        # handshake failure would masquerade as "no network" and hide a live
        # network - a false pass in the one direction this script must never
        # get wrong.
        curl --silent --show-error --connect-timeout "$PROBE_TIMEOUT_SECONDS" --max-time "$PROBE_TIMEOUT_SECONDS" "http://${address}:${port}/" >/dev/null 2>&1 || rc=$?  # NOSONAR shell:S5332
        if [[ "$rc" -eq 0 ]]; then
            return 0
        fi
        return 1
    fi

    # Last resort: bash's /dev/tcp. A build without net redirections reports
    # "No such file or directory", which must not be mistaken for "no network".
    PROBE_MECHANISM="bash /dev/tcp"
    if ( exec 3<>"/dev/tcp/${address}/${port}" ) 2>/dev/null; then
        return 0
    fi
    probe_error="$(
        { ( exec 3<>"/dev/tcp/${address}/${port}" ) 2>&1 1>/dev/null; } || true
    )"
    if [[ "$probe_error" == *"No such file or directory"* ]]; then
        die 3 "this bash was built without /dev/tcp networking, and neither python3 nor curl is available to probe with"
    fi
    # Any error other than a completed connection means no network.
    return 1
}

# Print the interface names visible in THIS network namespace, space separated.
# /proc/net/dev is per-network-namespace; /sys/class/net on an inherited /sys
# mount can still list the host's interfaces inside an unprivileged namespace
# (FAR-2966), which made the check fail on every normal host.
list_interfaces() {
    local file="$1" line name rendered=""
    while IFS= read -r line; do
        [[ "$line" == *:* ]] || continue
        name="${line%%:*}"
        name="${name//[[:space:]]/}"
        [[ -n "$name" ]] || continue
        rendered="${rendered}${rendered:+ }$name"
    done < "$file"
    printf '%s' "$rendered"
}

prove_no_network() {
    local interfaces=""

    interfaces="$(list_interfaces "$NET_DEV_FILE" 2>/dev/null || true)"
    if [[ -z "$interfaces" ]]; then
        printf 'interfaces: <cannot enumerate %s - relying on the TCP probe>\n' "$NET_DEV_FILE"
    else
        printf 'interfaces: %s\n' "$interfaces"
        if [[ "$interfaces" != "lo" ]]; then
            printf 'FAIL: the namespace still has a non-loopback interface: %s\n' "$interfaces" >&2
            return 1
        fi
    fi

    PROBE_MECHANISM=""
    if tcp_probe "$PROBE_ADDRESS" "$PROBE_PORT"; then
        printf 'FAIL: a TCP connection to %s:%s SUCCEEDED from inside the namespace - it is not isolated\n' \
            "$PROBE_ADDRESS" "$PROBE_PORT" >&2
        return 1
    fi
    printf 'network proof: TCP connect to %s:%s FAILED (%s) - no network\n' \
        "$PROBE_ADDRESS" "$PROBE_PORT" "$PROBE_MECHANISM"
}

# ---------------------------------------------------------------------------
# Inner mode: already inside the namespace
# ---------------------------------------------------------------------------

run_inner() {
    local pack="$1" key="$2" output="" status=0 first_line=""

    printf '\n== inside the network namespace ==\n'
    prove_no_network || return 1

    printf '\n== farna-control evidence verify ==\n'
    # The command signature is backend/src/farna/cli/evidence.py: verify PACK
    # --public-key <pem>. Its exit code follows the verification outcome (0
    # verified, 1 tampered, 2 unchecked, 3 unsigned, 4 not verified; a Click
    # usage error also exits 2 before verification); this script requires 0.
    output="$("$CLI" evidence verify "$pack" --public-key "$key" 2>&1)" && status=0 || status=$?
    printf '%s\n' "$output"

    # "INVALID" contains the substring "VALID", so match the first line exactly.
    first_line="$(printf '%s\n' "$output" | head -n 1)"
    if [[ "$status" -ne 0 ]]; then
        printf '\nFAIL: verification exited %d (expected 0)\n' "$status" >&2
        return 1
    fi
    if [[ "$first_line" != "VALID" ]]; then
        printf '\nFAIL: verification did not report VALID (first line was %q)\n' "$first_line" >&2
        return 1
    fi

    printf '\nOK: the pack verified against the pre-published key with no network.\n\n'
    return 0
}

# ---------------------------------------------------------------------------
# Isolation selection
# ---------------------------------------------------------------------------

#: Isolation command prefix, filled by select_isolation().
ISOLATE=()

try_isolation() {
    "$@" true >/dev/null 2>&1
}

select_isolation() {
    # `unshare` creates the user namespace first, so the flag order is cosmetic;
    # `--map-root-user --net` is the same mechanism as `unshare -rn`.
    if try_isolation unshare --map-root-user --net; then
        ISOLATE=(unshare --map-root-user --net --)
        ISOLATION_LABEL="unshare --map-root-user --net (unprivileged user namespace)"
        return 0
    fi
    if try_isolation sudo -n unshare --net; then
        ISOLATE=(sudo -n unshare --net --)
        ISOLATION_LABEL="sudo -n unshare --net (root)"
        return 0
    fi
    if try_isolation systemd-run --quiet --wait --pipe --user --property=PrivateNetwork=yes; then
        ISOLATE=(systemd-run --quiet --wait --pipe --user --property=PrivateNetwork=yes --)
        ISOLATION_LABEL="systemd-run --user --property=PrivateNetwork=yes"
        return 0
    fi
    return 1
}

# ---------------------------------------------------------------------------
# Outer mode: preflight, enter the namespace, verify the pack was not modified
# ---------------------------------------------------------------------------

SELF="$(abspath "${BASH_SOURCE[0]}")" || die 3 "cannot resolve this script's own path"

CLI="${FARNA_CONTROL_BIN:-}"
ISOLATION_LABEL=""

pack="${1:-}"
key="${2:-}"

if [[ "$pack" == "--inner" && "$#" -eq 3 ]]; then
    pack="${2:-}"
    key="${3:-}"
    CLI="${FARNA_CONTROL_BIN:-}"
    [[ -n "$CLI" ]] || die 4 "the inner process received no CLI (FARNA_CONTROL_BIN)"
    [[ -n "$pack" && -n "$key" ]] || { usage >&2; exit 2; }
    if ! run_inner "$pack" "$key"; then
        exit 1
    fi
    exit 0
fi

[[ -n "$pack" && -n "$key" ]] || { usage >&2; exit 2; }

[[ -f "$pack" && -r "$pack" ]] || die 3 "the evidence pack is not a readable file: $pack"
[[ -f "$key" && -r "$key" ]] || die 3 "the public key is not a readable file: $key"
pack="$(abspath "$pack")" || die 3 "cannot resolve the evidence pack path"
key="$(abspath "$key")" || die 3 "cannot resolve the public key path"

if [[ -z "$CLI" ]]; then
    CLI="$(command -v farna-control || true)"
fi
[[ -n "$CLI" ]] || die 4 "no farna-control CLI on PATH - pass FARNA_CONTROL_BIN, and do not use \`uv run\` (it may reach the network)"
if [[ "$CLI" != */* ]]; then
    CLI="$(command -v "$CLI" || true)"
fi
[[ -n "$CLI" && -x "$CLI" ]] || die 4 "the farna-control CLI is not an executable file: ${CLI:-<empty>}"

select_isolation || die 3 "no usable network isolation: need unprivileged user namespaces (unshare --map-root-user --net), passwordless sudo, or user systemd. Alternatives and their trade-offs are in the runbook."

command -v sha256sum >/dev/null 2>&1 \
    || command -v shasum >/dev/null 2>&1 \
    || command -v openssl >/dev/null 2>&1 \
    || die 3 "no sha256 tool found (need sha256sum, shasum or openssl)"

pack_sha_before="$(file_sha256 "$pack")"
key_sha_before="$(file_sha256 "$key")"
[[ -n "$pack_sha_before" ]] || die 1 "could not compute the evidence pack digest"
[[ -n "$key_sha_before" ]] || die 1 "could not compute the public key digest"

printf '== air-gapped evidence verification (FAR-2966) ==\n'
printf 'pack:      %s\n' "$pack"
printf 'key:       %s\n' "$key"
printf 'cli:       %s\n' "$CLI"
printf 'isolation: %s\n' "$ISOLATION_LABEL"
printf 'pack sha256 (before): %s\n' "$pack_sha_before"

inner_status=0
"${ISOLATE[@]}" env FARNA_CONTROL_BIN="$CLI" bash "$SELF" --inner "$pack" "$key" || inner_status=$?

pack_sha_after="$(file_sha256 "$pack")"
key_sha_after="$(file_sha256 "$key")"
[[ -n "$pack_sha_after" ]] || die 1 "could not recompute the evidence pack digest"
[[ -n "$key_sha_after" ]] || die 1 "could not recompute the public key digest"
printf 'pack sha256 (after):  %s\n' "$pack_sha_after"

if [[ "$pack_sha_before" != "$pack_sha_after" ]]; then
    die 1 "the evidence pack changed during verification (this must never happen)"
fi
if [[ "$key_sha_before" != "$key_sha_after" ]]; then
    die 1 "the public key changed during verification (this must never happen)"
fi
if [[ "$inner_status" -ne 0 ]]; then
    printf 'FAIL: air-gapped verification did not succeed (exit %d)\n' "$inner_status" >&2
    exit "$inner_status"
fi

printf '\nRESULT: valid, unmodified, and verified with no network.\n'
