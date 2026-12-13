#!/usr/bin/env bash
# ============================================================================
# FAR-3132 - Helm chart lifecycle test in kind.
# ============================================================================
# The existing k8s conformance gate (k8s-conformance.yml) validates the runtime
# provider and runs `helm lint` for a chart change; it never INSTALLS or
# UPGRADES the chart. This script closes that gap. It is wired into
# .github/workflows/helm-lifecycle.yml and can be run locally:
#
#   scripts/helm-lifecycle-test.sh            # create cluster, test, delete
#   scripts/helm-lifecycle-test.sh --keep     # leave the cluster for debugging
#
# What it proves, in order:
#   1. `helm template` (no cluster): the migration Job is a pre-install AND
#      pre-upgrade hook (weight -10, before-hook-creation); its real default
#      command runs the product migration runner with lock_timeout /
#      statement_timeout; every workload sets FARNA_CONTROL_SKIP_BOOT_MIGRATION;
#      a PDB is ABSENT at one replica and PRESENT at two; saq-system uses
#      Recreate.
#   2. Fresh install in kind: the pre-install migration Job completes BEFORE the
#      backend pod is created (Helm runs the hook before the release resources).
#   3. Upgrade: the pre-upgrade migration Job completes before the workloads are
#      replaced.
#   4. Rollback: the release returns to the previous revision and becomes Ready.
#   5. Node drain completes (no one-replica PDB blocks eviction) and the
#      workloads recover.
#
# Images: the lifecycle test is hermetic and never pulls the real product
# images (heavy, GHCR-gated, and irrelevant to Helm mechanics). ONE tiny stub
# image (python:3.12-alpine + a 200-to-everything server) is built locally, tagged
# v1 and v2, and loaded into the node; every workload runs it on its own port and
# the migration Job runs a stub shell command. The REAL migration runner is
# asserted by the `helm template` checks in step 1.
#
# Upgrade image tags: for the upgrade we retag the stub image locally v1 -> v2
# and load both into the node, because no pair of published farna-control image
# tags is reachable in this hermetic test. The upgrade therefore changes the
# image tag (a real Deployment rollout) while the chart itself is unchanged -
# exactly what "upgrade the same chart with a changed image tag" means.
# ============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
CHART="${REPO_ROOT}/deploy/helm/farna-control"
OVERLAY="${CHART}/values.lifecycle-test.yaml"

RELEASE="farna-lifecycle"
NAMESPACE="farna-lifecycle"
CLUSTER="farna-lifecycle"

KEEP=0
if [[ "${1:-}" == "--keep" ]]; then
  KEEP=1
fi

log() { printf '\n[%s] %s\n' "$(date -u +%H:%M:%S)" "$*"; }
fail() { printf '\nFAILED: %s\n' "$*" >&2; exit 1; }

for tool in kind kubectl helm docker; do
  command -v "$tool" >/dev/null 2>&1 || fail "required tool '$tool' is not on PATH"
done

cleanup() {
  if [[ "$KEEP" -eq 1 ]]; then
    log "--keep set: leaving cluster '$CLUSTER' and namespace '$NAMESPACE' in place"
    return
  fi
  log "Deleting the kind cluster"
  kind delete cluster --name "$CLUSTER" >/dev/null 2>&1 || true
}
trap cleanup EXIT

# ============================================================================
# Step 1: static template assertions (no cluster required).
# ============================================================================
log "Step 1: helm template assertions"

render_overlay() {
  helm template "$RELEASE" "$CHART" -f "$OVERLAY"
}
render_real_runner() {
  helm template "$RELEASE" "$CHART" \
    --set backend.env.SECRET_KEY=test-secret-key \
    --set backend.env.FERNET_KEY=test-fernet-key \
    --set backend.admin.users="admin@example.com:test-password" \
    --set postgres.host=pg \
    --set postgres.password=test
}

OVERLAY_RENDER="$(render_overlay)"

