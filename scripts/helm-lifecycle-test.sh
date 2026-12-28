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
#      statement_timeout, and (FAR-2675) takes the pre-upgrade snapshot before
#      Alembic; every workload sets FARNA_CONTROL_SKIP_BOOT_MIGRATION; a PDB is
#      ABSENT at one replica and PRESENT at two; both the backend and saq-system
#      roll with maxSurge 1 / maxUnavailable 0 (FAR-3338: saq-system is no
#      longer a Recreate singleton; the default chart runs two system workers);
#      the evidence signing key is a real Ed25519 Secret (resource-policy keep,
#      read-only mount, existingSecret / mint:false arms); the snapshot PVC
#      renders with resource-policy keep and the Job mounts the claim on upgrade.
#   2. Fresh install in kind: the pre-install migration Job completes BEFORE the
#      backend pod is created; the backend reads the shared evidence Secret
#      read-only with a restrictive mode and the same key bytes; the migration
#      Job wrote to the separately-mounted snapshot claim (uid 1000 / fsGroup).
#   3. Upgrade: the pre-upgrade migration Job mounts the snapshot claim and
#      completes before the workloads are replaced, and the evidence signing key
#      is byte-identical (hash unchanged).
#   4. Rollback: the release returns to the previous revision, becomes Ready, the
#      evidence signing key is unchanged, and the pre-created snapshot claim
#      survives with its file intact (the default chart claim's keep policy is
#      asserted by the helm-template check in step 1).
#   5. Node drain completes (no one-replica PDB blocks eviction) and the
#      workloads recover.
#   6. The evidence Secret mounts and reads identically on BOTH nodes - the
#      property the ReadWriteOnce PVC could not provide.
#   7. A two-replica roll (backend AND saq-system 1 -> 2 replicas, v1 -> v2)
#      with a live request loop against the backend Service: zero connection
#      errors, zero 5xx, one migration, a PDB for each workload that permits a
#      drain, two ready saq-system pods (stub images — chart mechanics only,
#      not SAQ cron concurrency), and the key unchanged throughout.
#   8. A missing key on upgrade FAILS rather than minting a new identity.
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

# The generated evidence signing key Secret name, resolved from the live cluster
# after install. Set in step 2.
EVIDENCE_SECRET=""

# Single definition for the first-item-name jsonpath used by every list lookup
# (keeps the literal defined once instead of duplicated five times).
FIRST_ITEM_NAME_JSONPATH='{.items[0].metadata.name}'

# Print ONLY a hash of the key (never the key). The base64 data field and the
# decoded PEM both hash identically across a rollout iff the identity is stable.
evidence_key_b64() { kubectl -n "$NAMESPACE" get secret "$EVIDENCE_SECRET" -o jsonpath='{.data.evidence-signing-key\.pem}'; }
evidence_key_hash() { evidence_key_b64 | base64 -d | sha256sum | awk '{print $1}'; }

# FAR-2675: prove the snapshot claim holds the file the migration Job wrote,
# readable by the same uid/fsGroup the Job runs as (1000). A one-off probe pod
# avoids depending on the completed Job pod still being present.
probe_snapshot_file() {
  local name="$1"
  kubectl -n "$NAMESPACE" delete pod "$name" --ignore-not-found >/dev/null 2>&1 || true
  cat <<POD | kubectl -n "$NAMESPACE" apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata:
  name: ${name}
spec:
  restartPolicy: Never
  securityContext:
    runAsNonRoot: true
    runAsUser: 1000
    runAsGroup: 1000
    fsGroup: 1000
  containers:
    - name: probe
      image: farna-lifecycle/stub:v1
      imagePullPolicy: IfNotPresent
      command: ["python", "-c", "import os; p='/backups/pre-upgrade-dump-kind-proof/database.sql'; assert os.path.getsize(p) > 0; print('snapshot-ok')"]
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities:
          drop: ["ALL"]
      volumeMounts:
        - name: snapshots
          mountPath: /backups
          readOnly: true
  volumes:
    - name: snapshots
      persistentVolumeClaim:
        claimName: farna-lifecycle-snapshots
POD
  kubectl -n "$NAMESPACE" wait --for=jsonpath='{.status.phase}'=Succeeded "pod/${name}" --timeout=120s \
    || { kubectl -n "$NAMESPACE" describe pod "$name" || true; fail "the snapshot probe ${name} did not succeed"; }
  kubectl -n "$NAMESPACE" logs "$name" | grep -q 'snapshot-ok' \
    || fail "the migration Job's snapshot file is missing from the snapshot claim (${name})"
}

for tool in kind kubectl helm docker openssl; do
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

# Replicas for one Deployment component in a rendered chart.
component_replicas() {
  local comp="$1" doc="$2"
  awk -v comp="app.kubernetes.io/component: $comp" '
    /^kind: / {in_dep = ($0 == "kind: Deployment"); matched = 0}
    in_dep && index($0, comp) {matched = 1}
    in_dep && matched && /^  replicas: / {print $2; exit}
  ' <<<"$doc"
}

