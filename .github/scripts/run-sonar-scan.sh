#!/usr/bin/env bash
# Shared SonarCloud scanner runner for ci.yml, merge-validate.yml and
# sonar-main-baseline.yml (FAR-3583).
#
# Single home for the bounded transient-failure classification, the CE-task
# failure handling and the CE task-id parsing so the three SonarCloud jobs
# cannot drift apart.
#
# Usage:
#   run-sonar-scan.sh [--oneshot] <scanner args...>
#
# Default (retry) mode: up to three attempts, retrying the known transient
# scanner failures and a server-side CE-task rejection once, as the validation
# and main-baseline scans require.
#
# --oneshot: single attempt for the PR tier, which imports no coverage and does
# not wait on the quality gate. With qualitygate.wait=false the scanner returns
# after upload, so the CE task id is parsed from the output and written to
# $GITHUB_OUTPUT as task_id (failing closed when it cannot be found).
set -uo pipefail

MODE="retry"
if [[ "${1:-}" = "--oneshot" ]]; then
  MODE="oneshot"
  shift
fi

: "${SONAR_HOST_URL:=https://sonarcloud.io}"

if [[ -z "${SCANNER:-}" ]]; then
  echo "::error::SCANNER is not set; run .github/scripts/install-sonar-scanner.sh first."
  exit 1
fi

parse_task_id() {
  local log_file="$1" task_match
  task_match="$(grep -oE 'api/ce/task\?id=[A-Za-z0-9_-]+' "$log_file" | tail -n 1 || true)"
  printf '%s' "${task_match#*id=}"
}

LOG="$(mktemp)"
trap 'rm -f "$LOG"' EXIT

if [[ "$MODE" = "oneshot" ]]; then
  set +e
  "$SCANNER" "$@" 2>&1 | tee "$LOG"
  RC=${PIPESTATUS[0]}
  set -e
  if [[ "$RC" -ne 0 ]]; then
    echo "::error::SonarCloud PR scan failed (exit ${RC}); failing closed."
    exit "$RC"
  fi
  TASK_ID="$(parse_task_id "$LOG")"
  if [[ -z "$TASK_ID" ]]; then
    echo "::error::Could not determine the SonarCloud CE task id from the scan output; failing closed."
    exit 1
  fi
  echo "task_id=${TASK_ID}" >> "${GITHUB_OUTPUT:?GITHUB_OUTPUT is not set}"
  echo "SonarCloud PR analysis uploaded; CE task ${TASK_ID}."
  exit 0
fi

CE_FAILURES=0
for attempt in 1 2 3; do
  : > "$LOG"
  set +e
  "$SCANNER" "$@" 2>&1 | tee "$LOG"
  RC=${PIPESTATUS[0]}
  set -e
  if [[ "$RC" -eq 0 ]]; then
    echo "::notice::SonarCloud scan succeeded on attempt ${attempt}/3."
    exit 0
  fi
  if grep -qE "NoSuchFileException: .*\.git/\.probe-|attempted duplicate abstract class definition" "$LOG"; then
    if [[ "$attempt" -lt 3 ]]; then
      echo "::warning::SonarCloud scan hit a known transient scanner failure (attempt ${attempt}/3); retrying."
      sleep $((attempt * 15))
    else
      echo "::warning::SonarCloud scan hit a known transient scanner failure on the final attempt (3/3); not retrying."
    fi
    continue
  fi
  if grep -qF "CE Task finished abnormally with status: FAILED" "$LOG"; then
    CE_FAILURES=$((CE_FAILURES + 1))
    TASK_ID="$(parse_task_id "$LOG")"
    CE_REASON=""
    if [[ -n "$TASK_ID" ]]; then
      CE_JSON="$(curl -sS --max-time 30 -H "Authorization: Bearer ${SONAR_TOKEN:-}" "${SONAR_HOST_URL}/api/ce/task?id=${TASK_ID}" 2>/dev/null || true)"
      CE_REASON="$(printf '%s' "$CE_JSON" | jq -r '.task.errorMessage // .errors[0].msg // empty' 2>/dev/null || true)"
      echo "::notice::SonarCloud CE task ${TASK_ID} failed server-side: ${CE_REASON:-<no errorMessage returned>}"
    fi
    if grep -qi "a newer report has already been processed" <<< "$CE_REASON"; then
      echo "::notice::SonarCloud report for this commit was superseded by a newer commit's analysis; skipping the stale report (non-fatal)."
      exit 0
    fi
    if [[ "$CE_FAILURES" -lt 2 ]] && [[ "$attempt" -lt 3 ]]; then
      echo "::warning::SonarCloud CE task rejected the report server-side (CE attempt ${CE_FAILURES}/2); retrying once."
      sleep 20
      continue
    fi
    echo "::error::SonarCloud CE task rejected the report server-side on ${CE_FAILURES}/2 attempt(s); not retrying further. Server reason: ${CE_REASON:-<no errorMessage returned>}"
    exit "$RC"
  fi
  echo "::error::SonarCloud scan failed with a non-transient error (neither the .git/.probe-* race, the security-engine duplicate-class LinkageError, nor a server-side CE task rejection); not retrying."
  exit "$RC"
done
echo "::error::SonarCloud scan still hit a known transient scanner failure after 3 attempts."
exit 1
