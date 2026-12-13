# Frozen evidence-pack fixtures (FAR-3261)

These are **immutable artefacts**. They pin the backwards compatibility of the
evidence-pack format: a pack issued by an earlier release must still verify years
later. The golden test
`backend/tests/unit/scripts/test_verify_evidence_pack_golden.py` runs BOTH
verifiers - the platform `farna.core.evidence_pack.verify_evidence_pack` and the
standalone `scripts/verify_evidence_pack.py` - against these frozen packs and
asserts the recorded verdict, exit code and full `--json` result dict.

The existing parity test (`test_verify_evidence_pack_parity.py`) builds every
fixture with the **current** exporter, so the exporter and both verifiers move
together and a change that breaks verification of an older pack would still pass
CI. These fixtures close that gap: they are never rebuilt at test time, so a
format change that would break an already-issued pack fails the golden test.

## Layout

```
evidence_packs/
  public_key.pem                 the fixture Ed25519 PUBLIC key (private half discarded)
  expected.json                  per-fixture expected outcome, exit code and source commit
  generate_fixtures.py           one-off provenance record; NOT run by any test
  valid/evidence-pack.json                 a well-formed, correctly-signed pack
  tampered/evidence-pack.json              a pack mutated AFTER signing (digest mismatch)
  outcome_not_verified/evidence-pack.json  a truncated chain that declares valid=false
```

All three packs were signed by the SAME ephemeral keypair, so the single
`public_key.pem` is their matching public key. The private key was never written
anywhere and is not recoverable from these files; the keypair is a fixture, not a
credential. `public_key.pem` is a public fixture: the repository-root
`.gitignore` re-includes this exact path past its `*.pem` rule, and the private
half does not exist anywhere.

## What each fixture pins

| Fixture | Expected outcome | Exit | What it pins |
|---|---|---|---|
| `valid/` | `verified` | 0 | A gapless org-scope chain (two linked events) plus a signed run record verifies: signature, per-file SHA-256/size and re-derived chain all agree. The positive path an auditor depends on. |
| `tampered/` | `tampered` | 1 | The `run-record.json` bundle bytes were mutated AFTER signing, so its recomputed SHA-256 no longer matches the signed manifest. Pins that a post-signing byte change to a bundle file is detected as a contradiction (exit 1). |
| `outcome_not_verified/` | `outcome_not_verified` | 4 | A **truncated org-scope chain**: the oldest event was dropped, so the retained segment no longer starts at genesis and the re-derived chain honestly declares `valid=false`. The exporter signs that truthful verdict, so integrity (signature, files, chain re-derivation) is intact but the evidence the pack carries is not verified. Pins the `outcome_not_verified` vocabulary value and exit 4. |

`expected.json` records, per fixture, the expected outcome vocabulary value, the
expected process exit code, and the git commit the fixtures were generated from.

## Generation procedure (one-off; a maintenance action, not routine)

The fixtures were minted ONCE from a real `build_evidence_pack` and
`generate_keypair`, at the commit recorded in `expected.json`. To regenerate
deliberately, from `backend/`:

```
uv run --no-sync python tests/fixtures/evidence_packs/generate_fixtures.py <git-commit>
```

`<git-commit>` is the commit the packs are generated from (written into
`expected.json`); omit it to let the script read `git rev-parse HEAD`.

Re-running the script mints a **fresh** keypair and therefore produces
**different** pack bytes and a **different** `public_key.pem`. It does NOT
reproduce the committed fixtures byte-for-byte - that is the point of a frozen
artefact. `generate_fixtures.py` is a provenance record of exactly how the
current fixtures were produced; no test imports or runs it, so the current
exporter can never rebuild (and therefore never silently re-bless) the packs the
golden test verifies.

## Why `outcome_not_verified` is a truncated chain, not a tampered variant

The `outcome_not_verified` outcome is "integrity is intact, but the pack's signed
audit chain does not declare the evidence verified". A run-scope truncated pack
re-anchors its chain walk and keeps `valid=true` (so it reads `verified`, not
`outcome_not_verified`). Dropping the oldest event of an **org-scope** chain,
however, leaves a retained segment that does not start at genesis, so the
re-derived org chain honestly declares `valid=false` - which is exactly the
`outcome_not_verified` case. That pack is produced honestly by the real exporter
and is what the third fixture carries.