# Whether a rendered chart contains a PodDisruptionBudget for one component.
has_pdb_for() {
  local comp="$1" doc="$2"
  awk -v comp="app.kubernetes.io/component: $comp" '
    /^kind: / {in_pdb = ($0 == "kind: PodDisruptionBudget")}
    in_pdb && index($0, comp) {found = 1}
    END {exit (found ? 0 : 1)}
  ' <<<"$doc"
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

# 1d. PDB is absent at one replica, present at two. The overlay pins every
#     workload to one replica for this base render; TWO_RENDER raises both the
#     backend and saq-system to two (FAR-3338), so each gets a PDB.
PDB_ONE="$(grep -c 'kind: PodDisruptionBudget' <<<"$OVERLAY_RENDER" || true)"
[[ "${PDB_ONE:-0}" -eq 0 ]] || fail "a PodDisruptionBudget must NOT render at one replica (it would block every node drain); found ${PDB_ONE}"
TWO_RENDER="$(helm template "$RELEASE" "$CHART" -f "$OVERLAY" --set backend.replicaCount=2 --set saqSystem.replicaCount=2)"
PDB_TWO="$(grep -c 'kind: PodDisruptionBudget' <<<"$TWO_RENDER" || true)"
[[ "${PDB_TWO:-0}" -ge 2 ]] || fail "a PodDisruptionBudget must render for backend and saq-system at two replicas; found ${PDB_TWO}"
has_pdb_for backend "$TWO_RENDER" || fail "no backend PodDisruptionBudget rendered at two replicas"
has_pdb_for saq-system "$TWO_RENDER" || fail "no saq-system PodDisruptionBudget rendered at two replicas"

# 1e. FAR-3338: saq-system is no longer a Recreate singleton. The default
#     replica count of two is deferred topology design evidence (PKG-10), not a
#     Beta or v1 supported topology; it rolls maxSurge 1 / maxUnavailable 0 so a
#     replacement system worker pod is registered before the old one exits, and
#     the Recreate strategy must be gone.
if grep -q 'type: Recreate' <<<"$OVERLAY_RENDER"; then
  fail "saq-system must not use the Recreate strategy (FAR-3338 default pod count)"
fi
[[ "$(component_replicas saq-system "$REAL_RENDER")" == "2" ]] \
  || fail "the default chart values must run two saq-system pods (got $(component_replicas saq-system "$REAL_RENDER"))"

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

# 1g. FAR-3133: the evidence signing key is a shared Secret, not a per-node RWO
#     PVC. The default install generates it once (a real Ed25519 key), keeps it
#     across uninstall, mounts it read-only; an operator Secret is referenced
#     instead of generated; mint:false mounts nothing.
[[ "$(grep -c 'component: evidence-signing-key' <<<"$OVERLAY_RENDER")" -ge 1 ]] \
  || fail "the chart must render the evidence-signing-key Secret"
grep -q 'helm.sh/resource-policy: keep' <<<"$OVERLAY_RENDER" \
  || fail "the evidence signing key Secret must carry helm.sh/resource-policy: keep"
grep -q 'evidence-signing-key.pem:' <<<"$OVERLAY_RENDER" \
  || fail "the evidence signing key Secret must carry the evidence-signing-key.pem key"
grep -q 'defaultMode: 0440' <<<"$OVERLAY_RENDER" \
  || fail "the evidence key volume must mount with a restrictive defaultMode (0440)"
grep -q 'mountPath: /var/lib/farna/evidence' <<<"$OVERLAY_RENDER" \
  || fail "the backend must mount the key at /var/lib/farna/evidence"
# The evidence-key mount must be readOnly: true (the pod never writes the key).
awk '/name: evidence-key/{f=1} f&&/readOnly: true/{found=1} END{exit !found}' <<<"$OVERLAY_RENDER" \
  || fail "the evidence key mount must be readOnly: true"
# A random string could not sign; the rendered key must be a real Ed25519 key.
OVERLAY_KEY_B64="$(sed -n 's/^  evidence-signing-key\.pem: "\(.*\)"$/\1/p' <<<"$OVERLAY_RENDER" | head -1)"
[[ -n "$OVERLAY_KEY_B64" ]] || fail "could not read the generated evidence key from the render"
printf '%s' "$OVERLAY_KEY_B64" | base64 -d | openssl pkey -noout 2>/dev/null \
  || fail "the generated evidence signing key is not a valid private key"
OVERLAY_PUB_PREFIX="$(printf '%s' "$OVERLAY_KEY_B64" | base64 -d | openssl pkey -pubout -outform DER 2>/dev/null | od -An -tx1 | tr -d ' \n' | cut -c1-24)"
[[ "$OVERLAY_PUB_PREFIX" == 302a300506032b6570032100 ]] \
  || fail "the generated evidence signing key is not Ed25519 (SPKI prefix '${OVERLAY_PUB_PREFIX}')"
# An operator Secret is mounted instead of a chart-generated one.
OP_RENDER="$(helm template "$RELEASE" "$CHART" -f "$OVERLAY" --set evidenceSigningKey.existingSecret=operator-evidence-key)"
[[ "$(grep -c 'component: evidence-signing-key' <<<"$OP_RENDER" || true)" -eq 0 ]] \
  || fail "with existingSecret set the chart must not generate an evidence key Secret"
grep -q 'secretName: operator-evidence-key' <<<"$OP_RENDER" \
  || fail "with existingSecret set the backend must mount that Secret"
# mint:false mounts nothing.
OFF_RENDER="$(helm template "$RELEASE" "$CHART" -f "$OVERLAY" --set evidenceSigningKey.mint=false)"
[[ "$(grep -c 'name: evidence-key' <<<"$OFF_RENDER" || true)" -eq 0 ]] \
  || fail "with evidenceSigningKey.mint=false no evidence-key volume must be rendered"

# 1h. FAR-3133 / FAR-3338: both backend and saq-system roll with maxSurge 1 /
#     maxUnavailable 0 (always a ready pod), and the PDB keeps one replica
#     serving (minAvailable 1, so a drain may evict one). The default values run
#     two replicas of each.
[[ "$(component_replicas backend "$REAL_RENDER")" == "2" ]] \
  || fail "the default values must run two backend replicas"
[[ "$(component_replicas saq-system "$REAL_RENDER")" == "2" ]] \
  || fail "the default values must run two saq-system replicas"
[[ "$(grep -c 'maxSurge: 1' <<<"$TWO_RENDER" || true)" -ge 2 ]] \
  || fail "backend and saq-system must both roll with maxSurge 1"
[[ "$(grep -c 'maxUnavailable: 0' <<<"$TWO_RENDER" || true)" -ge 2 ]] \
  || fail "backend and saq-system must both roll with maxUnavailable 0"
grep -q 'minAvailable: 1' <<<"$TWO_RENDER" || fail "the two-pod PDB must permit at most one disruption (minAvailable 1)"

# 1i. FAR-2675: pre-upgrade snapshot claim + Job wiring.
grep -q 'kind: PersistentVolumeClaim' <<<"$REAL_RENDER" \
  || fail "the default chart must render the pre-upgrade snapshot PersistentVolumeClaim"
grep -q 'name: farna-lifecycle-farna-control-snapshots' <<<"$REAL_RENDER" \
  || fail "the default snapshot PVC must be named <fullname>-snapshots"
grep -q 'helm.sh/resource-policy": keep' <<<"$REAL_RENDER" \
  || fail "the snapshot PVC must carry helm.sh/resource-policy: keep"
grep -Eq '"helm.sh/hook": pre-install[[:space:]]*$' <<<"$REAL_RENDER" \
  || fail "the snapshot PVC must be created by a pre-install hook (not pre-upgrade)"
grep -q 'python -m farna.launcher.upgrade' <<<"$REAL_RENDER" \
  || fail "the migration Job's default command must invoke the snapshot helper"
grep -q -- '--skip-if-pristine' <<<"$REAL_RENDER" \
  || fail "the migration Job's snapshot invocation must pass --skip-if-pristine"
grep -q 'FARNA_CONTROL_SNAPSHOT_DIR' <<<"$OVERLAY_RENDER" \
  || fail "the migration Job must set FARNA_CONTROL_SNAPSHOT_DIR when the snapshot claim is mounted"
grep -q 'claimName: "farna-lifecycle-snapshots"' <<<"$OVERLAY_RENDER" \
  || fail "the migration Job must mount the configured snapshot claim"
for comp in backend frontend saq-runner saq-system; do
  if grep -q 'FARNA_CONTROL_SNAPSHOT_DIR' <<<"$(helm template "$RELEASE" "$CHART" -f "$OVERLAY" --show-only "templates/${comp}-deployment.yaml")"; then
    fail "the ${comp} workload must not set FARNA_CONTROL_SNAPSHOT_DIR (the Job is the only snapshot taker)"
  fi
done
SNAP_LINE="$(grep -n 'python -m farna.launcher.upgrade' <<<"$REAL_RENDER" | head -1 | cut -d: -f1)"
AHEAD_LINE="$(grep -n 'ALIGNMENT_STATE.*= "ahead"' <<<"$REAL_RENDER" | head -1 | cut -d: -f1)"
ALEMBIC_LINE="$(grep -n 'alembic upgrade heads' <<<"$REAL_RENDER" | awk -F: -v s="${SNAP_LINE:-0}" '$1 > s {print $1; exit}')"
[[ -n "$SNAP_LINE" && -n "$AHEAD_LINE" && -n "$ALEMBIC_LINE" ]] \
  || fail "could not locate the ahead check, snapshot call or alembic step in the rendered Job command"
[[ "$AHEAD_LINE" -lt "$SNAP_LINE" && "$SNAP_LINE" -lt "$ALEMBIC_LINE" ]] \
  || fail "the Job must check the database-ahead state first, then snapshot, then migrate (ahead=${AHEAD_LINE}, snapshot=${SNAP_LINE}, alembic=${ALEMBIC_LINE})"

log "Step 1 passed: Job hooks, real runner, snapshot wiring, skip env, conditional PDB, saq-system rolling strategy, drain settings, shared evidence Secret, maxSurge 1"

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
# The lifecycle overlay uses a pre-created snapshot claim so the pre-install
# migration Job can mount it on this first install (the chart's own claim is a
# pre-install hook in the default chart; see the chart README). Create the
# namespace and claim before Helm starts the hook.
kubectl create namespace "$NAMESPACE" >/dev/null 2>&1 || true
cat <<'PVC' | kubectl -n "$NAMESPACE" apply -f - >/dev/null
apiVersion: v1
kind: PersistentVolumeClaim
metadata:
  name: farna-lifecycle-snapshots
spec:
  accessModes: ["ReadWriteOnce"]
  resources:
    requests:
      storage: 1Gi
PVC
INSTALL_TS=$SECONDS
helm install "$RELEASE" "$CHART" -f "$OVERLAY" -n "$NAMESPACE" --create-namespace --wait --timeout 6m
log "install completed in $((SECONDS - INSTALL_TS))s"

MIGRATE_JOB="$(kubectl -n "$NAMESPACE" get job -l app.kubernetes.io/component=migrate -o jsonpath="$FIRST_ITEM_NAME_JSONPATH")"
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

# FAR-3133: the evidence signing key is a shared Secret. Resolve it, validate it,
# and prove a backend pod reads it read-only at the path the entrypoint uses.
EVIDENCE_SECRET="$(kubectl -n "$NAMESPACE" get secret -l app.kubernetes.io/component=evidence-signing-key -o jsonpath="$FIRST_ITEM_NAME_JSONPATH")"
[[ -n "$EVIDENCE_SECRET" ]] || fail "the chart did not create the evidence signing key Secret"
evidence_key_b64 | base64 -d | openssl pkey -noout 2>/dev/null \
  || fail "the installed evidence signing key is not a valid private key"
KEY_PUB_PREFIX="$(evidence_key_b64 | base64 -d | openssl pkey -pubout -outform DER 2>/dev/null | od -An -tx1 | tr -d ' \n' | cut -c1-24)"
[[ "$KEY_PUB_PREFIX" == 302a300506032b6570032100 ]] || fail "the installed evidence signing key is not Ed25519"
EVIDENCE_HASH_0="$(evidence_key_hash)"
log "evidence signing key sha256 (install): ${EVIDENCE_HASH_0}"
BACKEND_POD="$(kubectl -n "$NAMESPACE" get pod -l app.kubernetes.io/component=backend -o jsonpath="$FIRST_ITEM_NAME_JSONPATH")"
READABLE="$(kubectl -n "$NAMESPACE" exec "$BACKEND_POD" -- sh -c 'test -r /var/lib/farna/evidence/evidence-signing-key.pem && echo yes || echo no')"
[[ "$READABLE" == "yes" ]] || fail "the backend pod (uid 1000) cannot read the mounted evidence key"
POD_MODE="$(kubectl -n "$NAMESPACE" exec "$BACKEND_POD" -- python -c 'import os,stat; print(oct(stat.S_IMODE(os.stat("/var/lib/farna/evidence/evidence-signing-key.pem").st_mode)))')"
[[ "${POD_MODE: -1}" == "0" ]] || fail "the mounted evidence key is accessible to 'other' (mode ${POD_MODE})"
POD_HASH="$(kubectl -n "$NAMESPACE" exec "$BACKEND_POD" -- python -c 'import hashlib; print(hashlib.sha256(open("/var/lib/farna/evidence/evidence-signing-key.pem","rb").read()).hexdigest())')"
[[ "$POD_HASH" == "$EVIDENCE_HASH_0" ]] || fail "the mounted key differs from the Secret (a per-pod copy would break verification)"
MOUNTED_SECRET="$(kubectl -n "$NAMESPACE" get deploy -l app.kubernetes.io/component=backend -o jsonpath='{.items[0].spec.template.spec.volumes[?(@.name=="evidence-key")].secret.secretName}')"
[[ "$MOUNTED_SECRET" == "$EVIDENCE_SECRET" ]] || fail "the backend does not mount the evidence Secret (mounted: '${MOUNTED_SECRET}')"
log "backend reads the key read-only (mode ${POD_MODE}) with the same sha256 as the Secret"
probe_snapshot_file snapshot-install-probe
log "snapshot PVC contains a non-empty file written by the migration Job before its migration marker"
log "Step 2 passed: fresh install through the pre-install Job, workloads Ready, skip env set, evidence key shared + read-only, snapshot claim writable"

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

MIGRATE_JOB_2="$(kubectl -n "$NAMESPACE" get job -l app.kubernetes.io/component=migrate -o jsonpath="$FIRST_ITEM_NAME_JSONPATH")"
kubectl -n "$NAMESPACE" wait --for=condition=complete "job/${MIGRATE_JOB_2}" --timeout=120s
UPGRADE_SNAPSHOT_ENV="$(kubectl -n "$NAMESPACE" get job "$MIGRATE_JOB_2" -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="FARNA_CONTROL_SNAPSHOT_DIR")].value}')"
[[ "$UPGRADE_SNAPSHOT_ENV" == "/backups" ]] || fail "the pre-upgrade migration Job must set FARNA_CONTROL_SNAPSHOT_DIR=/backups; got '${UPGRADE_SNAPSHOT_ENV}'"
UPGRADE_SNAPSHOT_CLAIM="$(kubectl -n "$NAMESPACE" get job "$MIGRATE_JOB_2" -o jsonpath='{.spec.template.spec.volumes[?(@.name=="snapshots")].persistentVolumeClaim.claimName}')"
[[ "$UPGRADE_SNAPSHOT_CLAIM" == "farna-lifecycle-snapshots" ]] || fail "the pre-upgrade migration Job must mount the snapshot claim; got '${UPGRADE_SNAPSHOT_CLAIM}'"
kubectl -n "$NAMESPACE" logs "job/${MIGRATE_JOB_2}" | grep -q 'lifecycle migration stub: snapshot written before migration' \
  || fail "the pre-upgrade Job did not run its snapshot step before migration"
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
EVIDENCE_HASH_1="$(evidence_key_hash)"
[[ "$EVIDENCE_HASH_1" == "$EVIDENCE_HASH_0" ]] \
  || fail "the evidence signing key CHANGED across the upgrade (${EVIDENCE_HASH_0} -> ${EVIDENCE_HASH_1}); the key is an identity and must never be regenerated"
log "evidence signing key sha256 (upgrade): ${EVIDENCE_HASH_1} (unchanged)"
probe_snapshot_file snapshot-upgrade-probe
log "snapshot claim still contains the verified pre-upgrade file after the upgrade"
log "Step 3 passed: upgrade ran the pre-upgrade Job before the workloads rolled, image is now :v2, key unchanged, snapshot retained"

# ============================================================================
# Step 4: rollback.
# ============================================================================
log "Step 4: helm rollback to revision 1"
ROLLBACK_TS=$SECONDS
helm rollback "$RELEASE" 1 -n "$NAMESPACE" --wait --timeout 6m
log "rollback completed in $((SECONDS - ROLLBACK_TS))s"
IMAGE_TAG_ROLLBACK="$(kubectl -n "$NAMESPACE" get deploy -l app.kubernetes.io/component=backend -o jsonpath='{.items[0].spec.template.spec.containers[0].image}')"
[[ "$IMAGE_TAG_ROLLBACK" == *":v1" ]] || fail "rollback did not restore the backend image to :v1 (got '${IMAGE_TAG_ROLLBACK}')"
EVIDENCE_HASH_2="$(evidence_key_hash)"
[[ "$EVIDENCE_HASH_2" == "$EVIDENCE_HASH_0" ]] \
  || fail "the evidence signing key CHANGED across the rollback (${EVIDENCE_HASH_0} -> ${EVIDENCE_HASH_2}); a signature made before the rollback would stop verifying"
log "evidence signing key sha256 (rollback): ${EVIDENCE_HASH_2} (unchanged)"
probe_snapshot_file snapshot-rollback-probe
PVC_AFTER_ROLLBACK="$(kubectl -n "$NAMESPACE" get pvc farna-lifecycle-snapshots -o jsonpath='{.status.phase}')"
[[ "$PVC_AFTER_ROLLBACK" == "Bound" ]] || fail "snapshot PVC was not Bound after helm rollback (got ${PVC_AFTER_ROLLBACK})"
log "snapshot claim survived helm rollback and still contains the verified pre-upgrade file"
log "Step 4 passed: rollback restored revision 1, workloads Ready, key unchanged, snapshot PVC retained"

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

# ============================================================================
# Step 6: the Secret mounts on BOTH nodes (the RWO PVC could not).
# ============================================================================
# A ReadWriteOnce PVC deadlocked a surge pod scheduled on another node. A Secret
# is served by the API server, so the kubelet on every node mounts the same
# identity. Probe each node directly with a pod pinned by nodeName.
log "Step 6: prove the evidence Secret mounts and reads identically on both nodes"
mapfile -t NODES < <(kubectl get nodes -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}')
[[ "${#NODES[@]}" -ge 2 ]] || fail "expected a 2-node kind cluster, found ${#NODES[@]} node(s)"
for node in "${NODES[@]}"; do
  probe="evidence-probe-$(echo "$node" | tr '[:upper:]_' '[:lower:]-')"
  kubectl -n "$NAMESPACE" delete pod "$probe" --ignore-not-found >/dev/null 2>&1 || true
  cat <<POD | kubectl -n "$NAMESPACE" apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata:
  name: ${probe}
  labels:
    app.kubernetes.io/component: evidence-probe
spec:
  restartPolicy: Never
  nodeName: ${node}
  securityContext:
    runAsNonRoot: true
    runAsUser: 1000
    runAsGroup: 1000
    fsGroup: 1000
  containers:
    - name: probe
      image: farna-lifecycle/stub:v1
      imagePullPolicy: IfNotPresent
      command: ["python", "-c", "import hashlib; print(hashlib.sha256(open('/var/lib/farna/evidence/evidence-signing-key.pem','rb').read()).hexdigest())"]
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities:
          drop: ["ALL"]
      volumeMounts:
        - name: evidence-key
          mountPath: /var/lib/farna/evidence
          readOnly: true
  volumes:
    - name: evidence-key
      secret:
        secretName: ${EVIDENCE_SECRET}
        defaultMode: 0440
        items:
          - key: evidence-signing-key.pem
            path: evidence-signing-key.pem
POD
done
for node in "${NODES[@]}"; do
  probe="evidence-probe-$(echo "$node" | tr '[:upper:]_' '[:lower:]-')"
  kubectl -n "$NAMESPACE" wait --for=jsonpath='{.status.phase}'=Succeeded "pod/${probe}" --timeout=120s \
    || { kubectl -n "$NAMESPACE" describe pod "$probe" || true; fail "the mount probe on node ${node} did not succeed"; }
  probe_hash="$(kubectl -n "$NAMESPACE" logs "$probe" | tr -d '[:space:]')"
  [[ "$probe_hash" == "$EVIDENCE_HASH_0" ]] \
    || fail "node ${node} mounted a DIFFERENT key (${probe_hash} != ${EVIDENCE_HASH_0})"
  log "node ${node}: same evidence key sha256 ${probe_hash}"
done
log "Step 6 passed: the evidence Secret mounts on every node with the same identity"

# ============================================================================
# Step 7: two-replica roll with a live request loop (zero 5xx at the Service).
# ============================================================================
# Absorbs the surge portion moved out of FAR-3132. The backend goes 1 -> 2
# replicas AND v1 -> v2 in one upgrade, so a maxSurge 1 rollout creates a third
# pod while two serve. A loop hits the Service throughout; zero connection errors
# and zero 5xx is the "no lost work" proof. The single migration Job (plus the
# skip env on both pods) is the "no duplicated work" proof.
log "Step 7: two-replica roll, zero 5xx at the Service"
BACKEND_SVC="$(kubectl -n "$NAMESPACE" get svc -l app.kubernetes.io/component=backend -o jsonpath="$FIRST_ITEM_NAME_JSONPATH")"
[[ -n "$BACKEND_SVC" ]] || fail "could not find the backend Service"
CLIENT_PY="$(cat <<'PY'
import sys, time, urllib.request
url = sys.argv[1]
duration = float(sys.argv[2])
deadline = time.time() + duration
requests = 0
errors = 0
bad5xx = 0
codes = {}
while time.time() < deadline:
    requests += 1
    try:
        with urllib.request.urlopen(url, timeout=2) as r:
            codes[r.status] = codes.get(r.status, 0) + 1
            if r.status >= 500:
                bad5xx += 1
    except Exception:
        errors += 1
    time.sleep(0.1)
print("REQUESTS=%d ERRORS=%d BAD5XX=%d CODES=%s" % (requests, errors, bad5xx, sorted(codes.items())))
PY
)"
kubectl -n "$NAMESPACE" delete pod evidence-roll-client --ignore-not-found >/dev/null 2>&1 || true
# The client pod probes the backend Service on its in-cluster plain-HTTP port;
# TLS terminates at the ingress, so clear text is intended for this hop.
CLIENT_URL="http://${BACKEND_SVC}:8000/healthz"  # NOSONAR shell:S5332: in-cluster Service health probe over the pod's plain-HTTP port
kubectl -n "$NAMESPACE" run evidence-roll-client --image=farna-lifecycle/stub:v1 --restart=Never --command -- python -c "$CLIENT_PY" "$CLIENT_URL" 100 >/dev/null  # NOSONAR shell:S5332: in-cluster Service health probe over the pod's plain-HTTP port
# Run the upgrade in the background and poll the backend pod count so we can
# prove maxSurge 1 actually created a third (surge) pod - the pod the RWO PVC
# would have blocked. This is the surge behaviour moved out of FAR-3132.
TWO_TS=$SECONDS
UPGRADE_LOG="$(mktemp)"
helm upgrade "$RELEASE" "$CHART" -f "$OVERLAY" -n "$NAMESPACE" \
  --set backend.replicaCount=2 \
  --set saqSystem.replicaCount=2 \
  --set backend.image.tag=v2 \
  --set saqRunner.image.tag=v2 \
  --set saqSystem.image.tag=v2 \
  --wait --timeout 6m >"$UPGRADE_LOG" 2>&1 &
