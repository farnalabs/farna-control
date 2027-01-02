# Upgrade Process

How to upgrade an existing Farna Control deployment with minimal downtime. Covers version upgrades, database migrations, and rollback procedures.

---

## Project Version Convention

The **single source of truth** for the product version is `backend/pyproject.toml` (`[project].version`). It is mirrored into:

| File | Field |
|------|-------|
| `backend/uv.lock` | `version` on the editable `farna-control` package entry |
| `frontend/package.json` | `"version"` |
| `deploy/helm/farna-control/Chart.yaml` | `version` and `appVersion` |

All of these files carry a plain numeric `X.Y.Z`. A pre-release suffix (`-rc1`) lives in the **git tag only** (e.g. `v0.4.0-rc1`) and is never written into the files.

Bump with `scripts/bump-version.py` (reads the current version from `backend/pyproject.toml`, writes every mirror):

```bash
python scripts/bump-version.py patch        # or: minor | major
python scripts/bump-version.py --set 1.2.3  # explicit version
```

The script fails loudly (non-zero exit, nothing written) if any mirror has drifted away from the source of truth or is already at the target version - it never reports a change it did not make. It writes `backend/uv.lock` directly (the editable `farna-control` package entry), so no separate `uv lock` run is needed after a bump. The `check-uv-lock` pre-commit hook and the CI `UV lockfile freshness` job fail closed when `backend/uv.lock` is stale against `backend/pyproject.toml`; if the resolution itself changed, run `uv lock` in `backend/` and commit the result.

---

## Before You Start

1. **Read the release notes** for the target version: check for breaking changes, new required env vars, and deprecated features.
2. **Check the Alembic migration chain**: review what schema changes will be applied:
   ```bash
   uv run alembic history
   uv run alembic upgrade heads --sql  # preview SQL without applying
   ```
   Run these from `backend/` with `DATABASE_URL` (or the owner-role override
   `DATABASE_ADMIN_URL`) set in the process environment or in the `.env` file
   in `backend/`. `backend/alembic.ini` deliberately carries no default URL, so
   Alembic refuses with an explicit error when neither is configured rather
   than silently targeting a local database (FAR-2183).
3. **Back up the database**: always take a backup before upgrading
   (from the repository root - `scripts/` lives at the repo root, not in
   `backend/`):
   ```bash
   uv run scripts/backup.py --output /backups/pre-upgrade-$(date +%Y%m%d).tar.gz.enc
   ```
4. **Test in staging first**: apply the upgrade to a staging environment with a copy of production data.

---

## Upgrade Paths

For the order of operations on each shape, the drain, the failed-migration
abort state and the roll-forward rule, follow the
[upgrade runbook](./operations/upgrade-runbook.md). This page carries the
expand-and-contract rule, the stop record and the preflight contract that the
runbook points at.

### Native single-install (Linux and macOS)

The native single-install path supports the published Linux bundle and the
signed, notarized native macOS arm64 and x86_64 `.dmg` artifacts. Windows native installer support is Beta
scope, opt-in only (FAR-2337 / FAR-2338): the release pipeline builds the native
payload, compiles, signs (Azure Trusted Signing) and attests the installer, and
includes it in `SHA256SUMS` and the release manifest only when the Beta-only
`include_windows` input is explicitly enabled (it defaults to false). Publication only happens when a release runs, so no signed Windows
installer is published yet: there is no published native Windows upgrade path
today, and real-host validation is outstanding under FAR-2250. Linux uses
`scripts/install.sh`; macOS uses `scripts/macos/install.sh` and installs the
LaunchAgent seam from the app bundle. See the platform support matrix in
[`docs/system-requirements.md`](./system-requirements.md).

On macOS there are two equivalent ways to install the app. The scripted path
(`bash scripts/macos/install.sh <dmg>`) verifies and copies the bundle, writes
and loads the LaunchAgent, and prints the CLI commands. The drag-to-Applications
path needs no script: open the DMG, drag "Farna Control.app" onto the
Applications alias, then double-click the app. The first double-click installs
the per-user LaunchAgent itself (via the bundled launcher), waits for the stack
to report ready, and opens the UI; a first boot that fails shows a dialog naming
`~/Library/Application Support/Farna Control/data/launcher.log`. When it has to
start the service, the launch posts a best-effort macOS notification that the
first run can take a minute (the Dock icon stays put while it waits). If a stored
Postgres, Redis or API port has since been taken by another process, the launcher
re-picks a free port, re-saves the HMAC-signed `state.json` and records the old
and new ports in `launcher.log`, so a later boot recovers instead of failing
after the readiness timeout. The CLI remains
available inside the bundle at
`/Applications/Farna Control.app/Contents/MacOS/FarnaControl` for `status`,
`users add` and the rest of the `farna-control` surface. Both the drag path and
the scripted installer migrate a pre-rebrand install: they unload and remove the
old LaunchAgent, then move the old Application Support root to the Farna Control
root only when the new root is absent (so an existing new install is never
overwritten). Both refuse rather than move anything if the old agent is still
loaded after the unload; the scripted installer stops with an actionable error.
Setting `FARNA_CONTROL_DATA_DIR` suppresses the migration because it names the
data location explicitly (`FARNA_CONTROL_INSTALL_ROOT` alone does not).

A macOS install from the Homebrew cask upgrades with `brew upgrade --cask
farna-control`, then open the app. There is no in-app self-update on macOS and
the package manager owns the app bytes, so do not hand-edit the installed `.app`.

On macOS, Homebrew quarantines the downloaded app, so macOS asks for permission
to open it on the first launch. This is Gatekeeper asking for permission for a
quarantined download, and it is expected. The app does not run until you click
Open. After that, Homebrew carries the approval across `brew upgrade --cask` when
the new version is signed by the same developer, so the prompt normally does not
appear again; if it cannot carry the approval, it warns during the upgrade and
macOS may ask again at the next launch.

The native upgrade swaps the `current` symlink after a verified data
snapshot; migrations run through the new bundle's boot lifespan. On macOS, install the signed/notarized DMG matching the host architecture:

| Mac | Native artifact | Rosetta |
|-----|-----------------|---------|
| Apple Silicon | `FarnaControl-<version>-macos-arm64.dmg` | Not required |
| Intel | `FarnaControl-<version>-macos-x86_64.dmg` | Not required |

These are separate native bundles, not a universal artifact. The installer validates the mounted app's launcher architecture as well as the host architecture, so renaming a DMG cannot bypass the check. The Linux installer verifies the signed release manifest/checksum
chain before copying the app; the macOS installer does not read the release
manifest and instead verifies the DMG and app bundle through `hdiutil verify`
plus Apple Developer ID signing/notarization. Two entry points perform the same
swap:

- the published installer (`bash scripts/install.sh`), and
- the launcher command (`farna-control upgrade <target-version>`).

