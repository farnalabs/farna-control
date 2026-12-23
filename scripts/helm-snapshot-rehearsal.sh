#!/usr/bin/env bash
# ============================================================================
# FAR-2675 - kind rehearsal for the Helm pre-upgrade database snapshot.
# ============================================================================
# Proves, against a REAL Postgres pod and the REAL backend image (not the
# lifecycle test's stub migration command):
#
#   1. The chart-managed snapshot PVC is created by the chart and mounted by the
#      pre-upgrade migration Job on an upgrade.
#   2. The Job writes a verified snapshot of the pre-upgrade schema BEFORE
#      `alembic upgrade heads`, and the migration reaches head afterwards.
#   3. The snapshot is usable: a one-off `farna-control restore` pod restores
#      it, returning the schema to the snapshot revision and preserving seeded
#      pre-upgrade data.
#
# The rehearsal seeds a database at the previous migration revision by running
# `alembic upgrade <prev>` with the same backend image, then upgrades the
# chart. It uses stub workload images so the rehearsal measures the migration
# Job, not the full application stack.
#
# What it does NOT prove: the disk guard (kind's local-path StorageClass does
# not enforce PVC capacity, so a small claim still reports the node's free
# space - the disk guard is proven by the unit tests in
# backend/tests/unit/test_helm_snapshot.py and
# backend/tests/unit/launcher/test_upgrade_snapshot.py), a specific CSI or
# StorageClass, an external managed Postgres service, a two-replica application
# rollback, or an off-cluster backup. The adoption path where the claim does
# not exist until a pre-upgrade hook creates it is not exercised here. The
# chart README states those limits.
#
# Usage:
#   bash scripts/helm-snapshot-rehearsal.sh          # build, run, delete
#   bash scripts/helm-snapshot-rehearsal.sh --keep   # keep cluster/kubeconfig
#   BACKEND_IMAGE=repo/backend:tag bash scripts/helm-snapshot-rehearsal.sh
#     (use an existing image; set BACKEND_IMAGE_SKIP_BUILD=1 to skip the build)
#
# The script always uses its own temporary KUBECONFIG, so it never disturbs a
# concurrent kind cluster on the same host.
# ============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
CHART="${REPO_ROOT}/deploy/helm/farna-control"

CLUSTER="farna-snapshot-rehearsal-$$"
CLUSTER_CREATED=0
PG_NS="pg"
PG_PASSWORD="rehearsal-pg-password"
RELEASE_OK="snap-ok"
NS_OK="snap-ok"

KEEP=0
if [[ "${1:-}" == "--keep" ]]; then
  KEEP=1
fi

log() { printf '\n[%s] %s\n' "$(date -u +%H:%M:%S)" "$*"; }
fail() { printf '\nFAILED: %s\n' "$*" >&2; exit 1; }

for tool in kind kubectl helm docker; do
  command -v "$tool" >/dev/null 2>&1 || fail "required tool '$tool' is not on PATH"
done

KUBECONFIG_DIR="$(mktemp -d)"
export KUBECONFIG="${KUBECONFIG_DIR}/kubeconfig"
: >"$KUBECONFIG"
TMP="$(mktemp -d)"

cleanup() {
  if [[ "$KEEP" -eq 1 ]]; then
    log "--keep set: leaving cluster '${CLUSTER}', kubeconfig ${KUBECONFIG}, and temp dir ${TMP}"
    return
  fi
  if [[ "$CLUSTER_CREATED" -eq 1 ]]; then
    log "Deleting the kind cluster '${CLUSTER}'"
    kind delete cluster --name "$CLUSTER" >/dev/null 2>&1 || true
  fi
  rm -rf "$KUBECONFIG_DIR" "$TMP"
}
trap cleanup EXIT

# ----------------------------------------------------------------------------
# Images
# ----------------------------------------------------------------------------
BACKEND_IMAGE="${BACKEND_IMAGE:-farna-snapshot-rehearsal/backend:local}"
if [[ -z "${BACKEND_IMAGE_SKIP_BUILD:-}" ]]; then
  log "Building the backend image from this checkout: ${BACKEND_IMAGE}"
  docker build --platform linux/amd64 --provenance=false --sbom=false \
    -f "${REPO_ROOT}/backend/Dockerfile" "${REPO_ROOT}/backend" -t "$BACKEND_IMAGE" >/dev/null
fi
backend_repo="${BACKEND_IMAGE%:*}"
backend_tag="${BACKEND_IMAGE##*:}"

