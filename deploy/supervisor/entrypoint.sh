#!/bin/sh
# Farna Control all-in-one container entrypoint.
#
# FAR-2667: the pre-upgrade database snapshot is taken HERE, immediately
# before the migrations run, because at this point
#   - the application is stopped (supervisord has not started anything),
#   - the database is up (compose gates on its healthcheck), and
#   - the operator cannot forget it.
# A snapshot the operator has to remember to create is weaker than one the
# container cannot skip: if this step fails, `set -e` aborts the boot and NO
# migration is applied.
#
# ORDER (FAR-2659 + FAR-2667, pinned by test): alignment guard -> snapshot ->
# migrate. A database from a NEWER release skips the whole migration block
# (snapshot included), so nothing is dumped or migrated; a migration that is
# actually PENDING is the only case that takes a snapshot, so a release that
# migrates and then crash-loops cannot rotate its own recovery point away on
# every restart.
#
# The snapshot lives on the /backups mount, never inside the postgres_data
# volume: it survives image replacement and `compose down` (but NOT
# `compose down -v`), does not double the volume the 98%-capacity monitor
# watches, and is reachable while Postgres is stopped (which is exactly when a
# restore runs). The compose file mounts a pre-created, image-owned volume
# there: an operator-supplied bind mount must be writable by the container user
# or the boot aborts with the ownership fix named.
set -eu

echo "Running database migrations..."

# FAR-3132 / ADR 072 Decision 3: a container whose database is AHEAD of its own
# head must SKIP its migration and serve, never crash-loop one step later. Ask
# the shared alignment module for the verdict in REPORT mode (one token on
# stdout, always exit 0 - ADR 072 makes the boot guard a reporter and never a
# refusal). Passing the alignment check is NOT enough on its own: an N-1 image
# that skipped it would still reach `alembic upgrade heads`, fail with "Can't
# locate revision identified by <N>", and `set -e` would end the container.
ALIGNMENT_STATE="$(python -m farna.db.alignment --report)" || ALIGNMENT_STATE="ok"
SKIP_MIGRATION=0
if [ "$ALIGNMENT_STATE" = "ahead" ]; then
  echo "SKIP MIGRATION: the database is AHEAD of this image (farna-control ${FARNA_CONTROL_VERSION:-unknown}); this container does not own the migration and will serve the existing schema (ADR 072 Decision 3). The reason was logged above." >&2
  SKIP_MIGRATION=1
fi
# FAR-3132: when a separate deployment step (the Helm migration Job) owns the
# schema it sets this, and the all-in-one container never migrates.
case "${FARNA_CONTROL_SKIP_BOOT_MIGRATION:-}" in
  1 | true | TRUE | yes)
    echo "SKIP MIGRATION: FARNA_CONTROL_SKIP_BOOT_MIGRATION is set; a separate migration step owns this schema (ADR 072 Decision 3)." >&2
    SKIP_MIGRATION=1
    ;;
  *)
    # Unset/anything else: this container keeps ownership and migrates on boot.
    : ;;
esac

if [ "$SKIP_MIGRATION" -eq 0 ]; then
  # FAR-2667: the snapshot is taken only when a durable snapshot directory is
  # wired. The compose deployment sets FARNA_CONTROL_SNAPSHOT_DIR=/backups; a
  # non-compose all-in-one deployment that does not set it keeps booting (the
  # migrations fall back to DATABASE_URL) instead of hard-requiring
  # DATABASE_ADMIN_URL on a pristine or already-at-head database.
  if [ -n "${FARNA_CONTROL_SNAPSHOT_DIR:-}" ]; then
    snapshot_dir="$FARNA_CONTROL_SNAPSHOT_DIR"
    # pg_dump must run as the OWNER role: farna_control_app is NOBYPASSRLS, so a
    # dump through it would read only the rows its session can see and produce a
    # trailer-complete but ROW-PARTIAL snapshot. Refuse rather than silently fall
    # back to DATABASE_URL (the application role).
    if [ -z "${DATABASE_ADMIN_URL:-}" ]; then
      echo "ERROR: FARNA_CONTROL_SNAPSHOT_DIR is set but DATABASE_ADMIN_URL is not, so the pre-upgrade snapshot cannot dump as the owner role. Set DATABASE_ADMIN_URL (the migration/owner connection URL) — a dump through the NOBYPASSRLS application role would be silently incomplete. No migration has been applied." >&2
      exit 1
    fi

    echo "Pre-upgrade database snapshot (FAR-2667)..."
    if [ -n "${FARNA_CONTROL_VERSION:-}" ]; then
      snapshot="$(python -m farna.launcher.upgrade \
        --db-url "$DATABASE_ADMIN_URL" \
        --output-dir "$snapshot_dir" \
        --release "$FARNA_CONTROL_VERSION" \
        --skip-if-pristine)"
    else
      snapshot="$(python -m farna.launcher.upgrade \
        --db-url "$DATABASE_ADMIN_URL" \
        --output-dir "$snapshot_dir" \
        --skip-if-pristine)"
    fi

    if [ -n "$snapshot" ]; then
      echo "Pre-upgrade snapshot verified: $snapshot"
      echo "  Restore a bad release with: ./compose-restore.sh --confirm $snapshot"
    else
      echo "No pre-upgrade snapshot was needed (fresh database or no migration pending) — see the line above."
    fi
  else
    if ! python -m farna.launcher.backup_gate --owner all-in-one-boot; then
      echo "FATAL: boot migration stopped by the migration backup acknowledgement gate (see above). No migration was applied." >&2
      exit 1
    fi
  fi

  alembic upgrade heads
  echo "Migrations complete."
else
  echo "Migrations skipped (see the SKIP MIGRATION line above). Starting the stack against the existing schema."
fi

# FAR-2911: the all-in-one image does not run the native launcher, so it mints
# its own Ed25519 evidence signing key on first boot through the SAME
# load_or_create_evidence_signing_key. The compose file mounts the
# `evidence_data` named volume at /var/lib/farna/evidence (created and chowned
# to www-data in the Dockerfile), so the key survives image replacement and is
# shared by the API that signs (supervisord passes this process's environment to
# every program). An operator inline key or key file wins and nothing is minted;
# a mint that cannot write stops the boot instead of starting unable to sign.
# Never prints key material.
EVIDENCE_KEY_DIR="${FARNA_CONTROL_EVIDENCE_KEY_DIR:-/var/lib/farna/evidence}"
EVIDENCE_KEY_FILE="$(python -m farna.launcher.evidence_key --key-dir "$EVIDENCE_KEY_DIR")" || {
  echo "FATAL: evidence signing key could not be prepared (see the FATAL line above); refusing to start unable to sign evidence." >&2
  exit 1
}
if [ -n "$EVIDENCE_KEY_FILE" ]; then
  export FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE="$EVIDENCE_KEY_FILE"
  echo "Evidence signing key ready: $EVIDENCE_KEY_FILE"
fi

echo "Starting supervisord..."
exec supervisord -c /etc/supervisor/conf.d/supervisord.conf
