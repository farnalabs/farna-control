#!/usr/bin/env bash
# Install a signed, notarized Farna Control native .dmg for the current macOS user.
# The app bundle owns the service contract; this script only verifies/copies it.
#
# Usage: install.sh DMG_PATH [--no-telemetry-prompt] [--no-open]
#
# FAR-3037: the installer stops the running LaunchAgent before replacing the
# app, installs to the canonical space-free ``FarnaControl.app``, retires a
# legacy ``Farna Control.app`` once the new bundle verifies, and (unless
# ``--no-open`` / ``FARNA_CONTROL_NO_OPEN=1``) opens the UI after readiness.
#
# Product analytics (FAR-2741): the first-run install asks ONCE whether to send
# anonymous aggregate analytics, defaulting to OFF. Accepting writes the three
# FARNA_CONTROL_PRODUCT_ANALYTICS_* settings into the native config file
# (<data dir>/config.env, mode 600); declining writes nothing at all, so "no
# telemetry by default" stays true. The prompt is skipped when stdin is not a
# terminal or --no-telemetry-prompt is passed, so scripted installs never block.
set -euo pipefail
# FAR-3021: the installed app is signed, so nothing this installer runs may
# write __pycache__/*.pyc into it. `-B` on the bundled interpreter calls below
# is the belt-and-braces pair for this export.
export PYTHONDONTWRITEBYTECODE=1

DMG=""
NO_TELEMETRY_PROMPT=0
NO_OPEN=0
PRODUCT_ANALYTICS_ENDPOINT_URL="https://telemetry.farna.dev"
for argument in "$@"; do
  case "$argument" in
    --no-telemetry-prompt) NO_TELEMETRY_PROMPT=1 ;;
    --no-open) NO_OPEN=1 ;;
    -*) printf 'install.sh: unknown option: %s\n' "$argument" >&2; exit 1 ;;
    *)
      if [[ -n "$DMG" ]]; then
        printf 'usage: install.sh DMG_PATH [--no-telemetry-prompt] [--no-open]\n' >&2
        exit 1
      fi
      DMG="$argument"
      ;;
  esac
done
[[ -n "$DMG" ]] || { printf 'usage: install.sh DMG_PATH [--no-telemetry-prompt] [--no-open]\n' >&2; exit 1; }
# CI and headless installs must never launch a browser.
if [[ "${FARNA_CONTROL_NO_OPEN:-}" == '1' ]]; then
  NO_OPEN=1
fi
# Defensive: normalize path by stripping any duplicate .dmg extension (guard against .dmg.dmg bug)
while [[ "$DMG" == *.dmg.dmg ]]; do
  DMG="${DMG%.dmg}"
  printf 'install.sh: normalized duplicate .dmg extension -> %s\n' "$DMG" >&2
done
[[ -f "$DMG" ]] || { echo "ERROR: DMG not found: $DMG" >&2; exit 1; }
[[ "$(uname -s)" == Darwin ]] || { echo 'ERROR: this installer requires macOS' >&2; exit 1; }
HOST_ARCH="$(uname -m)"
case "$HOST_ARCH" in
  arm64|x86_64) ;;
  *) echo "ERROR: unsupported macOS architecture: $HOST_ARCH" >&2; exit 1 ;;
esac
case "$(basename "$DMG")" in
  *-macos-arm64.dmg) EXPECTED_ARCH=arm64 ;;
  *-macos-x86_64.dmg) EXPECTED_ARCH=x86_64 ;;
  *) EXPECTED_ARCH='' ;;
esac
if [[ -n "$EXPECTED_ARCH" && "$HOST_ARCH" != "$EXPECTED_ARCH" ]]; then
  echo "ERROR: native installer filename architecture mismatch: host=$HOST_ARCH artifact=$EXPECTED_ARCH" >&2
  exit 1