STUB_IMAGE="farna-snapshot-rehearsal/stub:v1"
STUB_REPO="${STUB_IMAGE%:*}"
STUB_TAG="${STUB_IMAGE##*:}"
BUILD_DIR="$(mktemp -d)"
cat >"$BUILD_DIR/serve.py" <<'PY'
import http.server
import signal
import socketserver
import sys

port = int(sys.argv[1]) if len(sys.argv) > 1 else 8000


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

    def log_message(self, *args):
        pass


socketserver.TCPServer.allow_reuse_address = True
with socketserver.ThreadingTCPServer(("0.0.0.0", port), Handler) as server:
    server.serve_forever()
PY
cat >"$BUILD_DIR/Dockerfile" <<'DOCKER'
FROM python:3.14-slim
COPY serve.py /stub/serve.py
CMD ["python", "/stub/serve.py", "8000"]
DOCKER
log "Building the stub workload image"
docker build --platform linux/amd64 --provenance=false --sbom=false -t "$STUB_IMAGE" "$BUILD_DIR" >/dev/null
rm -rf "$BUILD_DIR"

# A single-platform local wrapper: kind load rejects a multi-arch manifest list
# (observed with the published postgres:16-alpine) with a missing content digest.
PG_IMAGE="farna-snapshot-rehearsal/postgres:16"
PG_BUILD_DIR="$(mktemp -d)"
printf 'FROM postgres:16-alpine\n' >"$PG_BUILD_DIR/Dockerfile"
docker build --platform linux/amd64 --provenance=false --sbom=false -t "$PG_IMAGE" "$PG_BUILD_DIR" >/dev/null
rm -rf "$PG_BUILD_DIR"

# ----------------------------------------------------------------------------
# Cluster and Postgres fixture
# ----------------------------------------------------------------------------
log "Creating the kind cluster '${CLUSTER}'"
kind create cluster --name "$CLUSTER" --wait 180s
CLUSTER_CREATED=1
kind load docker-image "$BACKEND_IMAGE" "$STUB_IMAGE" "$PG_IMAGE" --name "$CLUSTER" >/dev/null

log "Deploying the Postgres 16 fixture"
kubectl create namespace "$PG_NS" >/dev/null
kubectl -n "$PG_NS" run postgres --image="$PG_IMAGE" --image-pull-policy=IfNotPresent \
  --env="POSTGRES_USER=farna_admin" --env="POSTGRES_PASSWORD=${PG_PASSWORD}" \
  --env="POSTGRES_DB=farna_control" --port=5432 >/dev/null
kubectl -n "$PG_NS" expose pod postgres --port=5432 --name=postgres >/dev/null
kubectl -n "$PG_NS" wait --for=condition=Ready pod/postgres --timeout=120s
for _ in $(seq 1 60); do
  if kubectl -n "$PG_NS" exec postgres -- pg_isready -h 127.0.0.1 -p 5432 -U farna_admin -d farna_control >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
kubectl -n "$PG_NS" exec postgres -- pg_isready -h 127.0.0.1 -p 5432 -U farna_admin -d farna_control >/dev/null \
  || fail "Postgres did not become ready"

# ----------------------------------------------------------------------------
# Helpers
# ----------------------------------------------------------------------------
psql_query() {
  local db="$1" sql="$2"
  kubectl -n "$PG_NS" exec postgres -- psql -U farna_admin -d "$db" -tAc "$sql" | tr -d '[:space:]'
}

