# Backup & Restore

## Overview

Farna Control provides CLI scripts for automated backup and restore of Postgres data,
Fernet keys, and configuration. Backups are encrypted with AES-256-CBC via
OpenSSL.

## Prerequisites

- Python 3.12-3.14 (the Docker images build on 3.14)
- `uv` (package manager)
- `pg_dump` >= 16 (Postgres client)
- `pg_restore` >= 16 (Postgres client, restore only)
- `openssl` (encryption)
- `psql` (Postgres client, restore only)

These are typically installed via your system package manager or the
Postgres distribution.

## Backup

### Usage

```bash
cd /opt/modulo/codebase
uv run scripts/backup.py --output /backups/daily/modulo-backup-20260624.tar.gz.enc
```

The script will:
1. Prompt for an encryption passphrase (or read `FARNA_CONTROL_BACKUP_PASSPHRASE`)
2. Check available disk space
3. Dump Postgres schema + data via `pg_dump`
4. Collect `FERNET_KEY`, `SECRET_KEY`, and other env vars
5. Pack the dump, configuration, manifest, and checksums into a `.tar.gz`
6. Encrypt with AES-256-CBC (PBKDF2, 600K iterations)
7. Write the encrypted archive. If `--output` is omitted, the filename is `modulo-backup-{org_id}-{timestamp}.tar.gz.enc`.

### Options

| Flag               | Description                                      |
|--------------------|--------------------------------------------------|
| `--output`, `-o`   | Output file path                                 |
| `--passphrase`, `-p` | Encryption passphrase                         |
| `--db-url`         | Postgres connection URL (default: `DATABASE_URL`) |
| `--pg-dump`        | pg_dump executable path                          |
| `--min-disk-gb`    | Minimum free disk space in GB (default: 1)       |

### Environment Variables

- `DATABASE_URL` – Postgres connection string
- `FARNA_CONTROL_BACKUP_PASSPHRASE` – Encryption passphrase (if not using `--passphrase`)

### Cron Job Template

```cron
0 2 * * * cd /opt/modulo/codebase && uv run scripts/backup.py --output /backups/daily/$(date +\%Y\%m\%d).tar.gz.enc
```

## Restore

### Usage

```bash
cd /opt/modulo/codebase
uv run scripts/restore.py --input /backups/daily/backup-20260624.tar.gz.enc --dry-run
uv run scripts/restore.py --input /backups/daily/backup-20260624.tar.gz.enc --full
```

### Options

| Flag               | Description                                      |
|--------------------|--------------------------------------------------|
| `--input`, `-i`    | Encrypted backup archive path (required)         |
| `--passphrase`, `-p` | Decryption passphrase                         |
| `--db-url`         | Postgres connection URL (default: `DATABASE_URL`) |
| `--pg-restore`     | pg_restore executable path                       |
| `--dry-run`        | Verify archive integrity without restoring       |
| `--full`           | Restore everything (data + config)               |
| `--data-only`      | Restore Postgres only                            |
| `--config-only`    | Restore config/keys only                         |

### What Happens

1. Decrypts the archive with AES-256-CBC
2. Extracts to a temporary directory
3. Verifies SHA-256 checksums for every file
4. Based on mode:
   - **Dry-run**: verify only
   - **Data-only**: drops existing database, recreates it, imports via `pg_restore`
   - **Config-only**: prints secrets.env contents for manual application
   - **Full**: both data and config restore
5. Cleans up the temporary directory

The `--data-only` and `--full` modes replace the target database. Stop the
application and any workers before using either mode, and verify the target
database URL before confirming the restore.

Restore replaces PostgreSQL data only; Redis is not included in the backup.
When auth rate limiting is enabled and a Redis URL is configured, login uses
the Redis-backed auth rate-limit store. If that store is unreachable, the login
rate-limit gate (`AuthRateLimitMiddleware` in
`backend/src/farna/api/middleware/rate_limiter.py`) fails closed with HTTP 503
and the RFC 9457 `service_unavailable` problem type. That 503 means the
Redis rate-limit store is unreachable, not that the restored PostgreSQL data is
corrupt.

## Retention Policy

Backups are pruned with `backup-prune.py`:

| Period | Retention |
|--------|-----------|
| Daily  | 7 most recent |
| Weekly | 4 most recent (Sundays) |
| Monthly | 12 most recent (1st of month) |

### Prune Usage

```bash
uv run scripts/backup-prune.py --backup-dir /backups/daily --dry-run  # preview
uv run scripts/backup-prune.py --backup-dir /backups/daily            # execute
```

### Prune Cron

```cron
0 3 * * * cd /opt/modulo/codebase && uv run scripts/backup-prune.py --backup-dir /backups/daily
```

## Run Data Retention Export

Separately from backup files, Farna Control retains run data in the database. The
**Run Retention** admin page (`/admin/run-retention`, system-admin only)
exports the runs matching the current filter so they can be archived before
the **purge**, which permanently deletes terminal runs and their checkpoints.
The export is created by `POST /api/v1/admin/run-retention/export` and
downloaded from the page.

### Export wire contract

The export body is **NDJSON**: exactly one run record per line. The **final
line is `{"_complete":true}`**, and it is emitted only when the export stream
ran to completion.

