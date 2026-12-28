#!/bin/bash
set -e

# Fly.io [release] command — runs ONCE per deploy on a single instance BEFORE
# the new machines roll out. This is the single migrator: the boot-time
# migration race (every machine running `alembic upgrade heads` simultaneously,
# serialised by a Postgres advisory lock, losers FATALing) disappears because
# migrations happen exactly once, up front, before any machine boots.
#
# Mirrors the common bootstrap section of entrypoint.sh (bootstrap_db.py, fixed
# URLs, role bootstrap) so the release instance prepares the DB exactly like an
# app boot would, then applies migrations with a bounded retry loop.

# Production defaults match the Fly image layout (/app and /tmp). The two
# overrides exist solely so the entrypoint contract tests can execute this
# script against a throwaway app root and release tmp directory without touching
# the host filesystem; leave them unset in production.
APP_ROOT="${FARNA_CONTROL_APP_ROOT:-/app}"
RELEASE_TMP="${FARNA_CONTROL_RELEASE_TMP:-/tmp}"
export PYTHONPATH="$APP_ROOT/src:${PYTHONPATH:-}"

echo "=== Release: single-migrator bootstrap + migrations ==="

# Fix DATABASE_URL and create alembic_version (same as entrypoint).
python3 "$APP_ROOT/deploy/fly/bootstrap_db.py"

if [[ -f "$RELEASE_TMP/database_url.env" ]]; then
  DATABASE_URL="$(cat "$RELEASE_TMP/database_url.env")"
  export DATABASE_URL
fi

if [[ -f "$RELEASE_TMP/database_admin_url.env" ]]; then
  DATABASE_ADMIN_URL="$(cat "$RELEASE_TMP/database_admin_url.env")"
  export DATABASE_ADMIN_URL
fi

# Create the farna_control_app role if missing (non-fatal on failure).
python3 -m farna.db.bootstrap_role || echo "  WARNING: role bootstrap failed (non-fatal)"

# FAR-3132 / ADR 072 Decision 3: the release command is the single migration
# owner on Fly, and it must SKIP the migration when the database is AHEAD of
# this image rather than refusing or failing - the image still starts and
# serves the existing schema. Ask the shared alignment reporter for the verdict
# in REPORT mode (one token on stdout, always exit 0; ADR 072 makes the boot
# guard a reporter and never a refusal). The default mode also proceeds now,
# but report mode gives this script the token it branches on.
if ! ALIGNMENT_STATE="$(python3 -m farna.db.alignment --report)"; then
  echo "  WARNING: alignment reporter failed; treating the database as not ahead and continuing to the migration loop" >&2
  ALIGNMENT_STATE="ok"
fi
SKIP_MIGRATION=0
if [[ "$ALIGNMENT_STATE" = "ahead" ]]; then
  echo "SKIP MIGRATION: the database is AHEAD of this image (farna-control ${FARNA_CONTROL_VERSION:-unknown}); this release does not own the migration and the machines will serve the existing schema (ADR 072 Decision 3). The distance report was logged above." >&2
  SKIP_MIGRATION=1
fi

# Run migrations ONCE with a bounded retry loop (3 attempts, 5s apart), only
# when this release owns the schema. A database already ahead skips the loop
# entirely (ADR 072 Decision 1/3: a rollback or an N-1 rollout boots and
# serves). A genuine migration failure is still bare-FATAL after the retries,
# because the fault is real and must be reported (ADR 072 Decision 6).
if [[ "$SKIP_MIGRATION" -eq 0 ]]; then
  if [[ "${ALEMBIC_REHEARSAL:-}" == "1" ]]; then
    echo "  Migration rehearsal mode (ALEMBIC_REHEARSAL=1): skipping the migration backup acknowledgement gate (all changes roll back)."
  elif ! python3 -m farna.launcher.backup_gate --owner fly-release; then
    echo "FATAL: Fly release stopped by the migration backup acknowledgement gate (see above). No migration was applied." >&2
    exit 1
  fi

  MIGRATIONS_OK=0
  for attempt in $(seq 1 3); do
      if alembic upgrade heads; then
          echo "  Migrations complete (attempt $attempt)"
          MIGRATIONS_OK=1
          break
      fi
      echo "  WARNING: migrations failed (attempt $attempt/3) -- retrying in 5s"
      sleep 5
  done
  if [[ "$MIGRATIONS_OK" -ne 1 ]]; then
      echo "FATAL: release migrations failed after 3 attempts" >&2
      exit 1
  fi
else
  echo "  Release migrations skipped (database ahead of this image) -- machines start and serve the existing schema."
fi

exit 0