write_values() {
  local out="$1" db="$2" size="$3" stub_command="$4" backoff="$5"
  cat >"$out" <<YAML
namespace:
  create: false
resourceQuota:
  enabled: false
limitRange:
  enabled: false
podSecurity:
  enforce: privileged
  audit: privileged
  warn: privileged
evidenceSigningKey:
  mint: true
redis:
  embedded: false
  host: redis.example
  port: 6379
postgres:
  host: postgres.${PG_NS}.svc.cluster.local
  port: 5432
  database: ${db}
  username: farna_control_app
  adminUsername: farna_admin
  systemUsername: farna_control_system
  password: "${PG_PASSWORD}"
backend:
  replicaCount: 1
  image:
    repository: ${STUB_REPO}
    tag: "${STUB_TAG}"
    pullPolicy: IfNotPresent
  command: ["python", "/stub/serve.py", "8000"]
  startupProbe:
    httpGet:
      path: /healthz
      port: http-backend
    periodSeconds: 2
    timeoutSeconds: 2
    failureThreshold: 30
  readinessProbe:
    httpGet:
      path: /healthz/ready
      port: http-backend
    initialDelaySeconds: 1
    periodSeconds: 2
    timeoutSeconds: 2
    failureThreshold: 3
  livenessProbe:
    httpGet:
      path: /healthz
      port: http-backend
    initialDelaySeconds: 1
    periodSeconds: 5
    timeoutSeconds: 3
    failureThreshold: 3
  env:
    SECRET_KEY: "rehearsal-secret-key-0123456789abcdef"
    FERNET_KEY: "rehearsal-fernet-key-0123456789abcdef"
    SAQ_AUTH_USERNAME: "admin"
    SAQ_AUTH_PASSWORD: "rehearsal-saq-password"
  admin:
    users: "admin@example.com:rehearsal-password"
frontend:
  replicaCount: 1
  image:
    repository: ${STUB_REPO}
    tag: "${STUB_TAG}"
    pullPolicy: IfNotPresent
  command: ["python", "/stub/serve.py", "8080"]
saqRunner:
  replicaCount: 1
  image:
    repository: ${STUB_REPO}
    tag: "${STUB_TAG}"
    pullPolicy: IfNotPresent
  command: ["python", "/stub/serve.py", "9000"]
  readinessProbe:
    httpGet:
      path: /healthz/worker
      port: 9000
    initialDelaySeconds: 1
    periodSeconds: 2
    timeoutSeconds: 2
    failureThreshold: 3
saqSystem:
  replicaCount: 1
  image:
    repository: ${STUB_REPO}
    tag: "${STUB_TAG}"
    pullPolicy: IfNotPresent
  command: ["python", "/stub/serve.py", "8081"]
  readinessProbe:
    httpGet:
      path: /healthz/worker
      port: 8081
    initialDelaySeconds: 1
    periodSeconds: 2
    timeoutSeconds: 2
    failureThreshold: 3
migration:
  enabled: true
  hookDeletePolicy: "before-hook-creation"
  backoffLimit: ${backoff}
  image:
    repository: ${backend_repo}
    tag: "${backend_tag}"
    pullPolicy: IfNotPresent
  snapshot:
    enabled: true
    size: ${size}
YAML
  if [[ "$stub_command" == "true" ]]; then
    cat >>"$out" <<'YAML'
  command:
    - /bin/sh
    - -c
    - "echo 'install migration stub: begin'; sleep 1; echo 'install migration stub: done'"
YAML
  fi
}

seed_database() {
  local db="$1"
  local pod="seed-${db//_/-}"
  local admin_url="postgresql+asyncpg://farna_admin:${PG_PASSWORD}@postgres.${PG_NS}.svc.cluster.local:5432/${db}"
  kubectl -n "$PG_NS" delete pod "$pod" --ignore-not-found >/dev/null 2>&1 || true
  cat <<POD | kubectl -n "$PG_NS" apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata:
  name: ${pod}
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext:
    runAsNonRoot: true
    runAsUser: 1000
    runAsGroup: 1000
    fsGroup: 1000
    seccompProfile:
      type: RuntimeDefault
  containers:
    - name: seed
      image: ${BACKEND_IMAGE}
      imagePullPolicy: IfNotPresent
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities:
          drop: ["ALL"]
      command: ["sh", "-ec"]
      args:
        - |
          HEADS="\$(python -c 'from alembic.script import ScriptDirectory; from farna.db.health_checks import build_alembic_config; s=ScriptDirectory.from_config(build_alembic_config()); heads=sorted(s.get_heads()); assert heads, "no migration heads"; r=s.get_revision(heads[0]); d=r.down_revision; parents=(d,) if isinstance(d, str) else tuple(d or ()); assert parents, f"head {heads[0]} has no previous revision"; print(",".join(heads)); print(parents[0])')"
          HEAD_REV="\$(printf '%s\n' "\$HEADS" | sed -n 1p)"
          PREV_REV="\$(printf '%s\n' "\$HEADS" | sed -n 2p)"
          echo "SEED_HEAD=\${HEAD_REV}"
          echo "SEED_PREV=\${PREV_REV}"
          alembic upgrade "\$PREV_REV"
          PSQL_URL="\$(printf '%s' "\$DATABASE_ADMIN_URL" | sed 's#postgresql+asyncpg://#postgresql://#')"
          psql "\$PSQL_URL" -v ON_ERROR_STOP=1 \
            -c "CREATE TABLE rehearsal_marker (note text)" \
            -c "INSERT INTO rehearsal_marker VALUES ('pre-upgrade')"
      env:
        - name: FARNA_CONTROL_DB
          value: "postgres"
        - name: DATABASE_ADMIN_URL
          value: "${admin_url}"
        - name: DATABASE_URL
          value: "${admin_url}"
POD
  kubectl -n "$PG_NS" wait --for=jsonpath='{.status.phase}'=Succeeded "pod/${pod}" --timeout=10m \
    || { kubectl -n "$PG_NS" logs "$pod" || true; fail "seed pod ${pod} failed"; }
  local logs
  logs="$(kubectl -n "$PG_NS" logs "$pod")"
  HEAD_REV="$(sed -n 's/^SEED_HEAD=//p' <<<"$logs" | tail -1)"
  PREV_REV="$(sed -n 's/^SEED_PREV=//p' <<<"$logs" | tail -1)"
  [[ -n "$HEAD_REV" && -n "$PREV_REV" ]] || fail "could not read the seed revisions from ${pod}"
  local seeded_rev
  seeded_rev="$(psql_query "$db" "SELECT string_agg(version_num, ',' ORDER BY version_num) FROM alembic_version")"
  [[ "$seeded_rev" == "$PREV_REV" ]] \
    || fail "seed did not leave ${db} at the previous revision (got ${seeded_rev}, expected ${PREV_REV})"
  log "${db}: seeded at ${PREV_REV}; image head is ${HEAD_REV}"
}

