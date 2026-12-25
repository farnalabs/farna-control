#!/usr/bin/env bash
#
# Farna Control native installer (Linux only) — single-install distribution, P1a.
# macOS arm64 uses scripts/macos/install.sh and the signed .dmg artifact.
# Spec: ADR 031 (single-install native distribution); this ticket: FAR-670.
#        + pre-upgrade upgrade path (FAR-672).
# macOS service/data seams are implemented separately in scripts/macos/; this
# Linux installer intentionally refuses Darwin rather than selecting the wrong
# artifact or implying that the Linux bundle is portable to macOS.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/farnalabs/farna-control/main/scripts/install.sh -o farna-control-install.sh
#   bash farna-control-install.sh [options]
#   ./install.sh [--force] [--from-file <tarball>] [--from-bundle <bundle-dir>] [--skip-backup]
#
# NOTE: download to a file and run it (as above) rather than streaming a
# download straight into a shell. install.sh verifies every download's sha256
# BEFORE executing anything, so the saved-file path is the one that actually
# enforces integrity; a streamed install skips that verification entirely.
#
# What it does:
#   1. Downloads the bundle release tarball for the detected architecture
#      (P1a: linux amd64/arm64) from GitHub Releases.
#   2. Verifies its sha256 against the release SHA256SUMS BEFORE extraction.
#   3. Lays it out under a user-writable install root:
#        ~/.local/opt/farna-control/versions/<version>/    (the extracted bundle)
#        ~/.local/opt/farna-control/current                (symlink -> versions/<version>)
#      The `current` symlink is the primitive reused by the upgrade machinery
#      (FAR-672): upgrades re-point it; nothing else is version-specific.
#   4. Writes a PATH shim at ~/.local/bin/farna-control pointing at current/launcher.
#   5. Writes ~/.local/opt/farna-control/env.sh with a safe PATH export and prints the
#      exact `source <path>` command; the installer never changes the caller's
#      current shell.
#
# Upgrade path (FAR-672, ADR 031 Decision 7 — the P1a upgrade = rerun this
# installer against an existing install):
#
#   1. When a populated bundled data dir exists, the installer ENFORCES a
#      pre-upgrade pg_dump via the OLD installation's bundled runtime
#      (python -m farna.launcher.upgrade): bundled pg_dump client, dump
#      written to a versioned snapshot dir inside the data dir, verified
#      non-empty. ANY dump failure aborts the whole installer — no binary
#      swap happens without a verified snapshot.
#      The dump is taken ONLY when a migration is actually pending against
#      the NEW bundle (the helper makes that decision, with --target-bundle
#      naming the new bundle): a re-run that installs nothing new is not an
#      upgrade and must not rotate the recovery points.
#      The dump needs the bundled Postgres REACHABLE, so run the installer
#      FIRST (while the launcher is running), then:
#   2. The installer REFUSES to perform the versioned-dir/current-symlink
#      swap while the data-dir lock is held (the live launcher holds it).
#      Stop the launcher ('farna-control stop'), then re-run this installer with
#      --skip-backup: the flag is THE loud, explicit acknowledgement that
#      the enforced dump already succeeded and must not be redone (the
#      stopped stack cannot be dumped).
#   3. The swap itself reuses the versioned dir + `current` symlink
#      primitive from step 3 above; the PATH shim never changes.
#
# Migrating from Docker Compose (pg_dump -> `farna-control restore`):
#   docker compose exec postgres pg_dump -U farna_control --clean --if-exists \
#            --no-owner --no-acl farna_control > farna-control-backup.sql
#   docker compose down
#   bash farna-control-install.sh     # fresh native install
#   farna-control restore <backup-dir> --data-dir <fresh-data-dir> --yes
#   (or restore the SQL directly: pg_restore-free plain SQL is replayed via
#   psql by the backup CLI). The compose cluster is alpine/musl and the
#   native one is glibc — the restore hard-warns on collation-version drift
#   (pg_collation versions) and prints reindexdb guidance (FAR-672).
#
# Bundle artifact layout (must stay in sync with .github/workflows/bundle-release.yml):
#   farna-control-<version>-linux-<arch>.tar.gz
#     └── farna-control-<version>-linux-<arch>/      (single top-level directory)
#         ├── VERSION                         (the release tag, e.g. bundle-v0.1.0)
#         ├── SHA256SUMS                      (sha256 over every shipped file)
#         ├── install.sh                      (this exact executable installer)
#         ├── launcher                        (native launcher wrapper)
#         ├── runtime/                        (python-build-standalone CPython tree)
#         ├── pg/                             (PostgreSQL server + client binaries)
#         ├── redis/                          (redis-server + redis-cli)
#         ├── backend/                        (backend src, .venv, pyproject.toml, uv.lock)
#         ├── mxc/                            (pinned MXC executor assets, LICENSE, SHA256SUMS, build-info.json)
#         └── frontend-dist/                  (built SPA static files)
#
# The installer also publishes the verified MXC tree at <install_root>/mxc/,
# the exact path the OS-sandbox executor resolver reads (FAR-3279/FAR-3318):
# <install_root>/mxc/lxc-exec. Ordering: the new tree is verified in a staging
# sibling BEFORE anything live changes, then swapped in immediately before the
# `current` symlink swap; if the `current` swap fails the previous MXC tree is
# restored. The two renames are not one atomic operation, so a process killed
# between them leaves `current` on the old version with the new mxc/ tree in
# place - re-running the installer re-publishes the matching tree and repairs
# the pair. A missing or tampered executor in a bundle that carries mxc/ (or
# declares it in its SHA256SUMS) fails the install closed before `current` is
# touched. A pre-MXC bundle without mxc/ still installs (provided its outer
# SHA256SUMS verifies at least one entry) and leaves any existing installed
# executor tree untouched (FAR-3501), matching the launcher upgrade.

set -euo pipefail