The macOS scripted installer (`scripts/macos/install.sh`) takes the same
recovery point the Linux path enforces. Before it stops the LaunchAgent or
replaces the app, it runs the installed bundle's own `farna-control backup`
command (the bundled `pg_dump`) and writes a timestamped snapshot directory
under the install root's `backups/` (`pre-upgrade-snapshot-<YYYYMMDD-HHMMSS>/`,
default `~/Library/Application Support/Farna Control/backups/`). It prints that
exact path and the restore command
(`<FarnaControl.app>/Contents/MacOS/FarnaControl restore <snapshot> --data-dir <data-dir> --yes`).
It fails closed: if the snapshot cannot be taken, the installer aborts with the
service still running and the installed app untouched, so the new bundle never
runs a migration without a recovery point. An install that has never been
started has no database to dump, so the snapshot is skipped with a message
saying so. The dump is a logical `pg_dump` that runs alongside the serving
launcher; a stopped launcher has no bundled database to dump, so start the app
before re-running the installer if the snapshot step fails.

The Linux bundle also carries the exact checked-out `install.sh` as an executable
file. After extracting a verified bundle, run `install.sh --from-bundle
/path/to/farna-control-<version>-linux-<arch>` from the bundle directory's parent. The
installer requires the adjacent tarball plus its signed release manifest and
signature, then verifies both the signed artifact and the bundle's internal
`SHA256SUMS`; it never guesses a download or accepts an unsigned extracted tree.
It writes a path-only activation helper to `~/.local/opt/farna-control/env.sh` and
prints the exact `source <path>` command at the end. The helper exports only the
canonical `FARNA_CONTROL_INSTALL_ROOT` and `FARNA_CONTROL_BIN_DIR` names; the
pre-rebrand compatibility aliases are gone. That command must be run by the caller
because an installer child process cannot modify its parent's shell.

The installed command is `farna-control` (`~/.local/bin/farna-control`), the
install root is `~/.local/opt/farna-control`, and the bundle artifact is
`farna-control-<version>-linux-<arch>.tar.gz`. A machine still carrying a
pre-rename install (`~/.local/opt/modulo` and `~/.local/bin/modulo`) is migrated
automatically on the next install run: the root is renamed, the marker file
becomes `.farna-control-native-install`, and the old shim is removed. The
installer refuses, rather than guessing, when both an old and a new install
root exist. A RUNNING pre-rebrand install is migrated in two passes, because the
root rename needs it stopped while the enforced dump needs a live stack: take an
out-of-band database backup first (see
[backup](./operations/backup.md): a `--data-dir` backup cannot run while the
launcher is live, so use its `--db-url`/`pg_dump` form), stop it
(`farna-control stop`), then re-run this installer with `--skip-backup`: the loud
acknowledgement that the out-of-band backup is the authoritative snapshot (a
stopped stack cannot be dumped). A fresh install uses
`~/.local/share/farna-control/data`; a pre-rename install keeps its existing
`~/.local/share/modulo/data` location so an upgrade never strands existing data.

Both entrypoints to that install export `FARNA_CONTROL_INSTALL_ROOT`: the
`~/.local/bin/farna-control` shim states the root it was generated for, and the
bundle's own `current/launcher` resolves its own PHYSICAL path (`cd -P` +
`pwd -P`): the `current` symlink resolves to `<root>/versions/<version>/launcher`,
and the install root is two levels above that physical directory, so `<root>`.
A direct `current/launcher` invocation therefore targets the install that is
actually on disk, even when `FARNA_CONTROL_INSTALL_ROOT` put it somewhere other
than the default `~/.local/opt/farna-control`. The built-in default and
`install.sh`'s default are additionally pinned together by a test.

`farna-control upgrade` flow:

Before anything below, the new bundle is verified: the manifest's signature,
then the tarball's sha256 against it (before extraction), then the bundle's own
`SHA256SUMS`, then any manifest entry that names a file inside the bundle. The
published manifest also lists the release's other downloads (DMGs, compose
archive, `.deb`); the upgrade does not fetch those and does not expect them
inside the bundle. The standalone `verify_evidence_pack.py` ships both as a
release asset and inside the bundle, so an older binary - which has no
exemption for an unversioned name - verifies it as a bundle member. When the
manifest names no PostgreSQL version, the
PostgreSQL major check reads it from the new bundle's own `pg_dump`.

