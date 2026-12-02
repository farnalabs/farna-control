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
`gaps` - it proves the exported run events were authored and not mutated, not
that no other event was omitted (that completeness is the estate's guarantee).

The multi-run evidence **estate** - the whole-org chain (`/export`, `/scan`),
the compliance evidence index, long-term retention, cross-run chaining and
assembled/scheduled compliance packs - remains Team-licensed under the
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

## Proving it offline

"Offline" is a claim that has to be observed rather than asserted. It is proven
by verifying a pack on a host with no network reachable at all, and by showing
from inside that environment that an outbound connection fails *before* the pack
is checked. The reproducible procedure is the
[air-gapped verification runbook](#air-gapped-verification-runbook) at the end
of this document; the script it drives is
`scripts/verify-evidence-airgapped.sh`.

That run is executed on a Linux host, and its captured transcript is pasted
into the runbook below. The transcript dated 2026-12-01 in
[the air-gapped verification runbook](#air-gapped-verification-runbook) is a
real capture: a genuine evidence pack verified against the pre-published key
while a connection attempt made from inside the isolated network namespace
failed.

An air-gapped run proves integrity and authorship: the pack is the one that was
signed, its files are unmodified, and the embedded audit chain re-derives to the
signed summary. It does **not** prove that the recorded facts are true - that is
the honest boundary described above, and running with the network off does not
move it.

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
per-request 503 - an instance never starts up silently unable to sign.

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
  provides one. Do **not** use `uv run` here: uv may resolve packages over the
  network, which would make the offline claim meaningless.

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

# or over the API
curl --silent --show-error --fail-with-body \
  --header "Authorization: Bearer ${FARNA_CONTROL_TOKEN}" \
  "${FARNA_CONTROL_URL}/api/v1/admin/audit/verification-key"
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

Exit codes: `0` verified and unmodified, `1` did not verify / network present /
an input changed, `2` usage, `3` isolation or prerequisite unavailable (an
unreadable input file included), `4` the CLI was not found.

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

A failure prints `INVALID` on the first line, marks the failing checks `FAILED`,
prints one `error:` line per problem, and the script exits non-zero.

### The commands it drives, exactly as the code defines them

From `backend/src/farna/cli/evidence.py`:

- `farna-control evidence verify PACK --public-key <key.pem> [--json]` - `PACK`
  is a required positional argument and `--public-key` a required option. The
  command exits 0 when the pack is valid and 1 otherwise, and its output is
  `VALID` or `INVALID` followed by one line per check.
- `farna-control evidence public-key [--data-dir <dir>] [--json]` - prints the
  instance's PEM public key. The private key is never printed.

Neither command opens a database connection, a Redis connection or a Settings
instance, so there is nothing for the missing network to break.