# --- leave the caller's working directory (FAR-2589) -------------------------
# The installer never needs its cwd, and GNU find (used below) aborts with
# "Failed to restore initial working directory" when started from a directory
# the user cannot search - e.g. `sudo -u <user>` run from another user's 0700
# home. Remember where we were invoked so every relative path the caller
# supplied still resolves against it - --from-file / --from-bundle, every
# FARNA_CONTROL_* path override (install root, bin dir, data dir,
# legacy roots and shims), XDG_DATA_HOME / XDG_STATE_HOME, HOME and TMPDIR -
# then move to "/", which every user can search. Nothing here writes into the
# cwd. Any NEW path override must go through absolute_from_invocation too
# (backend/tests/unit/scripts/test_install_unreadable_cwd.py enforces it).
INVOKED_FROM="${PWD:-}"
if [[ "${INVOKED_FROM}" != /* ]]; then
  # getcwd fails when a parent directory is unreadable; only a RELATIVE path
  # argument needs the value, and that case refuses loudly below.
  INVOKED_FROM="$(pwd 2>/dev/null || true)"
fi

absolute_from_invocation() {
  # absolute_from_invocation <path> - an absolute path is returned unchanged;
  # a relative one is anchored at the directory the installer was invoked from.
  local path="$1"
  case "${path}" in
    /*) printf '%s' "${path}" ;;
    *)
      if [[ "${INVOKED_FROM}" != /* ]]; then
        printf 'ERROR: cannot resolve the relative path %s: the current directory is not accessible. Pass an absolute path.\n' "${path}" >&2
        return 1
      fi
      printf '%s/%s' "${INVOKED_FROM%/}" "${path}"
      ;;
  esac
}

# HOME and TMPDIR feed every default below and mktemp; a relative value meant
# the invocation directory before the cd, so anchor it there and export it to
# the children (tee, mktemp, the pre-upgrade dump) too.
if [[ -n "${HOME:-}" && "${HOME}" != /* ]]; then
  HOME="$(absolute_from_invocation "${HOME}")"
  export HOME
fi
if [[ -n "${TMPDIR:-}" && "${TMPDIR}" != /* ]]; then
  TMPDIR="$(absolute_from_invocation "${TMPDIR}")"
  export TMPDIR
fi

cd /

REPO="farnalabs/farna-control"
RELEASES_LATEST_URL="https://github.com/${REPO}/releases/latest"
RELEASES_DOWNLOAD_URL="https://github.com/${REPO}/releases/download"

INSTALL_ROOT="$(absolute_from_invocation "${FARNA_CONTROL_INSTALL_ROOT:-${HOME}/.local/opt/farna-control}")"
BIN_DIR="$(absolute_from_invocation "${FARNA_CONTROL_BIN_DIR:-${HOME}/.local/bin}")"
MARKER_FILE="${INSTALL_ROOT}/.farna-control-native-install"

# Pre-rebrand (FAR-2571) locations. A machine that ran the installer before the
# rename has its bundle under this root and its shim at this path; both are
# migrated in preflight (see migrate_legacy_install) so an upgrade never leaves
# a half-migrated install behind.
LEGACY_INSTALL_ROOT="$(absolute_from_invocation "${FARNA_CONTROL_LEGACY_INSTALL_ROOT:-${HOME}/.local/opt/modulo}")"
LEGACY_USER_SHIM="$(absolute_from_invocation "${FARNA_CONTROL_LEGACY_USER_SHIM:-${BIN_DIR}/modulo}")"
# The pre-native system-wide shim: refused in preflight when unmanaged, renamed
# aside in finalise. One anchored value serves both (FAR-2589).
LEGACY_SYSTEM_SHIM="$(absolute_from_invocation "${FARNA_CONTROL_LEGACY_SHIM_PATH:-/usr/local/bin/modulo}")"

FORCE=0
FROM_FILE=""
FROM_BUNDLE=""
SKIP_BACKUP=0
# MXC tree publish state (see stage_mxc_tree / publish_mxc_tree / rollback_mxc_tree).
MXC_STAGED_TREE=""
MXC_BACKUP_TREE=""
MXC_PUBLISHED=0
MXC_TREE_ABSENT=0
# Opt-in post-install start (FAR-3029): never automatic; only when --start is
# passed. A start failure must NOT fail an otherwise-successful install.
START_AFTER_INSTALL=0
# Product-analytics opt-in (FAR-2741). The prompt is shown ONCE, during
# first-run setup, on an interactive terminal; it defaults to OFF and never
# blocks an unattended install. Declining writes nothing at all, so "no
# telemetry by default" stays true on every install.
NO_TELEMETRY_PROMPT=0
PRODUCT_ANALYTICS_ENDPOINT_URL="https://telemetry.farna.dev"
# Set to a non-empty multi-line string ONLY when the three settings should be
# persisted in config.env (an accepted opt-in, or values carried over from an
# earlier run). An empty value means "write none of them".
product_analytics_block=""

die() {
  printf 'ERROR: %b\n' "$*" >&2
  exit 1
}

info() {
  printf '%s\n' "$*"
}

usage() {
  cat <<'EOF'
Farna Control native installer (Linux, P1a)

Options:
  --force                  Replace an existing /usr/local/bin/modulo that this
                           installer did not create (it is renamed, not deleted).
  --from-file <tarball>    Install from a locally downloaded
                           farna-control-<version>-linux-<arch>.tar.gz instead of
                           downloading from GitHub Releases (offline installs;
                           the signed manifest and adjacent .sig are required).
  --from-bundle <dir>      Install from an extracted bundle directory that
                            contains VERSION and a verified internal SHA256SUMS.
                            The directory must be the bundle's own root; this
                            mode never downloads or guesses an adjacent file.

  --skip-backup            Skip the upgrade's ENFORCED pre-upgrade pg_dump
                           (upgrade-only). LOUD: pass this ONLY when a previous
                           installer run already produced the snapshot and the
                           bundled stack is stopped (the swap needs it stopped,
                           and a stopped stack cannot be dumped). The installer
                           prints the snapshot path it left behind.
  --no-telemetry-prompt    Do not ask the first-run product-analytics question;
                           take the default (OFF). Use this for scripted or
                           unattended installs. The prompt is also skipped
                           automatically when stdin is not a terminal.
  --start                  After a successful install, run `farna-control start
                           --detach` once so the UI URL is printed. Never
                           automatic; a start failure warns but does not fail
                           the install.
  --help                   Show this help.

Environment overrides:
  VERSION=<tag>            Install a specific bundle tag (default: latest release).
  FARNA_CONTROL_INSTALL_ROOT  Install root (default: ~/.local/opt/farna-control).
  FARNA_CONTROL_BIN_DIR       Shim directory (default: ~/.local/bin).
  FARNA_CONTROL_DATA_DIR      Bundled data dir (default: ~/.local/share/farna-control/data;
                              a pre-rename data dir is kept when it already exists).
  FARNA_CONTROL_LOCAL_WORKSPACE_DIR
                              Default host workspace folder for the built-in runner
                              (default: ~/.farna-control/workspace).

When running the downloaded script, pass options like:  bash farna-control-install.sh --force
EOF
}

# --- install transcript + support reference (FAR-2303) ----------------------
#
# A failed install is the most likely first experience for a new operator, and
# the terminal scrollback is gone by the time they ask for help. Everything the
# installer prints is mirrored into a private, size-capped log under
# ~/.local/state/farna-control/, and every failure path prints ONE delimited support
# block as its LAST output: the target being installed, the failing stage in
# plain words, the absolute log path, and a short support reference. The
# reference is also part of the log filename, so the block and the file can be
# matched without opening either.
#
# Logging is best-effort. If the state dir cannot be created or written the
# installer warns on stderr and continues exactly as before: no new failure
# mode, and no change to any exit code (requirement: exit codes stay as they
# are today).

MAX_INSTALL_LOGS=5
MAX_LOG_BYTES=1048576

STAGE="starting up (reading arguments)"
SUPPORT_REF=""
LOG_FILE=""
LOG_FIFO=""
LOG_FIFO_ERR=""
TEE_PID=""
TEE_PID_ERR=""
LOG_ACTIVE=0

support_ref() {
  # support_ref — 8 lowercase hex chars, stable for this run, embedded in the
  # log filename so a support block can be matched to its log at a glance.
  local ref=""
  if [[ -r /dev/urandom ]]; then
    ref="$(od -An -N4 -tx1 /dev/urandom 2>/dev/null | tr -d ' \n')" || ref=""
  fi
  if [[ ! "${ref}" =~ ^[0-9a-f]{8}$ ]]; then
    ref="$(printf '%08x' "$(( (RANDOM << 16 ^ RANDOM) & 0xffffffff ))")"
  fi
  printf '%s' "${ref}"
}

redact() {
  # redact <text> — strip credential-shaped content before it reaches the
  # terminal, the log, or the support block.
  #
  # This installer handles NO credentials today (public GitHub release URLs and
  # local paths only), so this is a defence-in-depth choke point: any future
  # value that could carry a token, password, signed-URL userinfo or
  # Authorization header must be passed through here before it is printed.
  # Redaction FAILS CLOSED — if the scrub cannot run, the value is withheld
  # rather than printed unredacted.
  local text="$1"
  if command -v sed >/dev/null 2>&1; then
    text="$(printf '%s' "${text}" | sed -E \
      -e 's#(://)[^/@[:space:]]+@#\1[redacted]@#g' \
      -e 's/(([Aa]uthorization|[Tt]oken|[Ss]ecret|[Pp]assword|[Pp]asswd|[Aa]pi[_-]?[Kk]ey|[Ss]ignature|[Cc]redential)[[:space:]]*[=:][[:space:]]*)(([Bb]earer|[Bb]asic|[Tt]oken)[[:space:]]+)?[^[:space:]"]+/\1[redacted]/g' \
      2>/dev/null)" || text="[withheld: redaction failed]"
  else
    text="[withheld: redaction unavailable]"
  fi
  printf '%s' "${text}"
}

stage() {
  # stage <plain-words> — record the phase the installer is in, so a failure
  # can name it. Also keeps the transcript bounded across long phases.
  STAGE="$1"
  trim_log
}

target_description() {
  # target_description — what is being installed, as far as it is known. The
  # support block must always answer this, even when the run died in preflight.
  if [[ -n "${VERSION_NUM:-}" ]]; then
    printf 'bundle-v%s (%s-%s)' "${VERSION_NUM}" "${OS:-unknown}" "${ARCH:-unknown}"
  elif [[ -n "${FROM_FILE:-}" ]]; then
    printf 'unversioned (offline install from %s)' "$(basename -- "${FROM_FILE}" 2>/dev/null || printf '%s' "${FROM_FILE}")"
  elif [[ -n "${VERSION:-}" ]] && [[ "${VERSION}" != "latest" ]]; then
    printf '%s' "${VERSION}"
  else
    printf 'latest (not yet resolved)'
  fi
}

trim_log() {
  # trim_log — cap the transcript, keeping the TAIL (the failure is the useful
  # part). Truncates IN PLACE: tee holds the log open in append mode, so
  # replacing the inode would silently orphan every later line.
  [[ -n "${LOG_FILE:-}" ]] || return 0
  [[ -f "${LOG_FILE}" ]] || return 0
  local size keep scratch
  size="$(wc -c < "${LOG_FILE}" 2>/dev/null)" || return 0
  [[ "${size}" =~ ^[0-9]+$ ]] || return 0
  (( size > MAX_LOG_BYTES )) || return 0
  keep=$(( MAX_LOG_BYTES - 96 ))
  (( keep > 0 )) || keep=0
  scratch="$(mktemp 2>/dev/null)" || return 0
  {
    printf '[log truncated: this transcript is capped at %s bytes; earlier output was discarded]\n' "${MAX_LOG_BYTES}"
    tail -c "${keep}" -- "${LOG_FILE}" 2>/dev/null || true
  } > "${scratch}" 2>/dev/null || { rm -f -- "${scratch}" 2>/dev/null; return 0; }
  cat -- "${scratch}" > "${LOG_FILE}" 2>/dev/null || true
  rm -f -- "${scratch}" 2>/dev/null || true
  chmod 600 -- "${LOG_FILE}" 2>/dev/null || true
}

prune_install_logs() {
  # prune_install_logs — keep only the newest (MAX_INSTALL_LOGS - 1) existing
  # transcripts; the run about to start becomes the Nth.
  local keep_existing stale
  keep_existing=$(( MAX_INSTALL_LOGS - 1 ))
  (( keep_existing >= 1 )) || keep_existing=1
  # shellcheck disable=SC2012  # log names are generated (timestamp + hex ref, no spaces); ls -1dt is the newest-first mtime primitive.
  while IFS= read -r stale; do
    [[ -n "${stale}" ]] || continue
    rm -f -- "${stale}" 2>/dev/null || true
  done < <(ls -1dt -- "${STATE_DIR}"/install-*.log 2>/dev/null | tail -n +"$(( keep_existing + 1 ))")
}

start_logging() {
  # start_logging — create the state dir + log, then mirror stdout and stderr
  # into the log through two tee processes.
  #
  # Two FIFOs, not one: stdout and stderr MUST stay separate streams (a caller
  # redirecting `2>/dev/null`, and the installer's own error assertions, depend
  # on it). Each tee keeps its own stream on the terminal and appends both to
  # the one log file. A FIFO (not a process substitution) is used so the tee
  # PIDs are known and can be waited on: without that wait the script can exit
  # before tee has flushed, losing exactly the tail that matters.
  SUPPORT_REF="$(support_ref)"
  STATE_DIR="$(absolute_from_invocation "${XDG_STATE_HOME:-${HOME}/.local/state}")/farna-control" || return 0
  if [[ ! -d "${STATE_DIR}" ]]; then
    if ! mkdir -p -- "${STATE_DIR}" 2>/dev/null; then
      printf 'WARNING: cannot create %s — the install transcript will not be saved.\n' "${STATE_DIR}" >&2
      return 0
    fi
    chmod 700 -- "${STATE_DIR}" 2>/dev/null || true
  fi
  prune_install_logs
  LOG_FILE="${STATE_DIR}/install-$(date -u +%Y%m%dT%H%M%SZ)-${SUPPORT_REF}.log"
  if ! : > "${LOG_FILE}" 2>/dev/null; then
    printf 'WARNING: cannot write %s — the install transcript will not be saved.\n' "${LOG_FILE}" >&2
    LOG_FILE=""
    return 0
  fi
  chmod 600 -- "${LOG_FILE}" 2>/dev/null || true
  LOG_FIFO="$(mktemp -u 2>/dev/null)" || { LOG_FIFO=""; LOG_FILE=""; return 0; }
  LOG_FIFO_ERR="$(mktemp -u 2>/dev/null)" || { LOG_FIFO=""; LOG_FIFO_ERR=""; LOG_FILE=""; return 0; }
  if ! mkfifo -- "${LOG_FIFO}" 2>/dev/null || ! mkfifo -- "${LOG_FIFO_ERR}" 2>/dev/null; then
    rm -f -- "${LOG_FIFO}" "${LOG_FIFO_ERR}" 2>/dev/null || true
    LOG_FIFO=""
    LOG_FIFO_ERR=""
    LOG_FILE=""
    return 0
  fi
  tee -a -- "${LOG_FILE}" < "${LOG_FIFO}" &
  TEE_PID=$!
  tee -a -- "${LOG_FILE}" < "${LOG_FIFO_ERR}" >&2 &
  TEE_PID_ERR=$!
  exec > "${LOG_FIFO}" 2> "${LOG_FIFO_ERR}"
  LOG_ACTIVE=1
}

stop_logging() {
  # stop_logging — close our ends of both FIFOs and wait for each tee to flush,
  # so the log file is complete before the process exits.
  [[ "${LOG_ACTIVE}" -eq 1 ]] || return 0
  LOG_ACTIVE=0
  exec 1>&- 2>&-
  if [[ -n "${TEE_PID}" ]]; then
    wait "${TEE_PID}" 2>/dev/null || true
  fi
  if [[ -n "${TEE_PID_ERR}" ]]; then
    wait "${TEE_PID_ERR}" 2>/dev/null || true
  fi
  rm -f -- "${LOG_FIFO}" "${LOG_FIFO_ERR}" 2>/dev/null || true
  LOG_FIFO=""
  LOG_FIFO_ERR=""
}

print_support_block() {
  # print_support_block — the delimited block every failure prints LAST.
  local target log_display
  target="$(target_description)"
  if [[ -n "${LOG_FILE}" ]]; then
    log_display="${LOG_FILE}"
  else
    log_display="(no log was created — the installer failed before it could start logging)"
  fi
  {
    printf '\n'
    printf -- '----- Farna Control install failed: support reference %s -----\n' "${SUPPORT_REF:-unknown}"
    printf '  Install target   : %s\n' "$(redact "${target}")"
    printf '  Failing stage    : %s\n' "$(redact "${STAGE}")"
    printf '  Install log      : %s\n' "$(redact "${log_display}")"
    printf '  Support reference: %s\n' "${SUPPORT_REF:-unknown}"
    printf '\n'
    printf 'Send this block AND the install log file above to Farna Control support so the\n'
    printf 'failure can be diagnosed: https://github.com/%s/issues\n' "${REPO}"
    printf -- '----- end of Farna Control install support block -----\n'
  } >&2
}

on_exit() {
  # on_exit — single EXIT path for every failure mode (die, a bare `exit 1`,
  # `set -e`, or a signal). The support block is the LAST thing printed.
  local rc=$?
  if [[ -n "${tmp:-}" ]]; then
    rm -rf -- "${tmp}" 2>/dev/null || true
    tmp=""
  fi
  if [[ -n "${MXC_STAGED_TREE:-}" ]]; then
    rm -rf -- "${MXC_STAGED_TREE}" 2>/dev/null || true
    MXC_STAGED_TREE=""
  fi
  if [[ "${rc}" -ne 0 ]]; then
    print_support_block || true
  fi
  stop_logging || true
  trim_log || true
  exit "${rc}"
}

trap on_exit EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

start_logging

fetch() {
  # fetch <url> <output-path> — curl with strict TLS, retries, and friendly
  # failure text (proxy / corporate TLS interception / offline alternative).
  local url="$1" out="$2" rc
  curl -fsSL --proto '=https' --tlsv1.2 --connect-timeout 15 --retry 3 --retry-delay 2 -o "$out" "$url" || {
    rc=$?
    printf 'ERROR: download failed (curl exit %s): %s\n' "$rc" "$url" >&2
    printf '\nTroubleshooting:\n' >&2
    printf '  - Behind a corporate proxy? Export HTTPS_PROXY and HTTP_PROXY (curl honours both).\n' >&2
    printf '  - Corporate TLS interception? curl may reject the interception CA\n' >&2
    printf '    (curl exit 60). Ask IT to trust the CA system-wide, or install from a file:\n' >&2
    printf '      install.sh --from-file /path/to/farna-control-<version>-linux-<arch>.tar.gz\n' >&2
    exit 1
  }
}

sha256_of() {
  # sha256_of <file> — print the digest, preferring sha256sum.
  local file="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$file" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$file" | awk '{print $1}'
  else
    die "no sha256 tool found (need sha256sum or shasum) — cannot verify the download"
  fi
}

verify_sums_in_dir() {
  # verify_sums_in_dir <dir> — verify every file listed in <dir>/SHA256SUMS.
  # A manifest with no verified entries (empty or blank-line-only) is rejected:
  # iterating zero lines must never succeed, or a malformed bundle would pass
  # with no file binding to the signed release (FAR-3501).
  # Validate every path component before invoking either checksum tool;
  # sha256sum --check follows symlinks named in the manifest.
  local dir="$1"
  local sum path actual artifact component current last_component
  local verified=0
  local -a components
  while IFS= read -r line || [[ -n "${line}" ]]; do
    [[ -z "${line}" ]] && continue
    sum="${line%%  *}"
    path="${line#*  }"
    [[ "${sum}" =~ ^[[:xdigit:]]{64}$ && "${path}" != "${line}" && -n "${path}" ]] || \
      die "bundle integrity check FAILED: malformed SHA256SUMS line '${line}'"
    # Native bundle checksum generators prefix every path with ./; remove
    # exactly one leading prefix before applying the path-safety validation.
    path="${path#./}"
    case "${path}" in
      *\\* | [[:alpha:]]:* | ../* | */../* | */.. | . | .. | /* | *// | */)
        die "bundle integrity check FAILED: unsafe artifact path '${path}'"
        ;;
      *)
        # Safe shape (a plain relative component chain); validated below.
        :
        ;;
    esac
    IFS='/' read -r -a components <<< "${path}"
    current="${dir}"
    last_component="${components[${#components[@]}-1]}"
    for component in "${components[@]}"; do
      [[ -n "${component}" && "${component}" != "." && "${component}" != ".." ]] || \
        die "bundle integrity check FAILED: unsafe artifact path '${path}'"
      current="${current}/${component}"
      if [[ "${component}" != "${last_component}" ]]; then
        [[ ! -L "${current}" && -d "${current}" ]] || \
          die "bundle integrity check FAILED: unsafe or missing artifact path '${path}'"
      fi
    done
    artifact="${current}"
    [[ -f "${artifact}" && ! -L "${artifact}" ]] || die "bundle integrity check FAILED: unsafe or missing artifact path '${path}'"
    actual="$(sha256_of "${artifact}")"
    [[ "${actual}" = "${sum}" ]] || die "bundle integrity check FAILED for ${path}: expected ${sum}, got ${actual}"
    verified=$((verified + 1))
  done < "${dir}/SHA256SUMS"
  [[ "${verified}" -gt 0 ]] || die \
    "malformed bundle: ${dir}/SHA256SUMS lists no entries to verify (refusing a bundle with no verified files)"
}

