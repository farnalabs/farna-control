#!/usr/bin/env bash
# Build a genuine native macOS bundle. Every input is downloaded from an
# upstream source and verified before it is compiled or copied into the app.
#
# The Python runtime is the pinned python-build-standalone CPython distribution,
# not a CPython source build. The third argument selects the native architecture
# (arm64 or x86_64); arm64 remains the default for existing callers.
set -euo pipefail
# FAR-3021: the app runs Python from inside its signed bundle, so no build or
# runtime step may write __pycache__/*.pyc into it (that mutates signed bytes).
export PYTHONDONTWRITEBYTECODE=1

VERSION=${1:?version required}
BUILD_ROOT=${2:?build root required}
MACOS_ARCH=${3:-arm64}
# FAR-3045: the release's pinned runner-opencode digest, baked into the bundled
# template before packaging. Empty is allowed here so a direct/manual build can
# run the fail-closed check below against the committed value instead.
RUNNER_IMAGE_REF=${4:-}
# FAR-3045: release builds keep this true. A manual rehearsal that publishes no
# runner image passes false so the committed placeholder does not fail it.
REQUIRE_RUNNER_IMAGE_PIN=${5:-true}
# FAR-3318: the downloaded, attested mxc-<platform> artefact directory built from
# deploy/mxc/PIN.json for this architecture. Required: the executor is a
# bundled binary and a build without it must fail closed.
MXC_ARTIFACT_DIR=${6:-}
case "${MACOS_ARCH}" in
  arm64) PBS_ARCH=aarch64; PBS_MACHO_ARCH=arm64; MXC_PLATFORM=macos-arm64 ;;
  x86_64) PBS_ARCH=x86_64; PBS_MACHO_ARCH=x86_64; MXC_PLATFORM=macos-x64 ;;
  *) echo "unsupported macOS architecture: ${MACOS_ARCH}" >&2; exit 2 ;;
esac
ROOT_DIR="$(cd -- "$(dirname -- "$0")/../.." && pwd)"
# The build directory name is deliberately space-free: PostgreSQL is configured
# with --prefix inside this bundle, and its makefiles do not quote the prefix.
# The build relinks every bundled pg Mach-O to @loader_path (see the
# postgres_bundle_relink block below) so make install's absolute install names
# do not leak into the shipped, relocatable bundle. The release workflow stages
# the signed bundle into the DMG under its display name, "Farna Control.app".
APP_NAME="FarnaControl.app"
APP_ROOT="${BUILD_ROOT}/${APP_NAME}"
BUNDLE_ROOT="${APP_ROOT}/Contents/Resources/bundle"
DOWNLOADS="${BUILD_ROOT}/downloads"
mkdir -p "${DOWNLOADS}" "${BUNDLE_ROOT}" "${APP_ROOT}/Contents/MacOS" "${APP_ROOT}/Contents/Resources"

# Render the checked-in brand mark into the native icon format before signing.
# qlmanage is part of macOS and renders the canonical Farna Control square app
# icon without introducing a second logo source. iconutil then embeds the
# complete @1x/@2x icon family in Contents/Resources, where Finder and
# LaunchServices read it.
ICON_SOURCE="${ROOT_DIR}/scripts/macos/assets/farna-control-icon.svg"
ICONSET_DIR="${BUILD_ROOT}/FarnaControl.iconset"
[[ -s "${ICON_SOURCE}" ]]
rm -rf "${ICONSET_DIR}"
mkdir -p "${ICONSET_DIR}"
qlmanage -t -s 1024 -o "${BUILD_ROOT}" "${ICON_SOURCE}" >/dev/null
ICON_RENDERED="${BUILD_ROOT}/farna-control-icon.svg.png"
[[ -s "${ICON_RENDERED}" ]]
sips -z 16 16 "${ICON_RENDERED}" --out "${ICONSET_DIR}/icon_16x16.png" >/dev/null
sips -z 32 32 "${ICON_RENDERED}" --out "${ICONSET_DIR}/icon_16x16@2x.png" >/dev/null
sips -z 128 128 "${ICON_RENDERED}" --out "${ICONSET_DIR}/icon_128x128.png" >/dev/null
sips -z 256 256 "${ICON_RENDERED}" --out "${ICONSET_DIR}/icon_128x128@2x.png" >/dev/null
sips -z 256 256 "${ICON_RENDERED}" --out "${ICONSET_DIR}/icon_256x256.png" >/dev/null
sips -z 512 512 "${ICON_RENDERED}" --out "${ICONSET_DIR}/icon_256x256@2x.png" >/dev/null
sips -z 512 512 "${ICON_RENDERED}" --out "${ICONSET_DIR}/icon_512x512.png" >/dev/null
sips -z 1024 1024 "${ICON_RENDERED}" --out "${ICONSET_DIR}/icon_512x512@2x.png" >/dev/null
iconutil --convert icns --output "${APP_ROOT}/Contents/Resources/FarnaControl.icns" "${ICONSET_DIR}"
[[ -s "${APP_ROOT}/Contents/Resources/FarnaControl.icns" ]]

PBS_RELEASE=20260901
PBS_VERSION=3.12.14
PBS_TARBALL="cpython-${PBS_VERSION}+${PBS_RELEASE}-${PBS_ARCH}-apple-darwin-install_only.tar.gz"
if [[ "${MACOS_ARCH}" == arm64 ]]; then
  PBS_SHA256="3ee3ee547cedfeb7c2b16b2b7156039f7b470bb8f857e226fd3d2eb11db83c76"