fi
MOUNT=$(mktemp -d)
MOUNT_ATTACHED=0
# The atomic-swap staging/backup paths are set once INSTALL_ROOT is known; the
# EXIT trap removes a staged copy left behind by any failure before the swap.
STAGED_TARGET=""
BACKUP_TARGET=""
cleanup() {
  local status=$?
  set +e
  if [[ -n "${STAGED_TARGET:-}" && -e "$STAGED_TARGET" ]]; then
    rm -rf "$STAGED_TARGET" 2>/dev/null || echo "ERROR: cleanup could not remove the staged app ${STAGED_TARGET}" >&2
  fi
  if [[ "$MOUNT_ATTACHED" -eq 1 ]]; then
    detach_status=1
    for _attempt in 1 2 3; do
      if hdiutil detach "$MOUNT" >/dev/null 2>&1; then
        detach_status=0
      fi
      if [[ "$detach_status" -eq 0 ]] && ! hdiutil info | grep -Fq "${MOUNT}"; then
        break
      fi
      sleep 1
    done
    if [[ "$detach_status" -ne 0 ]] || hdiutil info | grep -Fq "${MOUNT}"; then
      echo "ERROR: cleanup could not detach mounted volume ${MOUNT}" >&2
      [[ "$status" -eq 0 ]] && status=1
    fi
  fi
  rmdir "$MOUNT" 2>/dev/null || {
    echo "ERROR: cleanup could not remove temporary mount directory ${MOUNT}" >&2
    [[ "$status" -eq 0 ]] && status=1
  }
  return "$status"
}
trap cleanup EXIT
hdiutil verify "$DMG" >/dev/null
codesign --verify --verbose=2 "$DMG"
hdiutil attach "$DMG" -mountpoint "$MOUNT" -nobrowse -readonly >/dev/null
MOUNT_ATTACHED=1
# The mounted volume ships "Farna Control.app", but the DMG itself may be
# renamed (the installer accepts any DMG path, including one with spaces), so
# derive APP from the bundle actually present on the volume rather than from
# the DMG filename.
app_count=0
APP=''
while IFS= read -r candidate; do
  APP="$candidate"
  app_count=$((app_count + 1))
