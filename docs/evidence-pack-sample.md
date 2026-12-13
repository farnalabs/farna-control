# Sample evidence pack: verify it yourself

This page shows an evidence pack, a tampered copy of the same pack, and the
actual output of the shipped offline verifier for both. The files are in
[`docs/examples/evidence-pack/`](examples/evidence-pack/), and you can run the
same two commands on your own machine without installing Farna Control.

**The sample is synthetic.** It was built by the real exporter from invented
data: an example organisation, a sample pipeline called "Sample Daily Check",
filler UUIDs and placeholder payloads. No customer, person, repository, pipeline
or agent is named or described anywhere in it, and nothing was exported from any
running instance. It carries no customer data. The signature, the chain and the
digests are genuinely produced by the shipping code, so the artefact is real in
every way the verification claims; only the data is fictional.

## The files

| File | Size | SHA-256 |
|---|---|---|
| [`pack.json`](examples/evidence-pack/pack.json) | 4371 bytes | `46f3f4a0419beefa516c3f6c3f73d40df0d130ec8af60e9ce6b8ceaa1c78d214` |
| [`tampered-pack.json`](examples/evidence-pack/tampered-pack.json) | 4371 bytes | `cef13324f4a3d63a226698210ef3f12759122a2093a13b0c2bd6e3f1b799d810` |
| [`verification-key.pem`](examples/evidence-pack/verification-key.pem) | 113 bytes | `d06bdc79dde8339d2d8635ccff8d7e422e2a3cbfeab35408eca6e3e8c93c4b70` |

`pack.json` is the intact pack: the canonical manifest, the Ed25519 signature
(key id `92ffc163723eef3b`), the published public key, and two bundle files
(`audit-events.ndjson` with three audit events, and `run-record.json` with one
run's delivery record), each carried as base64 and digests in the signed
manifest. `tampered-pack.json` carries the same manifest and the same signature,
with one byte of `run-record.json` changed after signing.

The digests above are of the committed files exactly as they are stored (UTF-8,
LF line endings), so `sha256sum` on a fresh checkout reproduces them.

## What the verifier checks

The verifier re-derives every derived value rather than trusting it, in four
checks:

* **authorship** - the Ed25519 signature over the canonical manifest bytes
  verifies under the supplied public key, and the signature's key id is that
  key's fingerprint.
* **files** - every file listed in the signed manifest is decoded, its SHA-256
  and size are recomputed and compared against the signed values, and an
  unlisted file in the bundle is a contradiction.
* **audit chain** - the audit events are decoded and their hash chain is
  re-derived, then compared field by field against the signed chain summary.
* **manifest** - the signed manifest is structurally valid: required fields
  present, file entries well formed, truncation descriptor (when present)
  consistent.

See [Offline-verifiable evidence](offline-verifiable-evidence.md) for how a pack
is produced and what the mechanism is for.

## Verify the intact pack

```
uv run --project backend python scripts/verify_evidence_pack.py docs/examples/evidence-pack/pack.json --public-key docs/examples/evidence-pack/verification-key.pem
```

Captured 2026-12-13, verbatim, on Windows with Python 3.13.3 and
`cryptography` 51.0.1. Standard output:

```
VALID
  outcome:     verified - the pack is intact and its evidence is verified
  authorship:  ok
  files:       ok
  audit chain: ok
  manifest:    ok
```

Standard error: empty.

Exit code: `0`.

## Verify the tampered pack

```
uv run --project backend python scripts/verify_evidence_pack.py docs/examples/evidence-pack/tampered-pack.json --public-key docs/examples/evidence-pack/verification-key.pem
```

Captured 2026-12-13, verbatim, same environment. Standard output:

```
INVALID
  outcome:     tampered - a value contradicts the signed manifest
  authorship:  ok
  files:       FAILED
  audit chain: ok
  manifest:    ok
  error: file 'run-record.json' digest does not match the signed manifest
```

Standard error: empty.

Exit code: `1`.

The only check that fails is `files`, and the error names the file whose digest
no longer matches the signed manifest. Authorship still verifies, because the
signature was not touched: the byte was changed inside a file the signature
covers by digest, which is exactly the case the digest check exists for.

## What changed in the tampered copy

One byte, at offset 737 of `run-record.json`: the first character of the run's
`"status":"complete"` value was changed from `c` to `b`. The file stays valid
JSON and its length does not change; only its SHA-256 changes, from
`de31eab45b0f4d519c80eef12a70ce9f610bd22249fa49c97d2997e778ba6e80` (the value
in the signed manifest) to
`0024fb665c680e36500a5b3c1a4c7850b72eea1e50a903ff83aec0a278d659e8`. The
mutation is applied by code in the generator rather than by hand, so this exact
change is reproducible.

## What this proves, and what it does not

**It proves** that the pack's manifest was signed with the private key matching
the published `verification-key.pem`, that every bundle file is byte-for-byte
the file that was signed, that the embedded audit chain re-derives to the
summary the manifest claims, and that a single changed byte is caught and
reported as tampering rather than accepted. All of this was checked offline,
from the artefact and the key alone, with no Farna Control service, no network
and no login.

**It does not prove** that the chain contains every event there ever was: a
pack proves the integrity of what it holds, not that nothing was left out. It
does not prove that the recorded facts are true: a signature over an observation
attests that the observation was recorded and not altered, not that the world was
as recorded. It also does not establish on its own that the key is the right
key: that rests on trusting where you got `verification-key.pem`, which here is
the file committed beside the pack. And this particular pack is synthetic, so it
is evidence about the mechanism, not about any real delivery: it describes no
customer, no real pipeline and no real run.

## How the sample was made

The generator is
[`docs/examples/evidence-pack/generate_sample.py`](examples/evidence-pack/generate_sample.py);
the directory's [README](examples/evidence-pack/README.md) describes the files
and how to re-run them. It calls the real exporter (`build_evidence_pack`,
`sign_manifest`, `encode_run_record` and the one audit-event hash function) and
verifies its own output before writing it. The signing key was minted in memory
for the run and the private half was discarded: only the public key exists in
the repository, so nobody can produce a pack that `verification-key.pem` would
accept from the committed files.

To reproduce this page on your own machine, copy
`scripts/verify_evidence_pack.py`, `pack.json`, `tampered-pack.json` and
`verification-key.pem` into one directory and run the verifier against each pack
with `--public-key verification-key.pem`. The verifier needs only Python 3.12 or
newer and the `cryptography` package; it does not import Farna Control.
