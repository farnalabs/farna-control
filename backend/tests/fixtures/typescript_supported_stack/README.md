# TypeScript supported-stack proof fixture (STACK-05)

The proof cell `typescript-pnpm-vitest-base` is proved end to end by executing
the pinned TypeScript toolchain against a committed fixture repository and
recording the execution in `receipt.json`.

## Layout

```
typescript_supported_stack/
  fixture/                     a real small TypeScript repository pinned to the tuple
    package.json               packageManager pnpm@12.30.1, exact devDependencies
    pnpm-lock.yaml             exact resolved pins (TypeScript 6.0.2, vitest 5.1.2, eslint 10.17.0)
    tsconfig.json              TypeScript configuration
    vitest.config.ts           vitest configuration
    eslint.config.mjs          eslint flat config with typescript-eslint
    src/calculator.ts          TypeScript source
    src/calculator.test.ts     vitest test asserting the source behaviour
  receipt.json                 the recorded proof receipt (commands, exit codes, observations, provenance)
```

The fixture is a repository the repository probe can inspect and the toolchain
can run unchanged. It pins the exact tuple versions (`@typescript/typescript6`
6.0.2, pnpm 12.30.1, vitest 5.1.2, eslint 10.17.0) and declares the `typescript`
dependency and `tsconfig.json` the probe requires as TypeScript linkage.

## What the receipt records

`scripts/run_typescript_stack_proof.py` copies the fixture to an isolated
temporary directory and:

1. probes the fixture with the real repository probe for
   `typescript-pnpm-vitest`, requiring a pass with derived provenance for the
   discovered commands `pnpm install --frozen-lockfile`, `pnpm exec vitest run`
   and `pnpm exec eslint .` and observed evidence for the pnpm toolchain, TypeScript
   linkage, vitest and eslint markers;
2. executes those exact probe-discovered commands with the pinned pnpm
   12.30.1 and requires exit code 0 from each, plus an observed typecheck with
   the pinned TypeScript compiler (`pnpm exec tsc6 --noEmit`);
3. observes the installed package versions (`typescript` 6.0.2, `vitest` 5.1.2,
   `eslint` 10.17.0, `pnpm` 12.30.1) and Node 26, requiring them to match the
   manifest tuple versions and support window;
4. runs the shared reference-stack conformance kit (the same kit and bindings
   the Beta tuple uses) and records each port's conformance proof digest;
5. records every command with its exact command string, exit code, observed
   evidence and a derived provenance record naming the probe method, plus
   `unavailable` provenance records naming the two items this cell does not
   claim: the governed ticket-to-PR run (WIZ-05) and the TypeScript workspace
   rules projection (RULES-04).

`receipt.json` is minted by the real execution; the architecture test
`backend/tests/architecture/test_typescript_supported_stack.py` verifies the
receipt against the manifest, the committed fixture and a fresh probe, and
`test_typescript_supported_stack_live_proof_reproduces_receipt` re-executes the
proof and compares the result where the Node 26 toolchain is available.

## Regenerate and verify

Run from the repository root:

```bash
uv run --project backend --no-sync python scripts/run_typescript_stack_proof.py --verify
```

Verification is offline: it checks the receipt digest, fixture tree digest,
manifest tuple versions, probe block and conformance checks.

To regenerate the receipt after an intended fixture or tuple change (requires
Node 26 and pnpm 12.30.1, or npm so the script can install pinned pnpm):

```bash
uv run --project backend --no-sync python scripts/run_typescript_stack_proof.py --write
```

The script prints the new `receipt_digest`. Update the
`typescript-pnpm-vitest-base` proof-cell evidence in
`backend/src/farna/version_manifest/manifest.yaml` with that digest, then
regenerate `docs/version-manifest.md`:

```bash
uv run --project backend --no-sync python scripts/generate_version_manifest_tables.py --write
```

The receipt was minted on Node v26.14.0 with pnpm 12.30.1; a different Node 26
patch version changes the recorded `environment.node_version` and therefore the
receipt digest.