- If `{"_complete":true}` is **absent**, the export was **truncated**. A
  failure after the stream has started still returns HTTP 200 (the first
  record has already primed a successful response). For a consumer that holds
  only the saved file, the terminating line is the only truncation signal -
  a partial file simply ends without it. For a live download there is a second
  observable signal: an interrupted transfer rejects the body read outright.
  Verify the terminating line before treating a saved file as a complete
  compliance record.
- A consumer that maps each line to a schema must **skip** the
  `{"_complete":true}` line rather than read it as a run record.
- The in-product download (`AdminRunRetentionView.vue`) handles all of this:
  it performs the terminating-line check and, when it is missing, still saves
  the file but shows a non-blocking warning that it may be incomplete; when
  the transfer is interrupted outright, no file is produced at all and the
  page reports the export explicitly as did-not-complete
  (`role="alert"`).

See the feature's contract line in `docs/product-map/system/runtime.md`.

## Upgrade Path: Dump Before Migrating

A schema change is a migration event. Every upgrade path that can take the
dump takes it itself, immediately before the migrations run, so a bad upgrade
always has a recovery point that does not depend on the operator remembering a
command:

| Path | Who takes the snapshot | Where it lands |
|------|------------------------|----------------|
| Container (compose) | the image entrypoint, immediately before `alembic upgrade heads` and only when a migration is pending | `/backups/pre-upgrade-dump-<TAG>-<ts>/` in the `snapshot_data` volume |
| Native bundle | `farna-control upgrade` / the installer, before the binary swap and only when a migration is pending against the new bundle | `<data-dir>/pre-upgrade-dump-<version>-<ts>/`, a sibling of `pgdata/` |
| Helm (Kubernetes) | the single pre-install/pre-upgrade migration Job, as the owner role, immediately before `alembic upgrade heads` and only when a migration is pending | `/backups/pre-upgrade-dump-<version>-<ts>/` on the separate `migration.snapshot.*` PVC; the Job skips ahead/pristine/already-at-head states |
| Fly.io | no automatic snapshot; the `[release]` command migrates before any machine boots and gates a pending migration on `FARNA_CONTROL_UPGRADE_BACKUP_ACK` (`backup=<ref>;release=<version>;backed_up_at=<ISO-8601 timestamp with an explicit UTC offset>`) | out-of-band (take one before a schema-changing deploy), a Fly Postgres WAL backup, or a Fly Managed Postgres backup |
| Railway | no automatic snapshot; the boot entrypoint (`backend/entrypoint.sh` on the backend image; `deploy/supervisor/entrypoint.sh` on the all-in-one image) with `FARNA_CONTROL_SNAPSHOT_DIR` unset gates a pending migration on `FARNA_CONTROL_UPGRADE_BACKUP_ACK` before `alembic upgrade heads` | out-of-band or a Railway Postgres backup |

The snapshot-taking paths call the same helper and share the same guarantees.
Fly and Railway have no durable snapshot directory, so they instead enforce the
out-of-band backup through the shared acknowledgement gate
(`farna.launcher.backup_gate`): a pending migration fails before `alembic
upgrade heads` unless `FARNA_CONTROL_UPGRADE_BACKUP_ACK` names the backup
reference, the target release and the backup's completion time in UTC
(`backup=<backup-reference>;release=<target-version>;backed_up_at=<ISO-8601
timestamp with an explicit UTC offset, converted to UTC>`, for example
`backup=fly-postgres-backup:20270101T065627;release=0.4.9;backed_up_at=2027-01-01T06:58:34Z`). The gate
accepts the acknowledgement only when it names this target release and the
backup is at most 24 hours old; a missing, malformed, stale or
future-dated timestamp is rejected. A fresh, at-head or ahead database needs no
acknowledgement. A provider-managed backup is a valid recovery point: Fly
Postgres WAL backups (enable them with `fly postgres backup enable` -
`fly postgres backup list` returns no rows until backups are enabled, and the
CLI prints that fix; the full backup cadence is set with
`fly postgres backup config update --full-backup-frequency 24h`), Fly Managed
Postgres, or Railway Postgres. Record
the newest DONE backup's id as the backup reference and its completion time in
UTC as `backed_up_at`. The all-in-one image's `deploy/supervisor/entrypoint.sh`
applies the same gate when `FARNA_CONTROL_SNAPSHOT_DIR` is unset.

