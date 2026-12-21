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
- a generated pairwise covering array for the ports that share a run path,
  covering every interacting port pair without enumerating the full cross-product;
- live parity checks for the runtime and gateway seams; low-risk ports use
  (synthetic) reference wire fixtures and never claim live parity;
- negative-control checks for mutation runs, the import contract and redaction.

The matrix defines the cells. The cells' own execution proofs ship with their own
tickets. A meta-check rejects a matrix with a missing base cell, a missing swap
cell for a port, an incomplete pairwise covering array, a live parity claim for a
low-risk port, a missing negative-control kind, or a full cross-product job set.

## Regenerate and check

Run the drift check from the repository root:

```bash
uv run --project backend python scripts/generate_ci_cell_matrix.py
```

The check exits 0 only when the generated matrix passes the meta-check and the
committed generated block equals a fresh render of the definition. A hand-edited
cell, a missing marker, a malformed definition or manifest, or a meta-check
failure fails with exit 1. Regenerate the committed cells with:

```bash
uv run --project backend python scripts/generate_ci_cell_matrix.py --write
```

The same drift check and meta-check run in CI through the backend architecture
suite in `backend/tests/architecture/test_ci_cell_matrix.py` when backend files
change.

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
| live-parity-gateway | model_endpoint | gateway | Live parity check for the real second gateway endpoint binding against its live target. |

### Negative-control checks

| ID | Kind | Description |
| --- | --- | --- |
| negative-control-mutation | mutation_negative_controls | Mutation runs proving the conformance kit and guards fail when a defect is injected. |
| negative-control-import-contract | import_contract | Import-contract negative control proving a core module importing an adapter fails the boundary contract. |
| negative-control-redaction | redaction | Redaction negative controls proving seeded credentials fail the redaction checks. |

<!-- ci-cell-matrix:end -->