# The Linux MXC executor binary name (deploy/mxc/PIN.json platforms linux-x64
# and linux-arm64). install.sh verifies and publishes the bundled tree at the
# resolver's <install_root>/mxc/<executor> path.
MXC_EXECUTOR_NAME="lxc-exec"

bundle_declares_mxc() {
  # bundle_declares_mxc <bundle-dir> — whether the outer SHA256SUMS lists any
  # mxc/ artifact. A pre-MXC bundle has no mxc/ directory and declares none; a
  # bundle that declares mxc/ but lacks the directory is malformed.
  local dir="$1"
  grep -Eq '^[[:xdigit:]]{64}  (\./)?mxc/' "${dir}/SHA256SUMS"
}

verify_bundle_mxc() {
  # verify_bundle_mxc <bundle-dir> — a bundle carrying mxc/ must contain the
  # pinned MXC tree with its own SHA256SUMS intact; a missing/empty/tampered
  # executor fails the install closed before extraction is moved or `current`
  # is touched. A bundle with no mxc/ directory and no mxc/ entry in its outer
  # SHA256SUMS is a pre-MXC bundle and is accepted without an executor tree,
  # provided its outer SHA256SUMS verifies at least one entry (enforced by
  # verify_sums_in_dir).
  local dir="$1"
  local mxc_dir="${dir}/mxc"
  if [[ ! -e "${mxc_dir}" && ! -L "${mxc_dir}" ]]; then
    if bundle_declares_mxc "${dir}"; then
      die "malformed bundle: the MXC executor directory mxc/ is missing although the bundle SHA256SUMS declares it (expected the pinned linux ${MXC_EXECUTOR_NAME} under mxc/)"
    fi
    info "pre-MXC bundle: no mxc/ executor tree in ${dir} (skipping MXC verification)"
    return 0
  fi
  [[ -d "${mxc_dir}" && ! -L "${mxc_dir}" ]] || die \
    "malformed bundle: the MXC executor directory mxc/ is not a regular directory"
  [[ -f "${mxc_dir}/${MXC_EXECUTOR_NAME}" && ! -L "${mxc_dir}/${MXC_EXECUTOR_NAME}" ]] || die \
    "malformed bundle: the required MXC executor mxc/${MXC_EXECUTOR_NAME} is missing"
  [[ -x "${mxc_dir}/${MXC_EXECUTOR_NAME}" ]] || die \
    "malformed bundle: the MXC executor mxc/${MXC_EXECUTOR_NAME} is not executable (missing execute bit)"
  [[ -f "${mxc_dir}/LICENSE" && ! -L "${mxc_dir}/LICENSE" && -s "${mxc_dir}/LICENSE" ]] || die \
    "malformed bundle: the MXC licence mxc/LICENSE is missing or empty"
  [[ -f "${mxc_dir}/SHA256SUMS" && ! -L "${mxc_dir}/SHA256SUMS" ]] || die \
    "malformed bundle: the MXC integrity manifest mxc/SHA256SUMS is missing"
  verify_sums_in_dir "${mxc_dir}"
  info "MXC executor verified: ${mxc_dir}/${MXC_EXECUTOR_NAME}"
}

stage_mxc_tree() {
  # stage_mxc_tree <version-dir> — copy + verify the new bundle's MXC tree into
  # a staging sibling under the install root. Publishes NOTHING live: the
  # existing <install_root>/mxc/ and the `current` symlink are untouched until
  # publish_mxc_tree runs, so a failed verification aborts before any swap.
  local version_dir="$1"
  local source="${version_dir}/mxc"
  local staging="${INSTALL_ROOT}/.mxc.staging.$$"
  if [[ ! -e "${source}" && ! -L "${source}" ]]; then
    MXC_TREE_ABSENT=1
    info "pre-MXC bundle: no mxc/ executor tree to stage; leaving any existing executor tree untouched"
    return 0
  fi
  [[ -d "${source}" && ! -L "${source}" ]] || die "malformed bundle: mxc/ in ${version_dir} is not a regular directory"
  rm -rf -- "${staging}"
  mkdir -p -- "${staging}"
  MXC_STAGED_TREE="${staging}"
  if ! cp -a -- "${source}/." "${staging}/"; then
    rm -rf -- "${staging}"
    die "could not copy the MXC executor tree into ${staging}"
  fi
  # Verify the copied tree against its own SHA256SUMS before it can be published.
  if ! verify_sums_in_dir "${staging}"; then
    rm -rf -- "${staging}"
    die "staged MXC executor tree failed SHA256SUMS verification"
  fi
  if [[ ! -x "${staging}/${MXC_EXECUTOR_NAME}" ]]; then
    rm -rf -- "${staging}"
    die "staged MXC executor is missing or not executable: ${staging}/${MXC_EXECUTOR_NAME}"
  fi
  if [[ ! -s "${staging}/LICENSE" ]]; then
    rm -rf -- "${staging}"
    die "staged MXC licence is missing or empty: ${staging}/LICENSE"
  fi
  MXC_STAGED_TREE="${staging}"
}

publish_mxc_tree() {
  # publish_mxc_tree — swap the staged tree into <install_root>/mxc (the
  # resolver path), recording the previous tree as MXC_BACKUP_TREE so a failed
  # `current` swap can be rolled back. Must run AFTER stage_mxc_tree and
  # IMMEDIATELY BEFORE the `current` symlink swap; finalize_mxc_tree is called
  # once `current` points at the new bundle.
  local destination="${INSTALL_ROOT}/mxc"
  local staging="${MXC_STAGED_TREE:-}"
  if [[ "${MXC_TREE_ABSENT}" -eq 1 ]]; then
    info "pre-MXC bundle: leaving ${destination} untouched"
    return 0
  fi
  [[ -n "${staging}" ]] || die "internal error: no staged MXC tree to publish"
  if [[ -L "${destination}" ]]; then
    rm -rf -- "${staging}"
    MXC_STAGED_TREE=""
    die "refusing to replace ${destination}: it is a symlink; remove it and re-run"
  fi
  MXC_BACKUP_TREE=""
  if [[ -e "${destination}" ]]; then
    if [[ ! -d "${destination}" ]]; then
      rm -rf -- "${staging}"
      MXC_STAGED_TREE=""
      die "refusing to replace ${destination}: it is not a directory"
    fi
    MXC_BACKUP_TREE="${INSTALL_ROOT}/.mxc.previous.$$"
    rm -rf -- "${MXC_BACKUP_TREE}"
    if ! mv -- "${destination}" "${MXC_BACKUP_TREE}"; then
      rm -rf -- "${staging}"
      MXC_STAGED_TREE=""
      die "could not move the existing MXC tree aside: ${destination}"
    fi
  fi
  if ! mv -- "${staging}" "${destination}"; then
    if [[ -n "${MXC_BACKUP_TREE}" ]]; then
      mv -- "${MXC_BACKUP_TREE}" "${destination}" || true
      MXC_BACKUP_TREE=""
    fi
    rm -rf -- "${staging}"
    MXC_STAGED_TREE=""
    die "could not install the MXC executor tree into ${destination}"
  fi
  MXC_STAGED_TREE=""
  MXC_PUBLISHED=1
  info "installed MXC executor tree: ${destination}"
}

rollback_mxc_tree() {
  # rollback_mxc_tree — restore the pre-publish tree after a failed `current`
  # swap (or remove the newly published tree on a fresh install).
  local destination="${INSTALL_ROOT}/mxc"
  if [[ -n "${MXC_BACKUP_TREE:-}" ]]; then
    rm -rf -- "${destination}" 2>/dev/null || true
    mv -- "${MXC_BACKUP_TREE}" "${destination}" 2>/dev/null || true
    MXC_BACKUP_TREE=""
  elif [[ "${MXC_PUBLISHED}" -eq 1 ]]; then
    rm -rf -- "${destination}" 2>/dev/null || true
  fi
  MXC_PUBLISHED=0
}

finalize_mxc_tree() {
  # finalize_mxc_tree — discard the backup once `current` points at the new bundle.
  if [[ -n "${MXC_BACKUP_TREE:-}" ]]; then
    rm -rf -- "${MXC_BACKUP_TREE}"
    MXC_BACKUP_TREE=""
  fi
}

validate_legacy_shim_collision() {
  # Refuse an unmanaged legacy shim BEFORE downloads, extraction, or any install
  # root mutation. A dangling symlink is also a collision and must not be
  # silently replaced.
  local legacy_shim="${LEGACY_SYSTEM_SHIM}"
  if [[ -e "${legacy_shim}" || -L "${legacy_shim}" ]] && [[ ! -f "${MARKER_FILE}" ]] && [[ "${FORCE}" -ne 1 ]]; then
    die "found an existing ${legacy_shim} that this installer did not create.\\nRe-run with --force to rename it aside and let the native install take over, or remove it manually."
  fi
}

legacy_install_state() {
  # legacy_install_state — set LEGACY_HAVE_ROOT / LEGACY_HAVE_SHIM (0 or 1).
  LEGACY_HAVE_ROOT=0
  LEGACY_HAVE_SHIM=0
  if [[ -e "${LEGACY_INSTALL_ROOT}" ]]; then
    LEGACY_HAVE_ROOT=1
  fi
  if [[ -e "${LEGACY_USER_SHIM}" || -L "${LEGACY_USER_SHIM}" ]]; then
    LEGACY_HAVE_SHIM=1
  fi
}

validate_legacy_install() {
  # FAR-2571: the rebrand renamed the user install root and the PATH shim. A
  # machine that ran the PRE-rebrand installer still has its bundle under
  # ${LEGACY_INSTALL_ROOT} and its shim at ${LEGACY_USER_SHIM}. This is the
  # READ-ONLY half: it refuses the ambiguous cases before anything is
  # downloaded or mutated. The mutation itself is apply_legacy_install_migration,
  # which runs only after the new bundle has been verified, so a failed download
  # leaves the existing install completely untouched.
  legacy_install_state
  if [[ "${LEGACY_HAVE_ROOT}" -eq 0 && "${LEGACY_HAVE_SHIM}" -eq 0 ]]; then
    return 0
  fi
  # An explicit install root that IS the legacy path needs no migration.
  if [[ "${INSTALL_ROOT}" = "${LEGACY_INSTALL_ROOT}" ]]; then
    return 0
  fi
  if [[ -e "${INSTALL_ROOT}" ]]; then
    die "found BOTH a pre-rebrand install at ${LEGACY_INSTALL_ROOT} and an install at ${INSTALL_ROOT}.\\nRefusing to guess which one is live: remove the unused install (or set FARNA_CONTROL_INSTALL_ROOT to the one to keep) and re-run."
  fi
  # A running pre-rebrand launcher keeps its bundle open and holds the data-dir
  # lock; renaming the root underneath it would break the live process.
  local holder_pid=""
  if holder_pid="$(lock_holder_pid)" && [[ -n "${holder_pid}" && -d "/proc/${holder_pid}" ]]; then
    # Name a stop command the operator actually has: the legacy shim when it
    # is still present, otherwise the old bundle's own launcher.
    local stop_hint="${LEGACY_USER_SHIM}"
    if [[ "${LEGACY_HAVE_SHIM}" -eq 0 ]]; then
      stop_hint="${LEGACY_INSTALL_ROOT}/current/launcher"
    fi
    die "a pre-rebrand install at ${LEGACY_INSTALL_ROOT} is still running (holder PID ${holder_pid}).\nA RUNNING pre-rebrand install cannot be migrated in place: the root rename needs it stopped, while the installer's enforced dump needs a live stack. Take an out-of-band database backup first (see docs/operations/backup.md; a --data-dir backup cannot run while the launcher is live, so use its --db-url/pg_dump form), then:\n  1) ${stop_hint} stop\n  2) bash <this installer> --skip-backup\n--skip-backup is the explicit acknowledgement that the out-of-band backup above is the authoritative snapshot (a stopped stack cannot be dumped)."
  fi
}

