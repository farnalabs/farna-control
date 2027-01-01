#!/usr/bin/env bash
# Bundled-runner image smoke test (FAR-3522 / PRD 5.4).
#
# Runs inside the built runner-opencode image with the smoke scripts and the
# canonical bundle fixture mounted read-only. Proves the pinned runtime works
# without Docker-in-Docker: local-source generate/check, remote-source generate
# against a loopback fixture control server, raw-byte digest tamper failure,
# the shipped fetch script wrong-token auth failure, the wrapper contract
# (materialise, bootstrapper, harness env isolation, provenance), missing-runtime
# fail-closed, and no token in any logs/files.
set -euo pipefail

SMOKE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FIXTURE="${FIXTURE_BUNDLE:-/fixtures/resolved_agent.bundle.json}"
FETCH_SCRIPT_SOURCE="${FETCH_SCRIPT_SOURCE:-/backend-src/agent_bundle_grants.py}"
BOOTSTRAPPER="${FARNA_BOOTSTRAPPER_BIN:-farna-bootstrapper}"
WRAPPER="${FARNA_WRAPPER_BIN:-/usr/local/bin/farna-runner-wrapper}"
TOKEN="abg_smoke_fixture_token_0123456789"
WRONG_TOKEN="abg_smoke_wrong_token_0123456789"

[[ -x "$WRAPPER" ]] || { echo "smoke: wrapper not executable at $WRAPPER" >&2; exit 1; }
command -v "$BOOTSTRAPPER" >/dev/null 2>&1 || { echo "smoke: bootstrapper missing from PATH" >&2; exit 1; }
[[ -f "$FIXTURE" ]] || { echo "smoke: fixture bundle missing at $FIXTURE" >&2; exit 1; }
[[ -f "$FETCH_SCRIPT_SOURCE" ]] || { echo "smoke: shipped fetch-script source missing at $FETCH_SCRIPT_SOURCE" >&2; exit 1; }

WORK="$(mktemp -d /tmp/farna-runner-smoke.XXXXXX)"
SERVER_PID=""
cleanup() {
  if [[ -n "$SERVER_PID" ]]; then
    kill "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT

fail() {
  echo "smoke FAIL: $*" >&2
  exit 1
}

# 0. preinstalled Langfuse OpenCode trace plugin (FAR-3807): present at the
# pinned path, expected package version, and importable without network access.
PLUGIN_DIR="/opt/farna-opencode-plugins/node_modules/@langfuse/opencode-observability-plugin"
PLUGIN_FILE="$PLUGIN_DIR/dist/index.js"
[[ -f "$PLUGIN_FILE" ]] || fail "preinstalled trace plugin missing at $PLUGIN_FILE"
[[ -r "$PLUGIN_FILE" ]] || fail "preinstalled trace plugin not readable at $PLUGIN_FILE"
PLUGIN_VERSION="$(node -p "require('$PLUGIN_DIR/package.json').version")"
[[ "$PLUGIN_VERSION" == "0.7.0" ]] || fail "preinstalled trace plugin expected version 0.7.0, got $PLUGIN_VERSION"
node --input-type=module -e "const mod = await import('file://$PLUGIN_FILE'); if (!mod.default) process.exit(1);" \
  || fail "preinstalled trace plugin did not import as a module"

# The checked-in fixture file carries a trailing layout newline; the canonical
# bundle bytes never do. Normalise one copy for every smoke assertion.
FIXTURE_RAW="$FIXTURE"
FIXTURE="$WORK/bundle.json"
python3 -c 'import pathlib,sys; raw=pathlib.Path(sys.argv[1]).read_bytes(); pathlib.Path(sys.argv[2]).write_bytes(raw[:-1] if raw.endswith(b"\n") else raw)' "$FIXTURE_RAW" "$FIXTURE"
python3 - "$FETCH_SCRIPT_SOURCE" "$WORK/fetch_script.py" <<'PY'
import ast
import pathlib
import sys

source = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8")
module = ast.parse(source)
for node in module.body:
    if isinstance(node, ast.Assign) and any(
        isinstance(target, ast.Name) and target.id == "BOOTSTRAP_FETCH_SCRIPT"
        for target in node.targets
    ):
        value = ast.literal_eval(node.value)
        pathlib.Path(sys.argv[2]).write_text(value, encoding="utf-8")
        break
else:
    raise SystemExit("BOOTSTRAP_FETCH_SCRIPT assignment not found in source")
PY
[[ -s "$WORK/fetch_script.py" ]] || fail "could not extract BOOTSTRAP_FETCH_SCRIPT"

DIGEST="$(python3 -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$FIXTURE")"
read -r VERSION_ID PERSONA MODEL HARNESS < <(python3 -c 'import json,sys; d=json.load(open(sys.argv[1],encoding="utf-8")); print(d["agentVersionId"], d["personaId"], d["modelId"], d["harness"])' "$FIXTURE")