HELM_PID=$!
MAX_BACKEND_PODS=0
MAX_SAQ_SYSTEM_PODS=0
while kill -0 "$HELM_PID" 2>/dev/null; do
  pods_now="$(kubectl -n "$NAMESPACE" get pod -l app.kubernetes.io/component=backend --no-headers 2>/dev/null | wc -l)"
  [[ "$pods_now" -gt "$MAX_BACKEND_PODS" ]] && MAX_BACKEND_PODS="$pods_now"
  saq_pods_now="$(kubectl -n "$NAMESPACE" get pod -l app.kubernetes.io/component=saq-system --no-headers 2>/dev/null | wc -l)"
  [[ "$saq_pods_now" -gt "$MAX_SAQ_SYSTEM_PODS" ]] && MAX_SAQ_SYSTEM_PODS="$saq_pods_now"
  sleep 1
done
if ! wait "$HELM_PID"; then
  sed -n '1,30p' "$UPGRADE_LOG" >&2
  rm -f "$UPGRADE_LOG"
  fail "the two-replica upgrade failed"
fi
rm -f "$UPGRADE_LOG"
log "two-replica upgrade completed in $((SECONDS - TWO_TS))s; peak backend pods: ${MAX_BACKEND_PODS}; peak saq-system pods: ${MAX_SAQ_SYSTEM_PODS}"
[[ "$MAX_BACKEND_PODS" -ge 3 ]] \
  || fail "maxSurge 1 did not create a surge pod during the two-replica roll (peak backend pods: ${MAX_BACKEND_PODS})"