else
  PBS_SHA256="2e31b23f3f1319f707d0e620b48847a0046577541d357276821f9f1b5492e0ba"
fi
PG_VERSION=16.15
PG_SHA256="4f200ca23dfb120ff9838f13ce06014aad1d3c432d16ee9f93ab2000c0eeef7b"
REDIS_VERSION=8.0.2
REDIS_SHA256="caf3c0069f06fc84c5153bd2a348b204c578de80490c73857bee01d9b5d7401f"

# A placeholder digest is a deliberate build-stop, never a release path.
case "${PBS_SHA256}" in
  REPLACE_*|'' ) echo "::error::python-build-standalone macOS ${MACOS_ARCH} SHA-256 has not been provisioned" >&2; exit 1 ;;
  * ) ;;
esac

download_verify() {
  local url=$1 output=$2 expected=$3
  curl --fail --location --proto '=https' --tlsv1.2 --retry 3 --retry-delay 2 --connect-timeout 20 -o "${output}" "${url}"
  printf '%s  %s\n' "${expected}" "${output}" | shasum -a 256 --check --strict
}

download_verify "https://github.com/astral-sh/python-build-standalone/releases/download/${PBS_RELEASE}/${PBS_TARBALL}" "${DOWNLOADS}/${PBS_TARBALL}" "${PBS_SHA256}"
download_verify "https://ftp.postgresql.org/pub/source/v${PG_VERSION}/postgresql-${PG_VERSION}.tar.gz" "${DOWNLOADS}/postgresql-${PG_VERSION}.tar.gz" "${PG_SHA256}"
download_verify "https://github.com/redis/redis/archive/refs/tags/${REDIS_VERSION}.tar.gz" "${DOWNLOADS}/redis-${REDIS_VERSION}.tar.gz" "${REDIS_SHA256}"

tar -xzf "${DOWNLOADS}/${PBS_TARBALL}" -C "${BUNDLE_ROOT}"
mv "${BUNDLE_ROOT}/python" "${BUNDLE_ROOT}/runtime"
# Verify the trusted runtime input before it becomes part of the release bundle.
file "${BUNDLE_ROOT}/runtime/bin/python3" | grep -E "Mach-O 64-bit executable ${PBS_MACHO_ARCH}" >/dev/null
otool -L "${BUNDLE_ROOT}/runtime/bin/python3" | grep -q '/usr/lib/libSystem.B.dylib'
"${BUNDLE_ROOT}/runtime/bin/python3" -B --version | grep -Fqx "Python ${PBS_VERSION}"

mkdir -p "${BUILD_ROOT}/src"
tar -xzf "${DOWNLOADS}/postgresql-${PG_VERSION}.tar.gz" -C "${BUILD_ROOT}/src"
PG_SRC="${BUILD_ROOT}/src/postgresql-${PG_VERSION}"
mkdir -p "${BUILD_ROOT}/pg-build" "${BUNDLE_ROOT}/pg"
(
  cd "${BUILD_ROOT}/pg-build"
  "${PG_SRC}/configure" --prefix="${BUNDLE_ROOT}/pg" --without-readline --without-zlib --without-icu
  make -j"$(sysctl -n hw.ncpu)"
  make install
)

# BEGIN postgres_bundle_relink
# FAR-3030: PostgreSQL is configured with --prefix inside the build tree, so
# make install bakes that absolute path into every bundled binary's
# LC_ID_DYLIB and every dylib load command. On a user machine the build path
# does not exist, dyld aborts at initdb with SIGABRT, and the launcher retries
# initdb forever. Rewrite every in-bundle reference to @loader_path so the app
# is relocatable, then fail the build if any absolute non-system path remains.
relink_postgres_bundle() {
  local pg_root=$1 old_prefix=$2 file id dep target rel
  while IFS= read -r -d '' file; do
    if ! grep -q 'Mach-O' < <(file -b "$file"); then
      continue
    fi
    id="$(otool -D "$file" | sed -n '2p')"
    while IFS= read -r dep; do
      # The LC_ID_DYLIB line is the file's own install name; -change cannot
      # rewrite it, and it is handled by -id below.
      if [[ "$dep" == "$id" ]]; then
        continue
      fi
      if [[ "$dep" == "${old_prefix}/"* ]]; then
        target="${pg_root}${dep#"${old_prefix}"}"
        rel="$(python3 - "$file" "$target" <<'PY'
import os
import sys

print(os.path.relpath(sys.argv[2], os.path.dirname(sys.argv[1])))
PY
)"
        install_name_tool -change "$dep" "@loader_path/${rel}" "$file"
      fi
    done < <(otool -L "$file" | awk 'NR>1 {print $1}')
    if [[ -n "$id" && "$id" == "${old_prefix}/"* ]]; then
      install_name_tool -id "@loader_path/$(basename "$file")" "$file"
    fi
  done < <(find "$pg_root" -type f -print0)
}