# 1a. The Job is a pre-install + pre-upgrade hook with the right lifecycle.
grep -q 'helm.sh/hook": pre-install,pre-upgrade' <<<"$OVERLAY_RENDER" \
  || fail "the migration Job must be a pre-install,pre-upgrade hook"
grep -q 'helm.sh/hook-weight": "-10"' <<<"$OVERLAY_RENDER" \
  || fail "the migration Job must run before the workloads (hook-weight -10)"
grep -q 'helm.sh/hook-delete-policy".*before-hook-creation' <<<"$OVERLAY_RENDER" \
  || fail "the migration Job must use hook-delete-policy before-hook-creation"
grep -q 'kind: Job' <<<"$OVERLAY_RENDER" || fail "no migration Job was rendered"
# Note: `grep -c` returns non-zero when the count is 0 under `set -e`, so guard it.
[[ "$(grep -c 'app.kubernetes.io/component: migrate' <<<"$OVERLAY_RENDER")" -ge 1 ]] \
  || fail "the migration Job is not labelled component=migrate"

# 1b. The REAL default command runs the product migration runner with the
#     Postgres session bounds. (The overlay stubs the command for speed; the
#     real runner is what a production install uses.)
REAL_RENDER="$(render_real_runner)"
grep -q 'alembic upgrade heads' <<<"$REAL_RENDER" \
  || fail "the migration Job's default command must run 'alembic upgrade heads'"
grep -q 'python -m farna.db.bootstrap_role' <<<"$REAL_RENDER" \
  || fail "the migration Job's default command must bootstrap the DB roles first"
grep -q 'lock_timeout=' <<<"$REAL_RENDER" \
  || fail "the migration Job must apply PGOPTIONS lock_timeout"
grep -q 'statement_timeout=' <<<"$REAL_RENDER" \
  || fail "the migration Job must apply PGOPTIONS statement_timeout"
# The PRODUCTION default deletes the Job on success (hook-succeeded) so a
# fresh-install plaintext Job spec never lingers; the lifecycle overlay keeps it
# only so this script can read its completionTime (asserted below).
grep -q 'helm.sh/hook-delete-policy".*hook-succeeded' <<<"$REAL_RENDER" \
  || fail "production must delete the migration Job on success (hook-succeeded); the lifecycle overlay keeps it only for the ordering check"
# ...and on FAILURE (hook-failed): otherwise a failed fresh-install Job keeps the
# plaintext DB owner URL in its pod spec for a subject who can read jobs/pods but
# not secrets.
grep -q 'helm.sh/hook-delete-policy".*hook-failed' <<<"$REAL_RENDER" \
  || fail "production must delete the migration Job on failure (hook-failed) so a failed fresh-install plaintext Job spec does not linger"

# 1c. The workloads explicitly skip the boot migration.
SKIP_COUNT="$(grep -c 'FARNA_CONTROL_SKIP_BOOT_MIGRATION' <<<"$OVERLAY_RENDER")"
[[ "$SKIP_COUNT" -ge 3 ]] \
  || fail "expected the skip env on the backend + both workers, found ${SKIP_COUNT} occurrences"

# 1d. PDB is absent at one replica, present at two.
PDB_ONE="$(grep -c 'kind: PodDisruptionBudget' <<<"$OVERLAY_RENDER" || true)"
[[ "${PDB_ONE:-0}" -eq 0 ]] || fail "a PodDisruptionBudget must NOT render at one replica (it would block every node drain); found ${PDB_ONE}"
TWO_RENDER="$(helm template "$RELEASE" "$CHART" -f "$OVERLAY" --set backend.replicaCount=2)"
PDB_TWO="$(grep -c 'kind: PodDisruptionBudget' <<<"$TWO_RENDER" || true)"
[[ "${PDB_TWO:-0}" -ge 1 ]] || fail "a PodDisruptionBudget must render at two replicas; found ${PDB_TWO}"

# 1e. saq-system uses Recreate (single-writer).
grep -q 'type: Recreate' <<<"$OVERLAY_RENDER" \
  || fail "saq-system must use the Recreate strategy (single-writer guarantee)"

