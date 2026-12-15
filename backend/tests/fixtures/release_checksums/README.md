# Release checksum fixture (FAR-3268)

A frozen, valid release-checksum set that `scripts/verify_release_checksums.sh`
must verify to exit 0. `backend/tests/unit/scripts/test_verify_release_checksums.py`
runs the shipped script against this directory, so a regression in the script
(a dropped check, a reordered trust decision, a wrong exit code) fails on a
committed artefact instead of on an auditor's machine.

| File | What it is |
|---|---|
| `artefact.bin`, `artefact-two.bin` | The "release artefacts" the checksum list covers. |
| `SHA256SUMS` | `sha256sum` output for both artefacts. |
| `SHA256SUMS.minisig` | The detached minisign signature over `SHA256SUMS`. |
| `minisign.pub` | The public key that signature verifies under. |

## The key is a throwaway, and never the release key

`minisign.pub` is the public half of a **disposable minisign2 (SLH-DSA) keypair
minted once to produce this fixture** (key id `B321D2A90B242FA4`). Its private
key was destroyed immediately after signing and is not in this repository or
anywhere else.

It is deliberately **not** `release/minisign.pub`: the release private key must
never be used to produce a test fixture, and a test that depends on the release
key would be unrunnable anywhere the key is absent.

The key is a minisign2 key on purpose. A minisign 2.x binary is required to
verify it and minisign 0.11/0.12 reject it, which is exactly the compatibility
boundary `docs/offline-verifiable-evidence.md` documents: this fixture therefore
also exercises the minisign2 signature format the real release uses, which a
keypair minted by whatever minisign happened to be installed could not.

## Do not edit these files

`SHA256SUMS.minisig` is a signature over the exact bytes of `SHA256SUMS`, which
in turn records the exact bytes of the two artefacts. Editing any of them
invalidates the set. `.gitattributes` in this directory marks them `-text` so git
never rewrites their line endings.