apply_legacy_install_migration() {
  # FAR-2571: migrate the unambiguous pre-rebrand install by RENAMING it into
  # place. Called only after the new bundle is downloaded and verified, and
  # BEFORE the pre-upgrade dump guard, so the dump still reads the OLD
  # (migrated) install's bundled runtime and the swap keeps its snapshot.
  legacy_install_state
  if [[ "${LEGACY_HAVE_ROOT}" -eq 0 && "${LEGACY_HAVE_SHIM}" -eq 0 ]]; then
    return 0
  fi
  if [[ "${INSTALL_ROOT}" = "${LEGACY_INSTALL_ROOT}" ]]; then
    return 0
  fi
  if [[ "${LEGACY_HAVE_ROOT}" -eq 1 ]]; then
    info "migrating the pre-rebrand install root: ${LEGACY_INSTALL_ROOT} -> ${INSTALL_ROOT}"
    mv -- "${LEGACY_INSTALL_ROOT}" "${INSTALL_ROOT}" || die "could not move ${LEGACY_INSTALL_ROOT} to ${INSTALL_ROOT} — move it manually and re-run"
    if [[ -f "${INSTALL_ROOT}/.modulo-native-install" ]]; then
      mv -- "${INSTALL_ROOT}/.modulo-native-install" "${MARKER_FILE}" || die "could not rename the install marker in ${INSTALL_ROOT}"
    fi
  fi
  if [[ "${LEGACY_HAVE_SHIM}" -eq 1 ]]; then
    # Only remove the shim when it actually targets the pre-rebrand install root.
    # An unrelated user-owned 'modulo' binary at this path must never be deleted.
    local shim_target=""
    if [[ -L "${LEGACY_USER_SHIM}" ]]; then
      shim_target="$(readlink -- "${LEGACY_USER_SHIM}" 2>/dev/null || true)"
    elif [[ -f "${LEGACY_USER_SHIM}" ]]; then
      shim_target="$(cat -- "${LEGACY_USER_SHIM}" 2>/dev/null || true)"
    fi
    if [[ "${shim_target}" == *"${LEGACY_INSTALL_ROOT}"* ]]; then
      info "removing the pre-rebrand PATH shim: ${LEGACY_USER_SHIM}"
      rm -f -- "${LEGACY_USER_SHIM}" || die "could not remove ${LEGACY_USER_SHIM} — remove it manually and re-run"
    else
      info "leaving ${LEGACY_USER_SHIM} in place: it does not target the pre-rebrand install root ${LEGACY_INSTALL_ROOT} (looks user-owned, not a stale shim)"
    fi
  fi
}

# --- upgrade machinery (FAR-672) --------------------------------------------

# A relative override is anchored at the invocation directory: the installer
# has already left it (FAR-2589).
if [[ -n "${FARNA_CONTROL_DATA_DIR:-}" ]]; then
  DATA_DIR="$(absolute_from_invocation "${FARNA_CONTROL_DATA_DIR}")"
elif [[ "$(uname -s)" = "Darwin" && -z "${XDG_DATA_HOME:-}" ]]; then
  DATA_DIR="${HOME}/Library/Application Support/Modulo/data"
else
  # Mirror the launcher's single data-dir resolver (farna.launcher.platform):
  # a pre-rename install keeps its data under the legacy root; a fresh install
  # uses the farna-control root. Nothing is moved, renamed or deleted (FAR-3046).
  _data_root="$(absolute_from_invocation "${XDG_DATA_HOME:-${HOME}/.local/share}")"
  if [[ -d "${_data_root}/farna-control/data" || ! -d "${_data_root}/modulo/data" ]]; then
    DATA_DIR="${_data_root}/farna-control/data"
  else
    DATA_DIR="${_data_root}/modulo/data"
  fi
fi
LOCK_FILE="${DATA_DIR}.lock"

# FAR-3546: default host workspace folder the built-in runner may access.
# Created idempotently at install time (never clobbered on upgrade), exported
# in the generated env.sh AND persisted in config.env so the systemd service
# (which does not source env.sh) resolves the same path. Precedence mirrors
# the launcher: operator environment > existing config.env > default.
_workspace_dir_persisted=""
if [[ -z "${FARNA_CONTROL_LOCAL_WORKSPACE_DIR:-}" && -f "${DATA_DIR}/config.env" ]]; then
  _workspace_dir_persisted="$(sed -n 's/^FARNA_CONTROL_LOCAL_WORKSPACE_DIR=//p' "${DATA_DIR}/config.env" | head -n 1)"
fi
WORKSPACE_DIR="$(absolute_from_invocation "${FARNA_CONTROL_LOCAL_WORKSPACE_DIR:-${_workspace_dir_persisted:-${HOME}/.farna-control/workspace}}")"

# lock_holder_pid — the holder PID recorded in the data-dir lock file, or 0.
# The native launcher writes {"pid": N, "mode": ..., "starttime": ...} there
# while it holds the exclusive flock; it truncates on a CLEAN release, so a
# recorded PID is either a live holder or (after SIGKILL) a stale identity.
lock_holder_pid() {
  local pid
  [[ -f "${LOCK_FILE}" ]] || return 1
  pid="$(grep -o '"pid": *[0-9]*' "${LOCK_FILE}" 2>/dev/null | grep -o '[0-9]*' | head -n 1)" || return 1
  [[ -n "${pid}" ]] || return 1
  printf '%s' "${pid}"
}

# lock_holder_mode — the holder's recorded lock mode (backup/restore/serve),
# for the refusal transcript. Empty when the record lacks a mode field.
lock_holder_mode() {
  [[ -f "${LOCK_FILE}" ]] || return 1
  grep -o '"mode": *"[^"]*"' "${LOCK_FILE}" 2>/dev/null | head -n 1 | sed 's/"mode": *//' || true
}

# refuse_when_locked — the swap phase NEVER races a live launcher.
# Linux-first (P1a): liveness = /proc/<pid>. On a non-Linux host /proc/<pid>
# never matches, so a record would read as stale — but this installer refuses
# non-Linux platforms in preflight() anyway, so that branch is unreachable.
# The holder PID is RE-READ after the /proc check: a lock can change hands
# between the grep and the /proc check, and the die/info text must describe
# the record that is actually on disk now.
refuse_when_locked() {
  local holder_pid holder_mode
  holder_pid="$(lock_holder_pid)" || return 0
  [[ -n "${holder_pid}" ]] || return 0
  holder_mode="$(lock_holder_mode)"
  if [[ -d "/proc/${holder_pid}" ]]; then
    holder_pid="$(lock_holder_pid)" || return 0
    holder_mode="$(lock_holder_mode)"
    die "Refusing: the data dir is locked by another launcher (holder PID ${holder_pid}${holder_mode:+, mode ${holder_mode}}).\nStop it first:  farna-control stop\nThen re-run this installer. The enforced pre-upgrade snapshot already on disk is reused when you pass --skip-backup:\n  bash farna-control-install.sh --skip-backup"
  fi
  info "INFO: stale lock record (holder PID ${holder_pid}${holder_mode:+, mode ${holder_mode}} is gone) — the kernel released the lock; proceeding."
}

# select_upgrade_helper_module — the installed bundle's upgrade helper module.
# Only the current package name exists: the pre-rebrand backend/src/modulo
# tree was renamed to backend/src/farna, so a bundle with the old module
# cannot be run by a helper whose env contract predates the rename. Fail with
# the actionable message instead of invoking a helper whose env contract no
# longer exists (or raising a raw ImportError traceback).
select_upgrade_helper_module() {
  local old_root="$1"
  local action="$2"
  if [[ -f "${old_root}/backend/src/farna/launcher/upgrade.py" ]]; then
    printf '%s' "farna.launcher.upgrade"
  elif [[ -f "${old_root}/backend/src/modulo/launcher/upgrade.py" ]]; then
    die "cannot run the ${action}: the installed bundle ships the upgrade helper under the pre-rebrand 'modulo' package, whose env contract predates the rename: upgrade from a bundle that ships backend/src/farna/launcher/upgrade.py"
  else
    die "cannot run the ${action}: the installed bundle predates the launcher upgrade helper (looked for backend/src/farna/launcher/upgrade.py)"
  fi
}

# run_pre_upgrade_dump — the INSTALLER-ENFORCED pre-upgrade pg_dump (ADR 031
# Decision 7). Runs the OLD (current) installation's bundled runtime upgrade
# helper: bundled pg_dump client, versioned snapshot inside the data dir,
# non-empty verification in the helper itself. ANY failure aborts here and
# nothing version-specific is laid out. The snapshot path is the helper's
# final stdout line (the installer reports it; the operator aborts with it).
# An EMPTY stdout with exit 0 means the helper's pending check found nothing to
# migrate — reported, never treated as a missing path.
run_pre_upgrade_dump() {
  local old_root="${INSTALL_ROOT}/current"
  local py="${old_root}/runtime/bin/python3"
  local module
  local rc snapshot_path
  module="$(select_upgrade_helper_module "${old_root}" "pre-upgrade pg_dump")"
  # Run the helper inside the OLD bundle's OWN environment: its import chain
  # reaches third-party packages that live there, not beside backend/src. With
  # only backend/src on PYTHONPATH the helper died importing cryptography, after
  # the harmless "predates --target-bundle" warning and before any dump
  # (FAR-3179). Prefer the bundle's venv interpreter; extend PYTHONPATH below.
  if [[ -x "${old_root}/backend/.venv/bin/python3" ]]; then
    py="${old_root}/backend/.venv/bin/python3"
  fi
  [[ -x "${py}" ]] || die "cannot run the pre-upgrade pg_dump: no bundled runtime at ${py} (no prior native install to upgrade — remove the populated data dir or ignore)"
  info "Pre-upgrade pg_dump (enforced by FAR-672) — the bundled stack must be running..."
  # The helper runs from the OLD installation, so if it understands
  # --target-bundle it can compare the live database against the NEW bundle and
  # take a snapshot only when the new bundle actually migrates. An OLDER helper
  # (origin/main and every released bundle up to the one that added the flag)
  # uses argparse with only --data-dir/--bin-dir: handing it --target-bundle
  # exits 2 "unrecognized arguments" and the FIRST native upgrade aborts before
  # any swap. Probe the installed helper first and fall back to a plain
  # --data-dir dump (which always dumps — a recovery point before an upgrade is
  # never wrong, just occasionally redundant).
  local -a dump_args=(--data-dir "${DATA_DIR}")
  # Both the capability probe and the dump run need the helper to find the
  # bundled pg_dump. Set the value once here (the value test lifts this line
  # verbatim) and export it so neither invocation repeats the assignment.
  local FARNA_CONTROL_BUNDLED_BIN_DIR
  FARNA_CONTROL_BUNDLED_BIN_DIR="${old_root}/pg/bin"
  export FARNA_CONTROL_BUNDLED_BIN_DIR
  # The old bundle's src tree alone is not an environment: its third-party
  # dependencies sit in its venv (Linux/macOS) or its bundled Python (Windows).
  # Include every site-packages the old bundle actually has, then any inherited
  # PYTHONPATH, so both invocations below resolve the helper's imports.
  local helper_pythonpath="${old_root}/backend/src"
  local site_dir
  for site_dir in "${old_root}/backend/.venv/lib/python"*/site-packages \
      "${old_root}/runtime/python/Lib/site-packages"; do
    [[ -d "${site_dir}" ]] || continue
    helper_pythonpath="${helper_pythonpath}:${site_dir}"
  done
  if [[ -n "${PYTHONPATH:-}" ]]; then
    helper_pythonpath="${helper_pythonpath}:${PYTHONPATH}"
  fi
  if PYTHONPATH="${helper_pythonpath}" \
      "${py}" -m "${module}" --help 2>/dev/null | grep -q -- "--target-bundle"; then
    dump_args+=(--target-bundle "${bundle_dir}")
    # --target-bundle and --release shipped together (FAR-2667), so a helper
    # that understands the target bundle also accepts the release token; pass
    # the release the bundle IS so the skew report names it without inferring
    # one from a multi-release migration tree.
    if [[ -n "${VERSION_NUM:-}" ]]; then
      dump_args+=(--release "${VERSION_NUM}")
    fi
  else
    info "WARNING: the installed upgrade helper predates --target-bundle; taking a plain --data-dir dump (it cannot detect whether the new bundle migrates, so a snapshot is always taken)."
  fi
  if snapshot_path="$(PYTHONPATH="${helper_pythonpath}" \
      "${py}" -m "${module}" "${dump_args[@]}")"; then
    :
  else
    rc=$?
    die "pre-upgrade pg_dump FAILED (exit ${rc}) — upgrade ABORTED, no binary swap was made. The installer aborted BEFORE installing anything; fix the dump failure and re-run. If a verified snapshot ALREADY exists in ${DATA_DIR} and the bundled stack is stopped (a stopped stack cannot be dumped), re-run with --skip-backup:\n  bash farna-control-install.sh --skip-backup"
  fi
  if [[ -z "${snapshot_path}" ]]; then
    # The helper's own pending check decided no migration is owed: the database
    # already records the new bundle's schema, so an installer re-run must NOT
    # churn (and rotate) the recovery points.
    info "No migration is pending against the new bundle — no pre-upgrade snapshot was taken."
    UPGRADE_SNAPSHOT_PATH=""
    UPGRADE_SNAPSHOT_NOT_NEEDED=1
    return 0
  fi
  [[ -d "${snapshot_path}" ]] || die "pre-upgrade pg_dump succeeded but the snapshot path is missing: '${snapshot_path}'"
  UPGRADE_SNAPSHOT_PATH="${snapshot_path}"
  info "Pre-upgrade snapshot verified: ${UPGRADE_SNAPSHOT_PATH}"
  info "  Restore later with: farna-control restore ${UPGRADE_SNAPSHOT_PATH} --data-dir ${DATA_DIR} --yes"
}

