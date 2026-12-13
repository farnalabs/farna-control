# Sample evidence pack (synthetic)

This directory holds a **synthetic** example of a Farna Control evidence pack:
the intact signed pack, the public key it is signed with, a copy with one byte
changed after signing, and the generator that produced all three.

## These files are synthetic

Every identifier, timestamp and payload here is invented placeholder data. The
organisation is an example organisation, the pipeline is "Sample Daily Check",
and every id is a filler UUID. There is no real repository, pipeline, agent or
person in this directory, and nothing was exported from a customer or dogfood
instance.

The artefact is real in every way the verification claims, because the shipping
exporter produced it. Only the data is fictional.

## Files

| File | What it is |
|---|---|
| `pack.json` | The intact, signed evidence pack: canonical manifest, Ed25519 signature, published public key, and the bundle files (`audit-events.ndjson`, `run-record.json`) as base64. |
| `verification-key.pem` | The public key the manifest is signed with. The matching private key does not exist any more (see below). |
| `tampered-pack.json` | The same pack with exactly one byte of `run-record.json` changed after signing. The manifest and signature are byte-for-byte identical to `pack.json`, so the shipped verifier rejects it. |
| `generate_sample.py` | The generator. Re-runnable; see below. |

The reader-facing walkthrough, including a dated transcript of the shipped
verifier accepting `pack.json` and rejecting `tampered-pack.json`, is
[`docs/evidence-pack-sample.md`](../../evidence-pack-sample.md).

## How they were generated

From the repository root:

```
uv run --project backend python docs/examples/evidence-pack/generate_sample.py
```

`generate_sample.py` calls the real exporter, not a hand-assembled JSON writer:

* `build_evidence_pack` (`backend/src/farna/core/evidence_pack/`) writes the
  audit events, re-derives the hash chain with the one audit-event hash
  function, builds the canonical manifest, digests every bundle file and signs
  the manifest through `sign_manifest`.
* `encode_run_record` produces the `run-record.json` bundle file.
* Each event's `previous_hash` comes from `compute_event_hash`, so the intact
  pack carries a genuinely intact chain.
* Before writing anything, the generator verifies its own output with
  `verify_evidence_pack`: it fails loudly unless the intact pack verifies and the
  tampered copy is rejected on its file digest.

The timestamps, ids and payloads are fixed constants, so the data is identical
on every run.

## The signing key was discarded

The generator mints a fresh Ed25519 keypair in memory on every run
(`farna.core.crypto.generate_keypair`). The public half is written to
`verification-key.pem`; the private half is never written to disk, never printed
and never logged, and it is gone when the process exits. There is therefore no
private key in this repository, and nothing in it can sign a pack that
`verification-key.pem` would accept.

## Re-running

A re-run mints a new key, so `pack.json`, `tampered-pack.json` and
`verification-key.pem` would all change and the transcript captured in
`docs/evidence-pack-sample.md` would no longer describe the committed files. The
generator therefore refuses to overwrite existing artefacts:

```
uv run --project backend python docs/examples/evidence-pack/generate_sample.py
# refusing to overwrite the committed sample (pack.json, tampered-pack.json, verification-key.pem): ...
```

Pass `--force` only when you intend to recapture that transcript.

## The tampering

The tampered copy is derived in code from the signed pack, not edited by hand.
`tamper()` base64-decodes `run-record.json`, finds the single
`"status":"complete"` value and XORs its first byte with `0x01`, so `c` becomes
`b`. The record stays valid JSON and changes length by nothing, only its digest
changes, which is precisely what the verifier catches.

## Verify them yourself

```
uv run --project backend python scripts/verify_evidence_pack.py docs/examples/evidence-pack/pack.json --public-key docs/examples/evidence-pack/verification-key.pem
uv run --project backend python scripts/verify_evidence_pack.py docs/examples/evidence-pack/tampered-pack.json --public-key docs/examples/evidence-pack/verification-key.pem
```

The first exits `0` (`VALID`). The second exits `1` (`INVALID`, `files: FAILED`,
`file 'run-record.json' digest does not match the signed manifest`).