[[ "$MAX_SAQ_SYSTEM_PODS" -ge 3 ]] \
  || fail "maxSurge 1 did not create a surge pod during the two-replica saq-system roll (peak saq-system pods: ${MAX_SAQ_SYSTEM_PODS})"
kubectl -n "$NAMESPACE" wait --for=jsonpath='{.status.phase}'=Succeeded pod/evidence-roll-client --timeout=180s \
  || { kubectl -n "$NAMESPACE" logs evidence-roll-client || true; fail "the request loop did not finish"; }
ROLL_RESULT="$(kubectl -n "$NAMESPACE" logs evidence-roll-client)"
log "request loop result: ${ROLL_RESULT}"
grep -q 'ERRORS=0' <<<"$ROLL_RESULT" || fail "the request loop saw connection errors during the roll: ${ROLL_RESULT}"
grep -q 'BAD5XX=0' <<<"$ROLL_RESULT" || fail "the Service returned 5xx during the roll: ${ROLL_RESULT}"
grep -Eq 'CODES=\[\(200, [0-9]+\)\]$' <<<"$ROLL_RESULT" || fail "the roll produced a non-200 response: ${ROLL_RESULT}"
ROLL_REQUESTS="$(sed -n 's/.*REQUESTS=\([0-9]*\).*/\1/p' <<<"$ROLL_RESULT")"
[[ "${ROLL_REQUESTS:-0}" -ge 50 ]] || fail "the request loop made too few requests (${ROLL_REQUESTS}) to prove zero 5xx"
kubectl -n "$NAMESPACE" wait --for=condition=available deploy -l app.kubernetes.io/component=backend --timeout=180s
READY_REPLICAS="$(kubectl -n "$NAMESPACE" get deploy -l app.kubernetes.io/component=backend -o jsonpath='{.items[0].status.readyReplicas}')"
[[ "${READY_REPLICAS:-0}" -eq 2 ]] || fail "expected 2 ready backend replicas after the roll, got ${READY_REPLICAS}"
# FAR-3338: the chart rolled saq-system 1 -> 2 replicas alongside the v1 -> v2
# image bump. Both system-worker pods must be Ready (stub images — this proves
# the chart/rollout mechanics, not SAQ cron concurrency).
kubectl -n "$NAMESPACE" wait --for=condition=available deploy -l app.kubernetes.io/component=saq-system --timeout=180s
SAQ_SYSTEM_READY="$(kubectl -n "$NAMESPACE" get deploy -l app.kubernetes.io/component=saq-system -o jsonpath='{.items[0].status.readyReplicas}')"
[[ "${SAQ_SYSTEM_READY:-0}" -eq 2 ]] || fail "expected 2 ready saq-system replicas after the roll, got ${SAQ_SYSTEM_READY}"
for pod in $(kubectl -n "$NAMESPACE" get pod -l app.kubernetes.io/component=backend -o jsonpath='{.items[*].metadata.name}'); do
  phash="$(kubectl -n "$NAMESPACE" exec "$pod" -- python -c 'import hashlib; print(hashlib.sha256(open("/var/lib/farna/evidence/evidence-signing-key.pem","rb").read()).hexdigest())')"
  [[ "$phash" == "$EVIDENCE_HASH_0" ]] || fail "backend pod ${pod} mounted a different key during the two-replica roll"