1. **Enforced pre-upgrade dump - only when a migration is pending.** The
   bundled pg_dump writes a versioned snapshot dir beside the cluster
   (`pre-upgrade-dump-<version>-<ts>/`, a sibling of `pgdata/`, never inside
   it) with a restore manifest. The dump is proven complete at dump time
   (pg_dump's completion marker as the final non-empty line), checksummed, and
   the database's revision(s) are recorded as the snapshot's schema. The
   pending decision is made INSIDE the shared helper and compares the live
   database with the NEW bundle's migrations (`--target-bundle`), never with
   the old installation that runs the helper - so a database already at the
   new bundle's head takes no snapshot (one line says so) and an installer
   re-run cannot rotate the recovery points for nothing. Retention keeps the
   two newest verified snapshots plus the newest one recording the database's
   current schema - a bounded set, so the disk guard cannot eventually refuse
   every upgrade. The disk guard itself refuses when the output filesystem has
   less than `max(2 GB, 1.25 x database size)` free plus the snapshots
   retention keeps. A failed or unverified dump aborts the upgrade - NO binary
   swap happens without a verified snapshot. The dump needs the bundled
   Postgres reachable, so run the upgrade command while the stack is running.
2. Stop + swap. The data dir must not be locked for the swap; the command
   stops the stack, lays the new bundle down and stages/verifies the new
   bundle's pinned MXC executor tree (`mxc/`) before any live path changes,
   then swaps the verified tree into `<install_root>/mxc/` (the resolver path)
   immediately before re-pointing `current` to the new bundle, then boots the
   new bundle's migrations and gates on health. If the `current` swap fails the
   previous MXC tree is restored. The two renames are not one atomic operation:
   a process killed between them leaves `current` on the old version with the
   new `mxc/` tree in place, and re-running the upgrade (or installer)
   re-publishes the matching tree and repairs the pair. A bundle whose `mxc/`
   tree is missing, tampered or does not verify aborts before `current` is
   touched; a pre-MXC target bundle with no `mxc/` directory leaves the live
   tree untouched.
3. Failure output carries the snapshot path and the EXACT manual restore
   command - v1 does NOT auto-restore on a failed upgrade. The command re-points
   `current` back and restores the matching MXC tree from the previous version
   directory (`versions/<previous>/mxc` -> `<install_root>/mxc`), or removes a
   newly published tree when the previous version predates MXC. When no
   snapshot was needed, the guidance says so and re-points the binaries only.

`--skip-backup` skips the enforced dump, not the recovery point. This flag is
the loud, explicit acknowledgement that a verified snapshot already exists (the
stop-then-rerun flow used by the published installer); the upgrade **refuses
when no intact snapshot of the CURRENT schema is present** under the data dir -
the snapshot's recorded revisions must equal the live database's, so an archive
several migrations stale cannot satisfy it - and it probes the LIVE database for
its revision(s) rather than the old bundle's script heads, so a database
already migrated ahead is still detected.

### Upgrade recovery marker and failed-upgrade recovery

`farna-control upgrade` writes `<data_dir>/upgrade.json` before the destructive
phase and updates it through the upgrade:

- `intent` - written before the running stack is stopped and before `current`
  is swapped. The health-gated boot the upgrade itself launches carries the
  `--upgrade-boot` marker flag so the new release can start and run its
  migrations to the health gate. A later ordinary `start` that finds an
  `intent` marker does not treat the swap as authoritative: on a native install
  it falls back to the previous release once, records `fallback` in the
  marker, and refuses subsequent starts until the failure is acknowledged.
- `committed` - written after the health gate passes.
- `fallback` - written when the one-shot native fallback runs. The next start
  is refused rather than falling back again, and a further upgrade is refused
  until the failure is acknowledged.
- `acknowledged` - written by `farna-control acknowledge-upgrade-failure
  [--data-dir <dir>]` after an operator has reviewed the failed upgrade. The
  command clears the refusal so `start` (and a retry of `upgrade`) can proceed.

The marker is the durable record; `farna-control status` and the service status
do not currently read it. A refusal message names the marker path, the recorded
state and the `acknowledge-upgrade-failure` command.

`FARNA_CONTROL_ORCHESTRATOR` (truthy values `1`, `true`, `yes`) tells the
native start gate that an external orchestrator owns rollback: instead of
performing the native one-shot fallback, `start` (and the systemd
`ExecStartPre` `start --check-upgrade-marker` check) refuses with a non-zero
exit while an uncommitted marker exists. Native installs leave it unset. The
shipped container entrypoints (`backend/entrypoint.sh`, the supervisor and Fly
entrypoints) do not use the native launcher boot gate and do not set this
variable; an orchestrating wrapper around the native launcher sets it itself.

### Signed-manifest provisioning state (honest note)

`farna-control upgrade` and `scripts/install.sh` both refuse to install from an
unsigned or unverifiable release manifest (an ed25519 signature over the
manifest's exact bytes). The current production key, `modulo-2026-a`, is
provisioned in the shipped verifier and the release pipeline's
`BUNDLE_MANIFEST_SIGNING_KEY` GitHub Actions secret. The next rotation slot is
reserved and remains empty in both trust-store assemblies:
`backend/src/farna/launcher/manifest.py` `_TRUST_ROWS` and the installer's
`TRUST_KEY_CURRENT_B64` / `TRUST_KEY_NEXT_B64` values in `scripts/install.sh`.

When rotation begins, use this two-stage protocol; do not change only the
secret. First, provision the replacement public key under a new key id in the
reserved NEXT slot and ship that overlap while the old key remains in CURRENT.
For the promotion release, make one coordinated change before producing any
artifact: move the old public key to NEXT under its old id, move the replacement
public key to CURRENT under its new id, update the checked-in trust store and
current-key id (in both the verifier and installer), replace the
``BUNDLE_MANIFEST_SIGNING_KEY`` GitHub Actions secret with the matching new
private key, and update the release workflow's expected-key-id contract to the
new current id. Release signing always derives the envelope key id from the
checked-in CURRENT slot. Verify that promotion release before publishing it:
old releases continue to verify via NEXT and the new release verifies via
CURRENT. Merely changing the secret while CURRENT remains the old key creates
a mismatched envelope and is invalid. After the compatibility window, remove
the old key from NEXT in both trust-store assemblies. Keep private signing key
material in the GitHub Actions secret only; never commit it. These are manual,
keys-in-vault operations tracked as needs-human.


### Docker Compose

The production compose file pins the image through `TAG`; never upgrade by
silently changing a floating tag. Before touching a real deployment, rehearse
the complete matrix on a disposable host with the same release compose asset.
Run the harness from a Farna Control checkout, pointing it at the extracted
`docker-compose.prod.yml` and its generated `.env`:

```bash
python3 scripts/verify_compose_upgrade_rollback.py \
  --compose-file /path/to/compose-bundle/docker-compose.prod.yml \
  --env-file /path/to/compose-bundle/.env \
  --old-tag v0.4.0 \
  --new-tag v0.5.0 \
  --evidence-dir evidence/compose-upgrade
```

The harness records host/OS/Python versions, every command and exit code,
stdout/stderr, image tags, readiness assertions, and final `RESULT`. It owns a
unique Compose project name and always runs `down --volumes --remove-orphans`
in a `finally` block. The release workflow runs this same command against the
extracted RC compose asset after the clean-host check, using the previous
published `bundle-v*` release as `--old-tag`; it uploads the evidence directory
as a workflow artifact and fails closed when no previous release exists. The
matrix is:

1. clean install with the old immutable image tag;
2. upgrade to the new immutable image tag and readiness check, asserting the
   new release's verified pre-upgrade snapshot and that the database revision
   moved forward;
3. intentionally failed upgrade by replacing the app with an invalid
   `SECRET_KEY`, asserting readiness is no longer HTTP 200 and retaining the
   app logs;
4. the previous image started on the forward-migrated database: the harness
   probes its alignment contract and asserts the matching behaviour - a
   pre-ADR-072 predecessor refuses with exit 78 and the `REFUSED:` line, while a
   post-ADR-072 predecessor boots, becomes ready (HTTP 200) and serves the newer
   schema with the database revisions untouched (it skips the migration it does
   not own);
5. restore the verified pre-upgrade snapshot with the shipped
   `compose-restore.sh`; and
6. start the previous release with `compose-rollback.sh` and verify readiness,
   the reverted database revisions, and that the row written before the upgrade
   is still present.

The failed-upgrade leg is deliberately a real container replacement, not a
mocked command. A run is not evidence unless the evidence directory contains
`metadata.json`, `commands.jsonl`, the referenced stdout/stderr files, and a
`RESULT` line. Do not report Windows or macOS coverage from this Linux/Docker
matrix; macOS validation is recorded separately and Windows remains deferred.

For the operator upgrade itself:

```bash
# 1. Pull the exact new image named by TAG.
TAG=<new-version> docker compose -f deploy/compose/docker-compose.prod.yml pull farna-control

# 2. Restart with that immutable image (takes the pre-upgrade snapshot, then
#    runs migrations on startup).
TAG=<new-version> docker compose -f deploy/compose/docker-compose.prod.yml up -d farna-control

# 3. Verify migration completed and readiness is healthy.
TAG=<new-version> docker compose -f deploy/compose/docker-compose.prod.yml logs farna-control | grep -i alembic
curl http://localhost:80/healthz/ready
```

#### The pre-upgrade snapshot is automatic (FAR-2667)

The container entrypoint takes a verified `pg_dump` snapshot of the database
**immediately before** `alembic upgrade heads` runs, but only when a migration
is actually pending. Order is fixed: the release-alignment reporter
(`python -m farna.db.alignment --report`, ADR 072) runs first - it logs the
release distance and, when the database is ahead of this image, tells the
entrypoint to skip the migration - then the snapshot, then the migrations.

- **Only when a migration is pending.** The database's recorded revision(s)
  are compared with the revisions this image ships. A database already at head
  is not changed by this boot, so no snapshot is taken and one line says so.
  That is what stops a release that migrates and then crash-loops from
  rotating its own recovery point away on every restart.
- the snapshot lands in the `snapshot_data` volume at
  `/backups/pre-upgrade-dump-<TAG>-<UTC timestamp>/`, never inside the
  `postgres_data` volume - so it survives image replacement and
  `docker compose down`, and it is readable while Postgres is stopped. The
  volume is created from the image, so it is owned by the container user; only
  `docker compose down -v` deletes it (which also deletes the database);
- the dump is proven complete at dump time (pg_dump's completion marker as the
  final non-empty line), checksummed, and recorded in both `manifest.json` and
  the restore-compatible `backup-info.json`;
- retention keeps the two newest verified snapshots **plus the newest snapshot
  recording the database's current schema** - the recovery point a database
  that did not move since (a failed migration, a rollback) depends on. At most
  three directories survive: older generations are superseded and deleted, so
  snapshots cannot accumulate until the disk guard refuses every upgrade.
  Nothing is deleted before its replacement verifies;
- the guard refuses to run the upgrade at all when the output filesystem has
  less than `max(2 GB, 1.25 x database size)` free **plus the snapshots
  retention keeps**, naming the required space, the available space and that
  nothing has been changed. A refused snapshot aborts the boot, so no migration
  is applied;
- a first start against an empty database is not an upgrade: nothing is
  dumped and the boot proceeds;
- `DATABASE_ADMIN_URL` is required for the dump. There is no fallback to
  `DATABASE_URL`: the application role is `NOBYPASSRLS`, so a dump through it
  would be trailer-complete but row-partial.

The entrypoint prints the snapshot path it took. Record it.

#### If the new release fails: restore the snapshot

Run the recovery helper that ships beside the compose file. It requires an
explicit `--confirm` (it never confirms itself) and verifies before it
destroys:

```bash
./compose-restore.sh --confirm /backups/pre-upgrade-dump-<TAG>-<UTC timestamp>
```

1. **Verify the archive** - `restore --dry-run` in a one-off container checks
   the manifest, checksum coverage, every checksum and the dump's completeness.
   Each one-off container runs `--entrypoint farna-control … --no-deps`: the
   image's own `ENTRYPOINT` is `/entrypoint.sh`, which ignores its arguments,
   takes a snapshot, migrates and execs supervisord, so it must be overridden or
   the "dry run" would MIGRATE the live database.
2. **Verify the target** - `--verify-target-schema` refuses an unrelated target,
   so a wrong target cannot wipe a cluster the snapshot did not come from. The
   target it refuses is one whose recorded revision is not in the snapshot's
   lineage (a different release train, or no Farna Control database at all). A
   target the NEW release has migrated PAST the snapshot - the actual rollback
   case - is accepted, and the restore rolls those migrations back with the
   data: the archive replays over the later schema because the restore resets
   the `public` schema first (FAR-2763), so a dump taken at revision N cannot
   fail on a constraint a N+k migration added.
3. **No URL, no password.** The helper never reads or passes a database URL: the
   one-off container inherits `DATABASE_ADMIN_URL` from the service environment
   and the CLI resolves it there. Nothing needs exporting in the operator's
   shell, so `set -u` cannot abort the recovery and the superuser password never
   appears on a host command line.
4. **Stop, restore, stop.** It stops the application, restores the dump,
   re-applies the application role's grants, and then **stops** - it prints the
   exact start command (on failure as well as success) and never restarts the
   stack:

```bash
./compose-rollback.sh <previous-version>
```

The bundle's `docker-compose.prod.yml` pins the image to a literal release tag
(so the file can carry a `SHA256SUMS` entry), which is why `TAG=<previous>`
`docker compose up -d` does not start anything different - `TAG` only sets
`FARNA_CONTROL_VERSION`. `compose-rollback.sh` merges a one-line image override
for that one invocation and leaves the pinned file, and its checksum, untouched.

Start the previous release only after reading the restore output. Rolling the
database backwards (`alembic downgrade`) is not supported; the snapshot is the
way back. The pre-restore safety dump of the database you are replacing is
written into the same snapshot volume, next to the snapshot.

**The RC matrix now asserts this leg (FAR-2674).**
`scripts/verify_compose_upgrade_rollback.py` runs the documented recovery end to
end: it verifies the new release's pre-upgrade snapshot, stops the app on the
forward-migrated database, probes which alignment contract the previous image
implements (capability-aware, so older published images still work) and asserts
either the pre-ADR-072 refusal (exit 78 and the one `REFUSED:` line) or the
post-ADR-072 boot-and-serve behaviour (readiness HTTP 200, database revisions
unchanged), restores the snapshot with the shipped `compose-restore.sh`, and
starts the previous release with `compose-rollback.sh` on the restored database
with the row written before the upgrade still present. The green path through
that restore is still gated on FAR-2763, so a green matrix is evidence the leg
is asserted and exercised, not that the restore has yet completed successfully
against a real published pair.

### Fly.io

**Fly takes no automatic pre-upgrade snapshot; a hard acknowledgement gate now
enforces the out-of-band backup instead.** The Fly `[release]` command
(`deploy/fly/release.sh`) is the normal migrator: it runs once per deploy,
before any machine boots, and applies the migrations there. Because the release
command has no durable volume to write an automatic dump to, Duncan's FAR-3272
decision keeps the out-of-band backup as the documented procedure and makes it
mandatory for a schema-changing deploy: the release command calls the shared
gate (`farna.launcher.backup_gate`), which compares the database revision
with this image's migration head and, when a migration is pending, fails before
`alembic upgrade heads` unless
`FARNA_CONTROL_UPGRADE_BACKUP_ACK="backup=<backup-reference>;release=<target-version>;backed_up_at=<ISO-8601 timestamp with an explicit UTC offset, converted to UTC>"`
names this target release and a backup taken within the last 24 hours. A
missing, malformed or stale acknowledgement (one carried over from a different
schema-changing release, or naming a backup older than 24 hours, or more than
5 minutes in the future) stops the deploy; a fresh, at-head or ahead database
needs no acknowledgement. A provider-managed backup is also a valid recovery
point: Fly Postgres WAL backups (`FullBackupFrequency 24h`, listed by
`fly postgres backup list`) and Fly Managed Postgres. Record the newest DONE
backup's id as the backup reference and its completion time in UTC as
`backed_up_at`.

The Fly boot entrypoint (`deploy/fly/entrypoint.sh`) no longer migrates at
all - the unguarded 10-attempt `alembic upgrade heads` fallback is gone. An
ahead database serves (ADR 072 report mode); an at-head database serves; a
behind database fails loudly naming the Fly `[release]` command
(`/release.sh`) as the single migration owner instead of migrating at boot.

The release-alignment reporter (`python3 -m farna.db.alignment`) runs in both
`release.sh` and the boot entrypoint. Under ADR 072 it reports the release
direction and distance and exits 0 rather than refusing; `release.sh` asks it
in report mode and skips `alembic upgrade heads` when the database is ahead of
this image, so the deploy continues and the machines serve the existing schema.
The Fly machine entrypoint asks the reporter in report mode too and serves an
ahead database, and the application lifespan (the native bundle and bare
uvicorn) consults the same alignment report in-process and skips `alembic
upgrade heads` on an ahead database (ADR 072 Decision 3; FAR-3349).

### Railway

A Railway deployment of the backend container image runs
`backend/entrypoint.sh` with a managed database and no separate release stage;
that entrypoint runs `alembic upgrade heads` with no durable snapshot directory
(`FARNA_CONTROL_SNAPSHOT_DIR` is unset). It applies the same FAR-3272 gate: a
pending migration requires
`FARNA_CONTROL_UPGRADE_BACKUP_ACK="backup=<backup-reference>;release=<target-version>;backed_up_at=<ISO-8601 timestamp with an explicit UTC offset, converted to UTC>"`
naming this target release and a backup taken within the last 24 hours (or the
deploy stops before migrating), a fresh/at-head/ahead database needs none, and
a Railway Postgres backup is a valid recovery point (record the newest DONE
backup's id as the backup reference and its completion time in UTC as
`backed_up_at`). A Railway
deployment of the all-in-one image runs `deploy/supervisor/entrypoint.sh`,
which calls the same gate when `FARNA_CONTROL_SNAPSHOT_DIR` is unset. The
production Compose stack keeps its automatic pre-upgrade snapshot via
`FARNA_CONTROL_SNAPSHOT_DIR` and never reaches the acknowledgement gate.

### Self-Hosted (Bare Metal / VM)

```bash
# 1. Pull latest code
git pull origin main

# 2. Update dependencies
cd backend
uv sync

# 3. Run migrations
uv run alembic upgrade heads

# 4. Restart the service
sudo systemctl restart modulo

# 5. Verify
sudo journalctl -u modulo -n 50 --no-pager | grep alembic
curl http://localhost:8000/healthz
```

---

## Migration Behavior

Migrations run automatically on backend startup:

1. The backend pod/process starts
2. It acquires a two-key PostgreSQL advisory lock `(72001, 1)` via `pg_try_advisory_lock`
3. It runs `alembic upgrade heads` (idempotent)
4. On success, it proceeds to serve traffic
5. On failure, it retries up to 5 times with backoff, then fails boot

The advisory lock prevents concurrent migrations across multiple replicas. The lock key (`72001, 1`) must not conflict with other applications sharing the same Postgres instance.

### Expand-only in the deploy window (pre-deploy migration rule)

A rolling upgrade runs the new release's migrations first, then drains the
previous release. The previous release continues operating against the newer schema for that
window (ADR 072). That only works while the pre-deploy `upgrade` path is purely
additive: the moment a migration drops, renames, narrows or rewrites something,
a still-running previous release breaks. Contraction is therefore a **later
release**, behind a declared upgrade stop; it is never part of the deploy-window
migration.

The rule is enforced by a CI gate, not by review memory. It classifies only the
migration files a pull request **adds**, relative to the last published
`bundle-vX.Y.Z` release tag, and rejects anything that is not expand-only.

| Permitted in the pre-deploy (`upgrade`) path | Forbidden in the pre-deploy (`upgrade`) path |
|---|---|
| Add a nullable column | Drop a table, column, index or constraint (an accepted same-name CHECK widening exception is described below) |
| Add a table (with its indexes and constraints) | Rename a table, column, schema, index or constraint |
| Add an index `CONCURRENTLY` | A type change that narrows or rewrites the table |
| Add a constraint `NOT VALID`, then `VALIDATE` it (or adopt a pre-built index with `USING INDEX` for PRIMARY KEY/UNIQUE) | `SET NOT NULL` |
| A bounded, idempotent data backfill | A column with a volatile server default (`gen_random_uuid()`, `clock_timestamp()`, `nextval()`) |
| A literal server default, optionally cast (`0::bigint`, `'{}'::jsonb`) | `CREATE OR REPLACE` of a function, procedure, view or trigger |
| Widen a type where PostgreSQL does not rewrite the table (written as an annotated `op.execute`; a bare `alter_column` type change fails closed) | A non-concurrent index on a populated table |
| | Any DDL the classifier cannot resolve (for example an unresolved `DO`/`EXECUTE` block) |

**Raw SQL needs an explicit classification.** A gate cannot reliably parse SQL,
so `op.execute` with a raw string or a `sa.text` clause must carry a
`# migration-gate:` comment on the call line or on the contiguous comment block
directly above it. An unannotated statement fails closed. Two categories exist:

```python
op.execute("UPDATE t SET x = 1 WHERE x IS NULL")  # migration-gate: data-only
# migration-gate: additive-sql
op.execute(_CREATE_IF_MISSING_SQL)
```

| Category | Means | Rejected when |
|---|---|---|
| `data-only` | Bounded, idempotent DML: EVERY statement in the block (a batch may hold several) starts with `INSERT`, `UPDATE`, `DELETE`, `WITH`, `SELECT` or `MERGE` | Any statement is DDL/DCL rather than DML - including a trailing or batched DDL statement - or any contraction token appears |
| `additive-sql` | Additive DDL/DCL or a read-only diagnostic the object classifier cannot model (`CREATE ... IF NOT EXISTS`, `ALTER TABLE ... ADD CONSTRAINT ... NOT VALID`, `ALTER TABLE ... ADD CONSTRAINT ... USING INDEX`, `VALIDATE CONSTRAINT`, `GRANT`) | The text contains a contraction token: `DROP <object>`, `RENAME`, `SET NOT NULL`, `ALTER COLUMN ... TYPE`, `TRUNCATE`, `CREATE OR REPLACE`, an immediately-valid `ADD CONSTRAINT` on an existing table (add `NOT VALID` where PostgreSQL allows it; for PRIMARY KEY/UNIQUE build a unique index `CONCURRENTLY` and attach it with `USING INDEX`), a non-concurrent `CREATE [UNIQUE] INDEX` on a table the same migration does not create, or an unresolved `DO`/`EXECUTE` block |
| `expand-check` | A CHECK replacement proven wider: the drop line carries `previous="<col> IN (<literal list>)"`; the following same-name/same-table NOT VALID CHECK must use the same column with a literal IN-list containing every old value, then a `VALIDATE CONSTRAINT` for the same table and constraint | The previous or replacement predicate is missing or not an IN-list, the replacement narrows or changes the column, it is not NOT VALID, the following `VALIDATE CONSTRAINT` is missing or names another table/constraint, the target is schema-qualified, or `expand-check` is placed on an `op.execute`/raw-SQL call. Outside the annotated `drop_constraint` it grants no exemption. |

An explicit `expand-check` example:

```python
# migration-gate: expand-check previous="kind IN ('a', 'b')"
op.drop_constraint("ck_kind", "items", type_="check")
op.create_check_constraint("ck_kind", "items", "kind IN ('a', 'b', 'c')", postgresql_not_valid=True)
op.execute("ALTER TABLE items VALIDATE CONSTRAINT ck_kind")  # migration-gate: additive-sql
```

Every `DO` block, whether or not it contains a dynamic `EXECUTE`, is accepted only when its executable code (after stripping comments and blanking quoted literals) contains no DDL, DCL or utility operation: `CREATE`, `ALTER`, `DROP`, `TRUNCATE`, `RENAME`, `GRANT`, `REVOKE`, `REASSIGN OWNED`, `IMPORT FOREIGN SCHEMA`, `SET [SESSION|LOCAL] ROLE`, `SET [SESSION|LOCAL] SESSION AUTHORIZATION`, `RESET ROLE`, `RESET SESSION AUTHORIZATION`, `COMMENT ON`, `SECURITY LABEL`, `COPY`, `CALL`, `VACUUM`, `REINDEX`, `REFRESH MATERIALIZED VIEW`, `CLUSTER`, `LOCK` at the start of a statement in any form (with or without `TABLE`, per-element `ONLY` or `ONLY (name)`, comma-separated table lists, the optional `*`, and any lock mode or `NOWAIT`), `ANALYZE`/`ANALYSE` or `LOAD`, and it must not contain a nested `DO` (whose body would be unanalysable). Plain DML (a stamp or backfill), including `ON CONFLICT ... DO NOTHING/UPDATE`, and read-only diagnostics remain allowed. The remedy for a rejected `DO` block is to express the operation as recognised additive SQL the gate can classify, or move it to a later release behind a declared upgrade stop. A `DO` block with a dynamic `EXECUTE` is accepted only when every `EXECUTE` is additionally one recognised additive `GRANT`/`REVOKE`/`ALTER ... OWNER TO`/`ALTER DEFAULT PRIVILEGES` statement with no concatenation or extra statements, and the rest of the body passes the same forbidden-operation check; any other dynamic `EXECUTE` is an unresolved block and is rejected.

A raw `CREATE [UNIQUE] INDEX` is classified like `op.create_index`: `CONCURRENTLY`
and an index on a table created in the same migration are accepted; a
non-concurrent index on any other table is a `create_index` violation and a
`blocking-index` upgrade stop. Double-quoted identifiers, schema-qualified
names, `IF NOT EXISTS`, multi-line statements and SQL comments are recognised. A
justified plain build
is accepted by declaring the migration revision with a rationale of at least 10
characters in `backend/src/farna/migration_gate/acceptances.py`; an unlisted
revision is rejected, and the declaration does not waive contraction checks. The
accepted plain build passes the pre-deploy gate and is treated as additive for
the upgrade-stop record. Migrations 0378, 0380, 0384, 0386, 0393, 0399 and 0408
carry a declared acceptance entry.

A **same-name CHECK constraint widening** is the one accepted replacement shape.
The classifier cannot prove a new predicate does not narrow the vocabulary, so a
`drop_constraint` is contraction unless the revision is declared in
`CONSTRAINT_REPLACEMENT_ACCEPTANCES` (`backend/src/farna/migration_gate/acceptances.py`)
with a rationale, AND the drop declares `type_='check'`, AND the same migration
recreates a CHECK constraint of the same name on the same table AND includes a
matching `ALTER TABLE ... VALIDATE CONSTRAINT` for that name. The recreate is
still held to the `NOT VALID` then `VALIDATE` rule, and the declaration does not
waive a bare drop, a same-named constraint of another type or table, a missing
`VALIDATE CONSTRAINT`, or any other contraction. Note the lock the accepted
shape actually takes: `DROP CONSTRAINT` and the `NOT VALID` `ADD CONSTRAINT`
each acquire `ACCESS EXCLUSIVE` on the table and PostgreSQL holds it to
transaction commit, so the `VALIDATE CONSTRAINT` scan runs under `ACCESS
EXCLUSIVE` and blocks all reads and writes on the table for the migration's
duration (`VALIDATE CONSTRAINT` alone would take only `SHARE UPDATE
EXCLUSIVE`). A migration using it (0422 widens
`ck_pipeline_edges_type` to admit `loop` edges) passes the pre-deploy gate and
is treated as additive for the upgrade-stop record.

**Which signal the gate reads.** It imports each added migration and runs
`upgrade()` against a recording stand-in for `alembic.op`, so it reads the
structured Alembic operation objects with their resolved arguments
(`postgresql_concurrently`, `postgresql_not_valid`, the live `sa.Column`'s
`nullable` and `server_default`), including operations produced inside helper
functions and loops. A shadow-database schema diff was rejected: it needs live
databases, sees only the end state (a rename and a drop-and-add look identical),
and cannot express intent. The gate needs **no database** and runs in seconds.

**The false-positive cost, stated plainly.** Every raw `op.execute` needs one
annotation; a file of many backfill statements needs many. An operation outside
the modelled set fails closed and must be expressed as an annotated
`op.execute` or added to the gate - never waived. `alter_column` is rejected as a
whole, including a no-rewrite type widening the classifier cannot prove, so a
widening must be written as an annotated `op.execute` and reviewed as such. An
atomic `DROP POLICY IF EXISTS` then re-create is contraction (it can change
behaviour for the previous release) and fails closed.

**Scope and history.** The gate is prospective. It does not walk the whole
chain, so the historical violations that predate it - 0359 renames a column in
`upgrade`, 0362 renames a schema and a table in `upgrade` - do not flag
forever and turn the gate into a rubber stamp. They are recorded as violations
when a historical release pair is re-checked, and are not retro-fixed here.
Editing a shipped migration remains forbidden by the migration guide.

**CI wiring.** The `migration-gate` job in
`.github/workflows/migration-gate.yml` runs on pull requests that touch
`backend/src/farna/db/migrations/**` (and on `workflow_dispatch`). The
`workflow_dispatch` inputs `base` and `head` re-check a historical pair, for
example `base=bundle-v0.3.328 head=bundle-v0.3.329`.

### Released versions with an upgrade stop

The migration gate also classifies every consecutive published release pair, not
only a pull request's additions. Some older releases were shipped before the
expand/contract rule existed, so their migrations are not expand-only. Those
releases are listed below and must not be skipped: a plain rolling upgrade
across one can pass through a schema the previous release cannot serve, or
through a migration that locks writes while it builds an index or validates a
constraint.

Upgrade to a listed release directly only from its **Minimum upgrade from**
version. To cross more than one stop, install each listed release in the path in
order. For example, `v0.3.328` to `v0.4.0` is not a direct upgrade; the report
command prints the full ordered path.

<!-- schema-release-stops:begin -->
| Target release | Migration | Kind | Minimum upgrade from |
|---|---|---|---|
| v0.3.328 | `0355_drop_library_sync_state` | drop-table | v0.3.325 |
| v0.3.329 | `0359_registry_sourced_drop_index` | drop-index, column-rename | v0.3.328 |
| v0.3.330 | `0362_rename_legacy_db_objects` | rename | v0.3.329 |
| v0.3.330 | `0364_rewrite_legacy_persisted_values` | constraint-replacement | v0.3.329 |
| v0.3.330 | `0365_runs_family_owner_team` | blocking-index, blocking-constraint | v0.3.329 |
| v0.3.330 | `0366_onboarding_progress_rls_setting` | policy-replacement | v0.3.329 |
| v0.3.330 | `0367_scoped_bootstrap_pre_auth_policies` | policy-replacement | v0.3.329 |
| v0.3.331 | `0368_invitations_quarantine_rls` | policy-replacement | v0.3.330 |
| v0.3.332 | `0369_pipeline_family_owner_team` | blocking-index, blocking-constraint | v0.3.331 |
| v0.3.335 | `0372_collection_install_owner_team` | blocking-index, blocking-constraint | v0.3.334 |
| v0.4.0 | `0375_eval_collection_pins` | constraint-replacement, blocking-constraint | v0.3.335 |
<!-- schema-release-stops:end -->

The record is generated from the git release tags by
`scripts/generate_schema_release_stops.py`, is importable without a database from
`farna.schema_release.record`, and can be queried with:

```bash
uv run --project backend python -m farna.schema_release.report --current v0.3.328 --target v0.4.0
```

### Preflight: report what an upgrade will do (read-only)

`farna-control upgrade preflight` reports, before you commit to an upgrade, what
it will do. It is **read-only**: it never migrates, never writes to the database
and never needs the application to be running. It reads the database's recorded
schema revision (`alembic_version`), the release-stop record, the migration files
this release ships, and the pre-upgrade snapshots on disk.

**Database release identity.** The single migration owner - the Alembic
environment every upgrade path runs through - writes the release that produced
the schema into a dedicated single-row `schema_release` record as part of the
upgrade, in the same transaction. That record is the database's release
identity, so any process can compute the release distance between the database
and its own image without inferring a release from a revision. A database that
predates the carrier has no identity and is read from the generated
revision→release map instead.

**Run it from the TARGET release, against the OLD database, before the new
release starts.** That is the only ordering in which the target's migration files
are on disk to classify:

```bash
# from the new release, before it serves:
farna-control upgrade preflight --db-url "$DATABASE_ADMIN_URL"
# native single-install: also read the snapshots kept in the data dir
farna-control upgrade preflight --data-dir "$DATA_DIR"
```

It reports:

1. the database's current schema revision and the release it corresponds to
   (where it can be determined), and this release's version;
2. the **skew**: the direction (behind, ahead or aligned) and the **distance in
   released versions** between the database's release and this release. ADR 072
   makes this a reported fact, not a refusal - a release always runs against a
   database at or behind its schema, and against one ahead at any distance,
   because a boot refusal would turn a failed upgrade or a rollback into an
   outage. The release is read from the database's stamped identity (ADR 072
   Open 2, below), then from the generated revision→release map, so a revision
   that is not an upgrade stop still resolves; only a revision that is neither
   mapped nor this release's head is reported as unknown (with why), and
   `--current-release` identifies it;
3. whether the target declares an upgrade stop, and the ordered releases to step
   through. It distinguishes two facts: a **rolling** upgrade across a
   non-additive boundary is not safe (the previous release cannot serve the new
   schema), while a **stop-start** upgrade may still be attempted, with expected
   lock contention from a non-concurrent index build or an immediately-valid
   constraint. It does not claim a direct jump fails when only the rolling
   upgrade is unsafe;
4. the migrations this release would run, each labelled additive or non-additive
   with the reason, using the same classifier that produced the stop record;
5. whether a pre-upgrade backup exists and its age, and the recovery path:
   restore from that backup, never a schema downgrade. It reports only what it
   can observe and does not promise restorability;
6. the per-shape next step (a pointer to this document). On the Helm shape,
   migrations belong to the single migration step - the migration Job per ADR 072 -
   not each pod's boot; the current chart's migration Job takes a pre-upgrade
   snapshot on its separate `migration.snapshot.*` PVC (see the chart README's
   "Recovering from a failed migration (Kubernetes)"). Only a legacy chart that
   still migrates in the backend container entrypoint, or has snapshotting
   disabled, has no chart-owned recovery point - there, take an out-of-band
   backup first.

**The preflight reports and warns; it does not block by default.** A database
beyond the supported adjacent-release rollover, and a jump that crosses a
declared stop, are reported prominently as unsupported but still exit `0`. Only
the adjacent-release rollover is supported and rehearsed; beyond it is best
effort, and an intervening contraction can cause a runtime query error. Pass
`--strict` for scripted gating: those two cases then return a non-zero exit.

**Exit codes** (stable; a script can gate on them):

| Code | Meaning |
|---|---|
| `0` | answered - supported, or an unsupported case reported as a warning |
| `2` | usage/environment error - no database URL, or the database could not be read |
| `3` | `--strict` only: beyond the supported rollover - the database is more than one released version ahead of, or behind, the target |
| `4` | `--strict` only: needs step-through - the jump crosses an upgrade stop and must be installed in order |
| `5` | unknown - the revision or release is not mapped, so the distance and path cannot be given |

`--json` emits the same report as a stable object for scripting. The
migration classifier is the expand-only gate shipped in
`farna.migration_gate` (`backend/src/farna/migration_gate/`), the same
implementation the release gate and the stop-record generator use. The Docker
image and the native bundle ship `backend/src`, so the installed release
classifies migrations exactly as CI does; it does not depend on the repository
`scripts/` directory.

### The legacy `owner` org role on an upgraded database

Current releases have no `owner` org role: the CHECK constraint on
`org_memberships.role` admits only `admin`, `operator`, `runner` and `viewer`,
and older releases converted `owner` rows to `admin` in migration 0030, so a
database that has been upgraded continuously already carries none.

A database that still has `owner` rows - restored from a pre-0030 backup, or
carried over from a release that predates the conversion - is not renamed
automatically. On the first boot after the upgrade a startup guard
(`_assert_no_owner_rows`) refuses to boot, logs
`infra_blocked=owner_rows_present` with the affected account ids, and prints
the exact fix:

```sql
UPDATE org_memberships SET role='admin' WHERE role='owner';
```

Run that once against the database, then start the new version again. A boot
that stops here is the guard doing its job, not a migration failure: the data
is intact and the correction is one statement.

---

## Upgrade downtime requirements

| Requirement | Docker Compose |
|-------------|---------------|
| Minimum replicas | 1 (brief downtime on restart) |
| Readiness probe | Manual check |
| Rolling update | Not supported (stop + start) |

Docker Compose self-hosted deployments stop the old container before
starting the new one, so a brief downtime occurs during upgrades. A
zero-downtime upgrade is deferred design work (PKG-10) and is not a Beta or v1
claim: Fly.io runs rolling deployments between machine groups, but no topology
is claimed as zero-downtime support until it is specified with its own support
entry and proof.

The "1" above is the functional Compose minimum, not a capacity recommendation
or a supported topology. Measured read capacity on the reference host (see
[Capacity with one replica down](./operations/capacity.md)) is about **19 req/s
per backend replica** and **36 req/s with two**; at the documented 10 req/s load
one replica runs p95 ~125 ms and two p95 ~96 ms. Those figures are design
evidence for deferred topology work (PKG-10), not a Beta or v1 support claim; a
deployment that must keep serving through a lost replica is a
higher-availability topology and is deferred design work (PKG-10), not a Beta
or v1 supported shape. Keep PostgreSQL `max_connections` in mind before
considering a third replica (two pods reached 82 of the default 100
connections).

---

## Rollback

### Native single-install rollback playbook

The manual playbook. Run it when either trigger fires:

**Triggers**
1. A reproducible data-loss report against a released `bundle-vX.Y.Z`
   (failed upgrade, dropped data after restore, anything where the
   release artifact is the proximate cause).
2. A failed release - the nightly canary red for that release, or the
   release smoke failing on the tagged artifact.

**Actions (in order)**
1. **Unlist the failing release.** `gh release delete <tag> --yes` (or
   make it a draft). Published release assets are immutable, so a bad
   artifact must be removed from the download surface, not replaced.
2. **Re-point the install one-liner.** The installer resolves
   `releases/latest`; unlisting the bad release is usually sufficient.
   When you need an EXPLICIT re-point, run the rollback-verify target:
   `gh workflow run "Native: release smoke + canary (bundle-v*)" -f rollback_version=bundle-v<good>`.
   This verifies the target release exists with its artifact servable.
   A manual dispatch MUST pass one of `rollback_version` or `canary_version`:
   an argument-free dispatch would run only the tracking-housekeeping job and
   verify nothing, so the workflow rejects it with an explicit error naming
   both inputs (FAR-2161). To smoke a published release rather than verify a
   rollback target, pass `-f canary_version=bundle-v<good>` instead.
3. **Cut a patch.** Branch, fix, tag the next `bundle-v*` patch version; the release
   smoke runs against the exact artifact before Merge Queue can bless it.
4. **Operator-side recovery.** Any operator already holding the bad
   bundle restores from their pre-upgrade snapshot: the upgrade refusal
   output prints the snapshot dir and the exact `farna-control restore` command.

**Triggers rule:** if the canary is red and no customer report exists,
treat 1-3 as REQUIRED, not optional - an endangered release stays listed
only while it is being rolled forward.

**Version pin reference (Docker Compose production):**

| Variable | Purpose | Example |
|----------|---------|---------|
| `TAG` | Farna Control image version (required, no default) | `v0.4.0` |

### Application Rollback

```bash
# Docker Compose: pin the previous image version and restart
docker compose -f deploy/compose/docker-compose.prod.yml stop farna-control
docker tag ghcr.io/farnalabs/farna-control:old ghcr.io/farnalabs/farna-control:<previous-version>
TAG=<previous-version> docker compose -f deploy/compose/docker-compose.prod.yml up -d

# Self-hosted
git checkout <previous-tag>
uv sync
sudo systemctl restart modulo
```

### Database Rollback (Downgrade)

**Warning:** Rolling back the application does NOT revert database migrations. If the previous code expects an older schema:

#### Irreversible data-purge migrations

A database restore alone is not a durable rollback for a migration that permanently deletes data. Stop the purge image and hold any release or startup path that could boot it. Restore the database from the pre-purge backup, then roll the application image back to an image built before the purge migration before starting the application again. Otherwise, startup or release migration logic can apply the purge again as soon as it sees the restored pre-purge revision.

The order is mandatory: **stop or hold the purge image, restore the database, roll back the application image, then boot it**. Do not boot the purge image between the restore and the application rollback.

```bash
# Check current Alembic version
docker compose -f deploy/compose/docker-compose.prod.yml exec farna-control uv run alembic current

# Preview the downgrade SQL
docker compose -f deploy/compose/docker-compose.prod.yml exec farna-control uv run alembic downgrade --sql -1

# Downgrade (use with extreme caution: data loss possible)
docker compose -f deploy/compose/docker-compose.prod.yml exec farna-control uv run alembic downgrade -1
```

**Prefer a forward-fix over downgrading.** Write a new migration that reverts the schema change rather than using `alembic downgrade`. Not all migrations include a `downgrade()` function.

If downgrade fails, restore from the pre-upgrade backup instead
(from the repository root):

```bash
uv run scripts/restore.py --input /backups/pre-upgrade-<date>.tar.gz.enc --full
```

---

## Config Changes Between Versions

When upgrading, check for changes to:

1. **New required environment variables**: the application refuses to start if missing
2. **Deprecated environment variables**: log warnings indicate removal in a future version
3. **Changed defaults**: review [`docs/configuration-reference.md`](./configuration-reference.md) for current defaults
4. **New service dependencies**: e.g., Redis becoming required for new features
5. **API changes**: breaking endpoint changes are documented in release notes
6. **Provider registration changes (FAR-996)**: Docker providers are now registered exclusively via `FARNA_CONTROL_DOCKER_HOST` or `DOCKER_HOST`. An unrelated `FARNA_CONTROL_RUNNER_*` variable (e.g. `FARNA_CONTROL_RUNNER_MACHINE_ID`) no longer registers the Docker provider. If your `runner_docker` pipelines were relying on a `FARNA_CONTROL_RUNNER_*` variable to register Docker, you must now set `FARNA_CONTROL_DOCKER_HOST` (or `DOCKER_HOST`) and restart. The error message on `ProviderNotConfiguredError` already names the required env var.

---

## Post-Upgrade Verification

- [ ] Backend `/healthz` returns 200
- [ ] API responds to authenticated requests
- [ ] Existing pipeline runs appear in the UI
- [ ] WebSocket connections establish successfully
- [ ] Rate limiting is functional
- [ ] Audit log chain is intact (verified via `GET /api/v1/admin/audit/verify`; requires the Team-tier `audit_viewer` feature plus `audit.manage`. The chain is recorded on every tier, but on Community the product offers no route to verify it)
- [ ] All env vars are set correctly (no deprecation warnings in logs)
- [ ] Frontend loads without errors (check browser console)
- [ ] Cross-origin requests work (CORS)

---

## Cross-Reference

| Topic | Document |
|-------|----------|
| Per-shape upgrade runbook (drain, abort state, roll-forward) | [`docs/operations/upgrade-runbook.md`](./operations/upgrade-runbook.md) |
| System requirements (platform support matrix) | [`docs/system-requirements.md`](./system-requirements.md) |
| Deployment guide | [`docs/deployment.md`](./deployment.md) |
| Deployment security | [`docs/deployment-security.md`](./deployment-security.md) §7 |
| Backup & restore | [`docs/operations/backup.md`](./operations/backup.md) |
| Configuration reference | [`docs/configuration-reference.md`](./configuration-reference.md) |
| Troubleshooting | [`docs/troubleshooting.md`](./troubleshooting.md) |
| Public launch checklist | [`docs/public-launch-checklist.md`](./public-launch-checklist.md) |
