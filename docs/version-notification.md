# Version notification and the opt-in update check (FAR-3137)

Decision (2026-12-10): **no unattended self-upgrade on customer infrastructure.**
The operator is told a newer release exists and what it needs of them; the
instance is never mutated. This document describes the admin API contract and
the signed-release-manifest extension the version-notification surface is built
on. The frontend half is a separate follow-up; this is the browser contract.

## What it does and does not do

- **Defaults OFF.** When the check is disabled the instance constructs and calls
  **no HTTP client**, so it makes zero outbound requests.
- **When enabled, one plain `GET`.** The request carries no instance identifier,
  no version and no body - only the operator-configured feed URL. A customer can
  point it at an internal mirror. The request goes through the shared SSRF
  egress policy, so a feed on a private/internal (RFC1918) range is reachable
  only when that policy allows it (`SSRF_ALLOW_PRIVATE_RANGES` or an explicit
  `allow_networks` list); otherwise the failed check is recorded with an
  actionable error.
- **Verifies against the pinned trust anchor.** The released manifest is signed
  with ed25519 and verified against the trust anchor baked into
  `farna.launcher.manifest` (`_TRUST_ROWS`). Verification fails **closed**: a
  tampered, unsigned or wrongly-keyed manifest is rejected. TLS is not relied on
  alone.
- **Air-gapped path.** An operator can import a signed manifest (and optional
  artifact files) from disk; the imported artifacts are checked against the
  digests in the signed manifest.
- **No telemetry, no beacon, no licence check, no phone-home.**
- **No scheduled check.** Nothing runs at boot. A check runs only when an admin
  calls the run/import endpoint. If a periodic runner is added later it must stay
  off unless enabled and run at most once per `interval_seconds`.

## Manifest schema v2 (upgrade-facing fields)

The signed release manifest (`RELEASE_MANIFEST.json`) moved from schema v1 to
schema v2. Schema v1 manifests still **verify** unchanged (the parser accepts
both), so an N-1 published release upgrades and installs exactly as before.
`minimum_upgrade_from` is the release fact ADR 072 defines; it describes a
supported upgrade path, never a boot gate.

Schema v2 adds these top-level fields (all covered by the ed25519 signature):

| Field | Type | Meaning |
|---|---|---|
| `manifest_version` | int | `2` for new manifests; `1` is still accepted. |
| `latest_version` | string | The release's plain version, e.g. `0.4.7`. |
| `channel` | string | Release channel, e.g. `stable`. |
| `minimum_upgrade_from` | string | The oldest release a direct upgrade into this release is supported from, computed from the release-stop record (`release_floor`) and published as a release fact (ADR 072, *Schema/release skew is never a boot refusal*). It does not gate a boot and does not restrict which release may run against the schema. The parser still accepts an empty string ("no declared floor") from an older or hand-authored manifest. |
| `release_date` | string | ISO date the release was cut, e.g. `2026-12-10`. |
| `notes_url` | string | Where the operator reads the release notes. |
| `advisories` | list | Security advisories (see below). |

Each advisory is an object with `identifier`, `severity`, `fixed_in`,
`summary` and `url`. Example:

```json
{
  "manifest_version": 2,
  "release": "bundle-v0.4.7",
  "platform": "linux-amd64",
  "generated_at": "<source commit sha>",
  "components": {"postgres": "16.10.1", "redis": "8.4.0", "python": "3.12"},
  "artifacts": [
    {"name": "farna-control-0.4.7-linux-amd64.tar.gz", "sha256": "<64 hex>", "version": "0.4.7"}
  ],
  "latest_version": "0.4.7",
  "channel": "stable",
  "minimum_upgrade_from": "",
  "release_date": "2026-12-10",
  "notes_url": "https://github.com/farnalabs/farna-control/releases/tag/bundle-v0.4.7",
  "advisories": [
    {
      "identifier": "CVE-2026-0001",
      "severity": "high",
      "fixed_in": "0.4.8",
      "summary": "Example advisory summary.",
      "url": "https://github.com/farnalabs/farna-control/security/advisories/GHSA-..."
    }
  ]
}
```