assert_no_absolute_postgres_refs() {
  local pg_root=$1 file dep offenders=0
  while IFS= read -r -d '' file; do
    if ! grep -q 'Mach-O' < <(file -b "$file"); then
      continue
    fi
    while IFS= read -r dep; do
      case "$dep" in
        /usr/lib/* | /System/*) ;;
        /*)
          printf '::error::bundled PostgreSQL binary %s references absolute path %s\n' "$file" "$dep" >&2
          offenders=1
          ;;
        # Relative and @loader_path/@rpath references are relocatable; the
        # default is intentionally a no-op.
        *) ;;
      esac
    done < <(otool -L "$file" | awk 'NR>1 {print $1}')
  done < <(find "$pg_root" -type f -print0)
  if [[ "$offenders" -ne 0 ]]; then
    return 1
  fi
}

PG_ROOT="${BUNDLE_ROOT}/pg"
relink_postgres_bundle "${PG_ROOT}" "${PG_ROOT}"
assert_no_absolute_postgres_refs "${PG_ROOT}"
# Re-sign ad-hoc so the in-build runnable proof works after install_name_tool
# invalidates the linker's ad-hoc signature. The workflow re-signs with the
# Developer ID afterwards.
while IFS= read -r -d '' file; do
  if grep -q 'Mach-O' < <(file -b "$file"); then
    codesign --force --sign - "$file"
  fi
done < <(find "${PG_ROOT}" -type f -print0)
"${PG_ROOT}/bin/initdb" --version
"${PG_ROOT}/bin/psql" --version
"${PG_ROOT}/bin/pg_dump" --version
# END postgres_bundle_relink

tar -xzf "${DOWNLOADS}/redis-${REDIS_VERSION}.tar.gz" -C "${BUILD_ROOT}/src"
REDIS_SRC="${BUILD_ROOT}/src/redis-${REDIS_VERSION}"
(
  cd "${REDIS_SRC}"
  make -j"$(sysctl -n hw.ncpu)" BUILD_TLS=no
)
# BEGIN bundled_bin_layout
# The launcher exports this directory (Contents/Resources/bundle/bin) as
# FARNA_CONTROL_BUNDLED_BIN_DIR and the supervisor resolves every bundled
# binary out of it, so this is the one authoritative location: real binaries
# stay in pg/ and redis/, and bin/ holds only in-bundle relative symlinks. A
# copy in a second directory would drift; do not add one. The build-time gate
# below resolves the directory the compiled launcher actually exports and
# verifies every name in farna.launcher.entry.REQUIRED_BUNDLED_BINARIES there.
# BEGIN markers are executed verbatim by
# backend/tests/unit/test_macos_installer_normalize.py.
mkdir -p "${BUNDLE_ROOT}/redis" "${BUNDLE_ROOT}/bin"
cp "${REDIS_SRC}/src/redis-server" "${BUNDLE_ROOT}/redis/redis-server"
cp "${REDIS_SRC}/src/redis-cli" "${BUNDLE_ROOT}/redis/redis-cli"
for binary in initdb postgres pg_isready pg_dump psql; do
  ln -s "../pg/bin/${binary}" "${BUNDLE_ROOT}/bin/${binary}"
done
for binary in redis-server redis-cli; do
  ln -s "../redis/${binary}" "${BUNDLE_ROOT}/bin/${binary}"
done
# END bundled_bin_layout

# BEGIN mxc_bundle_layout
# FAR-3318: stage the pinned MXC executor artefact into the bundle's mxc/
# directory — the path the launcher's install root resolves
# (<bundle>/mxc/mxc-exec-mac; see mxc_bundle_contract_gate below). The helper
# re-runs the pin gates, rejects a missing/tampered/symlinked artefact, copies
# the complete verified tree (assets, LICENSE, SHA256SUMS, build-info.json,
# provider-def records) and sets the POSIX executable bits the download could
# not preserve. This runs BEFORE the signing step; the workflow then signs
# every Mach-O under Contents (macho-inventory discovers this tree) and the app
# code signature seals it.
if [[ -z "${MXC_ARTIFACT_DIR}" ]]; then
  echo "::error::the pinned MXC artefact directory is required as argument 6 (macOS platform ${MXC_PLATFORM})" >&2
  exit 2
fi
python3 "${ROOT_DIR}/scripts/mxc_bundle_stage.py" stage \
  --pin "${ROOT_DIR}/deploy/mxc/PIN.json" \
  --platform "${MXC_PLATFORM}" \
  --artifact-dir "${MXC_ARTIFACT_DIR}" \
  --destination "${BUNDLE_ROOT}/mxc"
[[ -x "${BUNDLE_ROOT}/mxc/mxc-exec-mac" ]] || {
  echo "::error::staged MXC executor is missing or not executable: ${BUNDLE_ROOT}/mxc/mxc-exec-mac" >&2
  exit 1
}
[[ -s "${BUNDLE_ROOT}/mxc/LICENSE" ]] || {
  echo "::error::staged MXC licence is missing or empty: ${BUNDLE_ROOT}/mxc/LICENSE" >&2
  exit 1
}
# END mxc_bundle_layout

# Build and copy the real Vue/Vite distribution. The macOS workflow pins Node
# 22 and pnpm 11 before invoking this script; never ship an API-only bundle.
(
  cd "${ROOT_DIR}/frontend"
  pnpm install --frozen-lockfile --ignore-scripts
  pnpm run build
)
mkdir -p "${BUNDLE_ROOT}/frontend-dist"
cp -a "${ROOT_DIR}/frontend/dist/." "${BUNDLE_ROOT}/frontend-dist/"

mkdir -p "${BUNDLE_ROOT}/backend"
cp -a "${ROOT_DIR}/backend/src" "${BUNDLE_ROOT}/backend/src"
cp "${ROOT_DIR}/backend/alembic.ini" "${ROOT_DIR}/backend/pyproject.toml" "${ROOT_DIR}/backend/uv.lock" "${BUNDLE_ROOT}/backend/"
[[ -f "${BUNDLE_ROOT}/backend/alembic.ini" ]]
[[ -d "${BUNDLE_ROOT}/backend/src/farna/db/migrations" ]]
# BEGIN bundled_runner_image_ref_gate
# FAR-3045: the native bundle is built from a tag, so it does not carry the
# release-unified.yml in-checkout rewrite. Inject the release's pinned
# runner-opencode digest here (validated with the release gate's rules), then
# fail CLOSED if the packaged copy still carries the all-zero placeholder. This
# is the same failure a real 0.4.4 macOS install hit: a working Docker engine
# with a placeholder image_ref cannot dispatch the Bundled Runner.
BUNDLED_RUNNER_TEMPLATE="${BUNDLE_ROOT}/backend/src/farna/db/bundled_runner_template.py"
if [[ -n "${RUNNER_IMAGE_REF}" ]]; then
  python3 "${ROOT_DIR}/scripts/inject_bundled_runner_image_ref.py" \
    --template "${BUNDLED_RUNNER_TEMPLATE}" \
    --image-ref "${RUNNER_IMAGE_REF}"
fi
if [[ "${REQUIRE_RUNNER_IMAGE_PIN}" == "true" ]]; then
  python3 "${ROOT_DIR}/scripts/inject_bundled_runner_image_ref.py" \
    --template "${BUNDLED_RUNNER_TEMPLATE}" \
    --check
fi
# END bundled_runner_image_ref_gate
# Keep Alembic's config beside the bundled backend source. The app starts from
# launchd's data directory, so the relative script_location in alembic.ini must
# be resolved from this installed bundle rather than the build checkout.
# Build the venv against the bundled interpreter with copies, rather than copying
# the developer venv. This keeps the signed app relocatable: venv entry points
# and interpreter links resolve inside the app instead of to build-time paths.
"${BUNDLE_ROOT}/runtime/bin/python3.12" -B -m venv --copies "${BUNDLE_ROOT}/backend/.venv"
uv sync --frozen --no-dev --extra docker --no-install-project --project "${BUNDLE_ROOT}/backend" --python "${BUNDLE_ROOT}/backend/.venv/bin/python"
# FAR-3045: prove the optional Docker client is actually importable from the
# bundled runtime, not merely present in the lockfile. `docker` is an optional
# extra; without it a native install with Docker reachable degrades
# runner_workspace_reconcile with "No module named 'aiodocker'". Run the
# bundle's own interpreter with the venv site-packages so this does not depend
# on the venv's build-time pyvenv.cfg after the app is relocated.
if ! PYTHONPATH="${BUNDLE_ROOT}/backend/.venv/lib/python3.12/site-packages" \
  "${BUNDLE_ROOT}/runtime/bin/python3" -B -c 'import aiodocker'; then
  echo "::error::the bundled runtime cannot import aiodocker; the 'docker' extra was not installed, so a native install with Docker running would report runner_workspace_reconcile degraded" >&2
  exit 1
fi
# The native launcher starts the bundled interpreter directly. Its child
# supervisor processes deliberately receive an allowlisted environment that
# excludes PYTHONPATH, so make the application source importable without an
# inherited environment variable. A relative .pth keeps the installed app
# relocatable after it is copied out of the build workspace.
RUNTIME_SITE_PACKAGES="${BUNDLE_ROOT}/runtime/lib/python3.12/site-packages"
mkdir -p "${RUNTIME_SITE_PACKAGES}"
printf '%s\n' '../../../../backend/src' > "${RUNTIME_SITE_PACKAGES}/modulo-bundle.pth"
env -u PYTHONPATH -u PYTHONHOME "${BUNDLE_ROOT}/runtime/bin/python3" -B -c 'import farna.launcher.app_launch, farna.launcher.supervisor'

# Assert the installed bundle's actual launcher module emits PostgreSQL's
# server argv contract as separate elements. A shell command string would be
# the wrong contract here: the supervisor passes an argv list directly.
PYTHONPATH="${BUNDLE_ROOT}/backend/src:${BUNDLE_ROOT}/backend/.venv/lib/python3.12/site-packages" \
  "${BUNDLE_ROOT}/backend/.venv/bin/python" -B - "${BUNDLE_ROOT}" <<'PY'
from pathlib import Path
import sys

from farna.launcher.initdb import postgres_server_argv

bundle = Path(sys.argv[1])
pgdata = bundle / "runtime-contract-pgdata"
argv = postgres_server_argv(pgdata, "127.0.0.1", 18000, bundle / "bin")
assert argv == [
    str(bundle / "bin" / "postgres"),
    "-D",
    str(pgdata),
    "-h",
    "127.0.0.1",
    "-p",
    "18000",
    "-k",
    "",
], argv
assert "--host" not in argv and "--port" not in argv, argv
assert f"--pgdata={pgdata}" not in argv, argv
print(f"bundled postgres argv contract: {argv}")
PY

assert_no_escaping_symlinks() {
  local root="$1" link target resolved canonical_root
  canonical_root="$(cd "$root" && pwd -P)"
  while IFS= read -r -d '' link; do
    target="$(readlink "$link")"
    if [[ "$target" = /* ]]; then
      resolved="$target"
    else
      resolved="$(dirname "$link")/$target"
    fi
    resolved="$(python3 - "$resolved" <<'PY'
import os
import sys
print(os.path.realpath(sys.argv[1]))
PY
)"
    case "$resolved/" in
      "$canonical_root/"*) ;;
      *)
        printf '::error::symlink escapes app bundle: link=%s target=%s resolved=%s\n' "$link" "$target" "$resolved" >&2
        return 1
        ;;
    esac
  done < <(find "${root}/Contents" -type l -print0)
}

assert_no_escaping_symlinks "$APP_ROOT"

cat > "${BUILD_ROOT}/launcher.c" <<'EOF'
#include <libproc.h>
#include <mach-o/dyld.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

int main(int argc, char **argv) {
    uint32_t size = 0;
    if (_NSGetExecutablePath(NULL, &size) == 0 || size == 0) return 70;
    char *path = calloc(size + 1, 1);
    if (!path || _NSGetExecutablePath(path, &size) != 0) return 70;
    char *contents = strrchr(path, '/');
    if (!contents) return 70;
    *contents = '\0';
    char *macos = strrchr(path, '/');
    if (!macos) return 70;
    *macos = '\0';
    char bundle[4096];
    snprintf(bundle, sizeof(bundle), "%s/Resources/bundle", path);
    char python[4096];
    snprintf(python, sizeof(python), "%s/runtime/bin/python3", bundle);
    char src[4096];
    snprintf(src, sizeof(src), "%s/backend/src", bundle);
    char site[4096];
    snprintf(site, sizeof(site), "%s/backend/.venv/lib/python3.12/site-packages", bundle);
    setenv("PYTHONPATH", src, 1);
    char path_env[8192];
    snprintf(path_env, sizeof(path_env), "%s/runtime/bin:%s/pg/bin:%s/redis:%s", bundle, bundle, bundle, getenv("PATH") ? getenv("PATH") : "");
    setenv("PATH", path_env, 1);
    char bin_dir[4096];
    snprintf(bin_dir, sizeof(bin_dir), "%s/bin", bundle);
    /* The resolver reads exactly this variable name; the build gate below
       compares it with farna.launcher.entry.BUNDLED_BIN_DIR_ENV. */
    setenv("FARNA_CONTROL_BUNDLED_BIN_DIR", bin_dir, 1);
    /* FAR-3318: the OS-sandbox executor resolver looks under
       <install_root>/mxc/<executor>, using farna.launcher.env_contract
       INSTALL_ROOT_ENV. The bundled MXC tree lives at <bundle>/mxc, so the
       launcher states the bundle root as the install root. The build gate
       below proves the exported name and that the resolver finds the staged
       executor there. */
    setenv("FARNA_CONTROL_INSTALL_ROOT", bundle, 1);
    char frontend_dist[4096];
    snprintf(frontend_dist, sizeof(frontend_dist), "%s/frontend-dist", bundle);
    /* The names are the shared service contract in
       farna.launcher.env_contract; the spa_env_contract_gate below reads them
       back out of this source and fails THIS BUILD on any drift. The consumers
       are farna.api.main._SERVE_SPA_ENV / _FRONTEND_DIST_ENV: FAR-2563/FAR-2564
       was the pre-rebrand spelling exported here while nothing read it,
       so the installed app never mounted the SPA and "/" returned the API JSON
       instead of the SPA entry document. backend/tests/unit/launcher/
       test_native_shim_env_contract.py derives both sides from the real files
       and fails when a launcher sets a name Python never reads. */
    setenv("FARNA_CONTROL_SERVE_SPA", "1", 1);
    setenv("FARNA_CONTROL_FRONTEND_DIST", frontend_dist, 1);
    /* FAR-3085/FAR-3083: the browser first-run setup flag is NOT set here, and
       must not be. It is a default, not a lock. The launcher opts the bundle in
       by composing FARNA_CONTROL_FIRST_RUN_SETUP=1 into the config.env it writes
       on start (farna.launcher.config_source.compose_config). Forcing it into
       the process environment with setenv(..., 1) would outrank BOTH a persisted
       config.env value and the operator's own exported value, so disabling
       /setup would be silently undone on the next boot. Letting config_source
       derive it preserves the documented env > config.env > derived priority. */
    char final_pythonpath[12288];
    snprintf(final_pythonpath, sizeof(final_pythonpath), "%s:%s", src, site);
    setenv("PYTHONPATH", final_pythonpath, 1);
    /* FAR-3021: `-B` disables bytecode writing from the very first import. The
       stdlib `encodings` cache is written during interpreter startup, BEFORE an
       environment variable set here can take effect, so `-B` is the startup
       guarantee. The env var below remains belt-and-braces so child processes
       inherit the same policy. putenv is deliberate: the SPA env contract gate
       scans every setenv call whose value is "1", and that shape is reserved
       for the runtime enable flag (the serving flag), never for a value that
       carries data. */
    putenv("PYTHONDONTWRITEBYTECODE=1");
    char **child = calloc((size_t)argc + 4, sizeof(char *));
    if (!child) return 70;
    child[0] = python;
    child[1] = "-B";
    child[2] = "-c";
    if (argc == 1) {
        /* A Finder double-click passes no arguments: launch the app, not the CLI. */
        child[3] = "import sys; sys.argv[0] = 'farna-control'; from farna.launcher.app_launch import main; raise SystemExit(main())";
        child[4] = NULL;
        execv(python, child);
        perror("Farna Control launcher execv");
        return 127;
    }
    child[3] = "import sys; sys.argv[0] = 'farna-control'; from farna.cli.main import cli; cli()";
    for (int i = 1; i < argc; ++i) child[i + 3] = argv[i];
    child[argc + 3] = NULL;
    execv(python, child);
    perror("Farna Control launcher execv");
    return 127;
}
EOF
clang -Wall -Wextra -Werror -o "${APP_ROOT}/Contents/MacOS/FarnaControl" "${BUILD_ROOT}/launcher.c"
chmod 755 "${APP_ROOT}/Contents/MacOS/FarnaControl"

