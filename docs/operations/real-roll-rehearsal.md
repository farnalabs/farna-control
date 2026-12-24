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

## Known FROM-side readiness defect classification (FAR-3507)

Releases before FAR-3507 gated API readiness on the SAQ system worker: a `GET /healthz/ready` from a pre-fix pod could return HTTP 503 with a `saq_workers` check reporting `no live saq workers on queue(s) ['system']...` while the system worker was being replaced during the roll. FAR-3507 (merged in PR #4576) made the system queue advisory so new-code pods stay HTTP 200 and never 503 on it.

The rehearsal attributes such a 503 to the known FROM-side defect instead of counting it as a candidate failure only when ALL of these hold:

- it is a `GET /healthz/ready` HTTP 503;
- the JSON body is a readiness response with `status: unavailable`, `checks.saq_workers.status: unavailable`, the old `no live saq workers on queue(s) [...]` wording with the `(N consecutive probes)` suffix naming only system queue(s) (for example `system` or `staging-system`; a `(sibling read failed for [...])` problem is not classified), the FROM release's own `version`, and a `probe_host` that is one of the FROM backend pod names captured before the roll;
- the FROM release is in the explicit allowlist `KNOWN_FROM_SYSTEM_QUEUE_READINESS_DEFECT_VERSIONS` (currently `{"v0.4.10"}`); and
- the response arrived while FROM-image pods could still be serving: both the rollout-completion and last-FROM-pod-gone timestamps are known and the response precedes both (a missing bound fails closed).

Every matching response is recorded in `matrix.json` under `known_from_defects.system_queue_readiness_503` with its count, per-response body detail, `probe_host` and timing, and the FAR-3507 ticket reference. Any 503 on an API path, any connection error, and any 503 that does not satisfy every rule above still fails `service-zero-5xx` — including a matching body after the rollout completed, after the last FROM pod is gone, carrying another version, or reporting a `probe_host` that is not a captured FROM pod.

The allowlist is an explicit set rather than a semver "below the first fixed release" rule. FAR-3507 is merged on main but no release tag carrying it exists yet, so the first fixed release is unknown; a semver upper bound would silently mask a future release cut from an older line or any version that has not been verified. An unknown FROM version fails closed until it is added to the allowlist deliberately.

The current chart also gives the SAQ workers a `/healthz/worker` readiness probe that only images from FAR-3492 onward serve. When the FROM release is in `FROM_VERSIONS_WITHOUT_WORKER_READY_ENDPOINT` (currently `v0.4.10`), the FROM install values omit that worker probe so the pre-fix worker pods can become Ready; the candidate upgrade keeps the chart's default probe. After `kubectl rollout status` reports completion the harness records the roll-complete timestamp, then waits for the last FROM backend pod to disappear before the post-roll assertions read the settled two-replica state; both timestamps are recorded separately in `from_pod_timeline`.

## Recorded runs

### Current run (`real-roll-from-defect`, run-time head `e672a58`)

Recorded on `dev-1` at committed code revision `e672a58bc` with FROM `ghcr.io/farnalabs/farna-control/backend:v0.4.10` and matching frontend, TO `farna-real-roll/backend:to` (`head-e672a58`), cluster `farna-real-roll-5f65d348`, teardown `deleted`.

- Traffic: 570 requests, 0 HTTP 5xx, 0 connection errors, statuses `{"200": 570}`; `service-zero-5xx` PASS (at the verify snapshot: 507 requests, `known_from_defect_503=0`, `unclassified_5xx=0`, `connection_errors=0`).
- Roll timing: interruption window `0.000s`, run handoff `15.620s`; 5 runs (1 before the roll, 4 during the roll) all completed exactly once with one human-gate review each.
- Pod/rollout timeline: both FROM pods identified before the roll; last FROM pod gone `223.496s` after roll start, rollout marked complete `223.886s` after roll start (watch error `null`).
- `known_from_defects`: `events_endpoint_pre_roll` (HTTP 500, the known pre-FAR-3445 `v0.4.10` events transaction defect); no readiness 503s occurred in this run, so there is no `system_queue_readiness_503` entry.
- Matrix: every assertion PASS, `passed_expectations: true`, exit 0.

In this run the pre-fix FROM readiness 503 was not emitted: the `v0.4.10` FROM install omits the post-FAR-3492 worker probe it cannot answer, the candidate upgrade's worker readiness probe gates replacement of the old system worker until the new heartbeat is registered, and the FAR-3507 candidate never gates API readiness on that worker. The classification stays in force for a FROM pod that does emit the old 503 while it can still serve.

### Earlier baseline (commit `6fbc852d`)

The earlier recorded run used FROM `v0.4.10`, TO checkout `6fbc852d`, cluster `farna-real-roll-r8`, teardown `deleted`. It recorded 1,464 requests, 62 HTTP 503 responses, 0 connection errors, a `159.710s` interruption window and `13.730s` handoff. That traffic evidence shows the failing 5xx state the FAR-3507 and FAR-3492 fixes removed; the classification above exists so a remaining pre-fix FROM readiness 503 is attributed without masking candidate failures.

The FROM-side `v0.4.10` run-events endpoint returned HTTP 500 with `a database session was used outside an active transaction`. This is the known pre-FAR-3445 defect. The harness records it as `known_from_defects.events_endpoint_pre_roll` and does not use the old endpoint failure to fail the candidate. The TO-side durable event replay is still required and passed.

## Honest limits

- This rehearsal runs kind on the CI runner's Docker engine, not a production Kubernetes distribution or a multi-node cloud cluster.
- The local model service is a deterministic test double. It proves the product's real model-backend and pipeline path without proving an external provider's availability.
- The request loop uses the backend Service through a kind NodePort. It measures the observed Service interruption, but it does not prove a cloud load balancer's retry and connection-draining behaviour.
- A successful run is a point measurement. Repeat it over time and on the target Kubernetes distribution before making a deployment SLO claim.
- Classification only covers the exact pre-fix FROM readiness signature and arrival window; any unclassified 5xx, API 503 or connection error still fails `service-zero-5xx`.

## Convergence with FAR-3150

PR #4480 was not merged when this harness was created, so this harness keeps its own report/evidence helpers rather than relying on an unmerged branch. Once the two changes are both on main, the report/evidence helpers and common assertion logic should be consolidated into the shared kind coexistence implementation while retaining this harness's real rolling-traffic and Service interruption checks.