The manifest is emitted at release time by `.github/workflows/bundle-release.yml`
(which passes `latest_version`, `channel` - `stable` - `minimum_upgrade_from`,
`release_date` and `notes_url`). `minimum_upgrade_from` is computed from the
committed release-stop record by `farna.schema_release.query.release_floor`: the
oldest release from which a direct upgrade into this release is supported, or
its immediate predecessor when it declares no upgrade stop (an additive release
keeps the floor at its predecessor, ADR 072 Decision 5). The version being cut
is not a tagged stop yet, so for it the floor is the newest published release.

## Feed envelope (what a feed URL must return)

When enabled, the check performs a single `GET` of the configured URL and
expects a JSON object with exactly two keys. The `manifest` is a **string**
carrying the exact bytes that were signed (not a re-serialised object, which
would not reproduce the signed bytes):

```json
{
  "manifest": "<the exact RELEASE_MANIFEST.json text>",
  "signature": {"key_id": "<signing-key-id>", "signature": "<128 hex chars>"}
}
```

A raw `RELEASE_MANIFEST.json` + `.sig` pair from a GitHub release is wrapped into
this envelope by the mirror. The signature is verified against the pinned trust
anchor before any field is trusted.

## Admin API

All endpoints are system-admin gated (`system.config.manage`). They live under
`/api/v1/admin/update-check`.

### `GET /api/v1/admin/update-check`

Returns the status payload:

```json
{
  "running_version": "0.4.6",
  "enabled": false,
  "feed_url": "",
  "interval_seconds": 86400,
  "last_check_at": null,
  "last_check_result": "never",
  "last_check_error": null,
  "latest_version": null,
  "update_available": null,
  "state": "disabled",
  "message": "Update check disabled, latest unknown",
  "channel": null,
  "minimum_upgrade_from": null,
  "release_date": null,
  "notes_url": null,
  "advisories": []
}
```

`state` is one of:

| `state` | Meaning | `latest_version` | `update_available` |
|---|---|---|---|
| `disabled` | The check is off. | `null` | `null` |
| `unknown` | On, but no verified result yet (never run or last attempt failed). | `null` | `null` |
| `up_to_date` | Last verified result is `<=` the running version. | the version | `false` |
| `update_available` | Last verified result is newer than the running version. | the version | `true` |

When disabled or unknown the payload **never** implies "up to date":
`latest_version` and `update_available` are `null` and the message says
"Update check disabled, latest unknown".

Each advisory in `advisories` carries the manifest fields plus an `affected`
boolean: `true` when the running version predates the advisory's `fixed_in`
(an uncomparable version is treated as affected).

### `PUT /api/v1/admin/update-check/config`

Body: `{"enabled": bool, "feed_url": "http(s) URL", "interval_seconds": 3600..}`.
Returns the status payload. A non-http(s) `feed_url` is rejected with `422`.

### `POST /api/v1/admin/update-check/run`

Runs one check now (no body), persists the result and returns the status
payload. When the check is disabled this performs no outbound/network I/O and
returns the disabled payload. A tampered/unsigned feed manifest is recorded as a
failed check (`last_check_result: "failed"`) and never trusted.

### `POST /api/v1/admin/update-check/import`

`multipart/form-data` for an air-gapped instance:

- `manifest` (file) - the signed `RELEASE_MANIFEST.json` bytes.
- `signature` (file) - the `RELEASE_MANIFEST.json.sig` JSON.
- `artifacts` (files, optional) - artifact files named by the manifest. Each is
  checked against the digest the signed manifest names.

A verification or digest mismatch is rejected with `400` and nothing is
persisted.

**Air-gapped flow.** The import persists the manifest and its fetch time. The
admin surface renders the last verified manifest while the check is `enabled`;
reading the status never makes a network request, so an air-gapped operator
enables the check, imports a signed manifest, and never presses **Run**. (When
the check is `disabled` the surface deliberately reports "latest unknown" per
the contract above, so it does not present a cached manifest as though a live
check had verified it.)

## Persistence

The operator configuration and the last check result live in the existing
`system_config` key/value store (`update_check.config`,
`update_check.last_result`) - no new table, no migration - so the admin surface
survives a restart.
