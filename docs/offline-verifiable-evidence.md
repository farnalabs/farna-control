# Offline-verifiable evidence

This document defines the product term **offline-verifiable evidence** and
describes the mechanism that produces and checks it.

The buyer-facing explanation is at https://farna.dev/control/docs/offline-verifiable-evidence.

Auditors can follow the reader-facing page at https://farna.dev/verifier/ for a
browser-friendly walkthrough of verifying an exported pack and the distribution
routes; this document remains the engineering reference.

The design rationale for one canonical verifier with many packaging front-ends is
ADR 073, One canonical evidence verifier, many packaging front-ends
(`Repos/devtools/adr/073-evidence-verifier-single-implementation.md` in the private
Farnalabs tooling): every packaging front-end vendors that one verifier rather than
carrying its own copy of the checks.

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
2. Additional signed files (the run/delivery record — see below) are written into
   the bundle as `extra_files`; each one's SHA-256 and size join the manifest's
   file list like `audit-events.ndjson`.
3. The chain is re-derived from those events, producing the chain summary
   (`valid`, `event_count`, `head_hash`, `first_gap_index`, `first_tampered_id`,
   `truncated`, `scope`, `gaps`).
4. A **canonical manifest** is built: pack version, organization id, exporter
   identity, creation time, run ids, the file list with per-file SHA-256 + size,
   and the chain summary. When the pack carries a run record, the manifest also
   sets `run_record_file` to its bundle path. When the exporter dropped events
   to stay within the event cap, the manifest also carries a signed `truncation`
   descriptor (see "Bounded exports" below).
5. The manifest is serialized canonically (compact JSON, sorted keys,
   `ensure_ascii=False`, UTF-8) and signed with the instance's Ed25519 key.
6. The pack is returned as a self-contained object: `pack_version`, `manifest`,
   `signature`, `verification_key` and the file bytes.

### The run/delivery record

A single-run pack carries the run's own **delivery record** as a signed file,
`run-record.json`, in addition to the audit chain. The record is the run's
outcome as Farna Control recorded it: `run_id`, `run_number`, `organisation_id`,
`pipeline_id`, `snapshot_id`, `trigger_type`, `execution_origin`, `status`,
`created_at`/`started_at`/`completed_at`, `error_code`/`error_detail`,
`work_intact`, `total_cost_usd`, `total_tokens`, and **`run_classification`** — the
delivery determination (`value`, `reason`, `delivered_pr_urls`,
`delivery_confidence` and the provenance fields written at terminalization).
A run whose capture scrub failed (OBS-07) is also marked
`capture_degraded: true` with `degraded_capture_count` and
`degraded_capture_classes`; the signed manifest carries `capture_degraded` and
a `capture_degraded_note` stating the record is not complete. Every run-record
surface qualifies a degraded complete run rather than showing plain Complete:
the run detail, runs list, evidence run picker, dashboard recent runs,
`/viewmodel/current` recent runs, run-linked notification cards, variant
comparisons and MCP run resources carry or render the capture-degraded marker.
It also carries `not_proven` — the first-class list of what the run did not
cover or verify: every seam-coverage statement resolved from the persisted
record whose state is not `enforced` (with its recorded reason, including
synthesized missing or malformed coverage), an explicit unrecorded-coverage
entry when a legacy row has no seam coverage, and every reported or unavailable
per-field provenance fact. The list is `[]` only when the composer finds
nothing uncovered or unverified (in Alpha `runtime_loop` is always reported as
`not_applicable`, so a stored run normally carries at least that entry); an
absent field is never treated as an empty list. It also carries
`governance_posture` — the read-time governance posture composed by the same
shared composer as the run detail API and MCP run status from this record's
`agent_provenance` pins and `binding_snapshot`: `requested_target` (unavailable,
because ADR 055 records no `authorized_targets` run-fact on this release),
`credential_scope` and `run_scope` (derived from the frozen binding snapshot's
agent grants and bound connector surfaces), `launched_config_verification`
(derived snapshot-pin and binding-snapshot consistency checks with a
`consistent` / `mismatch` / `unverifiable` state), `egress_posture` (the
FAR-1690 typed posture enum resolved from the frozen environment profile's
network policy and runtime tier; node-level overrides are not in the binding
snapshot) and `node_start_conformance_revalidation` (unavailable; node-start
re-validation writes audit events rather than a run-record outcome). Every
field is its own provenance record with its class and qualifier, and a
redacted pack redacts covered values while keeping those metadata fields.
When the run has a minted
binding snapshot, the record also carries
`binding_snapshot` — the frozen per-slot adapter identity, capabilities and
deltas, model identity with per-field provenance and frozen binding
configuration, rendered from the immutable `run_binding_snapshots` rows only
(SNAP-02). Since SNAP-05 it also carries `snapshot_identity` — the owning
`run_id` and `minted_at` read from those immutable rows plus a derived
`snapshot_digest` (`sha256:…` over the schema version, identity values and
ordered slots) — and
`snapshot_identity_provenance`, the per-field provenance of those identity facts
(observed for the row-sourced values, derived with
`binding_snapshot.canonical_digest` for the digest) alongside each slot's
`model_identity_provenance`. The digest is sealed over the masked rendered
snapshot bytes (and resealed over the redacted bytes in a `redact=true` pack),
so no raw credential-bearing value is hashed or emitted; an offline auditor can
recompute it from the signed `run-record.json`. Sensitive values in that frozen
binding configuration are rendered through the same config mask as the source
surfaces (never raw credentials), and the signed artefact carries the same
snapshot identity and provenance the run record API and receipt render, so the
two can be compared offline (a `redact=true` pack reseals the digest over the
redacted snapshot bytes while keeping the identity fields and provenance
classes). Raw node outputs and telemetry are deliberately
excluded: they are large, potentially sensitive, and already represented in the
run's audit events.

Because the record travels as an entry in the signed file list, the offline
verifier checks it exactly like `audit-events.ndjson`: a mutated record fails the
SHA-256 comparison against the signed manifest, a missing record is a missing
file, and a record smuggled into the bundle without being listed is rejected as
an unlisted file. Export remains gated - the pack is produced only when the
instance has a signing key configured (otherwise the export fails closed) and the
endpoint keeps the `audit.manage` permission described below.

The `GET /api/v1/admin/audit/evidence-pack` endpoint produces a pack scoped to
**one run**: `run_id` is required and the pack contains only that run's audit
events and its run/delivery record (the chain summary is marked `scope: "run"`).
A single run's own pack is **run-level truth and is available on every tier,
including Community** (FAR-2903); it is gated by the existing `audit.manage`
permission (an org admin). A run's events are a *subsequence* of the
organization's hash chain, so the run-scoped chain re-anchors across interleaved
events and records them as `gaps`. That chain is a linkage and integrity check
over the exported event set - event count, head hash and gap count - not a
per-event tamper proof: because each event's hash only feeds the comparison for
its immediate successor, a gap severs that inheritance and a gapped run chain can
leave its first event unlinked. The tamper defence for the events is the signed
manifest's per-file SHA-256: any change to `audit-events.ndjson` changes its
bytes, so the `files` check fails and the pack is invalid. The chain does not
prove that no other event was omitted (that completeness is the estate's
guarantee).

The multi-run evidence **estate** - the whole-org chain (`/export`, `/scan`),
the compliance evidence index, long-term retention, cross-run chaining and
assembled/scheduled compliance packs - remains Team-licensed under the
`audit_evidence` entitlement, which bundles the `audit_viewer` and
`admin_run_retention` flags, plus the `audit.manage` permission.

### Bounded exports

A run-scoped pack embeds at most 10,000 of the run's events. Over that cap the
exporter keeps the **newest** events. It also keeps terminal HITL gate decisions
(`hitl.gate_decided`) wherever they fall in the stream: pinned decisions are
retained first, the remaining budget is filled from the newest other events, and
the cap is never exceeded. If the pinned decisions alone exceed the cap the
newest of them are kept and the older dropped, so a pinned decision is never
dropped while an older pinned decision, or any unpinned event, is retained. The
retained events stay in `(created_at, id)` order, and a `scope: "run"` chain
re-anchors on the first retained event's recorded predecessor, so it remains
verifiable over the retained segment.

> **Dormant until FAR-3152 lands.** The `hitl.gate_decided` event type is
> introduced by FAR-3152 (in review). Until that merges, no event carries the
> type, so the pin is dormant and the retainer's newest-N behaviour is the live
> part. This section describes the retention policy the retainer implements, not
> a guarantee about event types that no code writes yet.

What was dropped is stated in a signed `truncation` object on the manifest, not
left implicit:

- `dropped_end` — which end was dropped: `"oldest"` for a clean oldest-prefix
  drop, or `"mixed"` when the retained set is not a contiguous newest suffix (a
  pinned decision kept ahead of a dropped younger event, or more pinned
  decisions than the cap);
- `dropped_event_count`, `retained_event_count`, `total_event_count`;
- `first_retained_id` and `first_retained_previous_hash` — the boundary and the
  recorded predecessor hash the retained segment's chain walk anchors on;
- `pinned_event_count` / `pinned_event_types` — retained terminal decisions
  that sit outside the contiguous newest suffix, so the retained set is not a
  clean suffix when one is kept.

