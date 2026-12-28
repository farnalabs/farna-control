# Version notification and the opt-in update check (FAR-3137)

Decision (2026-12-10): **no unattended self-upgrade on customer infrastructure.**
The operator is told a newer release exists and what it needs of them; the
instance is never mutated. This document describes the admin API contract and
the signed-release-manifest extension the version-notification surface is built
on. The frontend half is a separate follow-up; this is the browser contract.

## What it does and does not do

- **Defaults OFF.** `FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED` is the hard
  egress ceiling and defaults `false`. While it is false the instance constructs
  and calls **no HTTP client** on any path, so it makes zero outbound requests;
  stored admin config can never override the ceiling. The stored in-app toggle
  controls automatic checks only.
- **When egress is allowed, one plain `GET`.** The request carries no instance
  identifier, no version and no body - only the operator-configured feed URL. A
  customer can point it at an internal mirror. The request goes through the
  shared SSRF egress policy, so a feed on a private/internal (RFC1918) range is
  reachable only when that policy allows it (`SSRF_ALLOW_PRIVATE_RANGES` or an
  explicit `allow_networks` list); otherwise the failed check is recorded with
  an actionable error.
- **Verifies against the pinned trust anchor.** The released manifest is signed
  with ed25519 and verified against the trust anchor baked into
  `farna.launcher.manifest` (`_TRUST_ROWS`). Verification fails **closed**: a
  tampered, unsigned or wrongly-keyed manifest is rejected. TLS is not relied on
  alone.
- **Air-gapped path.** An operator can import a signed manifest (and optional
  artifact files) from disk; the imported artifacts are checked against the
  digests in the signed manifest.
- **No telemetry, no beacon, no licence check, no phone-home.**
- **No scheduled check.** Nothing runs at boot and no scheduler is wired. A
  manual check runs only when a system admin calls the run endpoint while the
  egress ceiling allows it. The stored in-app toggle records the operator's
  preference for automatic checks; if a periodic runner is added later it must
  stay off unless that toggle is on, run only while the egress ceiling allows
  it, and run at most once per `interval_seconds`.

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

When a check runs (and egress is allowed), it performs a single `GET` of the
configured URL and expects a JSON object with exactly two keys. The `manifest`
is a **string** carrying the exact bytes that were signed (not a re-serialised
object, which would not reproduce the signed bytes):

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
  "egress_allowed": false,
  "auto_check_enabled": false,
  "feed_url": "",
  "interval_seconds": 86400,
  "last_check_at": null,
  "last_check_result": "never",
  "last_check_error": null,
  "latest_version": null,
  "update_available": null,
  "state": "disabled",
  "message": "Update check disabled: outbound egress is not allowed (FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED is false), latest unknown",
  "channel": null,
  "minimum_upgrade_from": null,
  "release_date": null,
  "notes_url": null,
  "advisories": []
}
```

`egress_allowed` mirrors `FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED` (the hard
ceiling; stored config cannot change it). `auto_check_enabled` is the stored
in-app toggle for automatic checks.

`state` is one of:

| `state` | Meaning | `latest_version` | `update_available` |
|---|---|---|---|
| `disabled` | Egress is not allowed (`FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED` is false), so no check can run. | `null` | `null` |
| `unknown` | Egress is allowed, but no verified result yet (never run or last attempt failed). | `null` | `null` |
| `up_to_date` | Last verified result is `<=` the running version. | the version | `false` |
| `update_available` | Last verified result is newer than the running version. | the version | `true` |

When disabled or unknown the payload **never** implies "up to date":
`latest_version` and `update_available` are `null` and the message says
"Update check disabled" or "no verified latest version".

Each advisory in `advisories` carries the manifest fields plus an `affected`
boolean: `true` when the running version predates the advisory's `fixed_in`
(an uncomparable version is treated as affected).

### `PUT /api/v1/admin/update-check/config`

Body: `{"auto_check_enabled": bool, "feed_url": "http(s) URL", "interval_seconds": 3600..}`.
Returns the status payload. A non-http(s) `feed_url` is rejected with `422`.
`auto_check_enabled` is the stored preference for automatic checks; it never
grants egress permission and does not gate a manual run.

### `POST /api/v1/admin/update-check/run`

Runs one manual check now (no body), persists the result and returns the status
payload. A system admin may run it whenever `FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED`
is true, regardless of `auto_check_enabled`. When the ceiling is false the route
raises HTTP `409` with `detail` carrying the code
`update_check.egress_disabled` and naming
`FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED`; no HTTP client is constructed and
the `audited(...)` dependency records `outcome: "error"`. A tampered/unsigned
feed manifest is recorded as a failed check (`last_check_result: "failed"`) and
never trusted.

### `POST /api/v1/admin/update-check/import`

`multipart/form-data` for an air-gapped instance:

- `manifest` (file) - the signed `RELEASE_MANIFEST.json` bytes.
- `signature` (file) - the `RELEASE_MANIFEST.json.sig` JSON.
- `artifacts` (files, optional) - artifact files named by the manifest. Each is
  checked against the digest the signed manifest names.

A verification or digest mismatch is rejected with `400` and nothing is
persisted.

**Air-gapped flow.** The import itself never uses egress or constructs an HTTP
client; it persists the verified manifest and its fetch time. Reading the status
never makes a network request. While `FARNA_CONTROL_UPDATE_CHECK_EGRESS_ALLOWED`
is false the status deliberately reports `disabled` with "latest unknown" rather
than presenting any cached manifest as current. An air-gapped operator who wants
the imported manifest surfaced through the status endpoint sets the ceiling true
(which permits, but does not require, an outbound request), enables automatic
checks if desired, imports the signed manifest and never presses **Check for
updates**.

## Persistence

The operator configuration and the last check result live in the existing
`system_config` key/value store (`update_check.config`,
`update_check.last_result`) - no new table, no migration - so the admin surface
survives a restart. The stored `update_check.config` carries
`auto_check_enabled`, `feed_url` and `interval_seconds`; egress permission is
never stored.