# verify_existing_upgrade_snapshot — the --skip-backup acceptance check.
#
# --skip-backup skips the DUMP, not the recovery point, and the flow requires
# the bundled stack to be STOPPED (a stopped stack cannot be dumped), so the
# live database cannot be queried. The existing snapshot must be intact AND
# its recorded schema revision(s) must agree with the alembic_version rows in
# its own dump AND with the incumbent bundle's own migration-tree head(s).
# Runs the installed bundle's own shared helper (never an mtime
# guess) inside the old bundle's environment (its venv interpreter and
# site-packages when present, else the bundled runtime). Prints the verified
# snapshot path and returns 0 only when the helper accepts it; any other
# outcome returns non-zero with a clean error on stderr.
verify_existing_upgrade_snapshot() {
  local old_root="${INSTALL_ROOT}/current"
  local py="${old_root}/runtime/bin/python3"
  local module helper_pythonpath="${old_root}/backend/src"
  local site_dir
  module="$(select_upgrade_helper_module "${old_root}" "existing-snapshot verification")"
  if [[ -x "${old_root}/backend/.venv/bin/python3" ]]; then
    py="${old_root}/backend/.venv/bin/python3"
  fi
  [[ -x "${py}" ]] || die "cannot verify the existing pre-upgrade snapshot: no bundled runtime at ${py}"
  for site_dir in "${old_root}/backend/.venv/lib/python"*/site-packages \
      "${old_root}/runtime/python/Lib/site-packages"; do
    [[ -d "${site_dir}" ]] || continue
    helper_pythonpath="${helper_pythonpath}:${site_dir}"
  done
  if [[ -n "${PYTHONPATH:-}" ]]; then
    helper_pythonpath="${helper_pythonpath}:${PYTHONPATH}"
  fi
  PYTHONPATH="${helper_pythonpath}" "${py}" -c '
import importlib
import sys
from pathlib import Path

try:
    upgrade = importlib.import_module(sys.argv[1])
    data_dir = Path(sys.argv[2])
    verify = getattr(upgrade, "verify_existing_snapshot_stopped", None)
    if verify is not None:
        print(verify(data_dir))
        raise SystemExit(0)

    # Older (N-1) bundle: its helper predates the stopped-stack verifier. Use
    # the schema state that helper can resolve without a database connection:
    # the incumbent installation own migration-tree head(s).
    print(upgrade._require_existing_snapshot(data_dir, current_heads=upgrade._alembic_heads()))
except SystemExit:
    raise
except Exception as exc:
    print(f"ERROR: {exc}", file=sys.stderr)
    raise SystemExit(1)
' "${module}" "${DATA_DIR}"
}

resolve_latest_tag() {
  # Follow the /releases/latest redirect (no API token, no API rate limit):
  # https://github.com/farnalabs/farna-control/releases/latest -> .../tag/<tag>
  local effective
  effective="$(curl -fsSLI --proto '=https' --tlsv1.2 --connect-timeout 15 -o /dev/null -w '%{url_effective}' "${RELEASES_LATEST_URL}")" || {
    printf 'ERROR: could not resolve the latest bundle release (network or proxy problem).\n' >&2
    printf 'Set VERSION=<tag> to pin one, or use --from-file for offline installs.\n' >&2
    exit 1
  }
  RELEASE_TAG="${effective##*/}"
  case "${RELEASE_TAG}" in
    bundle-v*) : ;;
    *) die "resolved release tag '${RELEASE_TAG}' is not a bundle tag (expected bundle-v*)" ;;
  esac
}

preflight() {
  case "$(uname -s)" in
    Linux) OS="linux" ;;
     Darwin) die "this Linux installer cannot install the macOS arm64 artifact; use scripts/macos/install.sh with the signed .dmg." ;;
     *) die "this installer supports Linux only. Use the platform-specific macOS installer on Darwin; Windows installers are not supported yet — see ADR 031." ;;

  esac
  command -v curl >/dev/null 2>&1 || die "curl is required (install it, e.g. 'apt install curl')"
  command -v tar >/dev/null 2>&1 || die "tar is required (install it, e.g. 'apt install tar')"
  command -v python3 >/dev/null 2>&1 || die "python3 is required: install.sh extracts the sha256 + release fields from the SIGNED release manifest with it (FAR-675). Install it, e.g. 'apt install python3'."
  command -v sha256sum >/dev/null 2>&1 || command -v shasum >/dev/null 2>&1 || die "a sha256 tool (sha256sum or shasum) is required to verify the download"

  case "$(uname -m)" in
    x86_64) ARCH="amd64" ;;
    aarch64 | arm64) ARCH="arm64" ;;
    *)
      die "unsupported architecture: $(uname -m). Supported: x86_64 (amd64), aarch64 (arm64). Browse https://github.com/${REPO}/releases for available artifacts."
      ;;
  esac
  validate_legacy_install
  validate_legacy_shim_collision
}

# --- argument parsing -------------------------------------------------------

while [[ $# -gt 0 ]]; do
  case "$1" in
    --force)
      FORCE=1
      shift
      ;;
    --from-file)
      [[ $# -ge 2 ]] || die "--from-file requires a path to farna-control-<version>-linux-<arch>.tar.gz"
      FROM_FILE="$(absolute_from_invocation "$2")"
      shift 2
      ;;
    --from-bundle)
      [[ $# -ge 2 ]] || die "--from-bundle requires the extracted farna-control-<version>-linux-<arch> bundle directory"
      FROM_BUNDLE="$(absolute_from_invocation "$2")"
      shift 2
      ;;
    --skip-backup)
      SKIP_BACKUP=1
      shift
      ;;
    --no-telemetry-prompt)
      NO_TELEMETRY_PROMPT=1
      shift
      ;;
    --start)
      START_AFTER_INSTALL=1
      shift
      ;;
    --help | -h)
      usage
      exit 0
      ;;
    *)
      usage >&2
      die "unknown argument: $1"
      ;;
  esac
done

stage "preflight (platform and tool checks)"
preflight
stage "resolving the release to install"

# --- resolve version --------------------------------------------------------

if [[ -n "${FROM_FILE}" && -n "${FROM_BUNDLE}" ]]; then
  die "--from-file and --from-bundle are mutually exclusive"
fi

if [[ -n "${FROM_BUNDLE}" ]]; then
  [[ -d "${FROM_BUNDLE}" && ! -L "${FROM_BUNDLE}" ]] || die "--from-bundle: no such directory: ${FROM_BUNDLE}"
  [[ -f "${FROM_BUNDLE}/VERSION" ]] || die "--from-bundle: VERSION is missing from ${FROM_BUNDLE}"
  [[ -f "${FROM_BUNDLE}/SHA256SUMS" && ! -L "${FROM_BUNDLE}/SHA256SUMS" ]] || die "--from-bundle: SHA256SUMS is missing from ${FROM_BUNDLE}"
  VERSION_NUM="$(cat -- "${FROM_BUNDLE}/VERSION")"
  [[ "${VERSION_NUM}" =~ ^bundle-v?([A-Za-z0-9][A-Za-z0-9._-]*)$ ]] || die "--from-bundle: invalid VERSION '${VERSION_NUM}'"
  VERSION_NUM="${BASH_REMATCH[1]}"
  RELEASE_TAG="(offline: extracted bundle)"
  tarball_name="farna-control-${VERSION_NUM}-${OS}-${ARCH}.tar.gz"
  bundle_dir="$(CDPATH='' cd -- "${FROM_BUNDLE}" && pwd)"
elif [[ -n "${FROM_FILE}" ]]; then
  [[ -f "${FROM_FILE}" ]] || die "--from-file: no such file: ${FROM_FILE}"
  tarball_name="$(basename "${FROM_FILE}")"
  # Accept the pre-rebrand 'modulo-' prefix for legacy archives: the N-1
  # upgrade leg installs the previous release, whose asset predates the
  # farna-control rename. New artifacts are always 'farna-control-'.
  if [[ "${tarball_name}" =~ ^(farna-control|modulo)-([A-Za-z0-9][A-Za-z0-9._-]*)-(linux|darwin)-(amd64|arm64)\.tar\.gz$ ]]; then
    VERSION_NUM="${BASH_REMATCH[2]}"
    archive_os="${BASH_REMATCH[3]}"
    archive_arch="${BASH_REMATCH[4]}"
  else
    die "cannot parse archive name '${tarball_name}' (expected farna-control-<version>-${OS}-<arch>.tar.gz, or the pre-rebrand modulo-<version>-<os>-<arch>.tar.gz for a legacy archive)"
  fi
  [[ "${archive_os}" = "${OS}" ]] || die \
    "archive OS '${archive_os}' does not match detected host OS '${OS}' — refusing to install"
  [[ "${archive_arch}" = "${ARCH}" ]] || die \
    "archive architecture '${archive_arch}' does not match detected host architecture '${ARCH}' — refusing to install"
  RELEASE_TAG="(offline: ${tarball_name})"
else
  if [[ -n "${VERSION:-}" ]] && [[ "${VERSION:-}" != "latest" ]]; then
    RELEASE_TAG="${VERSION}"
    case "${RELEASE_TAG}" in
      bundle-v*) : ;;
      *) die "VERSION='${RELEASE_TAG}' is not a bundle tag (expected bundle-v*)" ;;
    esac
  else
    resolve_latest_tag
  fi
  VERSION_NUM="${RELEASE_TAG#bundle-v}"
  tarball_name="farna-control-${VERSION_NUM}-${OS}-${ARCH}.tar.gz"
fi

tmp="$(mktemp -d)"

# --- signed release manifest (FAR-675, ADR 031 Decision 3 P1b) ---------------
#
# The release ships an ed25519 SIGNED manifest (RELEASE_MANIFEST.json + .sig);
# its artifacts carry every shipped file's sha256 + version. Locked order:
#   1. verify the ed25519 signature over the manifest's EXACT bytes against
#      the embedded current+next trust store (below);
#   2. verify the tarball's sha256 against the manifest BEFORE extraction
#      (replacing the P1a checksums-page flow as the primary gate).
# --from-file (offline/corporate): the operator supplies manifest + .sig
# beside the tarball; the SAME trust store verifies (no operator-added keys).

# The embedded ed25519 trust store (SPKI DER, base64) - current + next.
# The current production public key is provisioned; NEXT remains reserved for
# rotation. The SAME keys must go into backend/src/farna/launcher/manifest.py
# (_TRUST_ROWS) - a unit test asserts the two assemblies stay equal (no drift).
# Rotation follows ADR 031 Decision 3.
TRUST_KEY_CURRENT_B64="MCowBQYDK2VwAyEAc/fdFIP/8MDfRdcGrpznpoFRlCuOLovHFbXZvrcZtbA="
TRUST_KEY_NEXT_B64=""

# The store-blessed signing key-ids (must mirror manifest.py's slot ids).
TRUST_KEY_ID_CURRENT="modulo-2026-a"
TRUST_KEY_ID_NEXT="modulo-2026-a-next"

_sig_key_id() {
  # sig_key_id <sig-file> — the .sig's recorded "key_id" (store-selected).
  local sig_file="$1"
  grep -o '"key_id"[[:space:]]*:[[:space:]]*"[^"]*"' "$sig_file" 2>/dev/null | head -n 1 | sed 's/.*"\([^"]*\)"$/\1/'
}