# 1f. Per-workload drain settings: backend 60s, frontend 30s, both workers 180s
#     (above the 90s SAQ shutdown ceiling + handback). preStop on backend +
#     frontend; minReadySeconds on backend + frontend.
for want in "terminationGracePeriodSeconds: 60" "terminationGracePeriodSeconds: 30" "terminationGracePeriodSeconds: 180"; do
  grep -q "$want" <<<"$OVERLAY_RENDER" || fail "expected pod-level '$want' in the render"
done
[[ "$(grep -c 'terminationGracePeriodSeconds: 180' <<<"$OVERLAY_RENDER")" -ge 2 ]] \
  || fail "both SAQ workers must carry a 180s grace (above the SAQ shutdown ceiling)"
[[ "$(grep -c 'preStop:' <<<"$OVERLAY_RENDER")" -ge 2 ]] \
  || fail "backend and frontend must carry a preStop hook"
grep -q 'minReadySeconds:' <<<"$OVERLAY_RENDER" \
  || fail "backend/frontend must carry minReadySeconds"

log "Step 1 passed: Job hooks, real runner, skip env, conditional PDB, Recreate, drain settings"

# ============================================================================
# Step 2: fresh install.
# ============================================================================
log "Step 2: create a 2-node kind cluster"
kind delete cluster --name "$CLUSTER" >/dev/null 2>&1 || true
KIND_CONFIG="$(mktemp)"
cat >"$KIND_CONFIG" <<'EOF'
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
nodes:
  - role: control-plane
  - role: worker
EOF
START_TS=$SECONDS
kind create cluster --name "$CLUSTER" --config "$KIND_CONFIG" --wait 180s
kubectl wait --for=condition=Ready nodes --all --timeout=120s
# Make BOTH nodes schedulable so a drain of one can reschedule its pods onto
# the other. kind may or may not taint its control-plane with NoSchedule; the
# removal is a harmless no-op when the taint is absent.
kubectl taint nodes --all node-role.kubernetes.io/control-plane:NoSchedule- 2>/dev/null || true
rm -f "$KIND_CONFIG"
log "cluster ready in $((SECONDS - START_TS))s"

log "Build ONE tiny hermetic stub image and load two tags into the node"
# A locally BUILT single-platform image loads cleanly into kind, unlike a
# re-tagged multi-arch pull (which can fail on the second node with a missing
# content digest). The stub answers 200 to every GET, so every readiness probe
# passes; the migration run overrides its command to a shell that exits. v1 and
# v2 differ by a label so the upgrade is a genuine image change.
BUILD_DIR="$(mktemp -d)"
cat >"$BUILD_DIR/serve.py" <<'PY'
import http.server
import signal
import socketserver
import sys

port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000


# Exit promptly on SIGTERM. As PID 1 a process IGNORES a default-action SIGTERM,
# which would make every pod wait out its full terminationGracePeriodSeconds and
# turn the drain into a timeout. A real uvicorn/SAQ container installs its own
# handler; the stub mimics that so the lifecycle test measures the CHART, not the
# stub's PID-1 signal behaviour.
def _terminate(*_args):
    sys.exit(0)


signal.signal(signal.SIGTERM, _terminate)
signal.signal(signal.SIGINT, _terminate)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 - http.server interface
        body = b"ok"
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # silence per-request noise
        pass


socketserver.TCPServer.allow_reuse_address = True
with socketserver.ThreadingTCPServer(("0.0.0.0", port), Handler) as server:
    server.serve_forever()
PY
cat >"$BUILD_DIR/Dockerfile" <<'DOCKER'
FROM python:3.12-alpine
ARG REVISION=v1
LABEL lifecycle.revision=$REVISION
COPY serve.py /stub/serve.py
CMD ["python", "/stub/serve.py", "8000"]
DOCKER
docker build --platform linux/amd64 --provenance=false --sbom=false --build-arg REVISION=v1 -t farna-lifecycle/stub:v1 "$BUILD_DIR" >/dev/null
docker build --platform linux/amd64 --provenance=false --sbom=false --build-arg REVISION=v2 -t farna-lifecycle/stub:v2 "$BUILD_DIR" >/dev/null
rm -rf "$BUILD_DIR"
kind load docker-image farna-lifecycle/stub:v1 farna-lifecycle/stub:v2 --name "$CLUSTER" >/dev/null