On Fly the acknowledgement refresh is automated in `farnalabs/devtools`: the
scheduled GitHub Actions workflow `upgrade-backup-ack-refresh.yml` runs daily at
10:30 UTC, shortly after the daily Fly Postgres backup completes, using
`harness/tools/upgrade_backup_ack.py`. It covers both clusters:
`farna-control-db` (Fly app `farna-control`) and `staging-farna-control-db`
(Fly app `staging-farna-control`). Each run reads the newest DONE backup from
`fly postgres backup list`, builds
`backup=fly-postgres-backup:<newest DONE id>;release=<target release>;backed_up_at=<UTC completion time with Z>`,
and stages it with `fly secrets set --stage`; staging does not restart the app
machines, and the staged secret applies on the next deploy whose release
command sees it. The target release is the version in `backend/pyproject.toml`
on `farnalabs/farna-control` main, with an optional dispatch override, and the
workflow uses the existing `FLY_API_TOKEN` GitHub Actions secret in
`farnalabs/devtools` (no secret is stored in the repo). A failed refresh fails
the workflow run loudly. What remains manual is Railway (the automation covers
Fly only), and a Fly deploy the gate blocks - for example when the daily backup
is overdue, no DONE backup is within the gate's 24-hour window, a backup
timestamp is unparseable, or the target release changed since the last refresh:
take an out-of-band backup with `pg_dump`/`farna-control backup` or wait for the
next DONE backup, then dispatch `upgrade-backup-ack-refresh.yml` (with
`apply_now` if the acknowledgement must take effect before the next deploy) or
set `FARNA_CONTROL_UPGRADE_BACKUP_ACK` by hand with `flyctl secrets set` and
re-run the deploy.

- **Only when a migration is pending.** A database already at the code's
  migration head cannot be changed by the boot, so no snapshot is taken (one
  line says so). The decision is made inside the shared helper, so no caller -
  not the container boot, not the installer - can bypass it. This is what stops
  a release that migrates and then crash-loops from replacing its own
  pre-upgrade recovery point on each restart, and what stops an installer
  re-run from rotating it for nothing.
- **Proven complete at dump time.** A plain SQL dump that is cut short still
  replays as a shorter script, so the snapshot is accepted only if pg_dump's
  completion marker is the final non-empty line of the file and the dump
  checksums. An incomplete dump is swept and the upgrade is refused.
- **Refused when there is no room.** The output filesystem must have at least
  `max(2 GB, 1.25 x pg_database_size(current_database()))` free, plus the bytes
  of the snapshots retention keeps. Otherwise the upgrade refuses and says so;
  nothing is changed.
- **Retention keeps the recovery points that matter.** Dump, verify, then
  prune. Kept: the two newest verified snapshots, plus the newest snapshot
  recording EXACTLY the database's current schema - the recovery point a
  database that did not move since (a failed migration, a rollback) depends on.
  At most three directories survive; older generations are superseded and
  deleted, so snapshots cannot accumulate until the disk guard refuses every
  upgrade. Nothing is deleted before its replacement verifies, and a corrupt
  (checksum-mismatched) snapshot is the one that is pruned, not the good one
  beside it.
- **Replayable by the release that took it.** pg_dump emits the settings of the
  *client* it came from; a client newer than the server writes settings the
  server rejects (pg_dump 17 writes `SET transaction_timeout` /
  `SELECT pg_catalog.set_config('transaction_timeout', ...)`, PostgreSQL 16
  refuses it) and wraps the dump in `\restrict` / `\unrestrict` meta-commands an
  older psql rejects. The dump's preamble is rewritten to drop settings the
  target server does not know and those meta-commands, so the snapshot restores
  into the server it came from.

The manual dump below remains the out-of-band fallback (for example when the
stack is stopped, or to keep a recovery point on separate media).

### 1. Take a dump by hand (fallback)

```bash
cd /opt/modulo/backend
uv run farna-control backup --db-url "$DATABASE_URL" \
  --output-dir "/backups/pre-upgrade-$(date +%Y%m%d-%H%M%S)"
```

### Which tool, which artifact

This page documents two backup tools. They produce different artifacts and are
**not interchangeable in either direction**:

| Tool | Produces | Restored by | Encrypted |
|------|----------|-------------|-----------|
| `scripts/backup.py` | one `modulo-backup-<org>-<timestamp>.tar.gz.enc` file | `scripts/restore.py --input` | Yes - AES-256-CBC (PBKDF2, 600K iterations) |
| `farna-control backup` | a **directory** holding `database.sql`, the three checkpoint JSON exports, `credentials_references.json` and `backup-info.json` | `farna-control restore <directory>` | **No** - the directory is written unencrypted |

`scripts/restore.py --input` reads only a `scripts/backup.py` archive, and
`farna-control restore` reads only a directory written by `farna-control backup`
(or by an upgrade's automatic pre-upgrade snapshot, which writes the same
directory shape). The automatic upgrade snapshots described above use the
`farna-control` directory, so that is the format a bad upgrade is recovered
with. The `scripts/backup.py` / `scripts/restore.py` pair remains the
encrypted-media / offsite tool. The AES-256-CBC claim in the Overview applies
to `scripts/backup.py` only, so store a `farna-control backup` directory on
encrypted media if the archive itself must be encrypted.
`scripts/backup-prune.py` prunes only `modulo-backup-*.tar.gz.enc` files, so it
does NOT prune `farna-control backup` directories - delete those yourself.

`farna-control backup`/`restore` resolve the migration tree from the installation
itself, so they work from any working directory. The `alembic` commands below still
read the CWD-relative `script_location` in `backend/alembic.ini`, so run those from
`backend/` (where `alembic.ini` lives).

### Native install: the launcher may keep serving

A native install is backed up **while the launcher runs**. This is the
supported flow, and on a native install it is the only flow available: the
bundled PostgreSQL is a child of the launcher, so `farna-control stop` takes
the database down with it and a stopped install has nothing to dump.