probe_snapshot() {
  local ns="$1" claim="$2" snap_name="$3" expected_prev="$4"
  local pod="snapshot-probe"
  kubectl -n "$ns" delete pod "$pod" --ignore-not-found >/dev/null 2>&1 || true
  cat <<POD | kubectl -n "$ns" apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata:
  name: ${pod}
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext:
    runAsNonRoot: true
    runAsUser: 1000
    runAsGroup: 1000
    fsGroup: 1000
    seccompProfile:
      type: RuntimeDefault
  containers:
    - name: probe
      image: ${STUB_IMAGE}
      imagePullPolicy: IfNotPresent
      command: ["python", "-c"]
      args:
        - |
          import json, os
          base = "/backups/${snap_name}"
          manifest = json.load(open(base + "/manifest.json", encoding="utf-8"))
          assert manifest["snapshot_for_upgrade"] is True
          assert manifest["schema_heads"] == ["${expected_prev}"], manifest["schema_heads"]
          assert os.path.getsize(base + "/database.sql") > 0
          assert os.path.exists(base + "/backup-info.json")
          sql = open(base + "/database.sql", encoding="utf-8").read()
          assert "rehearsal_marker" in sql
          assert "pre-upgrade" in sql
          print("snapshot-intact", manifest["schema_heads"])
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
        claimName: ${claim}
POD
  kubectl -n "$ns" wait --for=jsonpath='{.status.phase}'=Succeeded "pod/${pod}" --timeout=120s \
    || { kubectl -n "$ns" logs "$pod" || true; fail "snapshot probe failed"; }
  kubectl -n "$ns" logs "$pod" | grep -q 'snapshot-intact' || fail "snapshot probe did not report snapshot-intact"
}

restore_snapshot() {
  local ns="$1" release="$2" snap_path="$3"
  local pod="snapshot-restore"
  kubectl -n "$ns" delete pod "$pod" --ignore-not-found >/dev/null 2>&1 || true
  cat <<POD | kubectl -n "$ns" apply -f - >/dev/null
apiVersion: v1
kind: Pod
metadata:
  name: ${pod}
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext:
    runAsNonRoot: true
    runAsUser: 1000
    runAsGroup: 1000
    fsGroup: 1000
    seccompProfile:
      type: RuntimeDefault
  containers:
    - name: restore
      image: ${BACKEND_IMAGE}
      imagePullPolicy: IfNotPresent
      command:
        - farna-control
        - restore
        - ${snap_path}
        - --yes
        - --verify-target-schema
        - --safety-dump-dir
        - /backups
      env:
        - name: FARNA_CONTROL_DB
          value: "postgres"
        - name: DATABASE_ADMIN_URL
          valueFrom:
            secretKeyRef:
              name: ${release}-farna-control-secrets
              key: DATABASE_ADMIN_URL
        - name: DATABASE_URL
          valueFrom:
            secretKeyRef:
              name: ${release}-farna-control-secrets
              key: DATABASE_URL
        - name: SECRET_KEY
          valueFrom:
            secretKeyRef:
              name: ${release}-farna-control-secrets
              key: SECRET_KEY
        - name: FERNET_KEY
          valueFrom:
            secretKeyRef:
              name: ${release}-farna-control-secrets
              key: FERNET_KEY
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities:
          drop: ["ALL"]
      volumeMounts:
        - name: snapshots
          mountPath: /backups
        - name: tmp
          mountPath: /tmp
  volumes:
    - name: snapshots
      persistentVolumeClaim:
        claimName: ${release}-farna-control-snapshots
    - name: tmp
      emptyDir: {}
POD
  kubectl -n "$ns" wait --for=jsonpath='{.status.phase}'=Succeeded "pod/${pod}" --timeout=15m \
    || { kubectl -n "$ns" logs "$pod" || true; fail "restore pod failed"; }
}

