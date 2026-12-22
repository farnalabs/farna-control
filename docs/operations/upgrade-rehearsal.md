# Installed-version upgrade rehearsal

This runbook proves the version-boundary upgrade path for a self-hosted
deployment: an operator running an installed release can upgrade to the next
release without losing data, and the runbook states exactly what happens to a
rollback attempt.

It proves a **single-release** cutover. The separate coexistence rehearsal
([`coexistence-rehearsal.md`](coexistence-rehearsal.md), FAR-3129) proves the
rolling-upgrade window this one cannot: a previous release and the next release
both serving the same database and run queue at the same time.

It is deliberately different from the fresh-install and same-version checks.
Those prove a clean install and a single release's acceptance matrix. This
rehearsal installs bundle **A**, seeds real application state through the REST
API, upgrades to bundle **B**, and asserts that:

- the database is at **B**'s single Alembic head (the upgrade actually migrated),
- `/healthz/ready` is a healthy **body** (every check `ok`, including
  `dispatcher_reconcile` and `runner_health_probe` after their 60s-cron warm-up),
- the seeded organisation, pipeline and run are still readable by id,
- the predecessor's alignment contract is observed on the forward-migrated
  database (a pre-ADR-072 image refuses with exit `78`; an ADR-072 image serves
  the newer schema), and the documented recovery (restore the pre-upgrade
  snapshot) works.

The machinery is the existing acceptance harness,
`scripts/verify_compose_upgrade_rollback.py`, run with `--seed-api-state`.

## The pair exercised (observed 2026-12-04)

