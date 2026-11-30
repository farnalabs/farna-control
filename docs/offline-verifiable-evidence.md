# Offline-verifiable evidence

This document defines the product term **offline-verifiable evidence** and
describes the mechanism that produces and checks it.

## Definition

**Offline-verifiable evidence** is an exported compliance artifact that a party
holding **only**:

1. the artifact, and
2. a pre-published public verification key,

can verify - with no Farna Control service, no Farnalabs-operated endpoint, no network
and no login. Three things are checked, each by re-deriving it rather than
trusting it:

- **Authorship** - the artifact's canonical manifest carries a valid Ed25519
  signature under the published key.
- **Integrity of every file** - each file's SHA-256 and size are recomputed and
  compared against the signed manifest's file list.
- **The embedded audit chain** - the chain is replayed from the embedded audit
  events and the re-derived result is compared against the signed chain summary.

If any of the three disagrees, the pack is invalid. A tampered file, a mutated
event, a falsified chain claim, or a swapped verification key all fail.

## Honest boundary - what it does, and does not, prove

It proves the **integrity, authorship and reproducibility of what Farna Control
recorded**: the events Farna Control captured, the files it exported, and the identity
that exported them. It does **not** prove that the recorded facts are true, that
the sensors that captured them are infallible, or anything about execution that
happened outside Farna Control. A signed chain is still a chain of *observations*.

Use the phrase **"offline-verifiable evidence"** rather than the bare claim
"independently verifiable": the artifact proves authorship, integrity and
reproducibility against a pre-published key, not that the recorded facts are
independently true.

## How a pack is produced

`build_evidence_pack` (in `backend/src/farna/core/evidence_pack/`) assembles a
pack:

1. The audit events in scope are written into the bundle file
   `audit-events.ndjson` (one canonical JSON event per line).
2. The chain is re-derived from those events, producing the chain summary
   (`valid`, `event_count`, `head_hash`, `first_gap_index`, `first_tampered_id`,
   `truncated`, `scope`, `gaps`).
3. A **canonical manifest** is built: pack version, organization id, exporter
   identity, creation time, run ids, the file list with per-file SHA-256 + size,
   and the chain summary.
4. The manifest is serialized canonically (compact JSON, sorted keys,
   `ensure_ascii=False`, UTF-8) and signed with the instance's Ed25519 key.
5. The pack is returned as a self-contained object: `pack_version`, `manifest`,
   `signature`, `verification_key` and the file bytes.

The `GET /api/v1/admin/audit/evidence-pack` endpoint produces a pack scoped to
**one run**: `run_id` is required and the pack contains only that run's audit
events (the chain summary is marked `scope: "run"`). A single run's own pack is
**run-level truth and is available on every tier, including Community**
(FAR-2903); it is gated by the existing `audit.manage` permission (an org
admin). A run's events are a *subsequence* of the organization's hash chain, so
the run-scoped chain re-anchors across interleaved events and records them as
`gaps` — it proves the exported run events were authored and not mutated, not
that no other event was omitted (that completeness is the estate's guarantee).

The multi-run evidence **estate** — the whole-org chain (`/export`, `/scan`),
the compliance evidence index, long-term retention, cross-run chaining and
assembled/scheduled compliance packs — remains Team-licensed under the
`audit_evidence` entitlement, which bundles the `audit_viewer` and
`admin_run_retention` flags, plus the `audit.manage` permission.

## Publishing the verification key

The public key is derived from the instance's signing key and is published three
ways:

- **In the pack** - the `verification_key` section carries the PEM public key,
  so the artifact is self-describing.
- **As an endpoint** - `GET /api/v1/admin/audit/verification-key` returns the
  PEM public key and its `key_id` fingerprint.
- **As a command** - `farna-control evidence public-key` prints the PEM public
  key, so an operator can hand it to an auditor without copying a secret:

  ```
  farna-control evidence public-key > verification-key.pem
  ```

Verification always uses the **caller-supplied, pre-published key**, never the
one embedded in the artifact. If a pack's embedded key differs from the supplied
key, verification fails - so a pack cannot be silently re-keyed.

## Verifying a pack offline

Given the pack and the public key, verification needs nothing else:

```
farna-control evidence verify <pack.json> --public-key <verification-key.pem>
```

The command exits 0 when the pack is valid and 1 otherwise. `--json` emits the
per-check breakdown. The command imports no database, Redis or settings - it is
genuinely offline. Other than fetching the pack and the key, an auditor needs no
network access, no Farna Control service and no login.

The same check is available programmatically via `verify_evidence_pack`, which
returns an `OfflineVerificationResult` broken out by check.

## Key configuration

A default install **mints its own signing key on first boot with no manual
step** (FAR-2903): the native launcher generates an Ed25519 keypair, writes the
private key to `<data-dir>/evidence-signing-key.pem` with owner-only (`0600`)
permissions, and points the app at it through the 0600 `config.env`. The key is
reused on every later boot; it is never logged and never rotated automatically.

Signing **fails closed**: if no key can be resolved (for example a container
install with no launcher and no configured key), the export returns HTTP 503 and
no unsigned pack is produced. On a native install the launcher mints the key at
boot, so a filesystem that cannot be written makes the boot itself fail loudly
(`load_or_create_evidence_signing_key` raises) rather than surfacing later as a
per-request 503 — an instance never starts up silently unable to sign.

- `FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE` - the path the launcher sets to the
  minted key file; set it directly to use a key you manage yourself.
- `FARNA_CONTROL_EVIDENCE_SIGNING_KEY` - a PEM-encoded Ed25519 private key. Set
  it to override the launcher-minted key; the matching public key is derived and
  published automatically.
- `FARNA_CONTROL_EVIDENCE_EXPORTER_IDENTITY` - an optional human-readable identity
  stamped into the signed manifest (defaults to `modulo`).

Key rotation is out of scope for this capability.

## Out of scope (explicitly)

- Changing the audit-chain format or the existing hashing.
- Any vendor phone-home or Farnalabs-operated verification service.
- Export-UI redesign beyond the key/verify affordance.