done
# No duplicated work: the migration Job is the single owner and ran once; both
# backend replicas still skip their boot migration.
JOB_COUNT="$(kubectl -n "$NAMESPACE" get job -l app.kubernetes.io/component=migrate -o name | wc -l)"
[[ "${JOB_COUNT:-0}" -eq 1 ]] || fail "expected exactly one migration Job after the roll (single owner), found ${JOB_COUNT}"
BOOT_MIGRATE_ENV="$(kubectl -n "$NAMESPACE" get deploy -l app.kubernetes.io/component=backend -o jsonpath='{.items[0].spec.template.spec.containers[0].env[?(@.name=="FARNA_CONTROL_SKIP_BOOT_MIGRATION")].value}')"
[[ "$BOOT_MIGRATE_ENV" == "1" ]] || fail "the backend replicas must skip their boot migration (still set to '${BOOT_MIGRATE_ENV}')"
# The two-replica PDB permits a drain (one disruption) and protects one replica.
PDB_NAME="$(kubectl -n "$NAMESPACE" get pdb -o name | grep -- '-backend' | head -1 | sed 's#.*/##')"
[[ -n "$PDB_NAME" ]] || fail "no backend PodDisruptionBudget exists at two replicas"
DISRUPTIONS="$(kubectl -n "$NAMESPACE" get pdb "$PDB_NAME" -o jsonpath='{.status.disruptionsAllowed}')"
[[ "${DISRUPTIONS:-0}" -ge 1 ]] || fail "the two-replica backend PDB does not permit a drain (disruptionsAllowed ${DISRUPTIONS})"
SAQ_SYSTEM_PDB_NAME="$(kubectl -n "$NAMESPACE" get pdb -o name | grep -- '-saq-system' | head -1 | sed 's#.*/##')"
[[ -n "$SAQ_SYSTEM_PDB_NAME" ]] || fail "no saq-system PodDisruptionBudget exists at two replicas (FAR-3338)"
SAQ_SYSTEM_DISRUPTIONS="$(kubectl -n "$NAMESPACE" get pdb "$SAQ_SYSTEM_PDB_NAME" -o jsonpath='{.status.disruptionsAllowed}')"
[[ "${SAQ_SYSTEM_DISRUPTIONS:-0}" -ge 1 ]] || fail "the two-replica saq-system PDB does not permit a drain (disruptionsAllowed ${SAQ_SYSTEM_DISRUPTIONS})"
EVIDENCE_HASH_3="$(evidence_key_hash)"
[[ "$EVIDENCE_HASH_3" == "$EVIDENCE_HASH_0" ]] || fail "the evidence signing key changed across the two-replica roll"
log "Step 7 passed: ${ROLL_REQUESTS} requests, 0 errors, 0 5xx, 2 ready backend + 2 ready saq-system replicas, one migration, both PDBs allow a drain, key unchanged"