# 1. local-source generate/check on the fixture .farna tree
mkdir -p "$WORK/local"
python3 - "$FIXTURE" "$WORK/local/.farna" <<'PY'
import json
import pathlib
import sys

bundle = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
root = pathlib.Path(sys.argv[2])
root.mkdir(parents=True)
for entry in bundle["files"]:
    target = root / entry["path"]
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(entry["content"], encoding="utf-8", newline="")
PY
(
  cd "$WORK/local"
  "$BOOTSTRAPPER" generate --source local --persona "$PERSONA" >"$WORK/local-generate.log" 2>&1
  "$BOOTSTRAPPER" check --source local --persona "$PERSONA" >"$WORK/local-check.log" 2>&1
)
[[ -f "$WORK/local/opencode.jsonc" ]] || fail "local-source generate did not emit opencode.jsonc"
[[ -f "$WORK/local/.farna/lock.json" ]] || fail "local-source generate did not emit .farna/lock.json"

# 2. remote-source generate against the loopback fixture control server
python3 "$SMOKE_DIR/smoke_runner_fixture_server.py" --bundle "$FIXTURE" --token "$TOKEN" --port-file "$WORK/port" >"$WORK/server.log" 2>&1 &
SERVER_PID=$!
for _ in $(seq 1 100); do
  if [[ -s "$WORK/port" ]]; then break; fi
  sleep 0.1
done
[[ -s "$WORK/port" ]] || fail "fixture control server did not report a port"
PORT="$(cat "$WORK/port")"

mkdir -p "$WORK/remote"
(
  cd "$WORK/remote"
  FARNA_CONTROL_AGENT_BUNDLE_TOKEN="$TOKEN" "$BOOTSTRAPPER" generate \
    --source farna-control --agent-version-id "$VERSION_ID" --expect-digest "$DIGEST" \
    --persona "$PERSONA" --control-url "http://127.0.0.1:${PORT}" --allow-insecure-http \
    >"$WORK/remote-generate.log" 2>&1
)
[[ -f "$WORK/remote/opencode.jsonc" ]] || fail "remote-source generate did not emit opencode.jsonc"
[[ -f "$WORK/remote/.farna/lock.json" ]] || fail "remote-source generate did not emit .farna/lock.json"
grep -q '"kind": "farna-control"' "$WORK/remote/.farna/lock.json" || fail "remote lockfile did not record farna-control source"

# 3. raw-byte digest tamper fails closed before parse/write (exit 6, F016)
mkdir -p "$WORK/tamper"
set +e
(
  cd "$WORK/tamper"
  FARNA_CONTROL_AGENT_BUNDLE_TOKEN="$TOKEN" "$BOOTSTRAPPER" generate \
    --source farna-control --agent-version-id "$VERSION_ID" --expect-digest 0000000000000000000000000000000000000000000000000000000000000000 \
    --persona "$PERSONA" --control-url "http://127.0.0.1:${PORT}" --allow-insecure-http \
    >"$WORK/tamper.log" 2>&1
)
TAMPER_RC=$?
set -e
[[ "$TAMPER_RC" -eq 6 ]] || fail "digest tamper expected exit 6, got $TAMPER_RC"
grep -q "F016_SOURCE_DIGEST_MISMATCH" "$WORK/tamper.log" || fail "digest tamper did not report F016_SOURCE_DIGEST_MISMATCH"
[[ ! -e "$WORK/tamper/opencode.jsonc" ]] || fail "digest tamper still generated opencode.jsonc"

# 4. auth refusal fails closed with F014 and never echoes either token
mkdir -p "$WORK/authfail"
set +e
(
  cd "$WORK/authfail"
  FARNA_CONTROL_AGENT_BUNDLE_TOKEN="$WRONG_TOKEN" "$BOOTSTRAPPER" generate \
    --source farna-control --agent-version-id "$VERSION_ID" --expect-digest "$DIGEST" \
    --persona "$PERSONA" --control-url "http://127.0.0.1:${PORT}" --allow-insecure-http \
    >"$WORK/authfail.log" 2>&1
)
AUTH_RC=$?
set -e
[[ "$AUTH_RC" -eq 6 ]] || fail "auth refusal expected exit 6, got $AUTH_RC"
grep -q "F014_SOURCE_AUTH_FAILED" "$WORK/authfail.log" || fail "auth refusal did not report F014_SOURCE_AUTH_FAILED"
[[ ! -e "$WORK/authfail/opencode.jsonc" ]] || fail "auth refusal still generated opencode.jsonc"