# Producer/consumer contract gate (FAR-2554). The launcher exports an env name
# and a bin-dir expression; the packaged resolver reads that name and resolves
# that directory. Both are read back out of the compiled launcher's source and
# fed to the resolver, so a rename on either side, or a layout move, fails THIS
# BUILD instead of the installed app's first boot ("bundled binaries not found
# at .../runtime/bundled/bin", an env value the resolver never read).
# BEGIN bundled_bin_dir_contract_gate
LAUNCHER_BIN_DIR_ENV="$(sed -n 's/.*setenv("\([A-Za-z_][A-Za-z0-9_]*\)", bin_dir, 1).*/\1/p' "${BUILD_ROOT}/launcher.c")"
LAUNCHER_BIN_DIR_FORMAT="$(sed -n 's/.*snprintf(bin_dir, sizeof(bin_dir), "\([^"]*\)", bundle).*/\1/p' "${BUILD_ROOT}/launcher.c")"
if [[ -z "${LAUNCHER_BIN_DIR_ENV}" || -z "${LAUNCHER_BIN_DIR_FORMAT}" ]]; then
  echo "::error::could not read the bundled bin dir contract from ${BUILD_ROOT}/launcher.c (env name or bin dir expression is missing)" >&2
  exit 1
fi
LAUNCHER_BIN_DIR="${LAUNCHER_BIN_DIR_FORMAT/\%s/${BUNDLE_ROOT}}"
PYTHONPATH="${BUNDLE_ROOT}/backend/src:${BUNDLE_ROOT}/backend/.venv/lib/python3.12/site-packages" \
  env "${LAUNCHER_BIN_DIR_ENV}=${LAUNCHER_BIN_DIR}" \
  "${BUNDLE_ROOT}/backend/.venv/bin/python" -B - "${BUNDLE_ROOT}" "${LAUNCHER_BIN_DIR_ENV}" "${LAUNCHER_BIN_DIR}" <<'PY'
import sys
from pathlib import Path

from farna.launcher.entry import BUNDLED_BIN_DIR_ENV, REQUIRED_BUNDLED_BINARIES, resolve_bin_dir

bundle = Path(sys.argv[1])
exported_env_name = sys.argv[2]
exported_bin_dir = Path(sys.argv[3])
errors = []
if exported_env_name != BUNDLED_BIN_DIR_ENV:
    errors.append(f"launcher exports {exported_env_name!r} but the resolver reads {BUNDLED_BIN_DIR_ENV!r}")
resolved = resolve_bin_dir()
if resolved != exported_bin_dir:
    errors.append(f"launcher exports {exported_bin_dir} but the resolver returns {resolved}")
if resolved != bundle / "bin":
    errors.append(f"the bundle installs binaries into {bundle / 'bin'} but the launcher resolves {resolved}")
missing = [name for name in REQUIRED_BUNDLED_BINARIES if not (resolved / name).exists()]
if missing:
    errors.append(f"missing from the launcher-resolved bin dir {resolved}: {', '.join(missing)}")
if errors:
    for error in errors:
        print(f"::error::{error}", file=sys.stderr)
    raise SystemExit(1)
print(f"bundled bin dir contract: env={BUNDLED_BIN_DIR_ENV} dir={resolved} binaries={len(REQUIRED_BUNDLED_BINARIES)}")
PY
# END bundled_bin_dir_contract_gate

# SPA env contract gate (FAR-2563). The launcher exports the single-port SPA
# flag and the dist directory; farna.api.main reads those names. FAR-2563 was
# the third rebrand drift: this launcher exported a pre-rebrand spelling while
# the API read FARNA_CONTROL_*, so the built SPA was never
# mounted and every installed app answered "/" with 404. Read the exported
# names back out of the compiled source and hold them against the registry, and
# hold the dist value against the directory the layout block populates.
# BEGIN spa_env_contract_gate
# The launcher exports the single-port SPA serve flag with the literal "1" and
# the dist directory; hold each against the registry constant Python reads.
# (The browser first-run setup flag is deliberately NOT exported here: it is
# composed into config.env by config_source so an operator's value can win. A
# gate that required it here would re-introduce the hard-lock this replaces.)
LAUNCHER_ONE_SETENV_ENVS="$(sed -n 's/.*setenv("\([A-Za-z_][A-Za-z0-9_]*\)", "1", 1).*/\1/p' "${BUILD_ROOT}/launcher.c")"
LAUNCHER_FRONTEND_DIST_ENV="$(sed -n 's/.*setenv("\([A-Za-z_][A-Za-z0-9_]*\)", frontend_dist, 1).*/\1/p' "${BUILD_ROOT}/launcher.c")"
LAUNCHER_FRONTEND_DIST_FORMAT="$(sed -n 's/.*snprintf(frontend_dist, sizeof(frontend_dist), "\([^"]*\)", bundle).*/\1/p' "${BUILD_ROOT}/launcher.c")"
if [[ -z "${LAUNCHER_ONE_SETENV_ENVS}" || -z "${LAUNCHER_FRONTEND_DIST_ENV}" || -z "${LAUNCHER_FRONTEND_DIST_FORMAT}" ]]; then
  echo "::error::could not read the SPA env contract from ${BUILD_ROOT}/launcher.c (serve flag, dist dir name or dist expression is missing)" >&2
  exit 1
fi
LAUNCHER_FRONTEND_DIST="${LAUNCHER_FRONTEND_DIST_FORMAT/\%s/${BUNDLE_ROOT}}"
PYTHONPATH="${BUNDLE_ROOT}/backend/src:${BUNDLE_ROOT}/backend/.venv/lib/python3.12/site-packages" \
  "${BUNDLE_ROOT}/backend/.venv/bin/python" -B - "${BUNDLE_ROOT}" "${LAUNCHER_ONE_SETENV_ENVS}" "${LAUNCHER_FRONTEND_DIST_ENV}" "${LAUNCHER_FRONTEND_DIST}" <<'PY'
import sys
from pathlib import Path

from farna.launcher.env_contract import (
    FRONTEND_DIST_ENV,
    SERVE_SPA_ENV,
    read_env,
)

bundle = Path(sys.argv[1])
exported_one_flags = {line for line in sys.argv[2].splitlines() if line}
exported_dist = sys.argv[3]
exported_dist_dir = Path(sys.argv[4])
errors = []
# Each required name must be present in the C source, in BOTH directions:
# renaming the C spelling drops the name from this set, and renaming the Python
# constant makes the new spelling absent from it.
if SERVE_SPA_ENV not in exported_one_flags:
    errors.append(f'launcher does not set {SERVE_SPA_ENV!r} to "1" (it sets {sorted(exported_one_flags)})')
if exported_dist != FRONTEND_DIST_ENV:
    errors.append(f"launcher exports {exported_dist!r} but the API reads {FRONTEND_DIST_ENV!r}")
if exported_dist_dir != bundle / "frontend-dist":
    errors.append(f"launcher exports the SPA dist {exported_dist_dir} but the layout populates {bundle / 'frontend-dist'}")
if errors:
    for error in errors:
        print(f"::error::{error}", file=sys.stderr)
    raise SystemExit(1)
# The reader must resolve exactly what this launcher exports; there is one
# namespace, so a drifted export name cannot silently strand the SPA.
source = {name: "1" for name in exported_one_flags}
source[exported_dist] = str(exported_dist_dir)
resolved_dist = Path(read_env(source, FRONTEND_DIST_ENV))
if resolved_dist != exported_dist_dir:
    print(f"::error::read_env({FRONTEND_DIST_ENV!r}) returned {resolved_dist}, not the exported {exported_dist_dir}", file=sys.stderr)
    raise SystemExit(1)
print(f"spa env contract: one-flags={sorted(exported_one_flags)} dist={FRONTEND_DIST_ENV} dir={resolved_dist}")
PY
# END spa_env_contract_gate

# BEGIN mxc_bundle_contract_gate
# FAR-3318: the launcher must export the install-root env name the product
# resolver reads (farna.launcher.env_contract.INSTALL_ROOT_ENV) pointing at
# this bundle, and the staged <bundle>/mxc/mxc-exec-mac must be what the real
# product resolver returns for that install root. Also prove every staged MXC
# asset is a Mach-O file (a wrong-OS artefact must fail the build here, before
# signing and notarization).
MXC_INSTALL_ROOT_ENV="$(sed -n 's/.*setenv("\([A-Za-z_][A-Za-z0-9_]*\)", bundle, 1).*/\1/p' "${BUILD_ROOT}/launcher.c")"
if [[ -z "${MXC_INSTALL_ROOT_ENV}" ]]; then
  echo "::error::could not read the MXC install-root env contract from ${BUILD_ROOT}/launcher.c (no setenv(..., bundle, 1) export found)" >&2
  exit 1
fi
PYTHONPATH="${BUNDLE_ROOT}/backend/src:${BUNDLE_ROOT}/backend/.venv/lib/python3.12/site-packages" \
  env -u FARNA_CONTROL_MXC_EXECUTOR "${MXC_INSTALL_ROOT_ENV}=${BUNDLE_ROOT}" \
  "${BUNDLE_ROOT}/backend/.venv/bin/python" -B - "${BUNDLE_ROOT}" "${MXC_INSTALL_ROOT_ENV}" <<'PY'
import json
import struct
import sys
from pathlib import Path

from farna.core.runtime_provider.process_sandbox import resolve_mxc_executor
from farna.launcher.env_contract import INSTALL_ROOT_ENV, default_install_root

bundle = Path(sys.argv[1])
exported_env_name = sys.argv[2]
errors = []
if exported_env_name != INSTALL_ROOT_ENV:
    errors.append(f"launcher exports {exported_env_name!r} but the resolver reads {INSTALL_ROOT_ENV!r}")
if default_install_root() != bundle:
    errors.append(f"default_install_root() returned {default_install_root()} for the launcher's export, expected {bundle}")
resolved = resolve_mxc_executor(install_root=str(bundle), platform="darwin")
expected = bundle / "mxc" / "mxc-exec-mac"
if resolved != str(expected):
    errors.append(f"the product resolver returned {resolved!r}, expected the bundled executor {str(expected)!r}")
mxc_dir = bundle / "mxc"
if not (mxc_dir / "LICENSE").is_file() or (mxc_dir / "LICENSE").stat().st_size == 0:
    errors.append(f"MXC licence is missing or empty at {mxc_dir / 'LICENSE'}")
build_info = json.loads((mxc_dir / "build-info.json").read_text(encoding="utf-8"))
thin = {b"\xfe\xed\xfa\xce", b"\xfe\xed\xfa\xcf", b"\xce\xfa\xed\xfe", b"\xcf\xfa\xed\xfe"}
fat = {b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"}
for record in build_info.get("assets", []):
    name = record["name"]
    path = mxc_dir / name
    header = path.read_bytes()[:8]
    magic = header[:4]
    is_macho = magic in thin or (magic in fat and len(header) == 8 and 0 < struct.unpack(">I", header[4:8])[0] < 20)
    if not is_macho:
        errors.append(f"staged MXC asset {name} is not a Mach-O file")
if errors:
    for error in errors:
        print(f"::error::{error}", file=sys.stderr)
    raise SystemExit(1)
print(f"MXC bundle contract: install_root={bundle} executor={resolved} assets={len(build_info.get('assets', []))}")
PY
# END mxc_bundle_contract_gate

# Single source of truth for the app-bundle metadata: the shared helper in
# scripts/ owns the Info.plist contents (the gate0 filter watches it too).
(
  cd "${APP_ROOT}/Contents"
  "${ROOT_DIR}/scripts/create-macos-info-plist.sh" "${VERSION}" "Info.plist" "${MACOS_ARCH}"
)

# FAR-3021: purge every build-time bytecode artefact before the bundle is
# signed. Python leaves __pycache__/*.pyc wherever it imports a module, and the
# signed app must be byte-stable on first run (the launcher exports
# PYTHONDONTWRITEBYTECODE=1 so the interpreter stops writing new ones).
find "${BUNDLE_ROOT}" -type d -name '__pycache__' -prune -exec rm -rf {} +
find "${BUNDLE_ROOT}" -type f -name '*.pyc' -delete
# Fail CLOSED: a pipe into grep would report grep's status, so a find error
# would read as "no match" under pipefail and let a dirty bundle through.
PYC_FOUND="$(find "${BUNDLE_ROOT}" \( -type d -name '__pycache__' -o -type f -name '*.pyc' \) -print -quit)" || {
  echo "::error::find failed while verifying the bytecode purge under ${BUNDLE_ROOT}" >&2
  exit 1
}
[[ -z "$PYC_FOUND" ]] || {
  echo "::error::bundled Python bytecode (__pycache__/*.pyc) remains under ${BUNDLE_ROOT}: ${PYC_FOUND}; the signed bundle would mutate on first run" >&2
  exit 1
}

# Release identity stamp (FAR-2589). farna.version reads <bundle>/VERSION
# ("bundle-v<X.Y.Z>", the same format bundle-release.yml writes for the Linux
# bundle) once the app's Contents/Info.plist marks this as a macOS bundle. The
# bundled venv is synced with --no-install-project, so without this stamp the
# installed app's /healthz/ready reported "0.0.0-dev". The gate imports the
# bundled farna.version through the bundled interpreter (the .pth above, no
# inherited PYTHONPATH) and fails THIS BUILD unless it reports VERSION.
# BEGIN bundle_version_stamp
printf 'bundle-v%s\n' "${VERSION}" > "${BUNDLE_ROOT}/VERSION"
BUNDLED_REPORTED_VERSION="$(env -u PYTHONPATH -u PYTHONHOME "${BUNDLE_ROOT}/runtime/bin/python3" -B -c 'from farna.version import get_version; print(get_version())')"
if [[ "${BUNDLED_REPORTED_VERSION}" != "${VERSION}" ]]; then
  echo "::error::the bundled farna.version reports '${BUNDLED_REPORTED_VERSION}', expected the build version '${VERSION}' (stamp ${BUNDLE_ROOT}/VERSION)" >&2
  exit 1
fi
echo "bundle version stamp: ${BUNDLED_REPORTED_VERSION}"
# END bundle_version_stamp
file "${APP_ROOT}/Contents/MacOS/FarnaControl"
"${BUNDLE_ROOT}/pg/bin/postgres" --version
"${BUNDLE_ROOT}/redis/redis-server" --version
"${APP_ROOT}/Contents/MacOS/FarnaControl" --help >/dev/null
