# Release evidence

This document defines **release evidence**: a signed release pack over the
single-run evidence packs the product already produces, scoped to an explicit
release range. It covers the release MVP (FAR-2936) and the signed pack,
segregation-of-duties sign-off policy and evidence-index integration (FAR-2922).

The buyer-facing background is at
https://farna.dev/control/docs/offline-verifiable-evidence.

## What it is

A single-run evidence pack (see `offline-verifiable-evidence.md`) is run-level
truth: one run's audit chain plus its signed `run-record.json`. A release
auditor also needs the release-level statement: which commits and tickets the
release covers, which runs served them, what checks ran and were skipped, the
waivers, and who signed off. **Release evidence** is that statement, signed with
the same Ed25519 key and verifiable offline with only the pack and the published
public key.

The release manifest aggregates the run packs rather than re-signing their
contents: for every run in scope it records the SHA-256 of the exact
`run-record.json` bytes that travel inside that run's signed pack. A release
manifest therefore points at the packs the product already signs, by content.

## The release pack

`release-evidence build` writes one zip (`release-evidence.zip` by default)
containing:

| Member | What it is |
|---|---|
| `pack.json` | The outer evidence-pack envelope: file digests, signature, published key. No embedded file bytes. |
| `release-evidence.json` | The signed release manifest envelope (manifest + signature + embedded key). Verifies on its own with `release-evidence verify`. |
| `runs/<run_id>/run-record.json` | The exact bytes each run's signed pack signs for that run. |
| `audit-events.ndjson` | Empty: a release pack carries no audit chain of its own (the chain stays with the run packs and the org audit trail). |

The outer pack reuses the existing evidence-pack format and signing; there is
no new crypto format. Verification checks both signatures (the outer pack over
its file digests, and the inner release manifest), cross-checks the
organisation, the run ids and each run record's digest against the release
manifest, and rejects a pack holding an unnamed run record. Zip input is
untrusted: member counts, member and total sizes are bounded, and unsafe
(absolute, traversal, NUL, colon, backslash), duplicate or over-limit names
fail verification rather than being followed.

## Producing it

```
farna-control release-evidence build \
  --repo . \
  --from-ref v1.0.0 --to-ref v1.1.0 \
  --organisation-id <org-uuid> \
  --signer "Dana Signer" --signer-email dana@example.com \
  --output release-evidence.zip
```

Flags:

- `--repo` (default `.`), `--from-ref` (exclusive) and `--to-ref` (inclusive)
  select the git range. A ref starting with `-` is rejected.
- `--organisation-id` names the organisation whose records the pack covers.
- `--database-url` overrides the configured instance database.
- `--ticket` (repeatable) declares a ticket the release covers beyond those
  named in commit subjects/bodies.
- `--run-id` (repeatable) explicitly selects runs instead of ref-based
  selection; this bypasses ticket-to-run linking and records one
  `run_id_override` note rather than reporting every range ticket as unlinked.
- `--signer` (required) and `--signer-email` (repeatable) identify the signer.
- `--second-approver` and `--second-approver-email` (repeatable) identify a
  second, independent approver; required when the policy is `second_approver`
  and the signer authored a change in the window. Emails require the name.
- `--created-at` (default now), `--exporter-identity` (default configured or
  `farna-control`), `--output` (default `release-evidence.zip`).

`build` reads the real product records under the organisation:

- **Runs** — the runs whose `work_item_refs` name a ticket extracted from the
  commits in the range (or the explicit `--run-id` selection). Each run is
  referenced by `run_id`, `run_number`, `status`, `record_sha256` (the digest of
  its `run-record.json` bytes) and the refs that tied it to the release. The
  exact `run-record.json` bytes are bundled in the pack.
- **Checks** — the `check_results` recorded against those runs, with their
  outcome (`pass` / `fail` / `error`), summarised as the evaluations that ran.
- **Skipped checks** — every seam-scoped guardrail coverage statement on each
  run whose state is not `enforced`, with the product's recorded reason.
- **Waivers** — every licence-gate waiver and baseline (`licence_gate_waivers`,
  FAR-2935) with its owner identity, reason and expiry, and whether it is
  expired at build time.