# 4b. shipped fetch script wrong-token auth failure: 78, auth_failed, no bundle
mkdir -p "$WORK/fetch-authfail"
set +e
FARNA_CONTROL_AGENT_BUNDLE_TOKEN="$WRONG_TOKEN" \
FARNA_CONTROL_URL="http://127.0.0.1:${PORT}" \
FARNA_CONTROL_AGENT_BUNDLE_VERSION_ID="$VERSION_ID" \
FARNA_CONTROL_AGENT_BUNDLE_DIGEST="$DIGEST" \
FARNA_CONTROL_AGENT_BUNDLE_PATH="$WORK/fetch-authfail/agent-bundle.json" \
FARNA_BOOTSTRAP_ERROR_PATH="$WORK/fetch-authfail/bootstrap-error.json" \
  python3 "$WORK/fetch_script.py" >"$WORK/fetch-authfail.log" 2>&1
FETCH_AUTH_RC=$?
set -e
[[ "$FETCH_AUTH_RC" -eq 78 ]] || fail "fetch-script auth refusal expected exit 78, got $FETCH_AUTH_RC"
grep -q '"error_code": "agent_bundle.auth_failed"' "$WORK/fetch-authfail/bootstrap-error.json" || fail "fetch-script auth refusal envelope missing agent_bundle.auth_failed"
grep -q '"detail": "401"' "$WORK/fetch-authfail/bootstrap-error.json" || fail "fetch-script auth refusal envelope missing 401 detail"
grep -q "http_status" "$WORK/fetch-authfail.log" || fail "fetch-script auth refusal did not log http_status"
[[ ! -e "$WORK/fetch-authfail/agent-bundle.json" ]] || fail "fetch-script auth refusal wrote a bundle file"
if grep -q "$WRONG_TOKEN" "$WORK/fetch-authfail.log" "$WORK/fetch-authfail/bootstrap-error.json"; then
  fail "fetch-script auth refusal leaked the wrong token"
fi

# 5. wrapper contract: materialise staged bundle, invoke pinned bootstrapper,
# run harness with generated config, strip fetch-only env, write provenance.
mkdir -p "$WORK/wrapper"
cp "$FIXTURE" "$WORK/wrapper/staged-bundle.json"
python3 - "$WORK/wrapper/manifest.json" "$DIGEST" "$VERSION_ID" "$HARNESS" "$PERSONA" "$MODEL" <<'PY'
import json
import pathlib
import sys

path, digest, version_id, harness, persona, model = sys.argv[1:]
pathlib.Path(path).write_text(
    json.dumps(
        {
            "schema_version": 1,
            "agent_version_id": version_id,
            "expected_bundle_digest": digest,
            "harness": harness,
            "persona": persona,
            "model": model,
            "prompt_path": "/home/user/prompt.md",
            "source": "farna-control",
        }
    ),
    encoding="utf-8",
)
PY
cat >"$WORK/wrapper/command.sh" <<'CMD'
echo "wrapper-harness-ok"
env | sort >"$HARNESS_ENV_DUMP"
CMD
HARNESS_ENV_DUMP="$WORK/wrapper/harness-env.txt" \
FARNA_CONTROL_AGENT_BUNDLE_PATH="$WORK/wrapper/staged-bundle.json" \
FARNA_CONTROL_AGENT_BUNDLE_TOKEN="$TOKEN" \
FARNA_CONTROL_URL="https://control.invalid" \
OPENCODE_CONFIG_CONTENT='{"plugin":[["@langfuse/opencode-observability-plugin",{"tags":["farna:run_id=smoke"]}]]}' \
FARNA_BOOTSTRAP_ERROR_PATH="$WORK/wrapper/bootstrap-error.json" \
  "$WRAPPER" --manifest "$WORK/wrapper/manifest.json" --command-file "$WORK/wrapper/command.sh" \
  >"$WORK/wrapper-run.log" 2>&1
grep -q "wrapper-harness-ok" "$WORK/wrapper-run.log" || fail "wrapper did not run the harness command"
[[ -f "$WORK/wrapper/profile/opencode.jsonc" ]] || fail "wrapper profile did not contain generated opencode.jsonc"
[[ -f "$WORK/wrapper/profile/bootstrap-provenance.json" ]] || fail "wrapper did not write provenance"
[[ ! -e "$WORK/wrapper/bootstrap-error.json" ]] || fail "wrapper wrote an error envelope on success"
if grep -q "FARNA_CONTROL_AGENT_BUNDLE_TOKEN" "$WORK/wrapper/harness-env.txt"; then fail "wrapper leaked the bundle token to harness env"; fi
if grep -q "FARNA_CONTROL_URL" "$WORK/wrapper/harness-env.txt"; then fail "wrapper leaked the control URL to harness env"; fi
grep -q "OPENCODE_CONFIG=$WORK/wrapper/profile/opencode.jsonc" "$WORK/wrapper/harness-env.txt" || fail "wrapper did not point harness OPENCODE_CONFIG at generated profile"
python3 - "$WORK/wrapper/harness-env.txt" "$PLUGIN_FILE" <<'PY'
import json
import pathlib
import sys

