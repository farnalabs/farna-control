#!/usr/bin/env bash
# Verified SonarScanner CLI installer shared by ci.yml, merge-validate.yml and
# sonar-main-baseline.yml (FAR-3583).
#
# Single home for the pinned scanner version, the download URL and the GPG
# signing key, so the three SonarCloud workflows cannot drift apart. The
# archive is downloaded over HTTPS, its detached signature is verified against
# the pinned key, and only then extracted; an unverifiable download fails
# closed. The installed binary path is exported as SCANNER for later steps.
set -euo pipefail

SONAR_SCANNER_VERSION="${SONAR_SCANNER_VERSION:-8.1.0.6389}"
SONAR_SCANNER_BINARIES_URL="${SONAR_SCANNER_BINARIES_URL:-https://binaries.sonarsource.com/Distribution/sonar-scanner-cli}"
SONAR_SCANNER_GPG_KEY="${SONAR_SCANNER_GPG_KEY:-679F1EE92B19609DE816FDE81DB198F93525EC1A}"

ZIP_URL="${SONAR_SCANNER_BINARIES_URL}/sonar-scanner-cli-${SONAR_SCANNER_VERSION}-linux-x64.zip"
INSTALL_DIR="${RUNNER_TOOL_CACHE:-/opt/hostedtoolcache}/sonar-scanner-cli/manual"
mkdir -p "$INSTALL_DIR"
curl -sSL --proto '=https' --proto-redir '=https' --retry 3 --retry-delay 5 --max-time 300 -o /tmp/sonar-cli.zip "$ZIP_URL"
curl -sSL --proto '=https' --proto-redir '=https' --retry 3 --retry-delay 5 --max-time 60 -o /tmp/sonar-cli.zip.asc "${ZIP_URL}.asc"
for attempt in 1 2 3; do
  if gpg --batch --keyserver hkps://keyserver.ubuntu.com \
       --keyserver-options timeout=30 \
       --recv-keys "$SONAR_SCANNER_GPG_KEY"; then
    break
  fi
  if [[ "$attempt" -eq 3 ]]; then
    echo "::error::gpg keyserver fetch failed after 3 attempts; failing closed (no unverified fallback)."
    exit 1
  fi
  echo "::warning::gpg keyserver fetch failed (attempt ${attempt}/3); retrying."
  sleep $((attempt * 5))
done
gpg --batch --verify /tmp/sonar-cli.zip.asc /tmp/sonar-cli.zip
unzip -q -o /tmp/sonar-cli.zip -d "$INSTALL_DIR"
SCANNER="$INSTALL_DIR/sonar-scanner-${SONAR_SCANNER_VERSION}-linux-x64/bin/sonar-scanner"
[[ -x "$SCANNER" ]]
echo "SCANNER=$SCANNER" >> "$GITHUB_ENV"
"$SCANNER" --version
