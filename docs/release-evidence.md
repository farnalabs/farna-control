# Release evidence

This document defines **release evidence**: a signed manifest over the
single-run evidence packs the product already produces, scoped to an explicit
release range. It is the entry-7 release MVP (FAR-2936); the deeper version is
FAR-2922.

The buyer-facing background is at
https://farna.dev/control/docs/offline-verifiable-evidence.

## What it is

A single-run evidence pack (see `offline-verifiable-evidence.md`) is run-level
truth: one run's audit chain plus its signed `run-record.json`. A release
auditor also needs the release-level statement: which commits and tickets the
release covers, which runs served them, what the checks and waivers were, and
who signed off. **Release evidence** is that statement, signed with the same
Ed25519 key and verifiable offline with only the manifest and the published
public key.

The manifest aggregates the run packs rather than re-signing their contents: for
every run in scope it records the SHA-256 of the exact `run-record.json` bytes
that travel inside that run's signed pack. A release manifest therefore points
at the packs the product already signs, by content.

## Producing it

```
farna-control release-evidence build \
  --repo . \
  --from-ref v1.0.0 --to-ref v1.1.0 \
  --organisation-id <org-uuid> \
  --signer "Dana Signer" --signer-email dana@example.com \
  --output release-evidence.json
```

`build` reads the real product records under the organisation:

- **Runs** — the runs whose `work_item_refs` name a ticket extracted from the
  commits in the range. `--run-id` (repeatable) overrides ref-based selection for
  the rare run whose refs predate work-item tracking; because that is an explicit
  caller choice, it bypasses ticket-to-run linking and the manifest records a
  single `run_id_override` note saying so (not an `unlinked_tickets` gap). Each
  run is referenced by `run_id`, `run_number`, `status`, `capture_degraded`,
  `degraded_capture_count`, `degraded_capture_classes` and `record_sha256` (the
  digest of its `run-record.json` bytes), plus the refs that tied it to the
  release. A capture-degraded run is marked `capture_degraded: true` and is not
  presented as complete.
- **Checks** — the `check_results` recorded against those runs, with their
  outcome (`pass` / `fail` / `error`).
- **Skipped checks** — every seam-scoped guardrail coverage statement on each run
  whose state is not `enforced`, with the product's recorded reason.
- **Waivers** — every licence-gate waiver and baseline (`licence_gate_waivers`,
  FAR-2935) with its owner identity, reason and expiry, and whether it is expired
  at the manifest's creation time.
- **Sign-off** — the signer identity and whether any commit in the range carries
  one of the supplied signer emails (`authored_in_window` / `authored_refs`).
  This is recording only: an email comparison, never an inference about intent or
  quality.

Signing uses the instance's evidence key: `FARNA_CONTROL_EVIDENCE_SIGNING_KEY`,
or the key file the native launcher mints
(`FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE`). With no key, `build` fails closed.

### How the range selects runs and tickets

1. Commit subjects and bodies in `from_ref..to_ref` are scanned for `FAR-<n>`
   ids; the manifest records the commit list and the de-duplicated, numerically
   sorted ticket set.
2. A run is in scope when one of its `work_item_refs` names one of those
   tickets. A ticket with no matching run is recorded as a gap
   (`unlinked_tickets`), never dropped silently.

An explicit `--run-id` selection is the one exception: the caller chose the
runs, so the range tickets are not expected to be linked to a run. The manifest
records one `run_id_override` note explaining that linking was bypassed, rather
than reporting every range ticket as unlinked. Without `--run-id`, the normal
ref-based selection and its `unlinked_tickets` gaps are unchanged.

Because the manifest names the exact commit SHAs it covers, the same range
always yields the same ticket and run set.

## Verifying it offline

```
farna-control evidence public-key > verification-key.pem   # publish once
farna-control release-evidence verify release-evidence.json --public-key verification-key.pem
```

`verify` needs only the exported manifest and the pre-published public key: no
Farna Control service, no network, no login, no database. It re-serialises the
canonical manifest and checks the Ed25519 signature. Any post-signing change to
any field — the tickets, a run digest, a waiver, the sign-off — fails
verification. The command exits `0` for `VALID` and `1` for `INVALID`.

## The honest boundary — what is real and what is a gap

The manifest records what the product holds. Where a signal a release auditor
might expect is genuinely **not recorded**, the manifest says so in
`negative_evidence.gaps` rather than fabricating a value:

| Signal | Recorded? |
|---|---|
| Ticket ids and commits in the range | Yes, from git. |
| Runs that served the tickets, with the digest of their signed run record | Yes, from `runs` / `run-record.json`. |
| Check outcomes that ran | Yes, from `check_results`. |
| Guardrail seams that were not enforced | Yes, from `runs.seam_coverage_json`, with the recorded reason. |
| Licence-gate waivers, owner and expiry | Yes, from `licence_gate_waivers`. |
| Per-run check **coverage** / skipped-check counts | **No** — the product persists executed outcomes, not a coverage denominator. Reported as `check_coverage`. |
| Code-host CI check results or skipped tests | **No** — they live in the code host, not Farna Control. Reported as `ci_checks`. |
| Seam coverage on a legacy run (column NULL) | **No** — reported per run as a `seam_coverage` gap. |
| Signer authorship when no signer email is supplied | **No** — reported as `signer_authorship`. |
| Ticket-to-run linking when `--run-id` is used | **Bypassed by the explicit selection** — reported as one `run_id_override` note, not as unlinked tickets. |

The manifest proves authorship and integrity of the recorded release statement
and its link to the signed run records. It does not prove the recorded facts are
true, and it is not a completeness proof that no work outside the range
happened.
