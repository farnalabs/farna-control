# Real-image Helm rolling-roll rehearsal

This rehearsal is the Kubernetes proof that a real Farna Control release can roll while the API and workers are serving real work. It is the FAR-3339 complement to the Helm lifecycle test, which uses a stub application image, and to the Compose coexistence rehearsal, which keeps two application copies alive instead of exercising a Kubernetes Deployment roll.

## What it proves

`deploy/kind/real_roll_rehearsal.py` creates a throwaway kind cluster and installs:

- real Postgres 16 and Redis 8 deployments in the cluster;
- the real Helm chart with two backend replicas, `maxSurge: 1`, `maxUnavailable: 0`, a migration Job and a backend PDB;
- real backend, frontend and SAQ worker images;
- a local OpenAI-compatible stub model service. The pipeline calls this service and does not make paid model calls.

It seeds a schema, model backend, agent, pipeline, API key, a database probe row and an in-flight run. A request loop calls the backend Service while `helm upgrade` rolls from the previous release to the current checkout. During the roll it starts additional real runs. After the roll it completes every run through its one human gate, reconnects to the Service for durable run events, and reads the seeded data and API key again.

The harness writes `matrix.json`, `report.txt`, `commands.jsonl` and captured command output under the evidence directory. Credentials and tokens are redacted before evidence is written. The kind cluster is deleted in `finally` unless `--keep` is passed.

## Run it

From the repository root:

```sh
python3 deploy/kind/real_roll_rehearsal.py \
  --from-tag v0.4.10 \
  --evidence-dir /tmp/real-roll-evidence
```

The default target is `head`: the backend and frontend images are built from the checkout, loaded into kind, and used as release B. `--to-tag vX.Y.Z` uses a published image for release B instead. The previous release defaults to the newest stable git tag; pin it explicitly for a reproducible comparison.

The weekly workflow is `.github/workflows/real-roll-rehearsal.yml`. It also supports `workflow_dispatch`. The workflow is intentionally not a per-PR check because it builds a large backend image and runs a full kind cluster, but it fails when an assertion fails and uploads the evidence artifact on both success and failure.

## Observed baseline

The first successful run on `dev-1` used:

- FROM: `ghcr.io/farnalabs/farna-control/backend:v0.4.10` and matching frontend image;
- TO: checkout `6fbc852d` built as `farna-real-roll/backend:to` and `farna-real-roll/frontend:to`;
- cluster: `farna-real-roll-r8`;
- host: Linux `dev-1`;
- teardown: `deleted`.

Observed matrix:

| Assertion | Result | Evidence |
|---|---|---|
| Chart renders two replicas, maxSurge 1, maxUnavailable 0 and PDB | PASS | Static Helm render |
| Migration Job hook and real migration runner | PASS | Static Helm render |
| Release A real backend is ready through the Service | PASS | 2 ready replicas |
| Real stub-model run is in flight before the roll | PASS | 1 run parked at `awaiting_human` |
| Two new backend replicas and PDB after roll | PASS | 2 new-image pods, PDB present |
| Migration Job precedes first new backend pod | PASS | completion `2026-12-20T22:01:18Z`, first pod `2026-12-20T22:01:18Z` |
| Runs started during roll | PASS | 4 additional runs |
| In-flight runs complete exactly once | PASS | 5 runs completed, one review each |
| Events after reconnect | PASS | 5 events from the TO Service |
| Seeded data survives | PASS | pipeline, organisation, API key and probe row all readable |
| Service has zero 5xx | FAIL | 1,464 requests, 62 HTTP 503 responses |

The run recorded a `159.710s` interruption window and `13.730s` run handoff time. The 503s are not hidden or downgraded: they are the current HA defect this rehearsal is meant to expose. A clean run must make the zero-5xx assertion pass.

The FROM-side `v0.4.10` run-events endpoint returned HTTP 500 with `a database session was used outside an active transaction`. This is the known pre-FAR-3445 defect. The harness records it as `known_from_defects` and does not use the old endpoint failure to fail the candidate. The TO-side durable event replay is still required and passed in the baseline.

## Honest limits

- This rehearsal runs kind on the CI runner's Docker engine, not a production Kubernetes distribution or a multi-node cloud cluster.
- The local model service is a deterministic test double. It proves the product's real model-backend and pipeline path without proving an external provider's availability.
- The request loop uses the backend Service through a kind NodePort. It measures the observed Service interruption, but it does not prove a cloud load balancer's retry and connection-draining behaviour.
- A successful run is a point measurement. Repeat it over time and on the target Kubernetes distribution before making a deployment SLO claim.
- The current baseline fails zero-5xx. That is a finding, not a reason to weaken the assertion.

## Convergence with FAR-3150

PR #4480 was not merged when this harness was created, so this harness keeps its own report/evidence helpers rather than relying on an unmerged branch. Once the two changes are both on main, the report/evidence helpers and common assertion logic should be consolidated into the shared kind coexistence implementation while retaining this harness's real rolling-traffic and Service interruption checks.