# ----------------------------------------------------------------------------
# Main proof: 5 Gi claim, real snapshot before migration, then restore it
# ----------------------------------------------------------------------------
write_values "${TMP}/ok-install.yaml" farna_control 5Gi true 2
write_values "${TMP}/ok-upgrade.yaml" farna_control 5Gi false 2

log "Installing release '${RELEASE_OK}' with the stub migration command"
kubectl create namespace "$NS_OK" >/dev/null
helm install "$RELEASE_OK" "$CHART" -n "$NS_OK" -f "${TMP}/ok-install.yaml" --wait --timeout 6m

seed_database farna_control
OK_PREV="$PREV_REV"
OK_HEAD="$HEAD_REV"

log "Upgrading '${RELEASE_OK}' with the REAL migration Job (snapshot before Alembic)"
helm upgrade "$RELEASE_OK" "$CHART" -n "$NS_OK" -f "${TMP}/ok-upgrade.yaml" --wait --timeout 8m

JOB_OK="${RELEASE_OK}-farna-control-migrate"
JOB_LOG="$(kubectl -n "$NS_OK" logs "job/${JOB_OK}")"
SNAP_PATH="$(sed -n 's/^Pre-upgrade snapshot verified: //p' <<<"$JOB_LOG" | head -1)"
if [[ -z "$SNAP_PATH" ]]; then
  printf '%s\n' "$JOB_LOG" >&2
  fail "the migration Job did not report a verified snapshot"
fi
SNAP_NAME="$(basename "$SNAP_PATH")"
SNAP_LINE="$(grep -n 'Pre-upgrade snapshot verified:' <<<"$JOB_LOG" | head -1 | cut -d: -f1)"
ALEMBIC_LINE="$(grep -n '=== Migration Job: alembic upgrade heads ===' <<<"$JOB_LOG" | head -1 | cut -d: -f1)"
[[ -n "$SNAP_LINE" && -n "$ALEMBIC_LINE" ]] || fail "could not locate snapshot/alembic markers in the Job log"
[[ "$SNAP_LINE" -lt "$ALEMBIC_LINE" ]] || fail "snapshot line did not precede Alembic in the Job log"
log "Job log order proven: snapshot line ${SNAP_LINE} < alembic line ${ALEMBIC_LINE}; snapshot ${SNAP_PATH}"

DB_HEAD="$(psql_query farna_control "SELECT string_agg(version_num, ',' ORDER BY version_num) FROM alembic_version")"
[[ "$DB_HEAD" == "$OK_HEAD" ]] || fail "migration did not reach head (got ${DB_HEAD}, expected ${OK_HEAD})"
probe_snapshot "$NS_OK" "${RELEASE_OK}-farna-control-snapshots" "$SNAP_NAME" "$OK_PREV"
log "Snapshot verified on the claim: pre-migration schema ${OK_PREV}, dump present, marker data present"

log "Restoring the snapshot with a one-off farna-control restore pod"
restore_snapshot "$NS_OK" "$RELEASE_OK" "$SNAP_PATH"

DB_AFTER="$(psql_query farna_control "SELECT string_agg(version_num, ',' ORDER BY version_num) FROM alembic_version")"
[[ "$DB_AFTER" == "$OK_PREV" ]] || fail "restore did not return the schema to the snapshot revision (got ${DB_AFTER}, expected ${OK_PREV})"
MARKER="$(psql_query farna_control "SELECT note FROM rehearsal_marker")"
[[ "$MARKER" == "pre-upgrade" ]] || fail "seeded pre-upgrade data did not survive the restore (got '${MARKER}')"
log "Restore proven: schema back at ${OK_PREV}, marker data preserved"

log "ALL HELM SNAPSHOT REHEARSAL CHECKS PASSED"
