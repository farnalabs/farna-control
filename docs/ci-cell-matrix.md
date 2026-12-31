# CI Cell Matrix

The conformance CI cell matrix is not a full cross-product adapter matrix. It is
generated from one declarative definition at
`backend/src/farna/ci_cell_matrix/matrix.yaml` and the single base end-to-end
cell named in the pinned version manifest at
`backend/src/farna/version_manifest/manifest.yaml`.

The matrix contains:

- one base end-to-end cell, named in the version manifest;
- one single-seam-swap cell per closed port, proving a port is swappable without
  a pipeline definition change and with an empty governance-envelope diff;
- the cell execution proof: the base cell and every single-seam-swap cell
  execute the identical committed reference pipeline definition at
  `backend/src/farna/ci_cell_matrix/pipeline_definition.yaml` unchanged. The
  definition names only closed port capabilities, never a binding, and the
  generated block records each cell's binding assignment, the unchanged pipeline
  definition digest, the governance-envelope digest, the canonical
  governance-envelope diff against the base cell and whether the definition
  matches the base cell. Each cell selects validated reference or alternate
  contract-reference bindings from the versioned conformance kit, so the base
  cell uses the reference binding for every port and a swap cell uses the
  alternate binding for exactly its one port. The alternate binding is a
  reference-derived contract-reference fixture: its manifest clones the
  reference manifest payload with a distinct adapter identity, digest and
  conformance-kit proof reference, and its adapter carries a distinct
  captured-wire fixture while reusing the reference capability set, governance
  events, provenance table, fault battery and edge battery. Each pipeline node
  is resolved through its selected binding's capability probe and binding
  decision, and the cell's canonical governance envelope preserves every used
  port's canonical envelope exactly, keyed by port in closed-port order without
  sorting, deduplicating or merging any field (the cell composition wrapper
  schema is `farna.cell-governance-envelope/1.0`; each port envelope keeps the
  canonical `farna.governance-envelope/1.0` schema). The canonical diff between the
  base cell and each swap cell is asserted empty and is recorded in the
  generated block. The only envelope normalization is supplied event-name order
  at envelope build time (canonical sorted event names, deterministic
  `<port>:event:<ordinal>` identifiers and a causal chain in that order); the
  diff compares every field exactly, so any real difference is reported as a
  path-qualified diagnostic. The cells use contract-reference fixtures and do
  not invoke a live adapter; the proof does not claim an independently
  implemented alternate adapter;
- a generated pairwise covering array for the ports that share a run path,
  covering every interacting port pair without enumerating the full cross-product;
- live parity checks for the runtime and gateway seams, with one real second
  binding per seam and recorded live parity execution results; low-risk ports use
  (synthetic) reference wire fixtures, record their deterministic replay results
  and never claim live parity;
- negative-control checks for mutation runs, the import contract and redaction.

A meta-check rejects a matrix with a missing base cell, a missing swap cell for a
port, an incomplete pairwise covering array, a live parity claim for a low-risk
port, a missing negative-control kind, or a full cross-product job set. The cell
execution proof additionally rejects a swap cell whose pipeline definition
digest, canonical governance-envelope diff or governance-envelope digest differs
from the base cell, whose binding swap moves no binding or moves a non-swapped
port, or whose cell is missing from the execution records.

The base and single-seam-swap cell executions are proved against the reference
and reference-derived alternate contract-reference fixtures. The live parity
checks record one real second binding for the runtime seam (the local-process
agent-runtime adapter executing each task in a real local subprocess) and one
for the gateway seam (the HTTP model-endpoint adapter issuing real HTTP requests
to an in-process loopback OpenAI-compatible model-endpoint target), each
exercised live for a canonical workload and compared with the contract-reference
canonical workload output, with a passing conformance-kit result. These live
targets are local (a local subprocess runtime and an in-process loopback HTTP
gateway); no external sandbox, model provider, network or credential is
exercised. The low-risk rules-projection, tracker and
source-host bindings record captured-wire fixture replay results using the
committed synthetic reference fixtures replayed through the real adapters and
connectors; no live provider call and no live parity is claimed for them. The
pairwise covering array cells and the negative-control execution cells remain
separate deliveries; this page does not claim them.