# ============================================================================
# Step 8: a missing key on upgrade fails closed (no silent regeneration).
# ============================================================================
# The key is an identity. If the Secret is gone, an upgrade must NOT mint a new
# one and invalidate every pack signed under the lost key - it must fail.
log "Step 8: deleting the Secret must make an upgrade fail, not regenerate the key"
kubectl -n "$NAMESPACE" delete secret "$EVIDENCE_SECRET" >/dev/null
REGEN_LOG="$(mktemp)"
if helm upgrade "$RELEASE" "$CHART" -f "$OVERLAY" -n "$NAMESPACE" \
  --set backend.replicaCount=2 --set backend.image.tag=v2 >"$REGEN_LOG" 2>&1; then
  rm -f "$REGEN_LOG"
  fail "helm upgrade succeeded with the evidence Secret deleted - it silently regenerated the signing identity; the upgrade must fail closed"
fi
grep -q 'missing on upgrade' "$REGEN_LOG" \
  || { sed -n '1,20p' "$REGEN_LOG" >&2; rm -f "$REGEN_LOG"; fail "the failed upgrade did not explain the missing evidence key"; }
rm -f "$REGEN_LOG"
REMAINING_SECRETS="$(kubectl -n "$NAMESPACE" get secret -l app.kubernetes.io/component=evidence-signing-key -o name | wc -l)"
[[ "${REMAINING_SECRETS:-0}" -eq 0 ]] \
  || fail "a failed upgrade regenerated the evidence signing key Secret"
log "Step 8 passed: a missing key on upgrade fails closed; no silent regeneration"

log "ALL CHART LIFECYCLE CHECKS PASSED"