log "Step 2: helm install (fresh install through the pre-install Job)"
INSTALL_TS=$SECONDS
helm install "$RELEASE" "$CHART" -f "$OVERLAY" -n "$NAMESPACE" --create-namespace --wait --timeout 6m
log "install completed in $((SECONDS - INSTALL_TS))s"

MIGRATE_JOB="$(kubectl -n "$NAMESPACE" get job -l app.kubernetes.io/component=migrate -o jsonpath='{.items[0].metadata.name}')"
[[ -n "$MIGRATE_JOB" ]] || fail "the pre-install migration Job was not created"
kubectl -n "$NAMESPACE" wait --for=condition=complete "job/${MIGRATE_JOB}" --timeout=120s

JOB_DONE="$(kubectl -n "$NAMESPACE" get job "$MIGRATE_JOB" -o jsonpath='{.status.completionTime}')"
BACKEND_POD_CREATED="$(kubectl -n "$NAMESPACE" get pods -l app.kubernetes.io/component=backend --sort-by=.metadata.creationTimestamp -o jsonpath='{.items[-1:].metadata.creationTimestamp}')"
[[ -n "$JOB_DONE" && -n "$BACKEND_POD_CREATED" ]] || fail "could not read the Job completion / pod creation timestamps"
JOB_DONE_EPOCH="$(date -u -d "$JOB_DONE" +%s)"
POD_CREATED_EPOCH="$(date -u -d "$BACKEND_POD_CREATED" +%s)"
log "pre-install Job completed ${JOB_DONE}; first backend pod created ${BACKEND_POD_CREATED}"
[[ "$JOB_DONE_EPOCH" -le "$POD_CREATED_EPOCH" ]] \
  || fail "the migration Job completed AFTER the backend pod was created - the fresh install did not go through the pre-install hook ($JOB_DONE > $BACKEND_POD_CREATED)"

# The workloads must be Ready and must NOT have migrated: the stub never runs
# alembic, and the chart set the skip env, which we assert is present on the pod.
kubectl -n "$NAMESPACE" get pods
SKIP_ON_POD="$(kubectl -n "$NAMESPACE" get deploy -l app.kubernetes.io/component=backend -o jsonpath='{.items[0].spec.template.spec.containers[0].env[?(@.name=="FARNA_CONTROL_SKIP_BOOT_MIGRATION")].value}')"
[[ "$SKIP_ON_POD" == "1" ]] || fail "the backend deployment must set FARNA_CONTROL_SKIP_BOOT_MIGRATION=1; got '${SKIP_ON_POD}'"
log "Step 2 passed: fresh install through the pre-install Job, workloads Ready, skip env set"

# ============================================================================
# Step 3: upgrade (changed image tag -> real rollout, pre-upgrade Job first).
# ============================================================================
log "Step 3: helm upgrade (image tag v1 -> v2)"
PODS_BEFORE="$(kubectl -n "$NAMESPACE" get pods -l app.kubernetes.io/component=backend -o jsonpath='{.items[0].metadata.creationTimestamp}')"
UPGRADE_TS=$SECONDS
helm upgrade "$RELEASE" "$CHART" -f "$OVERLAY" -n "$NAMESPACE" \
  --set backend.image.tag=v2 \
  --set saqRunner.image.tag=v2 \
  --set saqSystem.image.tag=v2 \
  --wait --timeout 6m
log "upgrade completed in $((SECONDS - UPGRADE_TS))s"