env = dict(line.split("=", 1) for line in pathlib.Path(sys.argv[1]).read_text(encoding="utf-8").splitlines() if "=" in line)
config = json.loads(env["OPENCODE_CONFIG_CONTENT"])
expected = [["file://" + sys.argv[2], {"tags": ["farna:run_id=smoke"]}]]
assert config["plugin"] == expected, config
PY

# 6. wrapper digest tamper fails closed with a typed envelope, no harness run
mkdir -p "$WORK/wrapper-tamper"
cp "$FIXTURE" "$WORK/wrapper-tamper/staged-bundle.json"
printf ' ' >>"$WORK/wrapper-tamper/staged-bundle.json"
cp "$WORK/wrapper/manifest.json" "$WORK/wrapper-tamper/manifest.json"
cat >"$WORK/wrapper-tamper/command.sh" <<CMD
touch "$WORK/wrapper-tamper/harness-ran"
CMD
set +e
FARNA_CONTROL_AGENT_BUNDLE_PATH="$WORK/wrapper-tamper/staged-bundle.json" \
FARNA_BOOTSTRAP_ERROR_PATH="$WORK/wrapper-tamper/error.json" \
  "$WRAPPER" --manifest "$WORK/wrapper-tamper/manifest.json" --command-file "$WORK/wrapper-tamper/command.sh" \
  >"$WORK/wrapper-tamper.log" 2>&1
WRAPPER_TAMPER_RC=$?
set -e
[[ "$WRAPPER_TAMPER_RC" -eq 78 ]] || fail "wrapper tamper expected exit 78, got $WRAPPER_TAMPER_RC"
grep -q '"error_code": "bootstrap.digest_mismatch"' "$WORK/wrapper-tamper/error.json" || fail "wrapper tamper envelope missing bootstrap.digest_mismatch"
[[ ! -e "$WORK/wrapper-tamper/harness-ran" ]] || fail "wrapper ran harness after digest tamper"
[[ ! -e "$WORK/wrapper-tamper/profile/opencode.jsonc" ]] || fail "wrapper generated profile after digest tamper"

# 7. missing bootstrapper runtime fails closed with bootstrap.runtime_missing
mkdir -p "$WORK/wrapper-missing"
cp "$WORK/wrapper/manifest.json" "$WORK/wrapper-missing/manifest.json"
cp "$WORK/wrapper/command.sh" "$WORK/wrapper-missing/command.sh"
cp "$FIXTURE" "$WORK/wrapper-missing/staged-bundle.json"
set +e
env -i PATH=/usr/bin:/bin HOME="${HOME:-/home/user}" \
  FARNA_CONTROL_AGENT_BUNDLE_PATH="$WORK/wrapper-missing/staged-bundle.json" \
  FARNA_BOOTSTRAP_ERROR_PATH="$WORK/wrapper-missing/error.json" \
  "$WRAPPER" --manifest "$WORK/wrapper-missing/manifest.json" --command-file "$WORK/wrapper-missing/command.sh" \
  >"$WORK/wrapper-missing.log" 2>&1
MISSING_RC=$?
set -e
[[ "$MISSING_RC" -eq 78 ]] || fail "missing runtime expected exit 78, got $MISSING_RC"
grep -q '"error_code": "bootstrap.runtime_missing"' "$WORK/wrapper-missing/error.json" || fail "missing runtime envelope missing bootstrap.runtime_missing"

# 8. preflight diagnostics report wrapper/bootstrapper/supported targets
"$WRAPPER" --preflight >"$WORK/preflight.json" 2>"$WORK/preflight.err"
python3 - "$WORK/preflight.json" <<'PY'
import json
import sys

report = json.load(open(sys.argv[1], encoding="utf-8"))
assert report["wrapper_present"] is True, report
assert report["bootstrapper_present"] is True, report
assert report["bootstrapper_version"], report
assert report["supported_targets"] == ["opencodev1"], report
assert report["bootstrapper_compatible"] is True, report
PY

# 9. no smoke token or control URL leaked into any log/file produced
if grep -R "$TOKEN" "$WORK" >"$WORK/token-scan.log" 2>&1; then
  fail "smoke token leaked into work artefacts/logs"
fi
if grep -R "$WRONG_TOKEN" "$WORK" >"$WORK/wrong-token-scan.log" 2>&1; then
  fail "wrong smoke token leaked into work artefacts/logs"
fi
if grep -R "control.invalid" "$WORK/wrapper/harness-env.txt" "$WORK/wrapper/profile" >"$WORK/url-scan.log" 2>&1; then
  fail "control URL leaked into harness env or profile"
fi

echo "runner image smoke passed"