- **Sign-off** — the signer identity, the rule policy applied, the second
  approver when one is named, whether any commit in the range carries one of
  the signer's emails (`authored_in_window` / `authored_refs`) and
  `identity_assurance: "operator_declared"`.
- **Sign-off history** — past sign-off decisions recorded for the organisation
  whose commits overlap the range, oldest first, in
  `negative_evidence.signoff_history`. Only the most recent 500 decisions are
  searched; when that cap is reached the manifest carries a `signoff_history`
  gap stating older history is not listed.

Signing uses the instance's evidence key: `FARNA_CONTROL_EVIDENCE_SIGNING_KEY`,
or the key file the native launcher mints
(`FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE`). With no key, `build` fails closed.

### Redaction

Every string in the release manifest (commit subjects, identities, refs,
waiver and skipped-check reasons, sign-off history, gaps) is scrubbed of
credential-shaped values BEFORE signing, using the shared credential scrubber
(`farna.credential_redaction.scrub_credentials`), which masks credential-shaped
values; keys are not treated as credential names, so manifest schema keys are
preserved. The stored ref,
identity and detail columns of `release_evidence_records` are scrubbed the same
way. The bundled `run-record.json` bytes are the exact bytes the collector
hashes for the release manifest, matching the bytes the single-run evidence
path signs. A scrubbed manifest still verifies because the scrub happens before
signing.

## Segregation of duties

Nobody who authored, committed or co-authored a change in the release window
may sign the release off alone. The policy is **server configuration** and
never chosen by the signer:

```
FARNA_CONTROL_RELEASE_SIGNOFF_POLICY=refuse_author     # default
FARNA_CONTROL_RELEASE_SIGNOFF_POLICY=second_approver
```

- `refuse_author` (default) — a signer who authored a change in the window is
  refused, even if `--second-approver` is supplied.
- `second_approver` — an author sign-off is allowed only when a named second
  approver is supplied who is a different active member (not the same account
  or email) and did not author, commit or co-author any change in the window.
  An author signer without a second approver is refused
  (`second_approver_required`).

The signer and second approver are **operator-declared**: the build command
authenticates nobody. Their supplied emails are matched against active human
organisation members' account emails; every directory email the matched member
holds (account and SCIM alias) then counts as that member's authorship
identity. Everything fails closed — an identity that cannot be matched or is
ambiguous cannot be shown not to be an author, so it is refused. Refusal reason codes: `signer_email_missing`,
`signer_not_member`, `signer_ambiguous`, `authorship_unverifiable` (a commit
with no author email), `signer_is_author`, `second_approver_required`,
`second_approver_email_missing`, `second_approver_not_member`,
`second_approver_ambiguous`, `second_approver_not_independent`,
`second_approver_is_author`.

Authorship is a plain email comparison against the commits in the range: the
commit author email, committer email and `Co-authored-by` trailers (including
every email the directory knows for a matched member). It is never an inference
about intent or quality.

### Refusals are recorded

Every sign-off decision writes an append-only row to
`release_evidence_records` (`outcome` `signed` or `refused`; signed rows carry
the pack bytes, refused rows carry the reason and detail). The application role
has SELECT, INSERT and DELETE (for cascade erasure) but no UPDATE, so a recorded
refusal or a stored pack cannot be rewritten by the application. Each decision
also emits an audit event: `release_evidence.pack_signed` for an accepted
sign-off and `release_evidence.signoff_refused` for a refusal. `build` exits
non-zero on a refusal, naming the reason code and the record id, and writes no
pack file.

### How the range selects runs and tickets

1. Commit subjects and bodies in `from_ref..to_ref` are scanned for `FAR-<n>`
   ids; the manifest records the commit list and the de-duplicated, numerically
   sorted ticket set, plus any `--ticket` declarations in
   `release.declared_tickets`.
2. A run is in scope when one of its `work_item_refs` names one of those
   tickets. A ticket with no matching run is recorded as a gap
   (`unlinked_tickets`), never dropped silently.

An explicit `--run-id` selection is the one exception: the caller chose the
runs, so range tickets are not expected to be linked to a run. The manifest
records one `run_id_override` note explaining that linking was bypassed.

Because the manifest names the exact commit SHAs it covers, the same range
always yields the same ticket and run set.

## Verifying it offline