done < <(for candidate in "$MOUNT"/*.app; do [[ -d "$candidate" && ! -L "$candidate" ]] && printf '%s\n' "$candidate"; done)
[[ "$app_count" -eq 1 ]] || { echo "ERROR: expected exactly one non-symlink .app bundle on the DMG, found ${app_count}" >&2; exit 1; }
[[ -d "$APP" && ! -L "$APP" ]] || { echo 'ERROR: DMG does not contain the expected non-symlink .app bundle' >&2; exit 1; }
codesign --verify --deep --strict "$APP"
# FAR-3318: the bundled MXC executor is staged at the launcher's install-root
# path (<bundle>/mxc/mxc-exec-mac). The app's code-signature seal above already
# detects a missing or modified executor; this states the path explicitly so a
# bundle built without it fails closed with an actionable message.
MXC_DIR="$APP/Contents/Resources/bundle/mxc"
[[ -x "$MXC_DIR/mxc-exec-mac" ]] || {
  echo "ERROR: app bundle is missing the executable MXC executor: $MXC_DIR/mxc-exec-mac" >&2
  exit 1
}
[[ -s "$MXC_DIR/LICENSE" ]] || {
  echo "ERROR: app bundle is missing the MXC licence: $MXC_DIR/LICENSE" >&2
  exit 1
}
# The executor itself must carry a valid code signature (the app's deep-strict
# seal above already covers it; this names the exact failure if it is unsigned
# or modified).
codesign --verify --strict "$MXC_DIR/mxc-exec-mac" || {
  echo "ERROR: the bundled MXC executor failed codesign verification: $MXC_DIR/mxc-exec-mac" >&2
  exit 1
}
LAUNCHER="$APP/Contents/MacOS/FarnaControl"
[[ -f "$LAUNCHER" && ! -L "$LAUNCHER" ]] || { echo "ERROR: app bundle is missing its native launcher: $LAUNCHER" >&2; exit 1; }
LAUNCHER_FILE_OUTPUT="$(file "$LAUNCHER" 2>&1)"
case "$LAUNCHER_FILE_OUTPUT" in
  *'Mach-O 64-bit executable arm64'*) APP_ARCH=arm64 ;;
  *'Mach-O 64-bit executable x86_64'*) APP_ARCH=x86_64 ;;
  *) echo "ERROR: app launcher is not a supported 64-bit Mach-O executable: $LAUNCHER_FILE_OUTPUT" >&2; exit 1 ;;
esac
[[ "$HOST_ARCH" == "$APP_ARCH" ]] || {
  echo "ERROR: mounted app architecture mismatch: host=$HOST_ARCH app=$APP_ARCH" >&2
  exit 1
}
if [[ "${FARNA_CONTROL_MACOS_REHEARSAL_ALLOW_UNSTAPLED_TICKET:-}" == '1' && "${FARNA_CONTROL_MACOS_REHEARSAL_ALLOW_UNSTAPLED_TICKET_REASON:-}" == 'apple_cloudkit_ticket_unavailable' ]]; then
  printf '%s\n' '::warning::Rehearsal-only: deferring mounted-app Gatekeeper assessment because the Apple CloudKit notarization ticket is unavailable.' >&2
elif [[ "${FARNA_CONTROL_MACOS_REHEARSAL_ALLOW_UNSTAPLED_TICKET:-}" == '1' && "${FARNA_CONTROL_MACOS_REHEARSAL_ALLOW_UNSTAPLED_TICKET_REASON:-}" == 'apple_notarization_pending' ]]; then
  # FAR-2577: Apple is still processing the submission, so no ticket exists yet.
  printf '%s\n' '::warning::Rehearsal-only: deferring mounted-app Gatekeeper assessment because Apple notarization is still pending.' >&2
else
  spctl --assess --type execute "$APP"
fi
DEFAULT_INSTALL_ROOT="$HOME/Library/Application Support/Farna Control"
LEGACY_INSTALL_ROOT="$HOME/Library/Application Support/Modulo"
LEGACY_PLIST="$HOME/Library/LaunchAgents/run.modulo.launcher.plist"
LEGACY_LABEL="$(basename "$LEGACY_PLIST" .plist)"
# One-time migration from the pre-rebrand macOS install/data root (FAR-3021).
# Only an explicit FARNA_CONTROL_DATA_DIR suppresses it; an install-root
# override does not, because the data dir is what is being migrated. The
# pre-rebrand agent is always unloaded and removed, the migration fails closed
# if the label is somehow still loaded, and the legacy root is moved only when
# the new default root does not exist.
if [[ -z "${FARNA_CONTROL_DATA_DIR:-}" ]]; then
  if [[ -e "$LEGACY_PLIST" ]]; then
    /bin/launchctl unload -w "$LEGACY_PLIST" >/dev/null 2>&1 || true
    if /bin/launchctl print "gui/$(id -u)/$LEGACY_LABEL" >/dev/null 2>&1; then
      echo "ERROR: the pre-rebrand Farna Control service ($LEGACY_LABEL) is still loaded; stop it before upgrading." >&2
      exit 1
    fi
    rm -f "$LEGACY_PLIST"
  fi
  if [[ -d "$LEGACY_INSTALL_ROOT" && ! -e "$DEFAULT_INSTALL_ROOT" ]]; then
    printf 'install.sh: migrating the pre-rebrand macOS install root: %s -> %s\n' "$LEGACY_INSTALL_ROOT" "$DEFAULT_INSTALL_ROOT" >&2
    mv "$LEGACY_INSTALL_ROOT" "$DEFAULT_INSTALL_ROOT"
  fi
fi
INSTALL_ROOT="${FARNA_CONTROL_INSTALL_ROOT:-$DEFAULT_INSTALL_ROOT}"
mkdir -p "$INSTALL_ROOT"
# FAR-3037: install under the canonical space-free bundle name. The space in
# the display-name directory ("Farna Control.app") can wedge stale
# LaunchServices/TCC/AMFI state after a partial replacement; the user-facing
# name comes from CFBundleDisplayName/CFBundleName inside the bundle.
TARGET="$INSTALL_ROOT/FarnaControl.app"
# The installed launcher mirrors the mounted one; derive it from LAUNCHER so the
# retired product name stays out of this file (brand-consistency gate).
INSTALLED_LAUNCHER="$TARGET${LAUNCHER#"$APP"}"
# The installed bundle root mirrors the launcher shim's own layout expression
# ("<Contents>/Resources/bundle"); the pre-upgrade snapshot uses it only to
# reach the bundle's own pg_dump, never a hard-coded binary path.
INSTALLED_BUNDLE="$TARGET/Contents/Resources/bundle"
PLIST="$HOME/Library/LaunchAgents/dev.farna.control.launcher.plist"
LAUNCHD_LABEL="dev.farna.control.launcher"
DATA_DIR="${FARNA_CONTROL_DATA_DIR:-$DEFAULT_INSTALL_ROOT/data}"
# FAR-3040: an in-place bundle swap must take a pre-upgrade database snapshot
# BEFORE the service is stopped and the app replaced, exactly as the Linux
# installer enforces (ADR 031 Decision 7; docs/upgrade-process.md). The dump
# runs through the INSTALLED launcher's own `backup` command, so the snapshot
# layout, its completeness proof and the restore command are the ones
# `farna-control restore` already understands - this installer never
# reimplements pg_dump. Any failure aborts here, BEFORE anything is stopped or
# replaced, so the existing install is untouched and the new bundle never runs
# a migration without a recovery point.
# BEGIN pre_upgrade_snapshot
UPGRADE_SNAPSHOT_PATH=""
pre_upgrade_snapshot() {
  if [[ ! -f "$DATA_DIR/pgdata/PG_VERSION" ]]; then
    # Installed but never started (or a fresh install): the launchd stack has
    # not created its bundled PostgreSQL cluster yet, so there is no database
    # and no recovery point to take. Skipping is correct - the first start
    # after the upgrade initialises the database from scratch - and is
    # reported rather than failing the install.
    printf 'pre-upgrade snapshot: skipped - no database yet (%s/pgdata has no PG_VERSION).\n' "$DATA_DIR"
    printf '  The app has not completed its first start, so there is nothing to dump and no migration can lose data.\n'
    return 0
  fi
  if [[ ! -x "$INSTALLED_LAUNCHER" ]]; then
    printf 'ERROR: cannot take the pre-upgrade database snapshot: a database exists in %s but the installed launcher is missing: %s\n' "$DATA_DIR" "$INSTALLED_LAUNCHER" >&2
    printf '       the upgrade is ABORTED; nothing was stopped or replaced.\n' >&2
    exit 1
  fi
  local snapshot_dir
  snapshot_dir="$INSTALL_ROOT/backups/pre-upgrade-snapshot-$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$INSTALL_ROOT/backups"
  printf 'pre-upgrade snapshot: dumping the database to %s (the service may keep running)...\n' "$snapshot_dir"
  # The installed launcher's `backup` command shells out to the bundled
  # pg_dump. The launcher shim puts the bundle's own bin directories on PATH;
  # prepend the same directories here, derived from the installed bundle, so an
  # older installed launcher that predates that PATH export still finds its
  # pg_dump without any hard-coded binary path.
  if ! PATH="$INSTALLED_BUNDLE/runtime/bin:$INSTALLED_BUNDLE/pg/bin:$INSTALLED_BUNDLE/redis:$PATH" \
      "$INSTALLED_LAUNCHER" backup --data-dir "$DATA_DIR" --output-dir "$snapshot_dir"; then
    printf 'ERROR: the pre-upgrade database snapshot FAILED; the upgrade is ABORTED.\n' >&2
    printf '       Nothing was stopped or replaced - the running service and the installed app are untouched.\n' >&2
    printf '       The bundled database must be running to dump it: start the app (open it, or load its LaunchAgent), then re-run this installer. A database is never migrated without a recovery point.\n' >&2
    exit 1
  fi
  if [[ ! -f "$snapshot_dir/backup-info.json" ]]; then
    printf 'ERROR: the pre-upgrade backup exited 0 but wrote no backup-info.json in %s; the upgrade is ABORTED and nothing was replaced.\n' "$snapshot_dir" >&2
    exit 1
  fi
  UPGRADE_SNAPSHOT_PATH="$snapshot_dir"
  printf 'Pre-upgrade snapshot taken: %s\n' "$UPGRADE_SNAPSHOT_PATH"
  printf '  Restore from it later with:\n    "%s" restore "%s" --data-dir "%s" --yes\n' "$INSTALLED_LAUNCHER" "$UPGRADE_SNAPSHOT_PATH" "$DATA_DIR"
}
pre_upgrade_snapshot
# END pre_upgrade_snapshot
# Replacing a RUNNING bundle with ditto fails ("Operation not permitted") and
# can leave a half-written, unsigned bundle while the old process keeps
# running. Boot the LaunchAgent out FIRST, then wait (bounded to 30s) until
# launchd reports the service absent; fail closed rather than copy over it.
/bin/launchctl bootout "gui/$(id -u)/$LAUNCHD_LABEL" >/dev/null 2>&1 \
  || /bin/launchctl unload -w "$PLIST" >/dev/null 2>&1 || true
agent_stopped=0
for ((_stop_attempt = 0; _stop_attempt < 30; _stop_attempt++)); do
  if ! /bin/launchctl print "gui/$(id -u)/$LAUNCHD_LABEL" >/dev/null 2>&1; then
    agent_stopped=1
    break
  fi
  sleep 1
done
if [[ "$agent_stopped" -ne 1 ]]; then
  echo "ERROR: the Farna Control LaunchAgent ($LAUNCHD_LABEL) is still loaded; stop it before upgrading:" >&2
  echo "       /bin/launchctl bootout gui/$(id -u)/$LAUNCHD_LABEL" >&2
  exit 1
fi
# Stage the mounted app beside the install target and prove the copy's seal
# BEFORE touching the working bundle. A future same-name upgrade must never
# destroy the only working install when the copy or codesign verify fails.
STAGED_TARGET="$INSTALL_ROOT/.FarnaControl.app.new.$$"
BACKUP_TARGET="$INSTALL_ROOT/.FarnaControl.app.previous.$$"
rm -rf "$STAGED_TARGET" "$BACKUP_TARGET"
# ditto preserves the signature-relevant metadata (extended attributes,
# resource forks, timestamps) that `cp -R` can drop, which breaks the seal of a
# signed app. This is the macOS-recommended way to copy a signed bundle.
/usr/bin/ditto "$APP" "$STAGED_TARGET"
# Prove the staged copy kept the seal BEFORE launchd can start anything: a
# broken copy is an install-time failure that leaves the working bundle intact.
if ! codesign --verify --deep --strict "$STAGED_TARGET"; then
  echo "ERROR: the staged app failed code-signature verification: $STAGED_TARGET" >&2
  echo "       the installer copy is broken; the installed app was not touched; re-run from the DMG" >&2
  exit 1
fi
# Swap atomically: move the working bundle aside, move the verified staged copy
# into place, and restore the old bundle if that move fails.
had_target=0
if [[ -e "$TARGET" || -L "$TARGET" ]]; then
  mv "$TARGET" "$BACKUP_TARGET"
  had_target=1
fi
if ! mv "$STAGED_TARGET" "$TARGET"; then
  if [[ "$had_target" -eq 1 ]] && ! mv "$BACKUP_TARGET" "$TARGET"; then
    echo "ERROR: could not restore the previous app from $BACKUP_TARGET" >&2
  fi
  echo "ERROR: could not move the verified app into place: $TARGET" >&2
  exit 1
fi
# FAR-3037: retire the old display-name bundle ONLY after the new bundle
# verifies, so a failed upgrade never destroys the working install. Never
# follow a symlink; move the legacy tree to the Trash (best effort, logged).
LEGACY_TARGET="$INSTALL_ROOT/Farna Control.app"
if [[ -L "$LEGACY_TARGET" ]]; then
  printf 'install.sh: leaving the legacy symlink in place (not following it): %s\n' "$LEGACY_TARGET" >&2
elif [[ -d "$LEGACY_TARGET" ]]; then
  mkdir -p "$HOME/.Trash"
  legacy_trash="$HOME/.Trash/Farna Control.app.old-$(date +%Y%m%d%H%M%S)"
  if mv "$LEGACY_TARGET" "$legacy_trash"; then
    printf 'install.sh: moved the legacy app aside: %s\n' "$legacy_trash"
  else
    printf 'warning: could not move the legacy app aside; remove it by hand after stopping Farna Control: %s\n' "$LEGACY_TARGET" >&2
  fi
fi
# Verify the copied, relocatable app—not the mounted source bundle—can import
# the supervisor with the same clean environment used by launchd children.
env -u PYTHONPATH -u PYTHONHOME \
  "$TARGET/Contents/Resources/bundle/runtime/bin/python3" -B \
  -c 'import farna.launcher.supervisor'
mkdir -p "$HOME/Library/LaunchAgents"

configure_product_analytics() {
  # Ask ONCE (first run, interactive terminal) whether to send anonymous
  # aggregate analytics. Default OFF; decline writes nothing.
  local config_path existing endpoint secret enabled answer instance_secret
  config_path="$DATA_DIR/config.env"
  if [[ -n "${FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL:-}" \
     || -n "${FARNA_CONTROL_PRODUCT_ANALYTICS_INSTANCE_SECRET:-}" \
     || -n "${FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED:-}" ]]; then
    printf 'product analytics: configured through the environment; leaving %s unchanged\n' "$config_path"
    return 0
  fi
  existing=""
  if [[ -f "$config_path" ]]; then
    existing="$(cat "$config_path")"
  fi
  endpoint="$(printf '%s\n' "$existing" | sed -n 's/^FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL=//p' | head -n 1)"
  secret="$(printf '%s\n' "$existing" | sed -n 's/^FARNA_CONTROL_PRODUCT_ANALYTICS_INSTANCE_SECRET=//p' | head -n 1)"
  enabled="$(printf '%s\n' "$existing" | sed -n 's/^FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED=//p' | head -n 1)"
  if [[ -n "$endpoint" || -n "$secret" || -n "$enabled" ]] || [[ -e "$config_path" ]]; then
    if [[ -n "$endpoint$secret$enabled" ]]; then
      printf 'product analytics: keeping the existing opt-in settings in %s\n' "$config_path"
    fi
    return 0
  fi
  if [[ "$NO_TELEMETRY_PROMPT" -eq 1 ]]; then
    printf 'product analytics: off (--no-telemetry-prompt; the default)\n'
    return 0
  fi
  if [[ ! -t 0 ]]; then
    printf 'product analytics: off (non-interactive install; the default)\n'
    return 0
  fi

  printf '\nFarna Control can send anonymous product analytics to Farnalabs.\n'
  printf 'It is OFF unless you choose to turn it on now. You can turn it off\n'
  printf 'later in the app (Administration, Product analytics); turning it on\n'
  printf 'after declining requires updating the instance configuration.\n\n'
  printf 'If you turn it on, once a day this instance sends aggregate counts only:\n'
  printf '  - how many organisations, pipelines, agents, schemas, teams, model\n'
  printf '    backends, connector instances and triggers exist\n'
  printf '  - run statistics (counts, durations and outcomes)\n'
  printf '  - counts of error families\n'
  printf '  - an inventory of which provider and connector types are in use\n'
  printf 'No prompts, pipeline outputs, credentials or customer content are sent.\n'
  printf 'It goes to the Farnalabs telemetry service at %s.\n\n' "$PRODUCT_ANALYTICS_ENDPOINT_URL"
  printf 'Send anonymous aggregate product analytics? [y/N] '
  answer=""
  read -r answer || answer=""
  case "$answer" in
    [Yy] | [Yy][Ee][Ss]) ;;
    *)
      printf 'product analytics: off (the default)\n'
      return 0
      ;;
  esac

  instance_secret=""
  if command -v openssl >/dev/null 2>&1; then
    instance_secret="$(openssl rand -hex 32)" || instance_secret=""
  fi
  [[ -n "$instance_secret" ]] || { printf 'ERROR: could not generate the product-analytics instance secret with openssl\n' >&2; exit 1; }
  mkdir -p "$DATA_DIR"
  chmod 700 "$DATA_DIR"
  ( umask 077
    {
      printf 'FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL=%s\n' "$PRODUCT_ANALYTICS_ENDPOINT_URL"
      printf 'FARNA_CONTROL_PRODUCT_ANALYTICS_INSTANCE_SECRET=%s\n' "$instance_secret"
      printf 'FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED=true\n'
    } > "$config_path"
  )
  chmod 600 "$config_path"
  printf 'product analytics: on, recorded in %s (mode 600; never commit this file)\n' "$config_path"
}

# FAR-3546: create the default host workspace folder for the built-in runner.
# Idempotent and non-destructive: an existing folder is kept exactly as it is.
# Precedence mirrors the launcher: operator environment > existing config.env
# (so an upgrade keeps a previously persisted custom folder) > default.
_workspace_dir_persisted=""
if [[ -z "${FARNA_CONTROL_LOCAL_WORKSPACE_DIR:-}" && -f "$DATA_DIR/config.env" ]]; then
  _workspace_dir_persisted="$(sed -n 's/^FARNA_CONTROL_LOCAL_WORKSPACE_DIR=//p' "$DATA_DIR/config.env" | head -n 1)"
fi
WORKSPACE_DIR="${FARNA_CONTROL_LOCAL_WORKSPACE_DIR:-${_workspace_dir_persisted:-$HOME/.farna-control/workspace}}"
case "$WORKSPACE_DIR" in
  /*) ;;
  *) echo "ERROR: FARNA_CONTROL_LOCAL_WORKSPACE_DIR must be an absolute path: $WORKSPACE_DIR" >&2; exit 1 ;;
esac
if [[ ! -d "$WORKSPACE_DIR" ]]; then
  if [[ -e "$WORKSPACE_DIR" ]]; then
    echo "ERROR: default workspace path $WORKSPACE_DIR exists but is not a directory" >&2
    exit 1
  fi
  mkdir -p "$WORKSPACE_DIR" || { echo "ERROR: could not create default workspace directory $WORKSPACE_DIR" >&2; exit 1; }
  chmod 700 "$WORKSPACE_DIR" 2>/dev/null || true
fi

persist_local_workspace_dir() {
  # Persist the resolved default workspace folder into config.env so the
  # LaunchAgent (which does not inherit an interactive shell environment) and
  # the installer agree on the same path. Preserves every other line and keeps
  # the file owner-only (mode 600).
  local config_path="$1" existing="" temp_path
  mkdir -p "$(dirname "$config_path")" || return 1
  chmod 700 "$(dirname "$config_path")" 2>/dev/null || true
  if [[ -f "$config_path" ]]; then
    existing="$(cat -- "$config_path")" || return 1
  fi
  temp_path="${config_path}.workspace.$$"
  (
    umask 077
    {
      if [[ -n "$existing" ]]; then
        printf '%s\n' "$existing" | sed '/^FARNA_CONTROL_LOCAL_WORKSPACE_DIR=/d'
      fi
      printf 'FARNA_CONTROL_LOCAL_WORKSPACE_DIR=%s\n' "$WORKSPACE_DIR"
    } > "$temp_path"
  ) || { rm -f "$temp_path"; return 1; }
  chmod 600 "$temp_path" || { rm -f "$temp_path"; return 1; }
  mv -f "$temp_path" "$config_path"
}

configure_product_analytics
persist_local_workspace_dir "$DATA_DIR/config.env" || { echo "ERROR: could not persist FARNA_CONTROL_LOCAL_WORKSPACE_DIR in $DATA_DIR/config.env" >&2; exit 1; }
PYTHONPATH="$TARGET/Contents/Resources/bundle/backend/src:$TARGET/Contents/Resources/bundle/backend/.venv/lib/python3.12/site-packages" \
  "$TARGET/Contents/Resources/bundle/runtime/bin/python3" -B - "$TARGET" "$PLIST" "$DATA_DIR" <<'PY'
import sys
from pathlib import Path
from farna.launcher.service import render_launchd_plist
app = Path(sys.argv[1])
plist_path = Path(sys.argv[2])
data_dir = Path(sys.argv[3])
plist_path.write_text(render_launchd_plist(app / 'Contents/MacOS/FarnaControl', data_dir=data_dir), encoding='utf-8')
PY
/bin/launchctl unload -w "$PLIST" >/dev/null 2>&1 || true
load_ok=0
for _attempt in 1 2 3; do
  if /bin/launchctl load -w "$PLIST"; then
    load_ok=1
    break
  fi
  [[ "$_attempt" -lt 3 ]] && sleep 1
done
[[ "$load_ok" -eq 1 ]] || {
  echo "ERROR: could not load the Farna Control LaunchAgent after 3 attempts" >&2
  if [[ -n "${BACKUP_TARGET:-}" && -e "$BACKUP_TARGET" ]]; then
    echo "       the previous app is preserved at: $BACKUP_TARGET" >&2
  fi
  exit 1
}
# The new agent loaded, so the previous bundle is no longer needed.
if [[ -n "${BACKUP_TARGET:-}" && -e "$BACKUP_TARGET" ]]; then
  rm -rf "$BACKUP_TARGET"
fi
# FAR-3037: open the UI once the service is ready. The 0.4.2 `open` command
# does NOT wait for readiness, so poll /healthz/ready here with a bounded budget
# (120s) before invoking it. Opt out with --no-open or FARNA_CONTROL_NO_OPEN=1
# so CI and headless installs never launch a browser. The open is best effort:
# a browser failure is a warning, never an install failure.
if [[ "$NO_OPEN" -eq 1 ]]; then
  printf 'install.sh: skipping the browser launch (--no-open / FARNA_CONTROL_NO_OPEN=1)\n'
else
  ready=0
  if PYTHONPATH="$TARGET/Contents/Resources/bundle/backend/src:$TARGET/Contents/Resources/bundle/backend/.venv/lib/python3.12/site-packages" \
    "$TARGET/Contents/Resources/bundle/runtime/bin/python3" -B - "$DATA_DIR" <<'PY'
import sys
import time
from pathlib import Path
from farna.launcher.ui import probe_ready, read_api_port

data_dir = Path(sys.argv[1])
deadline = time.monotonic() + 120.0
while True:
    try:
        port = read_api_port(data_dir)
    except Exception:
        port = None
    if port is not None and probe_ready(port):
        raise SystemExit(0)
    if time.monotonic() >= deadline:
        raise SystemExit(1)
    time.sleep(1.0)
PY
  then
    ready=1
  fi
  if [[ "$ready" -eq 1 ]]; then
    if ! "$INSTALLED_LAUNCHER" open --data-dir "$DATA_DIR"; then
      printf 'warning: could not open a browser; open the Farna Control UI with: "%s" open --data-dir "%s"\n' "$INSTALLED_LAUNCHER" "$DATA_DIR" >&2
    fi
  else
    printf 'warning: the Farna Control service did not report ready within 120s; open the UI with: "%s" open --data-dir "%s"\n' "$INSTALLED_LAUNCHER" "$DATA_DIR" >&2
  fi
fi
printf 'Farna Control installed at %s\n' "$TARGET"
printf '\n'
printf 'The install creates no login account. The app starts now through its LaunchAgent\n'
printf 'and bootstraps the database on that first start. Once the app is ready, open it in\n'
printf 'your browser: it shows the first-run setup screen at /setup, where you create the\n'
printf 'first administrator. For a headless install with no browser, create that account\n'
printf 'with the launcher inside the app bundle (there is no farna-control on PATH):\n'
printf '  "%s" users add you@example.com --admin --data-dir "%s"\n' "$INSTALLED_LAUNCHER" "$DATA_DIR"
printf 'No account goes in %s/config.env: the launcher rewrites that file on every\n' "$DATA_DIR"
printf 'start with its fixed set of runtime keys, so a hand-added account would not survive.\n'