## Regenerate and check

Run the drift check from the repository root:

```bash
uv run --project backend python scripts/generate_ci_cell_matrix.py
```

The check exits 0 only when the generated matrix passes the meta-check with the
recorded live parity and captured-wire evidence, the cell execution proof
passes, and both the committed generated block and the committed live parity and
captured-wire evidence block equal fresh renders of the definition and executed
evidence. A hand-edited cell or evidence block, a missing marker, a malformed
definition or manifest, a meta-check or evidence failure, a cell execution proof
failure or a live parity claim for a low-risk port fails with exit 1. Regenerate
both committed blocks with:

```bash
uv run --project backend python scripts/generate_ci_cell_matrix.py --write
```

The same drift check, meta-check, live parity and captured-wire evidence check
and cell execution proof run in CI through the backend architecture suite in
`backend/tests/architecture/test_ci_cell_matrix.py` when backend files change,
and through the backend lint job's dedicated matrix check step on every pull
request.

## Generated cells

<!-- ci-cell-matrix:begin -->

### Base end-to-end cell

| ID | Stack | Packaging shape | Description |
| --- | --- | --- | --- |
| beta-reference-stack-base | python-uv-pytest | Linux amd64, Docker Engine, Compose v2, one host, one runner | Beta reference stack base end-to-end cell on the Linux amd64, Docker Engine, Compose v2, one host, one runner packaging shape and the python-uv-pytest stack; every port uses its reference binding. |

### Single-seam-swap cells

| ID | Swapped port | Description |
| --- | --- | --- |
| swap-agent_runtime | agent_runtime | Single-seam swap for the agent_runtime port: only this port moves to its alternate binding; the pipeline definition stays unchanged and the governance-envelope diff must be empty. |
| swap-model_endpoint | model_endpoint | Single-seam swap for the model_endpoint port: only this port moves to its alternate binding; the pipeline definition stays unchanged and the governance-envelope diff must be empty. |
| swap-execution_environment | execution_environment | Single-seam swap for the execution_environment port: only this port moves to its alternate binding; the pipeline definition stays unchanged and the governance-envelope diff must be empty. |
| swap-rules_projection | rules_projection | Single-seam swap for the rules_projection port: only this port moves to its alternate binding; the pipeline definition stays unchanged and the governance-envelope diff must be empty. |
| swap-policy_decision | policy_decision | Single-seam swap for the policy_decision port: only this port moves to its alternate binding; the pipeline definition stays unchanged and the governance-envelope diff must be empty. |
| swap-policy_enforcement | policy_enforcement | Single-seam swap for the policy_enforcement port: only this port moves to its alternate binding; the pipeline definition stays unchanged and the governance-envelope diff must be empty. |
| swap-tracker | tracker | Single-seam swap for the tracker port: only this port moves to its alternate binding; the pipeline definition stays unchanged and the governance-envelope diff must be empty. |
| swap-source_host | source_host | Single-seam swap for the source_host port: only this port moves to its alternate binding; the pipeline definition stays unchanged and the governance-envelope diff must be empty. |

### Cell execution proof