| Input | Value |
|---|---|
| from bundle | `bundle-v0.3.334` |
| from image | `v0.3.334-rc2` (pinned by that bundle's compose) |
| to bundle | `bundle-v0.3.335` |
| to image | `v0.3.335-rc2` (pinned by that bundle's compose) |
| migrations applied | `0371_hitl_claims_revision` -> `0372_collection_install_owner_team` -> `0373_licence_gate` |
| new Alembic head | `0373_licence_gate` |

Observed evidence from that run:

- `new-head-assertion`: head `0373_licence_gate`, database `0373_licence_gate`.
- `readiness-all-ok-assertion`: aggregate `ok`, `version 0.3.335`, and all 18
  checks `ok` (`database`, `redis`, `checkpointer`, `migrations`, `db_hygiene`,
  `saq_workers`, `system_crons`, `break_glass`, `event_loop_lag`,
  `dispatcher_reconcile`, `stale_run_recovery`, `slot_reconciliation`,
  `hitl_park_sweep`, `runner_workspace_reconcile`, `runner_marker_sweep`,
  `runner_health_probe`, `decision_record_reconcile`,
  `legacy_agent_return_sweep`).
- Seeded state stayed readable across the upgrade: organisation
  `4fd1062a-...`, pipeline `681be548-...`
  (`rehearsal-pipeline-far3010rehearsal`), run `e75efe82-...`
  (status moved `pending` -> `awaiting_human`, its real state).
- The upgrade log shows the two migrations applying with no error, then the
  pre-upgrade snapshot line and the restore command.
- Rollback contract on this pair (both images predate ADR 072): the previous
  image refused the newer database with exit `78` and the message `REFUSED:
  database revision 0373_licence_gate is not known to this release
  (farna-control 0.3.334) ...`. Current pairs probe the predecessor's contract:
  an ADR-072 image instead boots, skips the migration it does not own and serves
  the newer schema (`previous release served the newer schema (ADR 072)`). The
  harness then restored the snapshot, started `0.3.334`, and proved it served
  the pre-upgrade data.

## What happens on rollback (and what to do instead)

Migrations are **forward-only** (`backend/src/farna/db/alignment.py`, ADR 072).
Across a pair that applies migrations, a plain "put the old image back" rollback
is not the supported recovery. Under ADR 072 the startup alignment reporter does
not refuse on skew: an ADR-072 predecessor boots, skips the migration it does
not own and serves the newer database (`previous release served the newer
schema (ADR 072)`). A pre-ADR-072 image is still refused with exit `78`. Either
way the documented recovery is to restore the verified pre-upgrade snapshot.

For this pair the blockers are:
- `0372_collection_install_owner_team` (adds `collection_install.owner_team_id`)
- `0373_licence_gate` (adds the three `licence_gate_*` tables)

The documented recovery is **restore the verified pre-upgrade snapshot**, then
start the release that owns the database (FAR-2667). The 0.3.335 entrypoint takes
that snapshot automatically whenever a migration is pending and prints:

```
Pre-upgrade snapshot verified: /backups/pre-upgrade-dump-<version>-<timestamp>
  Restore a bad release with: ./compose-restore.sh --confirm <snapshot>
```

Restore with `./compose-restore.sh --confirm <snapshot>` and then start the
previous release with `./compose-rollback.sh <previous-version>`. The harness
asserts this whole chain. If a pair applies **no** migration, the harness reports
`recovery-not-required` and the previous image starts normally on the unchanged
schema.

## Prerequisites

- Docker Engine with Compose v2 on a host that can reach GHCR and the GitHub
  Releases.
- `gh`, authenticated to `farnalabs/farna-control` (the compose assets and
  images are on that repo/registry).
- The host should not be a shared production box: this binds a non-default port
  and creates a disposable compose project. Never point it at `control.farna.dev`.
- An env file (the bundle's `.env`) that additionally contains:
  - `FARNA_CONTROL_USERS=admin@farna.dev:<password>` - the rehearsal logs in as
    this principal. The boot seeder grants the `admin` org role only to `admin`
    or `admin@farna.dev` (`backend/src/farna/db/seed.py`), and the rehearsal's
    writes need it.
  - `FARNA_CONTROL_BREAK_GLASS_SECRET`, `FARNA_CONTROL_BREAK_GLASS_STANDBY_SECRET`
    and `FARNA_CONTROL_BREAK_GLASS_DATABASE_URL` - so the `break_glass`
    readiness check reports `ok` too. The URL **must name the dedicated
    break-glass role** (`farna_control_breakglass`), never the admin/superuser
    `farna_control`: bootstrap parses the break-glass URL's role name and
    reconciles that role as the dedicated operator role, so pointing it at the
    admin role would re-apply `ALTER ROLE` with `NOSUPERUSER BYPASSRLS` and the
    URL's password, which strips `SUPERUSER` from the cluster owner and resets
    its credentials.

## Repeat command (current pair)

Set the two version inputs and run from an extracted bundle. The script derives
the image tags from the two bundles' compose files, downloads and checksums the
published assets, renders the compose to select the image by `TAG`, then runs the
harness.

```sh
set -euo pipefail

REPO=farnalabs/farna-control
FROM_BUNDLE=bundle-v0.3.334
TO_BUNDLE=bundle-v0.3.335
PROJECT=far3010-rehearsal          # must be unique on a shared host
PORT=19081                         # never 80/443 on a shared host
REPO_ROOT=../farna-control          # path to the farna-control checkout
WORK=$(mktemp -d)

# 1. Download the published compose assets and verify them.
gh release download "$FROM_BUNDLE" --repo "$REPO" \
  --pattern "farna-control-${FROM_BUNDLE#bundle-v}-compose.tar.gz" \
  --pattern SHA256SUMS --dir "$WORK/from" --clobber
gh release download "$TO_BUNDLE" --repo "$REPO" \
  --pattern "farna-control-${TO_BUNDLE#bundle-v}-compose.tar.gz" \
  --pattern SHA256SUMS --dir "$WORK/to" --clobber
# SHA256SUMS lists every release asset, so ignore the ones not downloaded.
( cd "$WORK/from" && sha256sum --check --ignore-missing SHA256SUMS )
( cd "$WORK/to"   && sha256sum --check --ignore-missing SHA256SUMS )

# 2. Unpack BOTH bundles. Read each bundle's pinned image tag BEFORE the TO
#    compose is rendered, because rendering replaces the tag with ${TAG}.
tar -xzf "$WORK/from/farna-control-${FROM_BUNDLE#bundle-v}-compose.tar.gz" -C "$WORK/from"
tar -xzf "$WORK/to/farna-control-${TO_BUNDLE#bundle-v}-compose.tar.gz" -C "$WORK/to"

FROM_TAG=$(python3 - "$WORK/from" <<'PY'
import sys, yaml
from pathlib import Path
c = yaml.safe_load((Path(sys.argv[1]) / "docker-compose.prod.yml").read_text())
svc = c["services"].get("farna-control") or c["services"].get("modulo")
print(svc["image"].rsplit(":", 1)[1])
PY
)
TO_TAG=$(python3 - "$WORK/to" <<'PY'
import sys, yaml
from pathlib import Path
c = yaml.safe_load((Path(sys.argv[1]) / "docker-compose.prod.yml").read_text())
svc = c["services"].get("farna-control") or c["services"].get("modulo")
print(svc["image"].rsplit(":", 1)[1])
PY
)

# 3. The harness runs both phases against the TO bundle's compose, selecting the
#    image by TAG. Generate its env and render the image selector.
( cd "$WORK/to" && ./init-env.sh )
python3 "$REPO_ROOT/scripts/render_validation_compose.py" \
  --compose-file "$WORK/to/docker-compose.prod.yml"

# 4. Add the rehearsal login and break-glass config (append to the bundle .env).
DBPW=$(grep '^FARNA_CONTROL_DB_PASSWORD=' "$WORK/to/.env" | cut -d= -f2-)
cat >> "$WORK/to/.env" <<EOF
FARNA_CONTROL_USERS=admin@farna.dev:Rehearsal-$(openssl rand -hex 8)
FARNA_CONTROL_BREAK_GLASS_SECRET=$(openssl rand -hex 20)
FARNA_CONTROL_BREAK_GLASS_STANDBY_SECRET=$(openssl rand -hex 20)
FARNA_CONTROL_BREAK_GLASS_DATABASE_URL=postgresql+asyncpg://farna_control_breakglass:${DBPW}@postgres:5432/farna_control
EOF

# 5. Run the rehearsal. It tears down its project and volumes in a finally block.
python3 "$REPO_ROOT/scripts/verify_compose_upgrade_rollback.py" \
  --compose-file "$WORK/to/docker-compose.prod.yml" \
  --env-file "$WORK/to/.env" \
  --old-tag "$FROM_TAG" \
  --new-tag "$TO_TAG" \
  --project-name "$PROJECT" \
  --port "$PORT" \
  --timeout 180 \
  --seed-api-state \
  --evidence-dir "$WORK/evidence"
cat "$WORK/evidence/RESULT"
```

`python3` here only needs the standard library plus `pyyaml` (already needed by
the bundle tooling). If `pyyaml` is not on the interpreter, run these two
one-liners with `uv run --no-project --with pyyaml==6.0.3 python`.

Expected terminal line:

```
PASS clean-install -> upgrade (verified pre-upgrade snapshot) -> intentionally failed upgrade -> bad-release stop -> previous release served the newer schema (ADR 072) -> restore pre-upgrade snapshot -> previous release ready with pre-upgrade data -> API-seeded state readable across the upgrade
```

With a pre-ADR-072 predecessor the harness reports `guard refusal (exit 78)` in
place of `previous release served the newer schema (ADR 072)`.

The evidence directory holds `commands.jsonl` plus per-command stdout/stderr and
the synthetic assertion rows named above. Inspect
`readiness-all-ok-assertion`, `new-head-assertion`,
`api-state-seeded-assertion`, `api-state-readable-assertion` and
`alignment-serves-assertion` (or `guard-refusal-assertion` for a pre-ADR-072
predecessor).

## Repeat at the 0.4 boundary

The **only inputs to change** are the from/to bundle tags:

```sh
FROM_BUNDLE=bundle-v0.3.335
TO_BUNDLE=bundle-v0.4.0-rc1     # or bundle-v0.4.0 once published
```

Everything else is unchanged. Because the script reads each image tag from the
bundle's own compose, a stable bundle (`v0.4.0`) and an RC bundle
(`v0.4.0-rc1`) both work without editing the command. If the 0.4 bundle renames
the `farna-control` compose service, the service lookup already falls back to the
legacy `modulo` name.

Run it once against the final 0.4 candidate before promotion and keep the
evidence directory with the release record.

## What `--seed-api-state` does (new flag)

`scripts/verify_compose_upgrade_rollback.py --seed-api-state` adds one optional
leg to the acceptance matrix:

1. After the old release is ready, log in via `POST /api/v1/auth/login` using the
   `FARNA_CONTROL_USERS` admin entry, then create a schema, a pipeline
   (single deterministic `manual` node - no model backend needed), and a run.
2. After the upgrade is ready, assert `alembic_version` equals the new image's
   `alembic heads`, poll `/healthz/ready` until the aggregate is `ok`, no check
   is `unavailable`, and `migrations`, `dispatcher_reconcile` and
   `runner_health_probe` are `ok`, then re-read the seeded objects by id.

Without the flag the harness behaves exactly as before (image/migration
machinery with the raw SQL probe row). The flag is not wired into `rc-validate`;
it is an operator/release rehearsal, run manually and recorded in the release
evidence.

## Caveats

- **`break_glass` is advisory.** A plain `init-env.sh` leaves it `degraded`
  (no break-glass secrets), which still yields HTTP 200 and an overall `ok`
  aggregate. The rehearsal sets the three break-glass values so a genuinely
  all-`ok` body is observed and recorded. The URL must use the dedicated
  `farna_control_breakglass` role, not the admin role.
- **The seeded run parks in `awaiting_human`** (a `manual` node is a HITL
  pause). That is deliberate: it needs no model backend and is a real persisted
  run row. The assertion checks the row is readable and its `pipeline_id`, not a
  particular status.
- **Warm-up is real.** A never-run `dispatcher_reconcile` key inside the 120s
  boot grace reads `ok` (first-boot warm-up); it can read `unavailable` or
  `degraded` once past the grace for the first one to two 60s system-cron ticks,
  and a stale >5 min key reads `unavailable` even inside the grace. The harness
  waits up to the larger of 420s and `--timeout` for the healthy body; do not
  shorten that floor.
- **Shared hosts.** Always use a unique `--project-name` and a non-default
  `--port`; the harness binds `127.0.0.1:<port>` and owns its compose volumes for
  the duration.