```bash
farna-control backup --data-dir "${DATA_DIR}" --output-dir "backup-$(date +%Y%m%d-%H%M%S)"
```

Why running alongside the launcher is safe:

- the database artifact is a **logical `pg_dump`**, not a copy of the live
  `pgdata` directory. PostgreSQL takes a consistent server-side snapshot of an
  actively written database, which is the same instrument the enforced
  pre-upgrade snapshot uses, and the checkpoint/credential JSON exports read
  that same exported snapshot (see *One snapshot for the whole archive* below),
  so the archive is one database moment rather than a dump plus later exports;
- the launcher files in the archive (`state.json`, and with `--include-secrets`
  `secrets.json` / `config.env`, plus `tls/`) are small configuration files that
  the launcher does not rewrite while it serves; `state.json` is itself written
  atomically (temp file, fsync, rename), so a reader can never catch it torn;
- the only write inside the data dir is the atomic `state.json` rewrite that
  records the backup timestamp (temp file, fsync, rename, never a torn file);
  nothing else is renamed, moved or deleted there, and the launcher's lock
  record is left untouched for the whole run. The backup also records its own
  presence in a sibling readers registry, so a `restore` refuses while the dump
  is still running instead of rewriting the database underneath it.

What is refused: the data-dir lock still refuses a backup while a **mutating**
holder owns the dir - a `farna-control restore` in progress - naming its holder
PID. Never run a backup concurrently with a restore or an upgrade: the stop an
upgrade performs takes PostgreSQL down mid-dump, which fails the backup rather
than producing a partial archive.

If you want a quiescent database for other reasons, stop the writers yourself
and point the dump at a server you keep running (the compose path), or accept
the live snapshot above.

### 1. Take the dump

```bash
# Works from any working directory: the migration tree (and so the recorded
# schema versions) is resolved from the installation, not the CWD.
uv run farna-control backup --output-dir "/backups/pre-upgrade-$(date +%Y%m%d-%H%M%S)"
```

`farna-control backup` and `restore` resolve their maintenance connection from
`--db-url` if given, else an exported `DATABASE_ADMIN_URL`, else the `--data-dir`
itself - its `config.env` (`DATABASE_ADMIN_URL`, or the owner endpoint derived
from `DATABASE_URL`), then the launcher composition from `state.json` +
`secrets.json`. `DATABASE_ADMIN_URL` is preferred because the application role
is `NOBYPASSRLS` (a dump through it is row-partial, and a restore cannot
DROP/CREATE), and because leaving the URL out of the command keeps the
superuser password out of the shell history and the process argv.

A data dir that holds a database but names no endpoint is never guessed at and
never resolved from the ambient process: the command stops with one message
naming what is missing and how to supply it (`--db-url` /
`DATABASE_ADMIN_URL`). This is what lets an older release's data dir - whose
`config.env` may carry only the runtime keys, with the endpoints in
`state.json` + `secrets.json` - be upgraded by a newer installer that takes its
pre-upgrade snapshot through `farna-control backup --data-dir`.

Give every dump its own directory. `--output-dir` creates the directory when it
is missing but reuses it when it exists, and the files inside it are
overwritten - so a fixed path silently replaces the previous recovery point.
(Without `--output-dir`, `farna-control backup` creates a fresh
`./modulo-backup-<timestamp>-<rand>` directory in the current directory.)

That writes `database.sql` (a `pg_dump` of schema and data), the three
LangGraph checkpoint JSON exports (`checkpoints.json`,
`checkpoint_blobs.json`, `checkpoint_writes.json`),
`credentials_references.json`, and a `backup-info.json` manifest recording the
schema head, a SHA-256 checksum per file, and the dump-time completeness
attestation. `pg_dump` and `psql` must be on `PATH`; a client whose major is
newer than the server is supported (the dump preamble is rewritten to drop
settings the server does not know).

#### One snapshot for the whole archive

`farna-control backup` builds every database artifact from **one exported
PostgreSQL snapshot**. It opens a `REPEATABLE READ`, `READ ONLY` transaction,
exports the snapshot with `pg_export_snapshot()`, and holds that transaction
open while `pg_dump` reads it (`--snapshot=<id>`) and every JSON export (the
three checkpoint exports and `credentials_references.json`) imports it with
`SET TRANSACTION SNAPSHOT`. The transaction is rolled back and its connection
closed on both success and failure, so a failed backup never leaves an
idle-in-transaction session holding locks or a snapshot.

This matters because restore replays `database.sql` and then **truncates and
reloads** the checkpoint tables from the JSON. Before this guarantee, a
concurrent writer (a retention purge, a run finishing, an operator change) that
committed between the dump and an export produced an archive that mixed two
moments: the restored database could contain checkpoint state that never
coexisted with the dumped data. If a snapshot cannot be exported (for example
the server refuses `pg_export_snapshot()`), the backup **fails with the reason**
rather than silently writing a mixed-time archive.

The archive file set (`database.sql`, the three checkpoint JSON files,
`credentials_references.json`, `backup-info.json`) and the restore path are
unchanged, so **archives taken before this change remain valid** and restore
exactly as they did before.