| Cell ID | Cell class | Binding assignment | Pipeline definition digest | Governance-envelope digest | Canonical governance-envelope diff | Definition unchanged |
| --- | --- | --- | --- | --- | --- | --- |
| beta-reference-stack-base | base | agent_runtime=reference; model_endpoint=reference; execution_environment=reference; rules_projection=reference; policy_decision=reference; policy_enforcement=reference; tracker=reference; source_host=reference | sha256:8880c63272f31eaaea0a04f4e23f2f49b292b0653d7a859466b2290a0222c60a | sha256:915c29952349ac19ad13c0835a3f0ca47d4cc2006c24dacc9f2a9f179c177d80 | baseline | baseline |
| swap-agent_runtime | single_seam_swap | agent_runtime=alternate; model_endpoint=reference; execution_environment=reference; rules_projection=reference; policy_decision=reference; policy_enforcement=reference; tracker=reference; source_host=reference | sha256:8880c63272f31eaaea0a04f4e23f2f49b292b0653d7a859466b2290a0222c60a | sha256:915c29952349ac19ad13c0835a3f0ca47d4cc2006c24dacc9f2a9f179c177d80 | empty (identical to beta-reference-stack-base) | yes (identical to beta-reference-stack-base) |
| swap-model_endpoint | single_seam_swap | agent_runtime=reference; model_endpoint=alternate; execution_environment=reference; rules_projection=reference; policy_decision=reference; policy_enforcement=reference; tracker=reference; source_host=reference | sha256:8880c63272f31eaaea0a04f4e23f2f49b292b0653d7a859466b2290a0222c60a | sha256:915c29952349ac19ad13c0835a3f0ca47d4cc2006c24dacc9f2a9f179c177d80 | empty (identical to beta-reference-stack-base) | yes (identical to beta-reference-stack-base) |
| swap-execution_environment | single_seam_swap | agent_runtime=reference; model_endpoint=reference; execution_environment=alternate; rules_projection=reference; policy_decision=reference; policy_enforcement=reference; tracker=reference; source_host=reference | sha256:8880c63272f31eaaea0a04f4e23f2f49b292b0653d7a859466b2290a0222c60a | sha256:915c29952349ac19ad13c0835a3f0ca47d4cc2006c24dacc9f2a9f179c177d80 | empty (identical to beta-reference-stack-base) | yes (identical to beta-reference-stack-base) |
| swap-rules_projection | single_seam_swap | agent_runtime=reference; model_endpoint=reference; execution_environment=reference; rules_projection=alternate; policy_decision=reference; policy_enforcement=reference; tracker=reference; source_host=reference | sha256:8880c63272f31eaaea0a04f4e23f2f49b292b0653d7a859466b2290a0222c60a | sha256:915c29952349ac19ad13c0835a3f0ca47d4cc2006c24dacc9f2a9f179c177d80 | empty (identical to beta-reference-stack-base) | yes (identical to beta-reference-stack-base) |
| swap-policy_decision | single_seam_swap | agent_runtime=reference; model_endpoint=reference; execution_environment=reference; rules_projection=reference; policy_decision=alternate; policy_enforcement=reference; tracker=reference; source_host=reference | sha256:8880c63272f31eaaea0a04f4e23f2f49b292b0653d7a859466b2290a0222c60a | sha256:915c29952349ac19ad13c0835a3f0ca47d4cc2006c24dacc9f2a9f179c177d80 | empty (identical to beta-reference-stack-base) | yes (identical to beta-reference-stack-base) |
| swap-policy_enforcement | single_seam_swap | agent_runtime=reference; model_endpoint=reference; execution_environment=reference; rules_projection=reference; policy_decision=reference; policy_enforcement=alternate; tracker=reference; source_host=reference | sha256:8880c63272f31eaaea0a04f4e23f2f49b292b0653d7a859466b2290a0222c60a | sha256:915c29952349ac19ad13c0835a3f0ca47d4cc2006c24dacc9f2a9f179c177d80 | empty (identical to beta-reference-stack-base) | yes (identical to beta-reference-stack-base) |
| swap-tracker | single_seam_swap | agent_runtime=reference; model_endpoint=reference; execution_environment=reference; rules_projection=reference; policy_decision=reference; policy_enforcement=reference; tracker=alternate; source_host=reference | sha256:8880c63272f31eaaea0a04f4e23f2f49b292b0653d7a859466b2290a0222c60a | sha256:915c29952349ac19ad13c0835a3f0ca47d4cc2006c24dacc9f2a9f179c177d80 | empty (identical to beta-reference-stack-base) | yes (identical to beta-reference-stack-base) |
| swap-source_host | single_seam_swap | agent_runtime=reference; model_endpoint=reference; execution_environment=reference; rules_projection=reference; policy_decision=reference; policy_enforcement=reference; tracker=reference; source_host=alternate | sha256:8880c63272f31eaaea0a04f4e23f2f49b292b0653d7a859466b2290a0222c60a | sha256:915c29952349ac19ad13c0835a3f0ca47d4cc2006c24dacc9f2a9f179c177d80 | empty (identical to beta-reference-stack-base) | yes (identical to beta-reference-stack-base) |