```
farna-control evidence public-key > verification-key.pem   # publish once
farna-control release-evidence verify release-evidence.zip --public-key verification-key.pem
```

`verify` needs only the exported pack (or a bare `release-evidence.json`
manifest) and the pre-published public key: no Farna Control service, no
network, no login, no database. On a zip it verifies the outer pack and the
inner release manifest and cross-checks the bundled run records; on a bare
manifest it re-serialises the canonical manifest and checks the Ed25519
signature. Any post-signing change — a ticket, a run digest, a waiver, the
sign-off, a bundled run record, a signature — fails verification. A pack signed
with a different key than the one supplied reports `key_mismatch` (not checked,
not the same as tampered). The command exits `0` for `VALID` and `1` for
`INVALID`; `--json` emits the full result.

## In the compliance evidence index and export API

- `GET /api/v1/compliance/evidence-index` (admin-only
  `compliance.evidence_index.read`) carries one `release_evidence` artifact
  entry and a `releases` list: one row per release range that has a stored
  signed pack (the newest pack of each range), with `release_id`, refs,
  `head_sha`, `created_at`, `signer_identity`, `second_approver_identity`,
  tickets, `run_count`, `pack_path` and `verification_status`.
  `verification_status` is `verified` (checked at read time against the
  instance's published key and this record), `invalid` (checked and failed, with
  `verification_detail`) or `not_checked` (no signing key, a different key, an
  oversize pack, or outside the newest releases verified inline; download and
  verify offline). At most 50 releases are listed and the newest 10 are verified
  inline.
- `GET /api/v1/compliance/release-evidence/{release_id}/pack` downloads the
  stored pack as `application/zip`. It requires the `audit.manage` permission
  and the `audit_evidence` entitlement, and accepts a user JWT or an `mk_` org
  API key; the organisation comes from the authenticated principal, so another
  organisation's release id or a refused record reads as 404.

The operator UI's compliance evidence index (`/admin/compliance/evidence-index`,
`frontend/src/views/ComplianceEvidenceIndexView.vue`) renders the artifact rows
and coverage from this endpoint; it does not yet render the `releases` rows or a
pack download action. That UI surface is out of scope for this deliverable.

## The honest boundary — what is real and what is a gap

The manifest records what the product holds. Where a signal a release auditor
might expect is genuinely **not recorded**, the manifest says so in
`negative_evidence.gaps` rather than fabricating a value:

| Signal | Recorded? |
|---|---|
| Ticket ids and commits in the range | Yes, from git (plus declared `--ticket` ids). |
| Runs that served the tickets, with the digest of their signed run record | Yes, from `runs` / `run-record.json`; the exact record bytes travel in the pack. |
| Check outcomes that ran | Yes, from `check_results`, summarised in `negative_evidence.evaluations`. |
| Guardrail seams that were not enforced (skipped checks) | Yes, from `runs.seam_coverage_json`, with the recorded reason. |
| Licence-gate waivers, owner and expiry | Yes, from `licence_gate_waivers`. |
| Sign-off policy and authorship decision | Yes — the server policy (`refuse_author` / `second_approver`) and the email-based authorship check; a signer who authored, committed or co-authored a change is refused (or requires an independent second approver), and the refusal is recorded. |
| Who the signer really is | **Operator-declared** (`identity_assurance: "operator_declared"`) — matched to an active member by email, not authenticated. |
| Past sign-off decisions for the range | Yes, from `release_evidence_records`, limited to the newest 500 decisions; a `signoff_history` gap is reported when capped. |
| Per-run check **coverage** / skipped-check counts | **No** — the product persists executed outcomes, not a coverage denominator. Reported as `check_coverage`. |
| Code-host CI check results or skipped tests | **No** — they live in the code host, not Farna Control. Reported as `ci_checks`. |
| Seam coverage on a legacy run (column NULL) | **No** — reported per run as a `seam_coverage` gap. |
| Ticket-to-run linking when `--run-id` is used | **Bypassed by the explicit selection** — reported as one `run_id_override` note, not as unlinked tickets. |

The manifest proves authorship and integrity of the recorded release statement
and its link to the signed run records. It does not prove the recorded facts are
true, and it is not a completeness proof that no work outside the range
happened.