The verifier cross-checks the descriptor for **consistency** against the events
file (the retained count, the first event's id and its recorded predecessor)
and rejects one contradiction outright: a descriptor claiming an oldest-prefix
drop (`"oldest"`) with `dropped_event_count > 0` must carry a non-null
`first_retained_previous_hash` (a clean oldest-prefix drop necessarily dropped
the run's genesis event, so the first retained event has a predecessor). The
descriptor is a **signed assertion by the exporter** of what it dropped: it
cannot be altered without breaking the manifest signature, and it cannot
contradict the bytes the pack retains. It does **not** prove the stated loss is
correct — `dropped_event_count`, `total_event_count` and the `pinned_*` fields
are signed but are not independently verifiable against any external truth, so
they state what the exporter did, not that the loss was the right one. A pack
at or under the cap carries no `truncation` object, so its manifest is unchanged.

Because truncation can now drop interior events while keeping an older pinned
decision, a run-scoped chain's `gaps` count can reflect exporter truncation as
well as genuinely interleaved events: dropping events that sat between two
retained ones leaves a predecessor discontinuity the chain walk records as a gap.
A third cause is redaction: a redacted event's re-derived hash no longer matches
its successor's recorded predecessor hash, so the run-scoped walk records a
re-anchor gap. The verifier re-derives the chain over the same redacted bytes, so
it computes the same gap and the pack still verifies — the inflated `gaps` value
is expected for a redacted pack and is not a sign of tampering.

## Redacted packs

An ordinary run's pack is complete by default. A capture-degraded run's pack
deserves the same warning: its signed manifest and run record carry the
`capture_degraded` marker and a degraded note, and when exported as a redacted
pack its signed exclusion manifest also notes the degraded state. An operator
who wants to hand a pack to a wider audience — rather than to an auditor
cleared for the raw model output — can request a REDACTED pack with the
explicit opt-in query parameter:

    GET /api/v1/admin/audit/evidence-pack?run_id=<run>&redact=true

`redact=false` (the default) is the complete pack for an ordinary run,
unchanged. Redaction happens BEFORE signing, and the audit chain is re-derived
over the REDACTED events — the
builder and the offline verifier both run the same `recompute_chain` over the
same redacted bytes, so a redacted pack still verifies `VALID`.

### What is redacted

- **Event payloads only.** Inside each audit event's `payload_json`, at any
  depth, the keys covered by the two evidence-redaction classes are replaced
  with the `[REDACTED]` sentinel (`sensitive_output`: `raw_output`, `prompt`,
  `tool_args`, `reasoning`, …; `internal_metadata`: `config`, `node_id`,
  `snapshot_id`, … — see `farna.core.evidence_redaction`). The `hitl.gate_decided`
  payload's `actor_display_name` (a personal name) and the run record's
  `error_detail` and nested `run_classification.delivered_pr_urls` are not in a
  class and are named explicitly, so they are redacted too.
- **The exporter identity.** The manifest's `exporter_identity` (an operator
  identity string) is replaced with the same sentinel. Authorship is still
  proven by the Ed25519 signature, not by this display string.

### What is never redacted

The top-level event fields are structural and feed the chain hash, so they stay
verbatim: the event `id`, `created_at`, `previous_hash`, `event_type`,
`actor_user_id` (a stable UUID the chain needs), `resource_type`, `resource_id`
and `request_id`. Without these the chain could not be re-derived, so they are
never rewritten. Run outcome fields such as status, timestamps and cost are also
kept.

### The `redaction` descriptor

A redacted pack's signed manifest carries a `redaction` object:

    {
      "applied": true,
      "rule_set": ["internal_metadata", "sensitive_output"],
      "redacted_fields": ["actor_display_name", "config", "delivered_pr_urls",
                           "error_detail", "raw_output", ...],
      "redacted_event_count": 3,
      "chain_recomputed_over_redacted": true
    }

The offline verifier reads it onto `OfflineVerificationResult.redaction`, and
`farna-control evidence verify` prints one `redaction:` line (human output) and
includes the object in `--json` output. Its presence does not change the
verification outcome.

### The exclusion manifest

A redacted pack is a **redacted-derived artefact**: it is signed over the
redacted files and the chain re-derived from them. Its signed manifest also
carries an `exclusion_manifest` object that enumerates the fields the exporter
redacted and the run-record fields it deliberately omits:

    {
      "version": "1",
      "redacted_fields": ["actor_display_name", "config", "delivered_pr_urls",
                           "error_detail", "exporter_identity", "raw_output", ...],
      "excluded_fields": ["account_id", "cost_breakdown", "fixture_map",
                           "input_payload", "node_labels", "node_telemetry",
                           "node_telemetry_json", "outputs_json", ...],
      "redacted_event_count": 3,
      "note": "This pack is derived from redacted artefacts; completeness is limited to the signed exclusion manifest."
    }

`redacted_fields` names fields whose value is the `[REDACTED]` sentinel in the
pack. `excluded_fields` is the run-record omission inventory: the real field
names of the run row that the exporter deliberately leaves out of the signed
`run-record.json`. The exporter derives it from the Run schema at import time,
not hand-picked - every `runs` column the run record does not export, plus the
legacy raw-output and telemetry columns not mapped on the ORM (`outputs_json`,
`node_telemetry_json`, `raw_output_markers`) and the derived run-IO projection
fields (`node_telemetry`, `fixture_map`, `node_labels`, `stdout_total_length`,
`stderr_total_length`). Input payload (`input_payload`) and per-node raw
outputs/telemetry are therefore named by their real field names. The offline
verifiers cannot import the ORM, so they carry a static mirror of the same
inventory and a unit test pins the two equal. The object is inside the signed
manifest, so editing it breaks the Ed25519 signature.

For a capture-degraded run the signed manifest carries `capture_degraded: true`
and `capture_degraded_note` (stating the record is not complete), while the
signed `run-record.json` carries `capture_degraded`, `degraded_capture_count`
and `degraded_capture_classes`. A redacted pack's signed `exclusion_manifest`
additionally carries `capture_degraded`, `degraded_capture_count`,
`degraded_capture_classes` and `degraded_note`. The base `note` stays unchanged
so the schema and offline verifiers remain compatible. Both the platform offline
verifier and the single-file standalone verifier return the manifest's
capture-degraded marker (`capture_degraded`) and note (`capture_degraded_note`)
on their result, including in `--json` output, and both print a
`capture degraded: yes - <note>` line in human CLI output when the signed
manifest or exclusion manifest marks the pack degraded. A clean pack omits
those fields and prints no such line. The standalone parity suite includes a
degraded pack fixture and asserts the standalone JSON and human output match the
platform verifier.

Both verifiers (the platform verifier and the single-file standalone verifier)
validate the manifest signature and file digests, recompute the chain over the
redacted events, and return the exclusion manifest on the result. They also
cross-check the manifest against the redacted artefacts: every redaction is
enumerated and present as redacted, every field in the redaction vocabulary
that appears is redacted (never left in plaintext, including a vocabulary key
nested inside a `field_provenance` entry's `value` container), every field in
the canonical excluded inventory is enumerated in `excluded_fields` (an omitted
inventory entry fails), every declared excluded field is absent from the top
level of `run-record.json`, and the signed event count matches the redacted
events. The never-exported data fields (the legacy raw-output/telemetry columns
and the derived run-IO projection fields) must additionally be absent from
every audit-event payload and from `run-record.json` outside its
`binding_snapshot` subtree, at any depth. The `binding_snapshot` subtree is
skipped when collecting record keys because its `binding_config` carries
model-backend `default_params` verbatim (the stub backend documents a
`fixture_map` parameter), so a nested key there is user configuration, not a
leaked run column; other run-column names (including `input_payload` and
`trigger_id`) are run-record fields checked at the top level of
`run-record.json` only - they may legitimately appear in verbatim audit-event
payloads or nested user config, and a nested user-config key such as
`updated_at` inside `binding_snapshot.binding_config` is not a run-record field
and is not treated as a leak. A field outside the redaction vocabulary that
already holds the literal `[REDACTED]` sentinel (for example a value scrubbed
earlier by the credential scrubber) is not treated as an exporter redaction. The CLI prints an `exclusions:` line stating the signed
completeness boundary next to the `redaction:` note, and `--json` includes
`exclusion_manifest` when present. The manifest is a signed **inventory of the
fields the exporter redacted and the run-record fields it deliberately omits**.
It does not prove the source contained no other fields, and the verifier does
not claim completeness beyond that manifest.

### The honest boundary

A redacted pack proves **authorship** (the Ed25519 signature), **per-file
integrity** (the signed SHA-256 + size of every file), and the **integrity and
consistency of the REDACTED event set** (the chain re-derived over those exact
bytes). It does **not** prove linkage to the unredacted source chain — the
chain is recomputed over the redacted events, so a redacted pack cannot be tied
back to the original chain hashes without storing the secrets (which would
defeat the point) or changing the global audit hash format (out of scope). It
does **not** prove completeness either. Two things still hold: the values at the
redacted keys do not appear in the pack, including the base64 files (redaction is
key-name based, so an identical string stored under a non-vocabulary key is not
covered), and tampering
with a redacted pack — a mutated event, a changed file, a swapped key — still
fails verification, because the signed per-file digests and the signature cover
the redacted bytes.

## Publishing the verification key

The public key is derived from the instance's signing key and is published three
ways:

- **In the pack** - the `verification_key` section carries the PEM public key,
  so the artifact is self-describing.
- **As an endpoint** - `GET /api/v1/admin/audit/verification-key` returns a JSON
  object carrying the PEM public key in `public_key_pem` and its `key_id`
  fingerprint.
- **As a command** - `farna-control evidence public-key` prints the PEM public
  key, so an operator can hand it to an auditor without copying a secret:

  ```
  farna-control evidence public-key > verification-key.pem
  ```

Verification always uses the **caller-supplied, pre-published key**, never the
one embedded in the artifact. If a pack's embedded key differs from the supplied
key, verification fails - so a pack cannot be silently re-keyed.

## Three routes to a pack

There are three ways to obtain the same single-run pack, all keeping the same
`audit.manage` gate (an org admin) and all on the Community tier. **By default
none of them applies evidence redaction:** the pack is produced from the run's
recorded events as-is. The API additionally accepts the opt-in `redact=true`
flag described under "Redacted packs", which signs the pack over redacted-derived
artefacts and adds the signed exclusion manifest. This is separate from the
evidence dashboard's server-side field-redaction boundary.

### From the run detail page (UI)

On a run's detail page an admin sees two controls:

- **Export evidence pack** downloads `pack.json` - the signed manifest, the
  Ed25519 signature, the publishing public key and the bundled file bytes, the
  same body the API returns.
- **Download verification key** downloads `verification-key.pem` - the PEM
  public key on its own, ready to pass to `farna-control evidence verify`.

A failure never blanks the page: a missing signing key shows its own message
(the export answers 503, the key download 404), and a run outside the
organisation shows a run-not-found message (404).

### From MCP

The farna-control MCP server exposes the same two operations:

- `export_evidence_pack(run_id)` returns the pack object (mirrors
  `GET /api/v1/admin/audit/evidence-pack`). Write the returned JSON to
  `pack.json`.
- `get_verification_key()` returns `{algorithm, public_key_pem, key_id}`
  (mirrors `GET /api/v1/admin/audit/verification-key`). Write
  `public_key_pem` to `verification-key.pem`.

Both require `audit.manage`. They are the run-level export only; the multi-run
estate tools stay behind the `audit_evidence` entitlement.

### From the API

The curl route in [Step 1](#step-1---export-one-runs-pack-network-available)
below fetches the same pack, and [Step 2](#step-2---publish-the-verification-key-network-available)
fetches the same key.

## Verifying a pack offline

Given the pack and the public key, verification needs nothing else. The CLI is
the `farna-control` distribution on PyPI, which requires **Python 3.12 to 3.14**
(the distribution declares `>=3.12,<3.15`; pip on an older or newer Python
reports `No matching distribution found`). Install a pinned release that ships
`evidence` (0.4.9 as of 2026-12-12) and verify:

```
pip install 'farna-control==0.4.9'
farna-control evidence verify <pack.json> --public-key <verification-key.pem>
```

To verify without installing into the current environment, run the same command
under `uv`, pinning the version:

```
uv tool run --python 3.12 --from farna-control==0.4.9 farna-control evidence verify <pack.json> --public-key <verification-key.pem>
```

The full CLI install pulls the platform's whole dependency set (about 189
packages). When that is unnecessary, the
[single-file verifier](#verifying-a-pack-with-a-single-file-python--cryptography-only)
in the next section needs only Python and `cryptography`. Confirm the installed
release ships the command (`farna-control evidence verify --help`).

The exit code follows the verification outcome: `0` verified, `1` tampered (a
value contradicts the signed pack), `2` unchecked (verification could not be
completed on this input), `3` unsigned (the pack carries no signature), and `4`
not verified (integrity is intact, but the pack's signed audit chain does not
declare the evidence verified). Click also exits `2` for a usage error, which is
raised before verification runs, so read stderr to tell the two apart.

The `0`-`4` mapping above is implemented by the current source (0.4.10 and
later). The published 0.4.9 predates the finer mapping and exits `0`/`1` for a
non-verified pack; confirm the installed release with
`farna-control evidence verify --help`.

The output names the outcome. After the `VALID`/`INVALID` first line, an
`outcome:` line states the result in plain words with a one-line reason, for
example `not verified - integrity is intact, but the pack's signed audit chain
does not declare the evidence verified`. This matters most for `4`: every
individual check can be `ok` while the signed audit chain still does not declare
the evidence verified, and without the `outcome:` line that reads as an
unexplained `INVALID`. `--json` emits the full per-check breakdown as JSON
instead of the human formatter. The dated transcripts further down were captured
before the `outcome:` line was added, so they show the earlier four-line shape.

The command imports no database, Redis or settings - it is genuinely offline.
Other than fetching the pack and the key, an auditor needs no network access, no
Farna Control service and no login.

Verification re-derives **every** file in the manifest's signed file list, which
now includes the run/delivery record (`run-record.json`) as well as
`audit-events.ndjson`. A record edited after signing fails the `files` check; the
capture below shows a tampered record rejected with
`file 'run-record.json' digest does not match the signed manifest`.

The same check is available programmatically via `verify_evidence_pack`, which
returns an `OfflineVerificationResult` broken out by check.

### Format versions and forward compatibility

Every pack's signed manifest carries a `pack_version`, and the exported pack
envelope carries one too. A verifier accepts only a pack whose `pack_version`
(both the manifest's and, when the envelope declares one, the envelope's) is a
**string** in the set of formats it was built to check (today, `1`). Anything
else on a signed pack is reported as `unchecked` with exit code `2`, never
`verified`:

- a **non-string** value (`2`, `true`, `null`, a list) is a contradiction and is
  refused, not coerced to its string form;
- a **newer format** (`"2"`, `"3"`, ...) is refused, not attempted. This is a
  deliberate forward-compatibility rule: a verifier that does not carry a newer
  format's rules would otherwise risk reporting a false `verified`. To check a
  newer pack, use a verifier build that supports that format.

This enforcement first ships in the release after `farna-control` 0.4.10 and in
the standalone verifier 1.2.0 and later. Published `farna-control` 0.4.10 and
earlier, and earlier verifier builds, predate it and do not compare a pack's
version against a supported set.

The classifier runs the unsigned check (`_has_signature_value`) before the
format version. A pack whose signature block is absent or not an object, or whose
`value` is not a non-empty string, has no signature value and reads `unsigned`
(exit `3`) even when its version is unsupported - never `verified`, and not
`unchecked`. A pack with a present non-empty signature value is not unsigned: an
unsupported version on it reads `unchecked` (exit `2`), and a tampered body on it
reads `tampered` (exit `1`). An unrecognised version on a signed pack is not a
judgement of the pack's integrity (a `tampered` pack); it is refused as `unchecked`
(exit `2`) because verification could not be completed under the rules this build
knows.

## Verifying a pack with a single file (Python + cryptography only)

When installing the full CLI is unnecessary, verification is also available as
one self-contained file, `scripts/verify_evidence_pack.py`, which requires only
**Python 3.12 or newer** (no upper bound) and the `cryptography` package. It does
not import any Farna Control module; it needs only the standard library and
`cryptography`, so it runs anywhere those two are present.

Download it (it tracks `main` until the signed release asset lands, tracked as
FAR-3216):

```bash
curl -fsSL -o verify_evidence_pack.py https://raw.githubusercontent.com/farnalabs/farna-control/main/scripts/verify_evidence_pack.py
```

The command shape matches the CLI command:

```bash
python verify_evidence_pack.py pack.json --public-key verification-key.pem
```

It makes the same checks and uses the same `VALID`/`INVALID` output and the same
exit codes as `farna-control evidence verify`: `0` verified, `1` tampered, `2`
unchecked (also an argument-usage error), `3` unsigned, and `4` outcome not
verified. `--json` emits the same per-check breakdown as the CLI. The honest
boundary is unchanged: it proves authorship, per-file integrity and
re-derivation of the embedded chain against the signed summary; it does **not**
prove that the chain shows no events were omitted, nor that the recorded facts
are true. The self-check adds three codes of its own: `5` when a supplied
comparison did not match, its checksum input could not be used, or the
verifier's own file could not be read (so no digest could be computed), `6`
when it reported its facts and compared nothing, and `7` when it could not
complete because an unexpected error stopped it finishing. A self-check run never exits
`1`, which means a tampered pack; see
[Checking the verifier itself](#checking-the-verifier-itself---self-check) below.

### The published package (pip or uvx)

The same verifier is published as the `farna-verifier` wheel on PyPI, so it can
be installed by name instead of downloaded as a script. It requires **Python
3.12 or newer**, and its only runtime dependency is `cryptography` (50.0.0 or
later). Pin the release:

```bash
pip install 'farna-verifier==1.2.0'
farna-verifier pack.json --public-key verification-key.pem
```

To run it without installing into the current environment, use `uvx` with the
same pin:

```bash
uvx --from farna-verifier==1.2.0 farna-verifier pack.json --public-key verification-key.pem
```

The package ships `scripts/verify_evidence_pack.py` verbatim as
`farna_verifier._verify`, so the command shape, output, exit codes and
`--self-check` are the ones described above. The wheel is published by the same
`verifier-v<version>` release that carries the native binaries; see
[Verifying a native verifier binary](#verifying-a-native-verifier-binary-the-verifier-vversion-release)
for the release assets and their verification.

### Checking the verifier itself (`--self-check`)

A verifier cannot prove its own integrity: a replaced binary would print its own
reassurance. So it does not claim one. `--self-check` reports **facts only** — the
tool version, the evidence-pack formats this build enforces (printed as
`pack format:           1 (enforced)`, the sorted supported set), the path of the
file it is running from, and the SHA-256 of that file's bytes (the script file, or
`sys.executable` for a bundled executable) — plus the exact by-hand command to
reproduce the digest, so the file can be checked without running this code at all:

```
python verify_evidence_pack.py --self-check
```

The by-hand equivalents it prints are, with the path single-quoted for each shell
so a legal path containing shell metacharacters (`$`, a backtick, `%`, `[`, a
space, a single quote) is passed through literally and still names the real file.
A single quote in the path is escaped per shell - doubled for PowerShell, the
`'\''` sequence for a POSIX shell:

| Platform | Command |
|---|---|
| Linux | `sha256sum '<path>'` |
| macOS | `shasum -a 256 '<path>'` |
| Windows | `(Get-FileHash -LiteralPath '<path>' -Algorithm SHA256).Hash` |

The only pass or fail path is a comparison you supply:

- `--expect-digest <sha256>` pins the tool: the command exits non-zero (**5**) if
  the file's digest does not equal the given value. The value is compared with or
  without a `sha256:` prefix, case-insensitively. This is how a pipeline pins the
  verifier as well as the pack.
- `--checksums <path>` compares the same digest against a checksum file (a
  `SHA256SUMS` entry naming this file). That file **must be obtained independently
  of the artefact** — from the signed release manifest or the published
  `SHA256SUMS`. A checksum file that travelled with the artefact proves nothing,
  because the file and the checksum that vouches for it could have been swapped
  together.

The self-check never prints `OK`, `valid` or any other verdict word about its own
integrity; the exit code is the answer, and exit `0` only when a supplied
comparison matched. A bare `--self-check`, with no comparison, exits **6** — "facts
reported, nothing compared" — so "facts printed" can never be read as "verified".
Exit `5` means the comparison failed: a mismatch, a checksum file that could not
be read, a checksum file larger than 4 MiB, a checksum file with no entry for
this file, or the verifier's own file could not be read (so its digest could not
be computed). Exit `7` means the self-check could not complete: an unexpected error
(for example a broken output pipe) stopped it finishing. `5`, `6` and `7` are all
distinct from the pack-verdict codes `0`–`4`, and a self-check run never exits `1`
(the tampered-pack code), so none of them can be read as `VALID` or as a tampered
pack. `--self-check` is mutually exclusive with the pack invocation.

**What this does and does not prove.** The self-check catches corruption, a
truncated download, the wrong architecture, and a mirror that swapped the file.
It does **not** prove an uncompromised build. The stronger anchors are the signed
release manifest, build provenance, and reading this script itself.

### Captured transcript (2026-12-12)

This is the captured transcript from a real run on a Linux host. The pack was
built with the platform's `build_evidence_pack` and a fresh Ed25519 keypair; the
tampered copy had one bundle file's bytes changed after signing.

```
$ python verify_evidence_pack.py pack.json --public-key verification-key.pem
VALID
  outcome:     verified - the pack is intact and its evidence is verified
  authorship:  ok
  files:       ok
  audit chain: ok
  manifest:    ok

$ python verify_evidence_pack.py tampered-pack.json --public-key verification-key.pem
INVALID
  outcome:     tampered - a value contradicts the signed manifest
  authorship:  ok
  files:       FAILED
  audit chain: FAILED
  manifest:    ok
  error: file 'audit-events.ndjson' digest does not match the signed manifest
  error: re-derived audit chain disagrees with the signed manifest on: head_hash, valid, first_gap_index, first_tampered_id
```

Authorship still verified (the manifest was untouched), but the events file's
SHA-256 no longer matched the signed file list, the re-derived chain disagreed
with the signed summary, and the verifier exited `1`.

Verification of the two implementations is itself tested. `backend/tests/fixtures/evidence_packs/` holds frozen packs produced by a shipped exporter with an ephemeral keypair: a verified pack, a tampered pack, and a pack whose signed chain does not declare the evidence verified. A golden test runs both the platform verifier and this standalone script against each one and asserts the recorded verdict and exit code. This is what pins backwards compatibility. The parity guard alone cannot catch a format change that breaks an older pack, because the exporter and both verifiers move together, and these fixtures do not.

## Verifying a native verifier binary (the `verifier-v<version>` release)

Prebuilt one-file verifier executables are published on their own GitHub
release, separate from the product release, keyed by the verifier's own
`TOOL_VERSION` (in `scripts/verify_evidence_pack.py`), not by the product
version: the tag and release are `verifier-v<version>` (for example
`verifier-v1.2.0`; print the current version with
`python3 scripts/build_verifier_binary.py --print-version`). The release is
never Latest. It carries the platform binaries named
`farna-verifier-<version>-<os>-<arch>` (`farna-verifier-<version>-windows-x64.exe`
for Windows), plus `SHA256SUMS`, `SHA256SUMS.minisig` and the committed
`minisign.pub` asset. The product release does not contain these binaries.

Download every asset of that `verifier-v<version>` release into one directory
and verify it with the readable-script anchor
([1. The readable script](#1-the-readable-script-integrity-plus-our-signature-offline)):

    bash scripts/verify_release_checksums.sh <release-dir>

The script verifies the detached minisign signature over `SHA256SUMS` under the
`minisign.pub` in the release directory **before** it trusts the checksum list,
then checks every listed file against its recorded SHA-256. Because that key
travels with the release, you must still compare the derived key id against the
published id and the committed `release/minisign.pub` in this repository, as
described in
[Check the key yourself](#check-the-key-yourself-the-step-the-script-cannot-do).

Each binary also carries a GitHub build-provenance attestation produced by
`verifier-release.yml`. Verify it against that exact workflow, with the same
caveats as
[2. Build provenance](#2-build-provenance-which-run-and-commit-built-each-file):

    gh attestation verify <binary> --repo farnalabs/farna-control \
      --signer-workflow farnalabs/farna-control/.github/workflows/verifier-release.yml

The verifier release is driven from the default branch. `verifier-release.yml`
has no `push` trigger and accepts only a `workflow_dispatch` from `main`: a tag
push or a dispatch on a tag ref would run the workflow file as it exists at that
ref, so an off-main tag commit carrying an edited workflow would run its own
edited copy. To run a release, open Actions, choose "Verifier release", select
the `main` branch in the "Use workflow from" picker and supply the required
`version` input (a bare semver such as `1.2.0`, or `verifier-v1.2.0`); any other
dispatch ref fails closed. The workflow definition that runs is therefore
main's reviewed copy. It resolves `refs/tags/verifier-v<version>` on origin to a
commit SHA using git only (a missing tag fails), reads `TOOL_VERSION` from that
tag commit's `scripts/verify_evidence_pack.py` with `git show` and parses the
constant as text without executing anything from the tag, requires it to equal
the requested version, freshly fetches `origin/main` and requires the SHA to be
an ancestor of `origin/main` before checking the commit out by its explicit SHA
and building it. The build and release jobs receive that verified SHA, never
the mutable tag.

The attestation names the run's main commit, not the tag commit. The
build-provenance action binds the attestation to the workflow run's commit and
ref (`github.sha`, the dispatched default-branch commit that ran the reviewed
workflow definition), while the binaries are built from the verified tag SHA
the workflow resolved and proved on main. The signer workflow identity is
`verifier-release.yml` on `refs/heads/main`; pin the dispatching main commit
with `--source-ref refs/heads/main` and `--source-digest <main commit sha>` if
you need it.

The verifier release is gated by a lightweight `approve` job bound to the GitHub
Environment `verifier-release-approval`: restricted to the `main` branch, with
required reviewers `farnalabs` and `farna-reviewbot` and self-review prevented.
The `approve` job pauses once for human approval before the build and release
jobs start. That environment is the single approval gate and carries no secrets.

The signing credentials are environment-scoped, not repository secrets. The
`verifier-release` environment holds the same nine signing secrets the product
release workflows use (`MINISIGN_SECRET_KEY`, `AZURE_CLIENT_ID`,
`AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `MACOS_DEVELOPER_ID_CERTIFICATE_P12`,
`MACOS_DEVELOPER_ID_CERTIFICATE_PASSWORD`, `MACOS_NOTARY_API_KEY_P8`,
`MACOS_NOTARY_KEY_ID`, `MACOS_NOTARY_ISSUER_ID`). It is restricted to the `main`
branch with no required reviewers, so the verifier build and release jobs read
the secrets without adding a second or third approval prompt. The
repository-level copies of the signing secrets are deleted. A same-repo pull
request workflow that edits a workflow file cannot read an environment secret: a
job receives one only when it declares that environment, and the environment's
protection rules must pass first. The verifier signing jobs bind
`verifier-release`, so their Azure OIDC subject is
`repo:farnalabs@295734645/farna-control@1355129421:environment:verifier-release`,
which the `farna-signing-ci` app registration matches; its federated credentials
cover the main branch (kept for reference and rollback) and the
`environment:release`, `environment:release-automation` and
`environment:verifier-release` subjects.
The full environment table is in [release-process.md](release-process.md).

`PYPI_TOKEN` publishes the wheel from the `pypi` environment: restricted to the
`main` branch, with required reviewers `farnalabs` and `farna-reviewbot` and
self-review prevented. The publish job declares it and pauses for approval.
Verify the released binaries with the
[release artefact verification ladder](#release-artefact-verification-ladder).

A verifier release also publishes the standalone `farna-verifier` wheel to PyPI,
versioned by the same `TOOL_VERSION`: the wheel is built from
`packaging/farna-verifier` at the verified commit SHA (never the mutable tag),
checked with `twine check`, and compared against any already-published version
by file set and SHA-256 digest. An exact published match skips the upload; a
strict subset from a partial upload resumes with `skip-existing`; a foreign file
or digest mismatch is refused. The upload uses the pinned
`pypa/gh-action-pypi-publish` action and the `pypi` environment secret
`PYPI_TOKEN` (with
PEP 740 attestations disabled while that token is the publisher; trusted
publishing is tracked under FAR-3011), and every path that completes the state
check, including the skip path, verifies the published file set and SHA-256
digests from the PyPI JSON API. The publish job uses the `pypi` environment, the
same environment the product PyPI publish job uses.

Recommended hardening: add a repository tag ruleset (or immutable releases)
blocking force-push and deletion of `refs/tags/verifier-v*`. That ruleset is the
closure for a force-moved tag; the two `git ls-remote` tag-SHA rechecks in the
release job (immediately before publishing and immediately before the
post-upload proof) are detection of a move, not prevention.

## Verifying a pack with the container image

The same verifier is also published as a digest-pinned container image on
GitHub Container Registry. `.github/workflows/verifier-container.yml` builds
it from `packaging/farna-verifier/Dockerfile`: a digest-pinned `python:3.14-slim`
base that installs the published `farna-verifier` wheel from PyPI, runs as the
non-root `verifier` user (uid 10001), and has `farna-verifier` as its
entrypoint. Version 1.2.0 is:

    ghcr.io/farnalabs/farna-verifier@sha256:2d2e7642030c9e68b70502dc4bff41fb85337d4e302aa9555f285420e12f3a74

Run it with no network attached, mounting the directory that holds the pack and
the public key:

```bash
docker run --rm --network none -v "$PWD:/work" \
  ghcr.io/farnalabs/farna-verifier@sha256:2d2e7642030c9e68b70502dc4bff41fb85337d4e302aa9555f285420e12f3a74 \
  /work/pack.json --public-key /work/key.pem
```

`--network none` gives the container only a loopback interface, so the run is
offline by construction. Run 51789480026 of `verifier-container.yml` proved the
published digest under `--network none`: `--help` exited `0`, `--self-check`
exited `6`, the golden valid pack exited `0` and the tampered pack exited `1`.

The image is a separate artefact on ghcr and does not carry the
minisign-signed `SHA256SUMS` checksum file that the `verifier-v<version>` file
release does. Its anchor is the **digest** (the `verifier-v1.2.0` and `1.2.0`
tags are conveniences; always reference the digest) plus GitHub build
provenance, verified against that exact workflow:

    gh attestation verify oci://ghcr.io/farnalabs/farna-verifier@sha256:2d2e7642030c9e68b70502dc4bff41fb85337d4e302aa9555f285420e12f3a74 \
      --repo farnalabs/farna-control \
      --signer-workflow farnalabs/farna-control/.github/workflows/verifier-container.yml

## Installing the verifier with Homebrew

On macOS and Linux, Homebrew installs the native verifier binary from the
`verifier-v<version>` release through the formula in `farnalabs/homebrew-tap`
(`Formula/farna-verifier.rb`). Formula version `1.2.0` pins the four
`verifier-v1.2.0` binaries by SHA-256 - `farna-verifier-1.2.0-macos-arm64`,
`farna-verifier-1.2.0-macos-x64`, `farna-verifier-1.2.0-linux-arm64` and
`farna-verifier-1.2.0-linux-x86_64` - and installs the matching one as
`farna-verifier`:

```bash
brew install farnalabs/tap/farna-verifier
farna-verifier pack.json --public-key verification-key.pem
```

The formula's checksums pin the same native binaries whose release assets and
attestations are described under
[Verifying a native verifier binary](#verifying-a-native-verifier-binary-the-verifier-vversion-release).
`brew` was not run when this route was documented: the host used is Windows
and has no Homebrew, so the install command is taken from the tap and formula
names and is not locally exercised.

## Proving it offline

"Offline" is a claim that has to be observed rather than asserted. It is proven
by verifying a pack on a host with no network reachable at all, and by showing
from inside that environment that an outbound connection fails *before* the pack
is checked. The reproducible procedure is the
[air-gapped verification runbook](#air-gapped-verification-runbook) at the end
of this document; the script it drives is
`scripts/verify-evidence-airgapped.sh`.

That run is executed on a Linux host, and each capture is pasted into the
runbook below as a dated transcript. The transcript dated 2026-12-01 in
[the air-gapped verification runbook](#air-gapped-verification-runbook) is a
real capture: a genuine evidence pack verified against the pre-published key
while a connection attempt made from inside the isolated network namespace
failed. The container-install capture is dated 2026-12-02 and appears at the end
of the runbook. Any sample output that is not inside a dated "Captured
transcript" subsection is only the shape produced by the CLI's formatter, not
evidence.

An air-gapped run proves integrity and authorship: the pack is the one that was
signed, its files are unmodified, and the embedded audit chain re-derives to the
signed summary. It does **not** prove that the recorded facts are true - that is
the honest boundary described above, and running with the network off does not
move it.

## Key configuration

A default install **mints its own signing key on first boot with no manual
step** (FAR-2903). The native launcher generates an Ed25519 keypair, writes the
private key to `<data-dir>/evidence-signing-key.pem` with owner-only (`0600`)
permissions, and points the app at it through the 0600 `config.env`. A Compose
install mints through the same function on first boot (FAR-2911): the entrypoint
writes the key to the mounted evidence directory (`/var/lib/farna/evidence`, a
named volume) and exports `FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE` to the app. A
Helm install delivers the same key as a shared Kubernetes Secret mounted
read-only at the same path (FAR-3133): the chart generates it once (or an
operator supplies `existingSecret`), and the entrypoint reuses the mounted file.
The key is reused on every later boot; it is never logged and never rotated
automatically. On a container install the publish command reads the key from the
mounted evidence directory. Images built with the container CLI fix set
`FARNA_CONTROL_EVIDENCE_CLI_KEY_DIR`, so it works directly from a
`docker compose exec backend` shell:

```bash
docker compose exec backend farna-control evidence public-key
```

On an image that predates that fix, point the CLI at the same file explicitly:

```bash
docker compose exec backend sh -c \
  'FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE=/var/lib/farna/evidence/evidence-signing-key.pem \
   farna-control evidence public-key'
```

Signing **fails closed**: if no key can be resolved or minted, the export returns
HTTP 503 and no unsigned pack is produced, and a boot that cannot mint stops
instead of starting unable to sign. On a native install the launcher mints at
boot, so a filesystem that cannot be written makes the boot itself fail loudly
(`load_or_create_evidence_signing_key` raises); the container entrypoints behave
the same way and exit non-zero when the mint fails. An instance never starts up
silently unable to sign.

- `FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE` - the path the launcher or container
  entrypoint sets to the minted key file; set it directly to use a key you manage
  yourself.
- `FARNA_CONTROL_EVIDENCE_SIGNING_KEY` - a PEM-encoded Ed25519 private key. Set
  it to override the launcher-minted key; the matching public key is derived and
  published automatically.
- `FARNA_CONTROL_EVIDENCE_EXPORTER_IDENTITY` - an optional human-readable identity
  stamped into the signed manifest (defaults to `farna-control`).

Key rotation is a deliberate operator action, never automatic. On the Helm chart
the procedure (archive the current public key, install the new key in the Secret
or `existingSecret`, roll the backend pods, verify a new pack against the new key
and an old pack against the archived one) is in the chart README, "Evidence
signing key". It keeps verification working across the overlap because each pack
embeds the public key that signed it: keep both public keys until every pack
signed under the old one is outside your retention window.

## Out of scope (explicitly)

- Changing the audit-chain format or the existing hashing.
- Any vendor phone-home or Farnalabs-operated verification service.
- Export-UI redesign beyond the key/verify affordance.

## Air-gapped verification runbook

This is the end-to-end procedure for proving offline verification on a Linux
host with no network. Every command is copy-pasteable, and the script proves the
absence of network instead of asserting it.

### What this run establishes, and what it defers

Running it produces a transcript in which a real evidence pack verifies under a
pre-published key while an outbound connection from the same process fails. That
is the whole claim, and it is the only thing the transcript is evidence for.

The run is performed on a Linux host and its transcript is pasted into this
section below. The transcript dated 2026-12-01 is a real capture produced by the
CLI's own result formatter.

### Prerequisites

- A running Farna Control instance to export from. This is used in steps 1 and 2
  only, before the air gap.
- A token with the `audit.manage` permission (an org admin) for that instance.
- The UUID of the run whose pack you want to verify. The exporter is scoped to
  exactly one run and requires `run_id`.
- On the air-gapped host: Linux, bash, coreutils (for `sha256sum`), and one
  working isolation mechanism (see [the air-gap mechanism](#the-air-gap-mechanism)).
- The `farna-control` CLI installed on the air-gapped host; the native bundle
  provides one. The distribution requires **Python 3.12 to 3.14** (it declares
  `>=3.12,<3.15`); install a pinned release while you still have network access
  (`pip install 'farna-control==0.4.9'`). Do **not** use `uv run` here: uv may
  resolve packages over the network, which would make the offline claim
  meaningless.

### Step 1 - export one run's pack (network available)

```bash
curl --silent --show-error --fail-with-body \
  --header "Authorization: Bearer ${FARNA_CONTROL_TOKEN}" \
  "${FARNA_CONTROL_URL}/api/v1/admin/audit/evidence-pack?run_id=${RUN_ID}" \
  --output pack.json
```

`pack.json` is the self-contained artefact: the signed manifest, the Ed25519
signature, the publishing public key and the bundled file bytes.

### Step 2 - publish the verification key (network available)

The public key is not a secret, so it can be produced on the instance host or
fetched over the API - both give the same key:

```bash
# on the instance host
farna-control evidence public-key > verification-key.pem

# or over the API: the response is a JSON object, so extract the PEM
curl --silent --show-error --fail-with-body \
  --header "Authorization: Bearer ${FARNA_CONTROL_TOKEN}" \
  "${FARNA_CONTROL_URL}/api/v1/admin/audit/verification-key" \
  | python3 -c 'import json, sys; sys.stdout.write(json.load(sys.stdin)["public_key_pem"])' \
  > verification-key.pem
```

To also see the `key_id` fingerprint, inspect the key separately with
`farna-control evidence public-key --json`: it emits JSON (including `key_id`),
not the PEM key file, so it is a distinct invocation from the one redirected to
`verification-key.pem` above.

### Step 3 - carry the two files across the air gap

Move `pack.json` and `verification-key.pem` to the air-gapped host by whatever
approved transfer you have. Nothing else travels with them: the verifier needs
no credentials, no database and no running service. The host also needs the
script from step 4 - a copy of `scripts/verify-evidence-airgapped.sh` or a
checkout of this repository.

### Step 4 - verify with the network proven absent

```bash
scripts/verify-evidence-airgapped.sh pack.json verification-key.pem
```

The script:

1. checks that both inputs and the CLI are usable, and records the SHA-256 of
   each input;
2. re-executes itself inside a network namespace with no interfaces and no
   routes;
3. attempts a real TCP connection to a routable address and requires it to fail;
4. runs the real command,
   `farna-control evidence verify pack.json --public-key verification-key.pem`;
5. requires exit 0 and the first output line to be exactly `VALID`, then confirms
   that neither input file changed.

The script's own exit codes (distinct from the CLI's, which the script collapses
to a single failure): `0` verified and unmodified, `1` did not verify / network
present / an input changed, `2` usage, `3` isolation or prerequisite unavailable
(an unreadable input file included), `4` the CLI was not found.

### The air-gap mechanism

`unshare --map-root-user --net` (the same as `unshare -rn`) gives the process a
fresh network namespace whose only interface is a down loopback and which has no
routes, so every outbound connect fails immediately with "Network is
unreachable". The host's own networking is untouched, which makes the run safe to
repeat.

The script selects the first mechanism that works:

| Mechanism | Used when | Trade-off |
|---|---|---|
| `unshare --map-root-user --net` | default, unprivileged user namespaces enabled | needs `kernel.unprivileged_userns_clone=1` (Debian/Ubuntu) or a positive `user.max_user_namespaces` |
| `sudo -n unshare --net` | unprivileged user namespaces are unavailable | needs passwordless sudo |
| `systemd-run --user --property=PrivateNetwork=yes` | no `unshare`, a working user systemd | needs a user systemd instance |
| `docker run --network none` | offline alternative | needs Docker and an image holding the CLI; strongest blast-radius isolation, heaviest setup |
| a VM or host with its network device removed | when a non-scriptable guarantee is wanted | strongest evidence, not reproducible by a script |

Do not substitute a firewall rule for any of these. An `iptables` change is
host-wide, can be defeated by a connection that was already open, and is easy to
leave behind - it weakens the proof in a way a transcript will not show.

**The positive control.** The namespace is not taken on trust. Before verifying,
the script reads `/proc/net/dev`, which is per network namespace, so inside the
air-gapped namespace it must list only `lo`; it then attempts a TCP connection to
`1.1.1.1:443`, which must fail. That failed connect is the observation behind
"there is no network"; without it the run would only be an assertion.

### Captured transcript (2026-12-01)

The shape is fixed by the CLI's result formatter
(`backend/src/farna/cli/evidence.py`); paths, the isolation mechanism and the
digests vary per run. This is the captured transcript from a real run on a Linux
host. The `network proof` line is the in-namespace observation that no outbound
connection was possible.

```
== air-gapped evidence verification (FAR-2966) ==
pack:      /tmp/opencode/far-2966-airgap/pack.json
key:       /tmp/opencode/far-2966-airgap/verification-key.pem
cli:       /tmp/opencode/far-2966-airgap/bin/farna-control
isolation: sudo -n unshare --net (root)
pack sha256 (before): 797fc50bbc7945d25c3ffa9eb4f69cdebc4a1aa8ff6cf9d4577db93f68e387bb

== inside the network namespace ==
interfaces: lo
network proof: TCP connect to 1.1.1.1:443 FAILED (python3 socket.create_connection) - no network

== farna-control evidence verify ==
VALID
  authorship:  ok
  files:       ok
  audit chain: ok
  manifest:    ok

OK: the pack verified against the pre-published key with no network.

pack sha256 (after):  797fc50bbc7945d25c3ffa9eb4f69cdebc4a1aa8ff6cf9d4577db93f68e387bb

RESULT: valid, unmodified, and verified with no network.
```

A failure prints `INVALID` on the first line, then an `outcome:` line naming the
result and its reason, marks the failing checks `FAILED`, prints one `error:`
line per problem, and the script exits non-zero.

### The commands it drives, exactly as the code defines them

From `backend/src/farna/cli/evidence.py`:

- `farna-control evidence verify PACK --public-key <key.pem> [--json]` - `PACK`
  is a required positional argument and `--public-key` a required option. The
  exit code follows the outcome (`0` verified, `1` tampered, `2` unchecked, `3`
  unsigned, `4` not verified; a Click usage error also exits `2` before
  verification runs). The output is `VALID` or `INVALID` followed by an
  `outcome:` line naming the result and its reason, then one line per check.
- `farna-control evidence public-key [--data-dir <dir>] [--json]` - prints the
  instance's PEM public key. The private key is never printed.

Neither command opens a database connection, a Redis connection or a Settings
instance, so there is nothing for the missing network to break.

### Captured transcript - container install (2026-12-02)

This is a second capture, for the **container** install path. It was taken on a
Linux host with Docker Engine 29.9.0 and Docker Compose v5.6.0, from the
repository root `docker-compose.yml`. No signing key was configured anywhere:
`FARNA_CONTROL_EVIDENCE_SIGNING_KEY` and
`FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE` were absent from the shell and from the
resolved compose environment (a `grep -c` for each name returned `0` in both).
The container minted its own key on first boot; the key was not copied or
configured from outside it.

```
== the stack boots and mints its own key (no manual step) ==
$ docker compose ... logs backend | grep -E "Evidence signing key|Migrations complete"
backend-1  | Evidence signing key ready: /var/lib/farna/evidence/evidence-signing-key.pem
backend-1  | Migrations complete. Starting uvicorn...

== the key is in the evidence volume, owner-only, and the running API points at it ==
$ docker compose ... exec -T backend sh -c 'ls -la /var/lib/farna/evidence; stat -c "mode=%a owner=%U:%G size=%s path=%n" /var/lib/farna/evidence/evidence-signing-key.pem; tr "\0" "\n" < /proc/1/environ | grep EVIDENCE'
total 12
drwxr-xr-x 2 appuser appuser 4096 Dec  2 07:18 .
drwxr-xr-x 1 appuser appuser 4096 Dec  2 07:18 ..
-rw------- 1 appuser appuser  119 Dec  2 07:18 evidence-signing-key.pem
mode=600 owner=appuser:appuser size=119 path=/var/lib/farna/evidence/evidence-signing-key.pem
FARNA_CONTROL_EVIDENCE_SIGNING_KEY_FILE=/var/lib/farna/evidence/evidence-signing-key.pem

== the same file on the host side of the named volume ==
$ sudo ls -ln /var/lib/docker/volumes/far2911_evidence_keys/_data
total 4
-rw------- 1 10001 10001 119 Dec  2 07:18 evidence-signing-key.pem

== the published public key (the verification-key route) ==
$ curl --silent --show-error --fail-with-body \
    --header "Authorization: Bearer ${FARNA_CONTROL_TOKEN}" \
    "http://localhost:8000/api/v1/admin/audit/verification-key"
{
    "algorithm": "ed25519",
    "public_key_pem": "-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEAxRVWXOj4QxxZt8e8Jp5e9K0MUELWt9EkGBdN3kqi0mM=\n-----END PUBLIC KEY-----\n",
    "key_id": "2752bdf6bf20a9ad"
}

== the run: one agent node, one human approval gate, both nodes complete ==
$ curl ... /api/v1/runs/1890293c-b618-49fb-9476-01458f22dbfb/io
{"run_id":"1890293c-b618-49fb-9476-01458f22dbfb","run_number":1,"status":"complete","input_payload":{"prompt":"hello"},"outputs_json":{"369be098-54a6-4059-8dc4-e5db888d8947":{"text":"hello from the stub"},"b0a42520-ed84-4cf7-819d-c28d6e96f397":{"text":"hello from the stub"}},"node_telemetry":{"369be098-54a6-4059-8dc4-e5db888d8947":{"status":"completed","otel_span_id":"13e1d391c1ad77cc","otel_trace_id":"66b2bd9a18745b2b97d4db3296e74aa7"},"b0a42520-ed84-4cf7-819d-c28d6e96f397":{"status":"completed","otel_span_id":"7a8ca0affa169c5d","otel_trace_id":"66b2bd9a18745b2b97d4db3296e74aa7"}},"fixture_map":{"{'prompt': 'hello'}":"{'369be098-54a6-4059-8dc4-e5db888d8947': {'text': 'hello from the stub'}, 'b0a42520-ed84-4cf7-819d-c28d6e96f397': {'text': 'hello from the stub'}}"},"node_labels":{"369be098-54a6-4059-8dc4-e5db888d8947":"produce","b0a42520-ed84-4cf7-819d-c28d6e96f397":"after approval"},"stdout_total_length":0,"stderr_total_length":0}

$ curl ... /api/v1/runs/1890293c-b618-49fb-9476-01458f22dbfb/hitl/hitl_review_369be098-54a6-4059-8dc4-e5db888d8947_b0a42520-ed84-4cf7-819d-c28d6e96f397/approve
{"status":"approved","run_id":"1890293c-b618-49fb-9476-01458f22dbfb"}

== the signed pack ==
$ sha256sum pack.json
e3f2079519f885ae4bfc96ce98b252eebdfcc96ff06c6e22bb1f7c4633be366d  pack.json

manifest.exporter_identity: modulo
(This pack was recorded before the exporter-identity default became `farna-control`; the identity and hash are unchanged historical output.)
manifest.run_ids: ["1890293c-b618-49fb-9476-01458f22dbfb"]
manifest.audit_chain: {"event_count": 2, "head_hash": "dd7f495c411feedae14bcde390967a74ed9a793ed9bd174d2d7f9a3ea0976035", "valid": true, "scope": "run", "gaps": 0, "truncated": false}
manifest.files: [{"path": "audit-events.ndjson", "sha256": "7f3a0bb5d147ff1626aed0cbd93f8830b5a147c14c50368e17ade893a21272b9", "size": 1331}]

== air-gapped verification ==
$ FARNA_CONTROL_BIN=<repo-root>/backend/.venv/bin/farna-control \
    scripts/verify-evidence-airgapped.sh pack.json verification-key.pem
== air-gapped evidence verification (FAR-2966) ==
pack:      /tmp/opencode/far-2911/pack.json
key:       /tmp/opencode/far-2911/verification-key.pem
cli:       <repo-root>/backend/.venv/bin/farna-control
isolation: sudo -n unshare --net (root)
pack sha256 (before): e3f2079519f885ae4bfc96ce98b252eebdfcc96ff06c6e22bb1f7c4633be366d

== inside the network namespace ==
interfaces: lo
network proof: TCP connect to 1.1.1.1:443 FAILED (python3 socket.create_connection) - no network

== farna-control evidence verify ==
VALID
  authorship:  ok
  files:       ok
  audit chain: ok
  manifest:    ok

OK: the pack verified against the pre-published key with no network.

pack sha256 (after):  e3f2079519f885ae4bfc96ce98b252eebdfcc96ff06c6e22bb1f7c4633be366d

RESULT: valid, unmodified, and verified with no network.
```

### Captured transcript - run/delivery record (2026-12-06)

This capture is the local end-to-end proof for the run/delivery record
(FAR-2814). It ran on a Linux host with Docker, driving the real export handler
(`evidence_pack_endpoint`) against a real Postgres (testcontainers, the
repository's integration harness) with a real run row and a real Ed25519 key. The
pack and its published key were then handed to a separate
`farna-control evidence verify` process with a scrubbed environment (no
`DATABASE_URL`, no `REDIS_URL`, no signing-key variable, no Farna service
running). The integration test that produced it is
`backend/tests/integration/test_evidence_pack_run_record_e2e.py`. The capture
predates the per-field provenance and NOT PROVEN additions; a current export's
`run-record.json` additionally carries `field_provenance`, `not_proven` and
`governance_posture`.

```
== the signed manifest now covers the run/delivery record ==
manifest.run_ids: ["00a31812-947e-46d4-b3f2-20d19c51cb7f"]
manifest.run_record_file: "run-record.json"
manifest.files: [
  {"path": "audit-events.ndjson", "sha256": "92eba49f1f287648cf26ed4a2d576e1b69ac45bcf8773be2ae23f618a9f12836", "size": 584},
  {"path": "run-record.json",    "sha256": "2466151469917e3edda2ce373dc0514fc350e26858adc744078b0461d4896237", "size": 799}
]
manifest.audit_chain: {"event_count": 2, "head_hash": "32ce0f0a9cda88c413b2934c5c6637d86bd659cd271b06a91fcdeff328aa826a", "valid": true, "scope": "run", "gaps": 1, "truncated": false}

== run-record.json (the signed delivery record) ==
{"completed_at":"2026-12-05T09:04:00+00:00","created_at":"2026-12-05T09:00:00+00:00","error_code":null,"error_detail":null,"execution_origin":null,"organisation_id":"c74c7680-8358-4776-a8aa-791c53d727f8","owner_team_id":null,"pipeline_id":"47717632-2913-49cb-ae6a-0409676bdbf6","provenance":null,"record_version":"1","run_classification":{"delivered_pr_urls":["https://github.com/farnalabs/farna-control/pull/4029"],"delivery_confidence":"agent_reported","reason":"pr_url observed in node output","value":"delivered","work_intact":true},"run_id":"00a31812-947e-46d4-b3f2-20d19c51cb7f","run_number":3,"snapshot_id":"1180b6b4-b727-4936-baa3-99661a92125e","started_at":"2026-12-05T09:00:05+00:00","status":"complete","total_cost_usd":null,"total_tokens":4321,"trigger_type":"manual","work_intact":true}

== offline verification (pack + published key only, no Farna service) ==
VALID
  authorship:  ok
  files:       ok
  audit chain: ok
  manifest:    ok

== after tampering run-record.json inside the pack ==
$ farna-control evidence verify tampered-pack.json --public-key verification-key.pem
INVALID
  authorship:  ok
  files:       FAILED
  audit chain: ok
  manifest:    ok
  error: file 'run-record.json' digest does not match the signed manifest
```

The tamper attempt rewrote the run record's `run_classification.value` from
`delivered` to `not_delivered`; authorship still verified (the manifest was
untouched) but the record's SHA-256 no longer matched the signed file list, so
the pack was rejected. That is the property the ticket asked for: the
run/delivery record is verified from the pack and the published key alone, and a
tampered record fails.

## Release evidence

Run-level packs compose into a **release evidence** manifest: a signed statement
over an explicit git range (a tag pair or commit range) that aggregates the run
packs the release covers — each referenced by the SHA-256 of the
`run-record.json` inside its pack — plus the tickets in the range, the check
outcomes, the skipped guardrail seams, every licence-gate waiver with its owner
and expiry, and a release sign-off recording whether the signer authored a
change in the window. It is signed with the same Ed25519 key and verified
offline with only the manifest and the published key; a tampered manifest fails.
See [release-evidence.md](release-evidence.md).

## Release artefact verification ladder

This ladder applies to the **Latest release** - the one `/releases/latest`
resolves to, which a candidate installer fetches - and to that release's file
artefacts on the `bundle-v<version>` tag and on the GA `v<version>` tag that
carries the final compose bundle. Both ship the same three anchors over their file
artefacts. The anchors are not equally strong, so use the strongest one your trust
assumptions allow.

Three workflows publish these file artefacts, and every one of them signs: the
`cut`/`recut` path (`release-unified.yml`), the manual recovery route
(`bundle-release.yml`), and - for a release whose macOS notarization tickets only
arrive after publication - the staple backstop (`macos-staple-retry.yml`), which
regenerates `SHA256SUMS` and the manifest over the stapled DMGs and re-signs them.
All three install the same pinned minisign 2.0.1 (hash-verified, Linux-only) and
sign the same way. That signing logic is **inlined** in each workflow as a marked
shell block (`# >>> far-3268 minisign install`, `# >>> far-3268 sign and verify`,
`# >>> far-3268 verify published bytes`), not delivered through a shared action:
each publisher checks out a historical tag, and a local action resolves from that
tag's tree, which may predate the action or lack it entirely. The copies are held
identical by a structural test, and the small shared action
(`.github/actions/sign-release-checksums`) carries the same install step for the
jobs that run on the current commit (CI and the merge train) - so the signer and
every verifier still run the same pinned binary. The signer named in a build
attestation is therefore whichever workflow produced that exact file; the commands
below name all three.

### What each anchor actually covers

Coverage is exact, and a green result on one file says nothing about another.

| File | `SHA256SUMS` (anchors 1 and 3) | Signed `RELEASE_MANIFEST.json` | Build attestation (anchor 2) |
|---|---|---|---|
| `farna-control-<version>-linux-amd64.tar.gz` | yes | yes | yes |
| `FarnaControl-<version>-macos-arm64.dmg` | yes | yes | yes |
| `FarnaControl-<version>-macos-x86_64.dmg` | yes | yes | yes |
| `farna-control-<version>-compose.tar.gz` | yes | yes | yes |
| `farna-control_<version>_amd64.deb` | yes | yes | yes |
| `farna-control-<version>-windows-amd64.exe` (opt-in) | yes | yes | yes |
| `openapi.json` | **no** | **no** | **no** |
| `RELEASE_MANIFEST.json` and `.sig` | **no** | it is the manifest | yes |
| `SHA256SUMS` and `SHA256SUMS.minisig` | they are the anchor | **no** | yes |
| `minisign.pub` | **no** | **no** | **no** |
| container images | **no** | **no** | **yes**, on the image digest (see below) |

The Windows installer is opt-in (Beta scope): it is in `SHA256SUMS` and the
manifest when the release was cut with it, and absent from both when it was not.
The GA `v<version>` release's `SHA256SUMS` covers only its compose bundle.

Four consequences worth stating plainly:

- **`openapi.json` is in neither `SHA256SUMS` nor the signed manifest.** It is
  generated during publication, after both are built, so neither can cover it. The
  publisher proves it by published byte size only (the uploaded asset's size is
  compared with the local file's). Treat it as a convenience copy of the schema,
  not as a signed artefact.
- **`RELEASE_MANIFEST.json` is not in `SHA256SUMS`, and anchors 1 and 3 do not
  cover it.** It carries its own Ed25519 signature in
  `RELEASE_MANIFEST.json.sig`, verified against a key built into the release
  tooling by `scripts/install.sh` and by the release smoke workflow. That makes it
  the stronger artefact of the two; anchors 1 and 3 exist for readers who will not
  run that tooling.
- **`minisign.pub` is not covered by anything.** It is the public key the
  signature is checked against, which is why you have to check the key itself
  (below) rather than trusting it because it arrived with the release.
- **Container images carry their own build-provenance attestation, not a file
  anchor.** The compose bundle references the images by tag and a tag is mutable,
  so a checksum of the compose file cannot pin the image bytes it will pull. The
  images are attested separately: `release-unified.yml` attests all four images
  (`farna-control`, `backend`, `frontend` and `runner-opencode`) with
  `actions/attest-build-provenance`, then verifies every one of them with
  `gh attestation verify oci://<image>@<digest>` in the same run. You can verify
  one yourself with the image command in section 2 below. This is a build
  provenance attestation bound to the image digest, not a signature by our release
  key, and **cosign keyless signing is not in use** (see the "Attestation scope"
  section of [release-process.md](release-process.md)). A green result on the file
  artefacts says nothing about the images, and a green result on an image says
  nothing about the files.

### 1. The readable script (integrity plus our signature, offline)

For anyone who will not run the opaque provenance tooling, the shortest path is
the checked-in shell script, which you can read in full before running it:

    bash scripts/verify_release_checksums.sh <release-dir>

`<release-dir>` must contain `SHA256SUMS`, `SHA256SUMS.minisig`, `minisign.pub`
and the artefacts the checksums name. All four arrive with the release: the
public key is published as a release asset, so a directory holding that release's
downloads needs nothing added. (You can equally take `release/minisign.pub` from
this repository.)

**Prerequisites.**

- **minisign 2.0.0 or later.** The published key is a minisign2 (SLH-DSA) key.
  minisign 0.11 and 0.12, which is what most distributions ship, cannot verify
  it: they reject a valid signature, which would read as tampering. The script
  therefore reads `minisign -v` itself and refuses an older binary with exit `3`
  rather than misreport a good release.
- **`sha256sum`**, from GNU coreutils. macOS ships `shasum` instead and has no
  `sha256sum`, so on a stock Mac run `brew install coreutils` first (or put any
  `sha256sum` on `PATH`).

**What it does, in this order** - the order matters, because a checksum list is
not evidence until the list itself is proven:

1. verifies the detached signature over `SHA256SUMS`, so the list is authentic
   before anything consumes it;
2. runs `sha256sum --check --strict` over every file the list names;
3. prints the key id, **derived from the key bytes** (see below), so you have a
   value to compare against the value published independently.

**Exit codes.**

| Code | Meaning |
|---|---|
| `0` | the signature verified and every checksum matched |
| `1` | the signature did not verify, or a listed file did not match its checksum - the "tampered, or not the artefact we published" verdict |
| `2` | usage error, or a required file is missing from `<release-dir>` |
| `3` | `sha256sum` or `minisign` is missing, or `minisign` is older than 2.0.0 |

**What this cannot catch: a replaced key.** The script verifies the signature
under whichever `minisign.pub` it is handed, so an attacker who can replace a
release's files can also replace the key and re-sign everything under their own
key - and that verifies. The key's `untrusted comment` line is no defence either,
because minisign ignores that line: an attacker copies the genuine comment onto
their own key and it reads as authentic. Check the key itself, as described next.

### Check the key yourself (the step the script cannot do)

The script prints a **16-hex-digit key id derived from the key bytes**: it
base64-decodes the key line, takes the 8-byte id at bytes 2..10, reverses it (the
little-endian field, rendered as minisign prints it), and outputs uppercase hex. It
never reads the `untrusted comment` line for the id, so an attacker who copies the
genuine comment onto their own key still prints their own key's id.

Compare that printed id - or the base64 key line itself - against a value published
somewhere **other than the key file being validated**: the id below, or
`release/minisign.pub` in this repository at a commit or tag you trust. The id below
is derived from the bytes exactly as the script derives it, so an edited comment
line cannot forge a match:

    key id: AB2DF534B928FCEF
    untrusted comment: minisign2 public key AB2DF534B928FCEF
    U0zv/Ci5NPUtq4PhIvZ+OM6qm0h2dqYakEzRlWlUo1tTvGAksGF1YC3E

A published release is re-signed whenever its bytes change. A macOS DMG is
notarized and stapled after it is built, so when a notarization ticket only arrives
after publication the staple backstop (`macos-staple-retry.yml`) regenerates
`SHA256SUMS` from the stapled DMGs, makes a fresh `SHA256SUMS.minisig` over that
list, and re-publishes them together in one clobber - so the published checksum
list always matches the bytes on the release. That workflow is the signer of the
regenerated `SHA256SUMS` and manifest. A signature that does not match the checksum
list on the release is a real failure, not a version skew.

### 2. Build provenance (which run and commit built each file)

The release file artefacts carry GitHub build-provenance attestations
(`openapi.json`, generated during publication, is the one exception). Verify a file
against the workflow that produced that exact file:

    # the cut/recut/GA artefacts - the Linux tarball, the compose bundle, the .deb,
    # the Windows .exe, and (when nothing was re-stapled after publication) the DMGs
    # and metadata:
    gh attestation verify <file> --repo farnalabs/farna-control --signer-workflow farnalabs/farna-control/.github/workflows/release-unified.yml

    # the regenerated metadata and the stapled DMGs, on a release whose macOS
    # notarization tickets were stapled after publication:
    gh attestation verify <file> --repo farnalabs/farna-control --signer-workflow farnalabs/farna-control/.github/workflows/macos-staple-retry.yml

    # a bundle published or repaired through the manual recovery route, which signs
    # and uploads the checksum list, its signature and the signed manifest itself:
    gh attestation verify <file> --repo farnalabs/farna-control --signer-workflow farnalabs/farna-control/.github/workflows/bundle-release.yml

    # a container image, which is attested by digest rather than as a file:
    gh attestation verify oci://ghcr.io/farnalabs/farna-control@<digest> --repo farnalabs/farna-control --signer-workflow farnalabs/farna-control/.github/workflows/release-unified.yml

`--signer-workflow` is load-bearing: it requires the attestation to have been
produced by that exact workflow. Without it, an attestation from any workflow in
the repository that is allowed to write attestations would satisfy the check. The
command reports the workflow, the commit and the run that produced the file.

Which workflow signed a given file is decided by the bytes, not by the release
page:

- On a release published by the normal `cut`/`recut` path, the Linux tarball, the
  compose bundle, the `.deb`, the Windows `.exe` and (when nothing was re-stapled
  after publication) the DMGs and the metadata carry `release-unified.yml`
  attestations.
- On a release whose DMGs were stapled after publication, `SHA256SUMS`,
  `SHA256SUMS.minisig`, `RELEASE_MANIFEST.json`, `RELEASE_MANIFEST.json.sig` and
  the re-stapled DMGs are attested by `macos-staple-retry.yml` because their bytes
  changed; the tarball, compose bundle, `.deb` and `.exe` are byte-identical to
  what the release run produced and keep its `release-unified.yml` attestation.
- A bundle published or repaired by the manual recovery route carries
  `bundle-release.yml` attestations for the bundle tarball, the checksum list, its
  signature and the signed manifest that route uploads.

A DMG that the staple helper found already notarized is not modified, but a
repaired release re-attests the whole metadata-and-DMG set anyway. So one DMG can
carry an attestation from **either** signer: the `release-unified.yml` one from
publication and a `macos-staple-retry.yml` one from the repair. Either verifies the
same bytes. Pass the `--signer-workflow` of the one you are checking, and do not
read a missing attestation from the other as tampering.

**Limit.** It proves GitHub Actions built this exact file in a specific run at a
specific commit; it does not prove the commit's source is correct, and it puts
GitHub's attestation service in the trust path (a third party), unlike the offline
anchors. It also needs network access and the `gh` CLI. Use it to answer "did
Farna Labs really build this, and from where", not "is the code good".

### 3. Checksum plus signature, by hand (the primitives the script wraps)

Anchors 1 and 3 reduce to two commands you can run yourself. Run them in this
order, which is exactly what the script does - prove the list, then use it:

    minisign -V -p minisign.pub -m SHA256SUMS -x SHA256SUMS.minisig
    sha256sum --check --strict SHA256SUMS

`minisign` confirms the checksum list carries a valid signature under the
published key; `sha256sum` confirms every listed file matches that now-proven
list. The same minisign 2.0.0-or-later requirement and the same coreutils
prerequisite apply, and the same caveat about checking the key itself applies:
verify `minisign.pub` against the key id above before you trust what these
commands report.

**Limit.** Same as anchor 1: integrity of the files and authorship of the checksum
list by our key - not build provenance, and not a statement about the container
images.

### What reproducible builds would add, and whether we can reach it

Even the anchors above ask you to trust that *we* (or CI acting for us) produced the
stated bytes from the stated source. Reproducible builds remove that last step of trust:
you rebuild from the published source and get a byte-identical artefact, so you verify
the binary by construction rather than by the builder's word.

We do **not** currently produce bit-for-bit reproducible release artefacts, and we do not
claim to. The macOS installers are notarized by Apple (notarization changes the shipped
bytes) and so cannot be reproducible as published; the Linux tarball, `.deb` and compose
bundle embed build timestamps and are built on ephemeral runners with a moving toolchain,
with no pinned build image, no `SOURCE_DATE_EPOCH` discipline and no rebuild-and-compare
step. Reaching reproducibility for the non-notarized artefacts would need a pinned
toolchain image, per-format determinism flags, deterministic archive ordering and a CI
job that rebuilds and asserts the hash. Until that exists, the honest claim for release
artefacts is **provenance, integrity and authorship** - not reproducibility. (The evidence
*pack* documented above uses "reproducibility" for re-deriving its audit chain, not for
rebuilding a binary; do not read one as the other.)