MIGRATE_JOB_2="$(kubectl -n "$NAMESPACE" get job -l app.kubernetes.io/component=migrate -o jsonpath='{.items[0].metadata.name}')"
kubectl -n "$NAMESPACE" wait --for=condition=complete "job/${MIGRATE_JOB_2}" --timeout=120s
UPGRADE_JOB_DONE="$(kubectl -n "$NAMESPACE" get job "$MIGRATE_JOB_2" -o jsonpath='{.status.completionTime}')"
BACKEND_POD_AFTER="$(kubectl -n "$NAMESPACE" get pods -l app.kubernetes.io/component=backend --sort-by=.metadata.creationTimestamp -o jsonpath='{.items[-1:].metadata.creationTimestamp}')"
UPGRADE_JOB_EPOCH="$(date -u -d "$UPGRADE_JOB_DONE" +%s)"
POD_AFTER_EPOCH="$(date -u -d "$BACKEND_POD_AFTER" +%s)"
log "pre-upgrade Job completed ${UPGRADE_JOB_DONE}; replacement backend pod created ${BACKEND_POD_AFTER}"
[[ "$POD_AFTER_EPOCH" -gt "$(date -u -d "$PODS_BEFORE" +%s)" ]] \
  || fail "the backend pod was not replaced by the upgrade (created ${BACKEND_POD_AFTER}, before ${PODS_BEFORE})"
[[ "$UPGRADE_JOB_EPOCH" -le "$POD_AFTER_EPOCH" ]] \
  || fail "the pre-upgrade Job completed AFTER the replacement pod was created - the workloads rolled before the migration ($UPGRADE_JOB_DONE > $BACKEND_POD_AFTER)"

IMAGE_TAG_NOW="$(kubectl -n "$NAMESPACE" get deploy -l app.kubernetes.io/component=backend -o jsonpath='{.items[0].spec.template.spec.containers[0].image}')"
[[ "$IMAGE_TAG_NOW" == *":v2" ]] || fail "the backend image was not updated to :v2 (got '${IMAGE_TAG_NOW}')"
log "Step 3 passed: upgrade ran the pre-upgrade Job before the workloads rolled, image is now :v2"

# ============================================================================
# Step 4: rollback.
# ============================================================================
log "Step 4: helm rollback to revision 1"
ROLLBACK_TS=$SECONDS
helm rollback "$RELEASE" 1 -n "$NAMESPACE" --wait --timeout 6m
log "rollback completed in $((SECONDS - ROLLBACK_TS))s"
IMAGE_TAG_ROLLBACK="$(kubectl -n "$NAMESPACE" get deploy -l app.kubernetes.io/component=backend -o jsonpath='{.items[0].spec.template.spec.containers[0].image}')"
[[ "$IMAGE_TAG_ROLLBACK" == *":v1" ]] || fail "rollback did not restore the backend image to :v1 (got '${IMAGE_TAG_ROLLBACK}')"
log "Step 4 passed: rollback restored revision 1 and the workloads are Ready"

# ============================================================================
# Step 5: node drain.
# ============================================================================
log "Step 5: drain the node hosting the backend pod"
DRAIN_NODE="$(kubectl -n "$NAMESPACE" get pod -l app.kubernetes.io/component=backend --sort-by=.metadata.creationTimestamp -o jsonpath='{.items[-1:].spec.nodeName}')"
[[ -n "$DRAIN_NODE" ]] || fail "could not determine the backend pod's node"
log "draining node '${DRAIN_NODE}' (no one-replica PDB should block it)"
DRAIN_TS=$SECONDS
if ! kubectl drain "$DRAIN_NODE" --ignore-daemonsets --delete-emptydir-data --timeout=180s; then
  fail "kubectl drain did not complete - a disruptive PDB or an unmanaged pod blocked it"
fi
log "drain completed in $((SECONDS - DRAIN_TS))s"
kubectl uncordon "$DRAIN_NODE"
# Recovery: the workloads must reschedule and become Ready again.
kubectl -n "$NAMESPACE" wait --for=condition=available deploy --all --timeout=300s
log "Step 5 passed: node drain completed and the workloads recovered"

log "ALL CHART LIFECYCLE CHECKS PASSED"
