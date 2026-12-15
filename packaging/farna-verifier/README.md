# farna-verifier

Verify a Farna Control evidence pack offline, on a machine that has Python and
nothing else. The distribution's only runtime dependency is `cryptography`; it
never installs or imports the Farna Control platform.

It ships the canonical verifier (`scripts/verify_evidence_pack.py` from the
[farnalabs/farna-control](https://github.com/farnalabs/farna-control)
repository) verbatim as `farna_verifier._verify`, so the installed command and
the standalone script are the same file.

## Install

```bash
pipx install farna-verifier
```

or run it without installing anything:

```bash
pipx run farna-verifier pack.json --public-key key.pem
uvx farna-verifier pack.json --public-key key.pem
```

## Use

```bash
farna-verifier pack.json --public-key key.pem
```

Add `--json` for the full per-check result as JSON.

`--self-check` prints the verifier's own facts (tool version, pack format, file
path and sha256, and by-hand digest commands) without inspecting a pack; pass
`--expect-digest` or `--checksums` to compare them.

Exit codes: `0` verified, `1` tampered, `2` unchecked (also a usage error),
`3` unsigned, `4` outcome not verified, `5` self-check failed, `6` self-check
compared nothing, `7` self-check errored.

The package version tracks the verifier's own `TOOL_VERSION` (currently `1.2.0`),
not the Farna Control product release version.

## The canonical script is the same file

If you would rather not install a distribution, download
`scripts/verify_evidence_pack.py` from the repository and run it with
`python verify_evidence_pack.py pack.json --public-key key.pem`. It is the same
source file this package ships, byte for byte; `sync_verify_script.py` is the
only thing that produces the shipped copy.

## Documentation

<https://farna.dev/control/docs/offline-verifiable-evidence>