### Pairwise covering array

| ID | Alternate-binding ports | Assignment |
| --- | --- | --- |
| pairwise-01 | - | agent_runtime=reference; model_endpoint=reference; execution_environment=reference; rules_projection=reference; policy_decision=reference; policy_enforcement=reference; tracker=reference; source_host=reference |
| pairwise-02 | model_endpoint, execution_environment, rules_projection, policy_decision, policy_enforcement, tracker, source_host | agent_runtime=reference; model_endpoint=alternate; execution_environment=alternate; rules_projection=alternate; policy_decision=alternate; policy_enforcement=alternate; tracker=alternate; source_host=alternate |
| pairwise-03 | agent_runtime, execution_environment, policy_decision, tracker | agent_runtime=alternate; model_endpoint=reference; execution_environment=alternate; rules_projection=reference; policy_decision=alternate; policy_enforcement=reference; tracker=alternate; source_host=reference |
| pairwise-04 | agent_runtime, model_endpoint, rules_projection, policy_enforcement, source_host | agent_runtime=alternate; model_endpoint=alternate; execution_environment=reference; rules_projection=alternate; policy_decision=reference; policy_enforcement=alternate; tracker=reference; source_host=alternate |
| pairwise-05 | rules_projection, policy_decision, source_host | agent_runtime=reference; model_endpoint=reference; execution_environment=reference; rules_projection=alternate; policy_decision=alternate; policy_enforcement=reference; tracker=reference; source_host=alternate |
| pairwise-06 | model_endpoint | agent_runtime=reference; model_endpoint=alternate; execution_environment=reference; rules_projection=reference; policy_decision=reference; policy_enforcement=reference; tracker=reference; source_host=reference |
| pairwise-07 | policy_enforcement | agent_runtime=reference; model_endpoint=reference; execution_environment=reference; rules_projection=reference; policy_decision=reference; policy_enforcement=alternate; tracker=reference; source_host=reference |
| pairwise-08 | execution_environment | agent_runtime=reference; model_endpoint=reference; execution_environment=alternate; rules_projection=reference; policy_decision=reference; policy_enforcement=reference; tracker=reference; source_host=reference |

### Live parity checks

| ID | Port | Seam | Description |
| --- | --- | --- | --- |
| live-parity-runtime | agent_runtime | runtime | Live parity check for the real second runtime binding against its live target. |
| live-parity-gateway-direct-provider-endpoint | model_endpoint | gateway | Live parity check for the real direct-provider endpoint profile binding against its live target. |
| live-parity-gateway-external-gateway-endpoint | model_endpoint | gateway | Live parity check for the real external gateway endpoint profile binding against its live target. |

### Negative-control checks

| ID | Kind | Description |
| --- | --- | --- |
| negative-control-mutation | mutation_negative_controls | Mutation runs proving the conformance kit and guards fail when a defect is injected. |
| negative-control-import-contract | import_contract | Import-contract negative control proving a core module importing an adapter fails the boundary contract. |
| negative-control-redaction | redaction | Redaction negative controls proving seeded credentials fail the redaction checks. |

<!-- ci-cell-matrix:end -->

## Live parity and captured-wire evidence

<!-- ci-cell-matrix-live-parity:begin -->

### Live parity execution results