_openssl_ed25519_check() {
  # OpenSSL 3.0+ is required: ed25519 verification runs through
  # `pkeyutl -rawin`, which did NOT exist in 1.1.1's pkeyutl (it arrived in
  # 3.0). A 1.1.1/2.x `openssl version` must therefore fail this gate
  # loudly instead of reaching an argv their pkeyutl cannot parse.
  local openssl_version
  openssl version >/dev/null 2>&1 || die "openssl is required to verify the SIGNED release manifest (e.g. 'apt install openssl')"
  openssl_version="$(openssl version)"
  if ! printf '%s' "${openssl_version}" | grep -qE 'OpenSSL ([3-9]|[1-9][0-9])\.'; then
    die "openssl ed25519 verification needs OpenSSL 3.0+ (the 'pkeyutl -rawin' mode does not exist in 1.1.1); got: ${openssl_version}"
  fi
}

hex_to_bin() {
  # hex_to_bin <hex> -> binary on stdout (the ed25519 signature input).
  local hex="$1" out="" pair
  while [[ ${#hex} -ge 2 ]]; do
    pair="${hex%"${hex#??}"}"
    hex="${hex#??}"
    out="${out}\x${pair}"
  done
  printf '%b' "${out}"
}

b64_to_der() {
  # b64_to_der <b64> <output>: decode the trust-store SPKI DER key file.
  local key_body="$1" output="$2"
  [[ -n "$key_body" ]] || die "b64_to_der: empty key body"
  if [[ "${OS}" = "darwin" ]]; then
    printf '%s' "$key_body" | base64 -D > "$output" 2>/dev/null || die "base64 decode of the trust-store key failed (macOS base64 -D required)"
  else
    printf '%s' "$key_body" | base64 -d > "$output" 2>/dev/null || die "base64 decode of the trust-store key failed (Linux base64 -d required)"
  fi
}

verify_shipped_manifest() {
  # verify_shipped_manifest <manifest-path> <signature-path> <tarball-path>
  # <expected-release-tag>
  #
  # Signature verification ONLY accepts store-blessed key-ids: the .sig's
  # recorded key_id selects the embedded trust key; without a parsable
  # key_id BOTH embedded keys are tried (rotation race) - an unknown
  # key-id never reaches openssl at all.
  #
  # Preconditions: openssl (>=3.0, ed25519 -rawin), coreutils base64, and
  # python3 (the manifest sha256 extraction below). The trust store is
  # EMBEDDED: no operator-added key can ever verify.
  local manifest_file="$1" signature_file="$2" tarball_file="$3" expected_release="$4"
  _openssl_ed25519_check
  command -v base64 >/dev/null 2>&1 || die "coreutils base64 is required to decode the trust-store keys"
  [[ -f "${manifest_file}" ]] || die "the signed release manifest is missing: ${manifest_file}"
  [[ -f "${signature_file}" ]] || die "the signature file is missing: ${signature_file}"
  [[ -n "${TRUST_KEY_CURRENT_B64}" ]] || [[ -n "${TRUST_KEY_NEXT_B64}" ]] || die \
    "no production trust keys are provisioned in this installer (TRUST_KEY_CURRENT_B64/NEXT_B64 are empty) - refusing to verify anything (provisioning: backend/src/farna/launcher/manifest.py PROVISIONING_NOTE)"
  local key_file sig_file openssl_log sig_hex sig_key_id candidate_keys key_b64 verified=0
  local openssl_output=""
  key_file="$(mktemp)"
  sig_file="$(mktemp)"
  openssl_log="$(mktemp)"
  # Parse the signature envelope with the same strict JSON rules as Python's
  # verifier.  In particular, reject duplicate keys rather than letting a
  # permissive grep or JSON parser silently choose one conflicting value.
  local signature_fields
  signature_fields="$(python3 - "${signature_file}" "${TRUST_KEY_ID_CURRENT}" "${TRUST_KEY_ID_NEXT}" <<'PYEOF'
import json
import re
import sys

path, current_id, next_id = sys.argv[1:]
try:
    def reject_duplicate_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"duplicate field: {key}")
            result[key] = value
        return result

    with open(path, encoding="utf-8") as handle:
        signature = json.load(handle, object_pairs_hook=reject_duplicate_keys)
except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
    raise SystemExit(f"signature file is unreadable or malformed: {exc}")

if not isinstance(signature, dict) or set(signature) != {"key_id", "signature"}:
    raise SystemExit("signature file must contain exactly key_id and signature")
key_id = signature["key_id"]
sig_hex = signature["signature"]
if not isinstance(key_id, str) or key_id not in {current_id, next_id}:
    raise SystemExit(f"signature key_id is missing or not embedded: {key_id!r}")
if not isinstance(sig_hex, str) or re.fullmatch(r"[0-9a-fA-F]{128}", sig_hex) is None:
    raise SystemExit("signature field is malformed (expected 128 hex characters)")
print(key_id)
print(sig_hex)
PYEOF
  )" || die "cannot parse the signed manifest signature: ${signature_fields}"
  mapfile -t signature_parts <<< "${signature_fields}"
  [[ "${#signature_parts[@]}" -eq 2 && -n "${signature_parts[0]}" && -n "${signature_parts[1]}" ]] || die \
    "cannot parse the signed manifest signature: expected exactly one key_id and one signature"
  sig_key_id="${signature_parts[0]}"
  sig_hex="${signature_parts[1]}"
  case "${sig_key_id}" in
    "${TRUST_KEY_ID_CURRENT}") candidate_keys="current" ;;
    "${TRUST_KEY_ID_NEXT}") candidate_keys="next" ;;
    *) die "unknown signing key-id '${sig_key_id}' - not in the embedded current+next trust store; refusing" ;;
  esac
  hex_to_bin "${sig_hex}" > "${sig_file}"
  for slot in ${candidate_keys}; do
    case "${slot}" in current) key_b64="${TRUST_KEY_CURRENT_B64}" ;; next) key_b64="${TRUST_KEY_NEXT_B64}" ;; *) die "internal error: unknown trust-store slot '${slot}'" ;; esac
    [[ -n "${key_b64}" ]] || continue
    b64_to_der "${key_b64}" "${key_file}"
    # pkeyutl takes the PUBLIC KEY via -inkey + -keyform, and the SIGNED
    # BYTES via -in; it has NO -inform option (that is a `dgst`/`pkey`
    # option). Passing -inform makes pkeyutl exit 1 with "Unknown option"
    # before it ever looks at the signature.
    #
    # openssl's stdout+stderr go to openssl_log, NOT /dev/null: a failure
    # must be able to explain itself below (format error vs a genuine
    # signature mismatch look identical from the exit code alone).
    if openssl pkeyutl -verify -pubin -keyform DER -inkey "${key_file}" -rawin -in "${manifest_file}" -sigfile "${sig_file}" > "${openssl_log}" 2>&1; then
      verified=1
      info "release-manifest signature verified (embedded ${slot} trust store, key-id '${sig_key_id:-any-store-key}')"
      break
    fi
    openssl_output="$(cat "${openssl_log}" 2>/dev/null || true)"
  done
  rm -f "${key_file}" "${sig_file}" "${openssl_log}"
  if [[ "${verified}" -ne 1 ]]; then
    # Surface openssl's own verdict: without it, the generic message sends
    # the operator hunting for a key mismatch that may not exist.
    printf 'openssl reported:\n%s\n' "${openssl_output:-<no openssl output captured>}" >&2
    die "release-manifest signature FAILED to verify against the embedded trust store (key-id '${sig_key_id:-unparsable - both store keys tried}') - do not use this download; report it at https://github.com/${REPO}/issues. OpenSSL 3.0+ is required for the ed25519 'pkeyutl -rawin' mode."
  fi
  local expected actual
  expected="$(python3 - "$manifest_file" "$tarball_name" <<'PYEOF'
import json, sys
body = json.load(open(sys.argv[1], encoding="utf-8"))
listing = sys.argv[2]
for artifact in body.get("artifacts", []):
    if artifact.get("name") == listing:
        print(artifact["sha256"])
        break
else:
    sys.exit(1)
PYEOF
)" || die "cannot read the signed manifest (python3 is required at install time)"
  [[ -n "${expected}" ]] || die "${tarball_name} is not covered by the SIGNED release manifest - refusing to install an unlisted artifact"
  actual="$(sha256_of "${tarball_file}")"
  [[ "${actual}" = "${expected}" ]] || die "sha256 mismatch for ${tarball_name} (signed manifest): expected ${expected}, got ${actual}"
  info "sha256 verified against the SIGNED manifest: ${actual}"
  # The manifest's release field must BE the bundle the operator asked for
  # (never sign bundle-v1.2.0 and ship bundle-v9.9.9's bytes).
  local release_in_manifest
  release_in_manifest="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["release"])' "${manifest_file}" 2>/dev/null)" || \
    die "cannot read the signed manifest's release field"
  [[ "${release_in_manifest}" = "${expected_release}" ]] || \
    die "the signed release manifest describes '${release_in_manifest}', not the requested bundle '${expected_release}' - refusing the cross-version mismatch"
}


if [[ -n "${FROM_BUNDLE}" ]]; then
  bundle_parent="$(CDPATH='' cd -- "${FROM_BUNDLE}/.." && pwd)"
  adjacent_tarball="${bundle_parent}/${tarball_name}"
  manifest_file="${bundle_parent}/RELEASE_MANIFEST.json"
  signature_file="${manifest_file}.sig"
  [[ -f "${adjacent_tarball}" ]] || die "offline install REFUSED: --from-bundle requires the adjacent signed tarball ${adjacent_tarball}"
  [[ -f "${manifest_file}" && -f "${signature_file}" ]] || die "offline install REFUSED: --from-bundle requires RELEASE_MANIFEST.json and RELEASE_MANIFEST.json.sig beside ${adjacent_tarball}"
  info "Offline install from extracted bundle ${FROM_BUNDLE} using adjacent signed artifact"
  stage "verify (signature and checksum)"
  verify_shipped_manifest "${manifest_file}" "${signature_file}" "${adjacent_tarball}" "bundle-v${VERSION_NUM}"
  cp -- "${adjacent_tarball}" "${tmp}/${tarball_name}"
elif [[ -n "${FROM_FILE}" ]]; then
  info "Offline install from ${FROM_FILE}"
  # Resolve the manifest beside the tarball. FROM_FILE is absolute (argument
  # parsing anchors a relative one - including the canary leg's bare filename -
  # at the invocation directory), so `${FROM_FILE%/*}` is always its directory.
  from_file_dir="${FROM_FILE%/*}"
  manifest_file="${from_file_dir}/RELEASE_MANIFEST.json"
  signature_file="${manifest_file}.sig"
  # HARD GATE: the SIGNED manifest is NOT optional. A tarball without a
  # signature is exactly the bypass this design closes - the offline escape
  # hatch verifies against the SAME embedded trust store; there is no
  # SHA256SUMS-only fallback.
  if [[ ! -f "${manifest_file}" ]] || [[ ! -f "${signature_file}" ]]; then
    die "offline install REFUSED: the SIGNED release manifest must sit beside the tarball: ${manifest_file} (+ .sig). The bundle's internal SHA256SUMS is verified too, but a signature over the SIGNED manifest is REQUIRED (ADR 031 Decision 3) - download exactly these two release assets from the matched bundle release."
  fi
  stage "verify (signature and checksum)"
  verify_shipped_manifest "${manifest_file}" "${signature_file}" "${FROM_FILE}" "bundle-v${VERSION_NUM}"
  cp "${FROM_FILE}" "${tmp}/${tarball_name}"
else
  info "Installing Farna Control bundle ${RELEASE_TAG} (${OS}-${ARCH})"
  stage "download"
  fetch "${RELEASES_DOWNLOAD_URL}/${RELEASE_TAG}/${tarball_name}" "${tmp}/${tarball_name}"
  fetch "${RELEASES_DOWNLOAD_URL}/${RELEASE_TAG}/RELEASE_MANIFEST.json" "${tmp}/RELEASE_MANIFEST.json"
  fetch "${RELEASES_DOWNLOAD_URL}/${RELEASE_TAG}/RELEASE_MANIFEST.json.sig" "${tmp}/RELEASE_MANIFEST.json.sig"
  # The SIGNED manifest is the primary gate: signature verify FIRST, then the
  # tarball's sha256 against the manifest's entry - BEFORE extraction.
  stage "verify (signature and checksum)"
  verify_shipped_manifest "${tmp}/RELEASE_MANIFEST.json" "${tmp}/RELEASE_MANIFEST.json.sig" "${tmp}/${tarball_name}" "${RELEASE_TAG}"
  info "sha256 verified against the SIGNED manifest: $(sha256_of "${tmp}/${tarball_name}")"
fi

# --- extract and verify the bundle's internal checksums ---------------------

