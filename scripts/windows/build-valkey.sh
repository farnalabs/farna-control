#!/usr/bin/env bash
# Build Valkey for the Windows bundle from pinned upstream source (FAR-2323).
#
# Upstream Valkey is POSIX-only: it has no native Windows support and the
# maintainers reject it (valkey-io/valkey PR #3427), and mingw-w64 has no POSIX
# layer (no fork/pthread/pipe/unix sockets), so the server cannot be built with
# the mingw-w64 toolchain. This script therefore builds it with the MSYS2 POSIX
# toolchain (MSYSTEM=MSYS), whose binaries link msys-2.0.dll. That DLL and every
# other runtime DLL reported by ldd are copied beside the executables so the
# bundle can ship them, and a real PING/SET/GET smoke proves the produced binary
# boots before it is staged.
#
# This runs on the windows-latest runner inside an msys2 shell; it is not
# exercised on Linux. It fails closed on a source-pin mismatch, a missing
# executable, a missing runtime DLL, or a server that does not answer PING.
#
# Usage: build-valkey.sh <output-dir>
#   Environment:
#     VALKEY_SOURCE_REPO    git URL of the pinned upstream repository
#     VALKEY_SOURCE_COMMIT  exact commit to build (40 hex chars)
#     VALKEY_VERSION        released version carried by that commit (e.g. 9.1.3)
#
# Writes <output-dir>/bin/{valkey-server.exe,valkey-cli.exe} plus their runtime
# DLLs. The caller renames the executables to the canonical redis-* names when it
# stages the bundle. Exits 0 only when the version matches and PING returns PONG.
set -euo pipefail

REPO_URL="${VALKEY_SOURCE_REPO:?VALKEY_SOURCE_REPO must be set}"
COMMIT="${VALKEY_SOURCE_COMMIT:?VALKEY_SOURCE_COMMIT must be set}"
VERSION="${VALKEY_VERSION:?VALKEY_VERSION must be set}"
OUTPUT_DIR="${1:?usage: build-valkey.sh <output-dir>}"

command -v git >/dev/null 2>&1 || { echo "build-valkey: git is required" >&2; exit 1; }
command -v make >/dev/null 2>&1 || { echo "build-valkey: make is required" >&2; exit 1; }
command -v gcc >/dev/null 2>&1 || { echo "build-valkey: gcc is required" >&2; exit 1; }
command -v ldd >/dev/null 2>&1 || { echo "build-valkey: ldd is required to collect runtime DLLs" >&2; exit 1; }

source_dir="$(mktemp -d "${TMPDIR:-/tmp}/valkey-src.XXXXXX")"
smoke_dir="$(mktemp -d "${TMPDIR:-/tmp}/valkey-smoke.XXXXXX")"
server_pid=''

cleanup() {
    if [[ -n "$server_pid" ]] && kill -0 "$server_pid" 2>/dev/null; then
        kill -9 "$server_pid" 2>/dev/null || true
        wait "$server_pid" 2>/dev/null || true
    fi
    rm -rf "$source_dir" "$smoke_dir"
}
trap cleanup EXIT

echo "build-valkey: pinning ${REPO_URL} at ${COMMIT} (version ${VERSION})"
git init --quiet "$source_dir/repo"
git -C "$source_dir/repo" remote add origin "$REPO_URL"
# Fetch the released tag by name so it is available to compare against, but
# build from the pinned COMMIT - tag objects are mutable, the commit is not.
if git -C "$source_dir/repo" fetch --quiet --depth 1 origin "refs/tags/${VERSION}:refs/tags/${VERSION}" 2>/dev/null; then
    tag_commit="$(git -C "$source_dir/repo" rev-parse "refs/tags/${VERSION}^{commit}")"
    if [[ "$tag_commit" != "$COMMIT" ]]; then
        echo "build-valkey: tag ${VERSION} resolves to ${tag_commit}, which is not the pinned commit ${COMMIT}" >&2
        exit 1
    fi
else
    echo "build-valkey: tag ${VERSION} was not fetchable; fetching the pinned commit directly"
    git -C "$source_dir/repo" fetch --quiet --depth 1 origin "$COMMIT"
fi
git -C "$source_dir/repo" checkout --quiet --detach "$COMMIT"
checked_out="$(git -C "$source_dir/repo" rev-parse HEAD)"
if [[ "$checked_out" != "$COMMIT" ]]; then
    echo "build-valkey: checked-out commit ${checked_out} does not equal the pinned commit ${COMMIT}" >&2
    exit 1
fi
# The pinned commit must carry the release version this bundle claims. version.h
# is committed, so this is an exact, offline guard rather than a git-describe
# guess.
if ! grep -q "VALKEY_VERSION \"${VERSION}\"" "$source_dir/repo/src/version.h"; then
    echo "build-valkey: src/version.h at ${COMMIT} does not declare VALKEY_VERSION \"${VERSION}\"" >&2
    exit 1
fi

# MSYS2 portability (FAR-2323): src/fmacros.h defines _GNU_SOURCE only under
# __linux__. debug.c uses Dl_info and dladdr unconditionally, and MSYS2's
# <dlfcn.h> - like glibc - keeps them behind __GNU_VISIBLE, i.e. visible only
# when _GNU_SOURCE is defined. Without it the pinned source does not compile
# ("unknown type name 'Dl_info'" and "implicit declaration of function
# 'dladdr'"). Extend the guard to the MSYS2 POSIX toolchain (_GNU_SOURCE is
# what the Linux build defines via the same block); nothing else about the
# pinned source changes. Fail closed if the pinned fmacros.h layout has moved.
if ! sed -i 's/^#if defined(__linux__)$/#if defined(__linux__) || defined(__MSYS__) || defined(__CYGWIN__)/' "$source_dir/repo/src/fmacros.h"; then
    echo "build-valkey: failed to apply the MSYS2 _GNU_SOURCE portability patch" >&2
    exit 1