| Seam | Port | Reference binding | Second binding | Live target | Parity | Canonical diff | Response digest | Conformance kit |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| runtime | agent_runtime | contract-reference:agent_runtime (sha256:1c3ff8df48fc03f54562e64e52f3a6fc6ad6af1f38031c32f970d1a09e035a39) | local-process-runtime (sha256:b75393c48761ed50fe02cb68f437dfe8a0d3e07b69e2a3b291f00766528d30b3) | local_process_runtime | matched | empty | sha256:1935d4c1f88ff8be169ac34dfdd5ee2cc199d1764ae1c9d73453be7f6b83e1b7 | passed (sha256:2b405cee2d4b034c6e8fa29e199b08ec722bb60297441fa21de3c9c4bd51494b) |
| gateway | model_endpoint | contract-reference:model_endpoint (sha256:e14384f4c286d861bdcef1603aab7346e388d22b2594e18826bde7aadcae9495) | direct-provider-endpoint (sha256:a76434bf80d9cf2bf6bc0119dfd07c5aba153b110708d38a973e3875896a83cd) | loopback_http_model_endpoint | matched | empty | sha256:794b3f1cd4f69dab3e9c1cf57e7f3ae5134a8cae64ab52095b210378c217c524 | passed (sha256:336a8c69ee663bb7424add4d2999c5bd638b5c6e0b9b446897d98a5563269e5d) |
| gateway | model_endpoint | contract-reference:model_endpoint (sha256:e14384f4c286d861bdcef1603aab7346e388d22b2594e18826bde7aadcae9495) | external-gateway-endpoint (sha256:ecb7a02d374f55a6a2d64df1de69b20e6eab14b3a0d3b0609f8dafbd5abdaecf) | loopback_http_model_endpoint | matched | empty | sha256:794b3f1cd4f69dab3e9c1cf57e7f3ae5134a8cae64ab52095b210378c217c524 | passed (sha256:bad7b9342a350f9bcc0948ec357a27fda1ccfc9887ad6d017ef49a63612ea363) |

Limitations:

- runtime: The live target is the local-process runtime binding executing a real subprocess on the local host; no external sandbox, container or external network is exercised.
- gateway: The live target is a loopback HTTP model-endpoint service started in-process on 127.0.0.1 with an ephemeral port; no external model provider, external network or credential is exercised.
- gateway: The live target is a loopback HTTP model-endpoint service started in-process on 127.0.0.1 with an ephemeral port; no external model provider, external network or credential is exercised.

### Low-risk captured-wire fixture replay results

| Port | Binding | Fixtures | Replayed | Deterministic | Live parity claimed | Provenance | Results digest |
| --- | --- | --- | --- | --- | --- | --- | --- |
| rules_projection | python-workspace-rules | 5 | 5 | true | false | synthetic_reference_wire_fixture | sha256:e63e39662a508e71d0f305b572b0f599d251e265e693b49a11a2518e2fa5447e |
| tracker | linear | 5 | 5 | true | false | synthetic_reference_wire_fixture | sha256:2851bb8d953fdbeb1be7470b5377bf7dd5cf9aecbdc74842e25bb44443e7a6b8 |
| tracker | jira | 5 | 5 | true | false | synthetic_reference_wire_fixture | sha256:9052148fb51ebedff53080d2a562273196a6ef3966bb48ecee8767e19fb4c320 |
| source_host | github | 9 | 9 | true | false | synthetic_reference_wire_fixture | sha256:b7ab367e28d65f7684952a920fe98dc3cf6c5aed98b9e3d98bcdbcfbfb34111d |
| source_host | gitlab | 9 | 9 | true | false | synthetic_reference_wire_fixture | sha256:dd7ac945fdb013a2a0ade5c6315a15ebf99148e946a2df164259e2d6033fe5e7 |

The low-risk replays use explicitly synthetic reference wire fixtures replayed through the real adapters and connectors; no live provider call is made and no live parity is claimed.

<!-- ci-cell-matrix-live-parity:end -->