`farna-control backup` now refuses a dump that is empty, truncated, or a
pg_dump custom-format (`-Fc`) archive: the snapshot is proven complete before
the manifest is written.

### 2. Upgrade and check the result

```bash
uv run alembic upgrade heads
uv run alembic current
```

`alembic current` prints the revision the database is recorded at, suffixed
`(head)` when it matches the chain head. Use `heads` (plural) to match the
single head the chain has today - `alembic heads` prints one revision.

### 3. If the upgrade breaks: restore the dump

Check the archive first, then restore it (substituting the timestamped
directory you dumped in step 1):

```bash
uv run farna-control restore /backups/pre-upgrade-<timestamp> --dry-run
uv run farna-control restore /backups/pre-upgrade-<timestamp> --yes
```

`restore` verifies every file against the manifest's checksums before it
touches the database; `--dry-run` performs those checks and stops, with no side
effects (it does not stop the launcher or take the data-dir lock). It also
refuses, loudly and before anything is written, a dump that:

- is **missing** while the manifest describes one (a manifest entry that
  records a `database.sql` checksum, or an upgrade snapshot, must have the file
  on disk - a silent no-op restore is worse than a refusal);
- the manifest records **no checksum** for (a foreign or hand-assembled
  archive cannot be proven to belong to this backup);
- fails pg_dump's completion re-check, when the manifest attested completeness
  at dump time (a file truncated after the manifest was written). The marker
  must be the final non-empty line, not merely present somewhere in the tail;
- is a pg_dump **custom-format** (`-Fc`) archive, which this restore path
  cannot replay.

A manifest filename that escapes the archive directory (an absolute path, `..`,
or a symlink) is refused as well: the checksum loop would otherwise hash an
arbitrary file and print its digest. psql runs with `-X`, so an operator's
`~/.psqlrc` cannot turn `ON_ERROR_STOP` off and let a rolled-back restore exit
zero.

`--verify-target-schema` is the compose path's stand-in for the data-dir
instance identity: it refuses a target whose recorded revision is not in the
archive's lineage (a different release train, or not a Farna Control database
at all). A target the newer release has migrated PAST the archive is accepted,
because that is the rollback the archive exists for: the restore returns the
database to the archived revision with the archived data, naming the migrations
being rolled back. `--replace-cluster` overrides the refusal.
The disk pre-flight measures the DATABASE's filesystem - pass `--target-fs` (or
set `DB_CAPACITY_PATH`, which the compose deployment does) when the archive is
on a different volume from the database. The value only has to be a path on
that volume: it is only `statvfs`'d, so it does not need to be readable - a
permission the operator does not have is fine, and the pre-flight degrades with
a loud warning when it cannot measure.

Before the dump is applied, the replay recreates the target's `public` schema
**in the same `psql` transaction as the dump**. pg_dump's `--clean` preamble
only knows the objects that existed when the snapshot was taken, so replaying
it over a forward-migrated schema can fail on a drop a newer object depends on
(an FK added by a later migration onto a pre-existing primary key). Recreating
the schema first makes those drops no-ops, and because the reset and the dump
commit or roll back together, a failed replay leaves the target exactly as it
was - on top of the pre-restore safety dump taken before either runs.

Because `database.sql` is a dump of the whole database, restoring it also
restores the pre-upgrade `alembic_version` row, leaving the database recorded
at the revision it was dumped from.

With `--data-dir`, restore **stops a running launcher itself** and leaves the
stack stopped; it prints the exact `farna-control start --data-dir <dir>`
command on failure as well as success - and on a Ctrl-C / `SIGTERM` interrupt,
which is the same dark-stack risk - a failed restore must not leave a dark
stack with nothing to copy, and never restarts anything. Without `--data-dir`
it prints the compose start command instead. Nothing is auto-restarted: a
half-verified database must not be handed to an application.

That stop also takes down the bundled PostgreSQL the launcher supervises, and
the safety dump and the replay both need a server. So a `--data-dir` restore
whose target IS that bundled cluster **starts only the cluster** for the
duration of the dump and the replay (the API and the SAQ workers stay stopped),
then stops it again: a native recovery needs no extra flag, and the operator
still starts the release deliberately with the printed command. The target is
matched against the data dir's own bundled endpoint resolved from the same
sources listed below, so a data dir that names its endpoint only in
`state.json` + `secrets.json` (or only an application URL to derive the owner
URL from) still enters this window.

```
# native recovery, after a failed upgrade
farna-control restore <snapshot-dir> --data-dir <data-dir> --yes
#   ... writers stopped, bundled PostgreSQL started for the dump+replay, stopped again
#   -> then run the printed: farna-control start --data-dir <data-dir>
```

Where the connection settings come from, in order:

1. `--db-url` / `--app-db-url` (the operator's own arguments);
2. an exported `DATABASE_ADMIN_URL` / `DATABASE_URL`;
3. the data dir's own `config.env` - the launcher's pinned configuration, the
   only place a native installation's generated credentials live. If it names
   `DATABASE_URL` but not `DATABASE_ADMIN_URL`, the owner endpoint is derived by
   swapping the userinfo to the cluster owner (the launcher composes both URLs
   against the same bundled cluster with one shared password); if it names
   neither, the endpoints are composed from the data dir's `state.json` (ports)
   + `secrets.json` (the generated password);
4. the process `DATABASE_URL` (the compose path, where the service environment
   supplies it) - only for a data dir that holds no database, or when no
   `--data-dir` was given.

A target the stop did not take down - an explicitly named external database -
is never shadowed by a cluster the restore started. A bundled cluster that is
already accepting connections is reused and left running, because the restore
only stops what it started.

The cluster the window starts runs in its own session, so nothing supervises it.
For the whole window the restore handles `SIGTERM`, `SIGINT` and `SIGHUP`: each
stops that cluster (PostgreSQL's fast shutdown, then `SIGTERM`, then `SIGKILL`)
before the command unwinds, the shell's previous handlers are restored
afterwards, and a second Ctrl-C while that stop is running is ignored so the
shutdown can finish. The identity of the cluster the window started - its pid,
that process's start time and the data dir it belongs to - is recorded in
`<data-dir>/restore-window-postmaster.pid` while the window is open.

**If the process is killed with `SIGKILL`** (a timeout wrapper, the OOM killer, a
service manager) no handler can run: the postmaster keeps its data directory and
its port with nothing supervising it. The record is what makes that recoverable
rather than cryptic - but a pid on its own is not an identity, because the same
number can belong to any live postgres after a reboot, a `kill -9`, or a data
dir copied to another machine:

- all three recorded fields must match before anything is signalled. A pid that
  is alive and postgres-looking but whose start time differs is a different
  process, and it is never stopped;
- a record that cannot be verified (a legacy bare pid from an older release, a
  truncated or unreadable file, a record written for a different data dir) is
  reported with its file, the pid it names and what to do. It is never acted
  on: `farna-control restore` refuses rather than signal a process it cannot
  prove it started;
- `farna-control restore <snapshot> --data-dir <data-dir>` reports a verified
  leftover by pid and stops it before starting a fresh window;
- `farna-control start --data-dir <data-dir>` refuses with the pid, the file it
  was recorded in, and the command to run - instead of only "belongs to a live
  postgres process" or a port-in-use error.


Either way the process to stop is named for you:
`kill -INT <pid>` is the same fast shutdown the restore performs itself.

### A restore is resumable: the next `farna-control start` completes it

With `--data-dir`, `farna-control restore` records its progress in
`<data-dir>/restore.json` (0600 on POSIX; an owner-only, inheritance-disabled
Windows DACL that is verified on read, failing closed when widened) so a crash
between two post-commit steps does not leave a half-restored database:

- the marker is written **before** the replay commit (`phase: replaying`),
  updated to `post_commit` immediately after the replay commit, and updated
  after each post-commit step: checkpoint JSON re-insertion, credential
  re-encryption (including the collation-version compatibility check, so an
  incompatible collation leaves that step pending and the next `start` refuses
  again), role posture re-run and launcher-data-dir adoption;
- the marker records both the raw restore URL and the resolved admin URL, so a
  resumed posture re-run uses the same admin connection the initial restore
  used even when `--db-url` differs from `DATABASE_ADMIN_URL`;
- the replay transaction itself writes a commit sentinel inside the same
  `psql -1` transaction as the dump, so a crash in the window between the
  commit and the marker update is decided by that sentinel (committed or rolled
  back) instead of guessed. The posture step drops the sentinel, so a completed
  restore leaves no bookkeeping table behind;
- **the next `farna-control start --data-dir <data-dir>` reads the marker and
  completes the remaining steps** before it loads any launcher state: it brings
  up only the bundled PostgreSQL for the database steps (and the replay-commit
  sentinel check) when the target is that data dir's own cluster, runs the
  pending steps in order and then boots normally. A restore whose replay transaction never committed is discarded and
  `start` proceeds against the unchanged database;
- every post-commit step is idempotent and re-runnable: checkpoint re-insertion
  truncates and re-inserts the same archive rows; credential re-encryption
  inspects each row's current ciphertext and skips a row already encrypted
  under the current key; the role posture bootstrap is create-or-update /
  re-grant / re-assert; launcher adoption copies the same archive bytes;
- **completion requires the adopted `config.env` `FERNET_KEY` to match the
  restore's target key.** Launcher adoption installs the archive's
  `config.env`, which carries the `FERNET_KEY` the next boot will use, while
  the restored credentials are encrypted under the key the marker recorded as
  its target. Before the restore is marked complete, that adopted key is
  compared with the marker's target key hash. If they differ - for example
  when a `--include-secrets` archive's `config.env` names a different key than
  the one the restore re-encrypted the credentials to - completion is refused
  loudly (naming neither key), and the marker stays pending at
  `data_dir_adoption`, so the next `start` refuses again. Resolve it
  explicitly: edit the archive's `config.env` so its `FERNET_KEY` is the key
  the restore targeted and run `farna-control start --data-dir <data-dir>` to
  re-adopt it and complete, or re-run
  `farna-control restore <backup-dir> --data-dir <data-dir> --yes` so the
  restore targets the adopted key and restores the archive's credentials under
  it.

`farna-control status` shows the recorded restore state (completed, or
incomplete with the pending steps) and the backup directory. An incomplete
restore whose credential re-encryption step has not completed is flagged as a
**mixed-key** state: the restored credential rows are still encrypted under the
previous `FERNET_KEY` and cannot be decrypted by the current key until that
step completes. The marker carries the previous `FERNET_KEY` and the resolved
connection URLs only while they are needed: the key is cleared when the
re-encryption step completes, and every credential field is cleared when the
restore completes. The completed record stays visible in status without them.

Note the two different versions in play. The manifest's `schema_versions` field
records the **migration head of the code that wrote the backup** (`alembic`
script heads), not the database's `alembic_version` row. The two differ whenever
the dump is taken after deploying a new release but before
`alembic upgrade heads` runs. `farna-control restore` refuses an archive whose
recorded versions are not a subset of the running code's heads - which, in a
linear chain, means **the restore must run the same release that wrote the
dump**:

- dump and restore with the same release. In the steps above that is the new
  release: the dump records the new release's head while the database inside it
  is still at the old revision;
- if the upgrade breaks, restore with the **new** binary first (that is what
  step 3 does), and only then roll the code back if you still need to;
- a dump taken by the **old** release before deploying can only be restored by
  the old release, so roll the code back first and restore afterwards.

**Exception for an irreversible data-purge migration:** do not boot or release
with an image that contains the purge after restoring its pre-purge database.
Stop or hold that image, restore the database, roll the application image back
to one built before the purge migration, and only then boot the application.
The startup and release migration paths can see the restored pre-purge revision
and apply the purge again if the purge image starts first.

### What `alembic downgrade -1` does, and what it does not

`alembic downgrade -1` moves the schema back exactly one revision. The nightly
gate runs it, then upgrades back to head, to prove the head migration's
`downgrade()` executes against a real, populated database:

```bash
uv run alembic downgrade -1
uv run alembic current        # the head's parent revision, not head
uv run alembic upgrade heads  # back to head
```

Two things it does not do:

- **It moves one revision, not "to the previous release".** A release can carry
  many migrations; getting back before it takes as many steps as it added, and
  reversing *data* changes is not possible.
- **It does not restore data.** Anything an `upgrade()` removed or rewrote is
  not reconstructed.

The gate therefore only proves that the head migration's downgrade works. The
recovery path for a bad upgrade is the dump, not the downgrade.

### What the nightly gate proves

`.github/workflows/backup-restore-nightly.yml` runs
`scripts/verify_backup_restore.py` at 04:30 UTC daily and on demand, once per
supported major (PostgreSQL 16, 17 and 18) with matching-major PGDG client
tools. Against a throwaway server of each major it:

1. runs `alembic upgrade heads` from an empty database and asserts the recorded
   revision is head;
2. seeds an organization, account, membership, pipeline, snapshot and run
   through the ORM;
3. creates the LangGraph checkpoint tables exactly as app startup does and seeds
   one row in each of `checkpoints`, `checkpoint_blobs` and `checkpoint_writes`,
   so the checkpoint exports and restore path are not exercised on empty
   tables;
4. runs `farna-control backup` and asserts all six artifacts were produced and that
   `database.sql` is non-empty;
5. runs `farna-control restore` into a second, empty database and asserts the seeded
   rows and all three checkpoint rows are intact;
6. asserts the role posture the restore itself left behind: the restore re-runs
   the promoted first-boot path for the least-privilege `farna_control_app` role
   (the gate passes that role explicitly with `--app-db-url`, never the
   privileged admin connection), and the gate then asserts `NOBYPASSRLS` plus
   the expected schema, table and column grants (the posture is deliberately
   broken before the restore, so this assertion cannot pass vacuously);
7. runs `alembic downgrade -1` and asserts the recorded revision is the head's
   parent - a downgrade that was skipped fails the gate rather than passing
   silently;
8. runs `alembic upgrade heads` and asserts the revision is back at head, with
   the seeded rows still intact;
9. restores a PRE-UPGRADE snapshot over a forward-migrated database - the
   compose recovery. The source is stepped back one revision and snapshotted
   there, migrated forward again, then given the object a later release's
   migration would add (a table whose foreign key targets the existing
   `organisations` primary key) and a changed row; the restore must replay with
   `--verify-target-schema`, land back on the snapshot's revision, restore the
   seeded rows, remove the drift object and write its pre-restore safety dump.
   A snapshot that cannot be restored onto the database it protects is not a
   recovery point (FAR-2763).

A `downgrade()` that cannot run, a dump that cannot be restored, or data lost
in either direction fails the job.

The script also keeps a step ledger: every one of its legs must COMPLETE before
it prints its success line, so a leg that is skipped (a conditional branch, an
early return, a future edit) fails the run and names what never ran instead of
reporting success while that verification was never done.

### Run the gate by hand

Run the script from the **repo root** - it lives at
`scripts/verify_backup_restore.py`, and `--project backend` resolves the backend
package from there. Running it from `backend/` fails to find the script.

The script creates and drops its own scratch databases (`<db>_backup_src` and
`<db>_restored`) on the server it is pointed at, and leaves the database named
in the URL untouched. It also **resets the runtime roles** the migration chain
needs (`farna_control_app`, `farna_control_migrate`, `farna_control_breakglass`) with `DROP ROLE` /
`CREATE ROLE` and fixed passwords. Roles are **cluster-scoped, not
database-scoped**, so on a shared server that rotates the role passwords of
every deployment living on it. The script therefore refuses to start unless the
URL's host is loopback/private AND its database name ends in a scratch suffix
(`_test`, `_backup_src`, `_restored`, ...), or you pass `--allow-role-reset`,
which accepts that consequence deliberately. Only ever point it at a dedicated
throwaway server.

```bash
NAME=modulo-dr-gate-$(date +%Y%m%d-%H%M%S)
docker run -d --rm --name "$NAME" \
  -e POSTGRES_USER=farna_control_test -e POSTGRES_PASSWORD=farna_control_test \
  -e POSTGRES_DB=farna_control_test -p 0:5432 postgres:16-alpine
PORT=$(docker port "$NAME" 5432/tcp | tail -1 | sed 's/.*://')

# Production-shaped split: DATABASE_URL names the least-privilege application
# role, while the privileged cluster/database administration connection is
# passed explicitly with --database-url. The script also derives that application
# role itself and passes it with --app-db-url, so the restore's posture leg does
# not depend on DATABASE_URL. Wiring the admin superuser in as the application
# role makes the restore try to demote that superuser, which PostgreSQL refuses.
export DATABASE_URL=postgresql+asyncpg://farna_control_app:apppass@localhost:$PORT/farna_control_test
uv run --project backend python scripts/verify_backup_restore.py \
  --database-url postgresql://farna_control_test:farna_control_test@localhost:$PORT/farna_control_test
```

Let Docker assign the host port and give the container a unique name: a fixed
`--name` / `-p 55555:5432` pair collides with any concurrent run, and a killed
run leaves both held.

`--database-url` overrides `$DATABASE_URL`. `--keep-databases` leaves the two
scratch databases and the backup artifacts behind for inspection. If `pg_dump`
or `psql` is missing from `PATH` the script exits non-zero naming the missing
tool; if `SECRET_KEY` or `FERNET_KEY` is unset it prints a notice and generates
a throwaway value for that run rather than requiring deployment secrets.

To run the gate on demand, use the workflow's **Run workflow** control in the
Actions tab - it declares `workflow_dispatch` for exactly that.

## Full Restoration Walkthrough

```bash
# 1. Verify the backup is intact
uv run scripts/restore.py --input /backups/daily/backup-20260624.tar.gz.enc --dry-run

# 2. Stop the application
systemctl stop modulo

# 3. Restore everything
uv run scripts/restore.py --input /backups/daily/backup-20260624.tar.gz.enc --full

# 4. Verify data integrity
#    Re-apply secrets.env values, then restart
systemctl start modulo

# 5. Check health (the liveness endpoint is /healthz; /healthz/ready adds the
#    readiness gates)
curl https://farna-control.example.com/healthz
```

## Disaster Recovery Guide

### Scenario: Database corruption

```bash
# Restore just Postgres from latest backup
uv run scripts/restore.py --input /backups/latest.tar.gz.enc --data-only
```

### Scenario: Full server loss

1. Provision new server with PostgreSQL 16, 17 or 18
2. Install Python 3.12, uv, Postgres client tools, OpenSSL
3. Copy backup archive to server
4. Restore config first, then database:

```bash
uv run scripts/restore.py --input backup.tar.gz.enc --config-only  # print secrets
export FERNET_KEY=...
export SECRET_KEY=...
uv run scripts/restore.py --input backup.tar.gz.enc --data-only
```

### Scenario: Key rotation after restore

If restoring to a new environment, update `FERNET_KEY` and `SECRET_KEY` in
the application `.env` file. All existing encrypted data (connector
credentials, audit chains) will be re-encrypted on first access.

## `farna-control restore`: database roles and posture

`farna-control restore <backup-dir>` finishes by re-running the same first-boot role
bootstrap the application runs, so the restored cluster ends up with the
posture the application expects: the app role cannot bypass RLS, the system and
break-glass roles can, and every grant is re-applied.

- **Which role is the app role?** It is resolved from configuration, never from
  the restore target: `--app-db-url` if given, otherwise `DATABASE_URL` from
  settings. `--db-url` (and `DATABASE_ADMIN_URL`) is the privileged connection
  the restore itself writes through; using it as the app role would configure
  the admin role and leave the real app role untouched.
- **A posture failure fails the restore.** If the bootstrap raises, `farna-control restore` exits non-zero and names the failing check. The data is already
  restored at that point, but the cluster must not serve traffic until the
  posture is fixed: correct the reported problem, then run
  `uv run python -m farna.db.bootstrap_role` (with `DATABASE_ADMIN_URL` and
  `DATABASE_URL` set) before starting the application.
- **A restore into a cluster that uses a different app role** needs
  `--app-db-url` pointing at that role's connection URL.

`scripts/restore.py` (the encrypted-archive tool documented above) does not
perform this step; it applies the archive only.