fi
if ! grep -q "defined(__MSYS__)" "$source_dir/repo/src/fmacros.h"; then
    echo "build-valkey: MSYS2 _GNU_SOURCE portability patch did not apply; the pinned fmacros.h layout has changed" >&2
    exit 1
fi

echo "build-valkey: building with $(gcc --version | head -n 1)"
# MALLOC=libc skips jemalloc (which does not build under MSYS2); TLS is off so no
# OpenSSL headers are needed. This is the standard upstream build, just with the
# portable allocator.
make -C "$source_dir/repo" -j"$(nproc)" MALLOC=libc BUILD_TLS=no

server_exe="$source_dir/repo/src/valkey-server.exe"
cli_exe="$source_dir/repo/src/valkey-cli.exe"
for exe in "$server_exe" "$cli_exe"; do
    if [[ ! -f "$exe" ]]; then
        echo "build-valkey: expected build output is missing: $exe" >&2
        exit 1
    fi
done

echo "build-valkey: verifying --version"
version_output="$("$server_exe" --version)"
echo "  $version_output"
case "$version_output" in
    *"v=${VERSION}"*) ;;
    *)
        echo "build-valkey: built server does not report v=${VERSION}" >&2
        exit 1
        ;;
esac

echo "build-valkey: proving the server answers PING (real start, not --version)"
port=$(( (RANDOM % 1000) + 5000 ))
conf="$smoke_dir/valkey.conf"
{
    echo "bind 127.0.0.1"
    echo "port ${port}"
    echo "daemonize no"
    echo "save \"\""
    echo "appendonly no"
    echo "logfile \"\""
    echo "dir ${smoke_dir}"
} >"$conf"
"$server_exe" "$conf" >"$smoke_dir/server.log" 2>&1 &
server_pid=$!
pong=''
for _ in $(seq 1 60); do
    if ! kill -0 "$server_pid" 2>/dev/null; then
        echo "build-valkey: server exited before answering PING; log follows:" >&2
        cat "$smoke_dir/server.log" >&2 || true
        exit 1
    fi
    if pong="$("$cli_exe" -h 127.0.0.1 -p "$port" ping 2>/dev/null)" && [[ "$pong" = 'PONG' ]]; then
        break
    fi
    sleep 0.5
done
if [[ "$pong" != 'PONG' ]]; then
    echo "build-valkey: server did not answer PING (last response: '${pong}'); log follows:" >&2
    cat "$smoke_dir/server.log" >&2 || true
    exit 1
fi
set_reply="$("$cli_exe" -h 127.0.0.1 -p "$port" set build-valkey-smoke ok)"
get_reply="$("$cli_exe" -h 127.0.0.1 -p "$port" get build-valkey-smoke)"
if [[ "$set_reply" != 'OK' ]] || [[ "$get_reply" != 'ok' ]]; then
    echo "build-valkey: SET/GET smoke failed (SET='${set_reply}' GET='${get_reply}')" >&2
    exit 1
fi
kill "$server_pid" 2>/dev/null || true
wait "$server_pid" 2>/dev/null || true
server_pid=''
echo "build-valkey: PING/SET/GET smoke passed"

mkdir -p "$OUTPUT_DIR/bin"
cp "$server_exe" "$OUTPUT_DIR/bin/valkey-server.exe"
cp "$cli_exe" "$OUTPUT_DIR/bin/valkey-cli.exe"

# Ship every MSYS2 runtime DLL the executables need. ldd on MSYS2 reports the
# msys-2.0 POSIX layer plus the gcc support DLLs (all under /usr/bin) AND the
# Windows system DLLs (under /c/Windows/...). Only the MSYS2-installed DLLs may
# be shipped - copying the OS's own DLLs into bin/ would shadow the host's and is
# never what a redistribution should do - so the copy is scoped to /usr/bin.
runtime_dlls="$(mktemp "${TMPDIR:-/tmp}/valkey-dlls.XXXXXX")"
for exe in "$OUTPUT_DIR/bin/valkey-server.exe" "$OUTPUT_DIR/bin/valkey-cli.exe"; do
    ldd "$exe" | awk '/=>/ {print $3}' | grep -E '^/usr/bin/.*\.dll$' || true
done | sort -u >"$runtime_dlls"
while IFS= read -r dll; do
    [[ -n "$dll" ]] || continue
    if [[ -f "$dll" ]]; then
        cp "$dll" "$OUTPUT_DIR/bin/$(basename "$dll")"
    fi
done <"$runtime_dlls"
rm -f "$runtime_dlls"

if [[ ! -f "$OUTPUT_DIR/bin/msys-2.0.dll" ]]; then
    echo "build-valkey: msys-2.0.dll was not collected beside the executables; the produced binaries would not load on the operator's host" >&2
    exit 1
fi

echo "build-valkey: staged $(ls -1 "$OUTPUT_DIR/bin" | wc -l) files into $OUTPUT_DIR/bin"
ls -1 "$OUTPUT_DIR/bin"