if [[ -z "${FROM_BUNDLE}" ]]; then
  stage "extract"
  expected_bundle_dir="${tarball_name%.tar.gz}"
  extract_root="${tmp}/extracted"
  mkdir -p "${extract_root}"
  tar -xzf "${tmp}/${tarball_name}" -C "${extract_root}"
  entries=()
  while IFS= read -r -d '' entry; do
    entries+=("${entry}")
  done < <(find "${extract_root}" -mindepth 1 -maxdepth 1 -print0)
  if [[ "${#entries[@]}" -ne 1 || ! -d "${entries[0]}" || -L "${entries[0]}" ]]; then
    die "unexpected archive layout: expected exactly one non-symlink top-level directory '${expected_bundle_dir}', in ${tarball_name}"
  fi
  bundle_dir="${entries[0]}"
  bundle_dir_name="${bundle_dir##*/}"
  [[ "${bundle_dir_name}" = "${expected_bundle_dir}" ]] || die \
    "archive top-level directory '${bundle_dir_name}' does not match archive identity '${expected_bundle_dir}'"
else
  expected_bundle_dir="${tarball_name%.tar.gz}"
  bundle_dir_name="${bundle_dir##*/}"
  [[ "${bundle_dir_name}" = "${expected_bundle_dir}" ]] || die \
    "extracted bundle directory '${bundle_dir_name}' does not match archive identity '${expected_bundle_dir}'"
fi
[[ -f "${bundle_dir}/SHA256SUMS" && ! -L "${bundle_dir}/SHA256SUMS" ]] || \
  die "malformed bundle: SHA256SUMS missing from the archive"
stage "verify (bundle checksums)"
verify_bundle_mxc "${bundle_dir}"
verify_sums_in_dir "${bundle_dir}"
info "bundle internal SHA256SUMS verified"

# --- migrate a pre-rebrand install (FAR-2571) -------------------------------
#
# The new bundle is downloaded and verified, so it is safe to mutate the old
# install now. This MUST run before the upgrade guard below: the enforced
# pre-upgrade dump reads ${INSTALL_ROOT}/current, which only exists once the
# old root has been renamed into place.
stage "migrate (pre-rebrand install)"
apply_legacy_install_migration

# --- upgrade guard (FAR-672): enforced pre-upgrade dump + lock refusal ------
#
# Only when BOTH an existing populated data dir and a prior native install
# exist: that is the rerun-the-installer upgrade. A populated-but-first-time
# native install (e.g. a DR restore finished on a machine that has never had
# this installer) boots its data dir as-is; `current` is created fresh over
# an empty versions/ tree, so the swap below is inert in that case.

stage "pre-upgrade backup"
UPGRADE_SNAPSHOT_PATH=""
UPGRADE_SNAPSHOT_NOT_NEEDED=0
if [[ -f "${DATA_DIR}/state.json" ]]; then
  if [[ -f "${INSTALL_ROOT}/current/runtime/bin/python3" ]]; then
    if [[ "${SKIP_BACKUP}" -eq 1 ]]; then
      printf 'WARNING: --skip-backup: installing WITHOUT creating a new pre-upgrade snapshot.\nYou (the operator) passed the loud explicit flag: confirm a verified snapshot already\nexists in %s and that the bundled stack is stopped (a stopped stack cannot be dumped;\nthe previous installer run printed its snapshot path and left it in the data dir).\n' "${DATA_DIR}" >&2
      if snapshot_path="$(verify_existing_upgrade_snapshot)"; then
        UPGRADE_SNAPSHOT_PATH="${snapshot_path}"
        info "Verified pre-upgrade snapshot found in ${DATA_DIR}: ${UPGRADE_SNAPSHOT_PATH}"
        info "Restore later with: farna-control restore ${UPGRADE_SNAPSHOT_PATH} --data-dir ${DATA_DIR} --yes"
      else
        die "--skip-backup refused: no verified pre-upgrade snapshot of the current schema exists in ${DATA_DIR}; run the installer once with the stack live so the shared integrity check can verify it"
      fi
    else
      run_pre_upgrade_dump
    fi
  fi
  # The swap phase NEVER races a live launcher's data-dir lock — whenever a
  # bootstrapped data dir exists, whether or not this run produced a dump and
  # whether or not a prior native install existed. (The dump branch NEEDS
  # the running stack, so the refusal sits AFTER the dump, before the swap.)
  refuse_when_locked
  if [[ -n "${UPGRADE_SNAPSHOT_PATH}" ]]; then
    info "Upgrade snapshot requirement satisfied (snapshot: ${UPGRADE_SNAPSHOT_PATH})"
  elif [[ "${UPGRADE_SNAPSHOT_NOT_NEEDED}" -eq 1 ]]; then
    info "Upgrade snapshot requirement satisfied (no migration is pending against the new bundle)"
  else
    info "No prior native runtime at ${INSTALL_ROOT}/current/runtime/bin/python3; adopting the populated data dir as-is (no pre-upgrade snapshot is required)"
  fi
fi

configure_product_analytics_optin() {
  # configure_product_analytics_optin <config_path> <existing_contents> [config_existed_before]
  #
  # Decides what (if anything) to persist for product analytics and sets the
  # global `product_analytics_block` to the zero-or-more config.env lines.
  #
  # Rules (FAR-2741):
  #   * Ask ONCE, during first-run setup, default OFF. An existing config.env
  #     means setup already happened, so a re-run/upgrade never asks again.
  #   * The operator environment always wins for each name it supplies, so a
  #     copy of an environment value is never persisted. The persisted lines for
  #     the names it does NOT supply are still carried over.
  #   * ACCEPT writes all three (endpoint, a freshly generated instance secret,
  #     and the ON switch). DECLINE writes NOTHING - absence is the off state,
  #     so `..._ENABLED=false` is deliberately not written either.
  #   * Non-interactive (stdin not a TTY) or --no-telemetry-prompt takes the
  #     default silently and never blocks an unattended install.
  #   * Existing analytics lines are carried over verbatim so a re-run of this
  #     installer cannot silently turn analytics off (or rotate the secret).
  #
  # `config_existed_before` is whether config.env existed BEFORE this install:
  # the ask now runs after the installed summary (FAR-3042), by which point
  # ensure_runtime_keys has always created the file, so the file's own presence
  # no longer tells an upgrade from a first run.
  local config_path="$1" existing="$2" existed_before="${3:-1}"
  local endpoint secret enabled answer instance_secret carry key line
  product_analytics_block=""

  endpoint="$(printf '%s\n' "${existing}" | sed -n 's/^FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL=//p' | head -n 1)"
  secret="$(printf '%s\n' "${existing}" | sed -n 's/^FARNA_CONTROL_PRODUCT_ANALYTICS_INSTANCE_SECRET=//p' | head -n 1)"
  enabled="$(printf '%s\n' "${existing}" | sed -n 's/^FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED=//p' | head -n 1)"

  if [[ -n "${FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL:-}" \
     || -n "${FARNA_CONTROL_PRODUCT_ANALYTICS_INSTANCE_SECRET:-}" \
     || -n "${FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED:-}" ]]; then
    # Never persist a copy of an environment value, but DO carry over the
    # persisted lines for the names the environment did not supply.
    # apply_product_analytics_optin rewrites config.env from
    # `product_analytics_block` after stripping these three lines, so returning
    # here with an empty block
    # would silently delete a persisted endpoint/secret/switch on a partial
    # env override and the next boot could rotate the secret or leave
    # analytics off (FAR-2741 review).
    carry=""
    while IFS= read -r line; do
      key="${line%%=*}"
      case "${key}" in
        FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL)
          [[ -n "${FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL:-}" ]] && continue ;;
        FARNA_CONTROL_PRODUCT_ANALYTICS_INSTANCE_SECRET)
          [[ -n "${FARNA_CONTROL_PRODUCT_ANALYTICS_INSTANCE_SECRET:-}" ]] && continue ;;
        FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED)
          [[ -n "${FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED:-}" ]] && continue ;;
        *)
          :
          ;;
      esac
      carry="${carry}${line}"$'\n'
    done < <(printf '%s\n' "${existing}" \
      | sed -n '/^FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL=/p; /^FARNA_CONTROL_PRODUCT_ANALYTICS_INSTANCE_SECRET=/p; /^FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED=/p')
    product_analytics_block="${carry%$'\n'}"
    info "product analytics: configured through the environment; keeping the persisted settings it did not override"
    return 0
  fi

  if [[ -n "${endpoint}" || -n "${secret}" || -n "${enabled}" ]] || [[ "${existed_before}" -eq 1 ]]; then
    # Already answered (or this is an upgrade): keep whatever is there.
    product_analytics_block="$(printf '%s\n' "${existing}" \
      | sed -n '/^FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL=/p; /^FARNA_CONTROL_PRODUCT_ANALYTICS_INSTANCE_SECRET=/p; /^FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED=/p')"
    if [[ -n "${product_analytics_block}" ]]; then
      info "product analytics: keeping the existing opt-in settings in ${config_path}"
    fi
    return 0
  fi

  if [[ "${NO_TELEMETRY_PROMPT}" -eq 1 ]]; then
    info "product analytics: off (--no-telemetry-prompt; the default)"
    return 0
  fi
  if [[ ! -t 0 ]]; then
    info "product analytics: off (non-interactive install; the default)"
    return 0
  fi

  info ""
  info "Farna Control can send anonymous product analytics to Farnalabs."
  info "It is OFF unless you choose to turn it on now. You can turn it off"
  info "later in the app (Administration, Product analytics); turning it on"
  info "after declining requires updating the instance configuration."
  info ""
  info "If you turn it on, once a day this instance sends aggregate counts only:"
  info "  - how many organisations, pipelines, agents, schemas, teams, model"
  info "    backends, connector instances and triggers exist"
  info "  - run statistics (counts, durations and outcomes)"
  info "  - counts of error families"
  info "  - an inventory of which provider and connector types are in use"
  info "No prompts, pipeline outputs, credentials or customer content are sent."
  info "It goes to Farnalabs' telemetry service at ${PRODUCT_ANALYTICS_ENDPOINT_URL}."
  info ""
  answer=""
  printf 'Send anonymous aggregate product analytics? [y/N] '
  read -r answer || answer=""
  case "${answer}" in
    [Yy] | [Yy][Ee][Ss]) ;;
    *)
      info "product analytics: off (the default)"
      return 0
      ;;
  esac

  instance_secret=""
  if command -v openssl >/dev/null 2>&1; then
    instance_secret="$(openssl rand -hex 32)" || instance_secret=""
  fi
  # The user already consented and the install has succeeded by now
  # (apply_product_analytics_optin runs after the installed summary): a missing
  # or failing openssl must WARN and leave analytics off, never abort the
  # install post-consent (FAR-3042).
  if [[ -z "${instance_secret}" ]]; then
    info "WARNING: product analytics could not be enabled: openssl is unavailable or failed to generate the instance secret (at least 32 random bytes are required). The install continues with product analytics OFF."
    return 0
  fi
  printf -v product_analytics_block 'FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL=%s\nFARNA_CONTROL_PRODUCT_ANALYTICS_INSTANCE_SECRET=%s\nFARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED=true' \
    "${PRODUCT_ANALYTICS_ENDPOINT_URL}" "${instance_secret}"
  info "product analytics: on (you can change this later in the app)"
}

ensure_runtime_keys() {
  # Persist the application keys before the first launcher start. Values from
  # the operator environment or an existing config.env win; generated values
  # are never printed and are written only to the owner-readable config file.
  local config_path temp_path secret_key fernet_key existing
  mkdir -p -- "${DATA_DIR}"
  chmod 700 -- "${DATA_DIR}"
  config_path="${DATA_DIR}/config.env"
  if [[ -L "${config_path}" ]]; then
    die "refusing to write native runtime configuration: ${config_path} is a symlink"
  fi

  existing=""
  # Remembers whether config.env existed BEFORE this install: the product
  # analytics opt-in now asks after the installed summary (FAR-3042), by which
  # point this function has created the file, so the ask-once rule needs the
  # pre-install answer rather than the file's presence at prompt time.
  if [[ -f "${config_path}" ]]; then
    existing="$(cat -- "${config_path}")"
    config_env_preexisted=1
  else
    config_env_preexisted=0
  fi
  secret_key="${SECRET_KEY:-}"
  fernet_key="${FERNET_KEY:-}"
  if [[ -z "${secret_key}" ]]; then
    secret_key="$(printf '%s\n' "${existing}" | sed -n 's/^SECRET_KEY=//p' | head -n 1)"
  fi
  if [[ -z "${fernet_key}" ]]; then
    fernet_key="$(printf '%s\n' "${existing}" | sed -n 's/^FERNET_KEY=//p' | head -n 1)"
  fi
  command -v openssl >/dev/null 2>&1 || {
    [[ -n "${secret_key}" && -n "${fernet_key}" ]] || die "openssl is required to generate missing native runtime keys (install it, e.g. 'apt install openssl')"
  }
  [[ -n "${secret_key}" ]] || secret_key="$(openssl rand -hex 32)" || die "could not generate SECRET_KEY with openssl"
  [[ -n "${fernet_key}" ]] || fernet_key="$(openssl rand -base64 32 | tr -d '\n')" || die "could not generate FERNET_KEY with openssl"
  [[ -n "${secret_key}" && -n "${fernet_key}" ]] || die "openssl generated an empty native runtime key"

  # Product analytics lines are carried through untouched here; the opt-in is
  # decided and applied after the installed summary by apply_product_analytics_optin.
  temp_path="${config_path}.tmp.$$"
  umask 077
  {
    if [[ -n "${existing}" ]]; then
      printf '%s\n' "${existing}" \
        | sed '/^SECRET_KEY=/d; /^FERNET_KEY=/d; /^FARNA_CONTROL_LOCAL_WORKSPACE_DIR=/d'
    fi
    printf 'SECRET_KEY=%s\n' "${secret_key}"
    printf 'FERNET_KEY=%s\n' "${fernet_key}"
    # FAR-3546: persist the resolved default workspace folder so the service
    # launcher (which does not source env.sh) and the installer agree.
    printf 'FARNA_CONTROL_LOCAL_WORKSPACE_DIR=%s\n' "${WORKSPACE_DIR}"
  } > "${temp_path}" || die "could not write native runtime configuration"
  chmod 600 -- "${temp_path}" || die "could not secure native runtime configuration"
  mv -f -- "${temp_path}" "${config_path}" || die "could not install native runtime configuration"
}

apply_product_analytics_optin() {
  # apply_product_analytics_optin <config_path> <config_existed_before>
  #
  # Runs the ask-once product-analytics opt-in AFTER the installed summary
  # (FAR-3042) so the "installed" moment is not interrupted by a prompt, then
  # rewrites config.env's three analytics lines with the decision. The decision
  # itself is unchanged: configure_product_analytics_optin keeps the exact
  # consent text, the non-interactive OFF default and the carry-over rules.
  #
  # The install already succeeded, so a failure to persist the answer is a
  # warning, never a nonzero exit.
  local config_path="$1" existed_before="$2" existing temp_path
  [[ -f "${config_path}" ]] || return 0
  existing="$(cat -- "${config_path}")" || {
    info "WARNING: could not read ${config_path}; product analytics stays off"
    return 0
  }
  configure_product_analytics_optin "${config_path}" "${existing}" "${existed_before}"
  temp_path="${config_path}.analytics.$$"
  umask 077
  if ! {
    if [[ -n "${existing}" ]]; then
      printf '%s\n' "${existing}" \
        | sed '/^FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL=/d; /^FARNA_CONTROL_PRODUCT_ANALYTICS_INSTANCE_SECRET=/d; /^FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED=/d'
    fi
    if [[ -n "${product_analytics_block}" ]]; then
      printf '%s\n' "${product_analytics_block}"
    fi
  } > "${temp_path}"; then
    rm -f -- "${temp_path}"
    info "WARNING: could not update ${config_path}; product analytics stays off"
    return 0
  fi
  if ! chmod 600 -- "${temp_path}" || ! mv -f -- "${temp_path}" "${config_path}"; then
    rm -f -- "${temp_path}"
    info "WARNING: could not update ${config_path}; product analytics stays off"
    return 0
  fi
  if [[ -n "${product_analytics_block}" ]]; then
    info "  product analytics settings: ${config_path} (mode 600, never commit this file)"
  fi
}

# --- lay out the versioned install + `current` symlink ----------------------

stage "layout (installing the bundle)"
mkdir -p "${INSTALL_ROOT}/versions"

target="${INSTALL_ROOT}/versions/${VERSION_NUM}"
staging="${INSTALL_ROOT}/versions/.staging-${VERSION_NUM}.$$"
mv "${bundle_dir}" "${staging}"

# Re-run over the SAME version keeps the old bytes at <target>.prev-<ts>
# (never destroyed before any post-install verification), matching the
# upgrade flow's restore guidance.
if [[ -e "${target}" ]]; then
  mv "${target}" "${target}.prev-$(date +%Y%m%d%H%M%S)"
fi
mv "${staging}" "${target}"
info "installed bundle to ${target}"

# Stage the new MXC executor tree BEFORE any live swap. Verification happens
# on the staged copy; nothing under <install_root>/mxc or `current` changes
# until both the staged tree and the symlink target are ready.
stage "mxc (verifying the new executor tree)"
stage_mxc_tree "${target}"

# Publish the MXC executor tree at the resolver's <install_root>/mxc/ path and
# swap `current`. The MXC tree is published first and rolled back if the
# symlink swap fails, so a failed install never leaves `current` on the new
# bundle with the old (or missing) executor. See the header comment for the
# crash window: the two renames are not one atomic operation, and re-running
# the installer repairs the pair because each version keeps its own mxc/.
stage "layout (publishing the MXC tree and switching current)"
publish_mxc_tree
# Atomic-ish symlink swap: build a temp symlink, then rename it over `current`
# (GNU mv -T). The upgrade machinery (FAR-672) reuses this primitive.
if ! ln -sfn "versions/${VERSION_NUM}" "${INSTALL_ROOT}/.current.new.$$"; then
  rollback_mxc_tree
  die "could not create the new current symlink under ${INSTALL_ROOT}"
fi
if [[ "${OS}" = "darwin" ]]; then
  if ! mv -f "${INSTALL_ROOT}/.current.new.$$" "${INSTALL_ROOT}/current"; then
    rm -f -- "${INSTALL_ROOT}/.current.new.$$"
    rollback_mxc_tree
    die "could not switch the current symlink to versions/${VERSION_NUM}"
  fi
else
  if ! mv -Tf "${INSTALL_ROOT}/.current.new.$$" "${INSTALL_ROOT}/current"; then
    rm -f -- "${INSTALL_ROOT}/.current.new.$$"
    rollback_mxc_tree
    die "could not switch the current symlink to versions/${VERSION_NUM}"
  fi
fi
finalize_mxc_tree
info "current -> $(readlink "${INSTALL_ROOT}/current")"

# Persist the shared application runtime keys before any launcher child starts.
stage "security (persisting native runtime configuration)"
ensure_runtime_keys

# --- neutralise a previous /usr/local/bin/modulo ----------------------------
#
# The collision was validated in preflight before any install-root mutation.
# This phase only performs the already-authorised rename.

stage "finalise (PATH shim and summary)"
legacy_shim="${LEGACY_SYSTEM_SHIM}"
if [[ -e "${legacy_shim}" || -L "${legacy_shim}" ]]; then
  if [[ -f "${MARKER_FILE}" ]] || [[ "${FORCE}" -eq 1 ]]; then
    backup="${legacy_shim}.pre-native-$(date +%Y%m%d%H%M%S)"
    mv "${legacy_shim}" "${backup}" || die "could not rename ${legacy_shim} — re-run with sudo, or remove it manually"
    info "neutralised previous ${legacy_shim} (renamed to ${backup})"
  else
    die "found an existing ${legacy_shim} that this installer did not create.\nRe-run with --force to rename it aside and let the native install take over, or remove it manually."
  fi
fi

# --- marker, shim, PATH -----------------------------------------------------

# Marker: presence marks this machine as having a native install managed by
# install.sh. It gates future neutralisation of /usr/local/bin/modulo.
cat > "${MARKER_FILE}" <<EOF
# Written by install.sh (FAR-670). The presence of this file marks this
# machine as having a Farna Control native install managed by install.sh.
managed_by=install.sh
installed_version=${VERSION_NUM}
updated=$(date -u +%Y-%m-%dT%H:%M:%SZ)
EOF

mkdir -p "${BIN_DIR}"
shim="${BIN_DIR}/farna-control"
cat > "${shim}" <<EOF
#!/bin/sh
# Farna Control shim — generated by install.sh (FAR-670). Do not edit.
# Points at the stable \`current\` symlink so upgrades need no shim change.
# FAR-2571: state the install root. \`farna-control upgrade\` resolves
# FARNA_CONTROL_INSTALL_ROOT and only falls back to its built-in default, so an
# install at a custom FARNA_CONTROL_INSTALL_ROOT would otherwise have every
# upgrade resolve the DEFAULT root and refuse with "no native install to
# upgrade". The shim knows the real root, so it exports it.
export FARNA_CONTROL_INSTALL_ROOT="${INSTALL_ROOT}"
exec "${INSTALL_ROOT}/current/launcher" "\$@"
EOF
chmod 755 "${shim}"

activation_file="${INSTALL_ROOT}/env.sh"
# FAR-3546: create the default host workspace folder (idempotent; an existing
# folder is left untouched, never recreated or emptied).
if [[ ! -d "${WORKSPACE_DIR}" ]]; then
  if [[ -e "${WORKSPACE_DIR}" ]]; then
    die "default workspace path ${WORKSPACE_DIR} exists but is not a directory"
  fi
  mkdir -p -- "${WORKSPACE_DIR}" || die "could not create default workspace directory ${WORKSPACE_DIR}"
  chmod 700 -- "${WORKSPACE_DIR}" 2>/dev/null || true
fi
# FAR-2569: this heredoc is UNQUOTED, so every ${...} in the body expands at
# INSTALL time. A name written here that must stay literal in the GENERATED
# file (a variable belonging to the sourcing shell, e.g. PATH) has to be
# escaped as \${...}; everything else must name a variable that is actually SET
# at this point, or `set -u` aborts finalise and env.sh is never written.
cat > "${activation_file}" <<EOF
# Farna Control shell activation — generated by install.sh. Do not edit.
# This file contains paths only; it never contains runtime credentials.
export FARNA_CONTROL_INSTALL_ROOT="${INSTALL_ROOT}"
export FARNA_CONTROL_BIN_DIR="${BIN_DIR}"
export FARNA_CONTROL_LOCAL_WORKSPACE_DIR="${WORKSPACE_DIR}"
case ":\${PATH}:" in
  *":${BIN_DIR}:"*) ;;
  *) export PATH="${BIN_DIR}:\${PATH}" ;;
esac
EOF
chmod 600 "${activation_file}"

path_updated=0
for rc_file in "${HOME}/.bashrc" "${HOME}/.profile" "${HOME}/.zshrc"; do
  [[ -f "${rc_file}" ]] || continue
  if grep -Fqs "${BIN_DIR}" "${rc_file}"; then
    continue
  fi
  # shellcheck disable=SC2016  # $PATH must reach the generated rc line literally, not expand now.
  printf '\n# Added by Farna Control install.sh (FAR-670)\nexport PATH="%s:$PATH"\n' "${BIN_DIR}" >> "${rc_file}"
  path_updated=1
  info "added ${BIN_DIR} to PATH in ${rc_file}"
done

case ":${PATH}:" in
  *":${BIN_DIR}:"*) bin_on_path=1 ;;
  *) bin_on_path=0 ;;
esac

info ""
info "Farna Control bundle ${VERSION_NUM} installed."
info "  Bundle:  ${INSTALL_ROOT}/current"
info "  Command: ${shim}"
info "  Shell activation: source ${activation_file}"
if [[ -n "${UPGRADE_SNAPSHOT_PATH}" ]]; then
  info "  Pre-upgrade snapshot: ${UPGRADE_SNAPSHOT_PATH}"
fi
info ""
info "Next steps (as your normal user). Run it one of these two ways:"
info "  Foreground / one-off:"
info "    farna-control start --detach        # prints the UI URL when ready"
info "  Or as a service that starts on login (systemd):"
info "    farna-control service install"
info ""
info "Then open the printed URL; the first administrator is created in the browser at /setup."
info "  (Prefer the CLI? Seed one instead: farna-control users add you@example.com --admin)"
if [[ "${bin_on_path}" -eq 0 ]] && [[ "${path_updated}" -eq 0 ]]; then
  info ""
  info "NOTE: ${BIN_DIR} is not on your PATH and no shell rc file was updated."
  info "Add this to your shell rc:  export PATH=\"${BIN_DIR}:\$PATH\""
elif [[ "${bin_on_path}" -eq 0 ]]; then
  info ""
  info "For 'farna-control' to be on PATH now: source ~/.bashrc  (or open a new shell)"
fi

# Product analytics opt-in (FAR-2741): asked ONCE on a first run, AFTER the
# installed summary so the done moment is not interrupted (FAR-3042). It keeps
# the exact consent text, the non-interactive OFF default, and asks nothing on an
# upgrade (config_env_preexisted=1). A persistence failure only warns.
apply_product_analytics_optin "${DATA_DIR}/config.env" "${config_env_preexisted}"

# Opt-in post-install start (FAR-3029). Only when --start was passed; a start
# failure WARNS and continues - the install itself already succeeded, so its
# exit code must stay 0. `start --detach` prints the UI URL once ready.
if [[ "${START_AFTER_INSTALL}" -eq 1 ]]; then
  info ""
  info "Starting Farna Control (--start)..."
  if "${shim}" start --detach; then
    info "Farna Control started; the URL above is the UI."
  else
    start_rc=$?
    info "WARNING: 'farna-control start --detach' exited ${start_rc}; the install itself succeeded."
    info "Start it later with: farna-control start --detach"
  fi
fi
