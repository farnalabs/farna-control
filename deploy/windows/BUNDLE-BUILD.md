# Windows native bundle: build and installer compile

`deploy/windows/modulo.iss` compiles a Windows installer around a **native
Windows bundle directory**. The installer is fail-closed: it refuses to compile
unless the bundle's required inputs are present, so a partial artifact or a
relabelled Linux build can never be published as a Windows installer. Windows
native packaging is Beta scope: the Alpha release path does not build, sign or
publish it.

## How the bundle directory is built

`.github/workflows/windows-artifacts.yml` (push to `main` on the pinned inputs,
weekly schedule, or `workflow_dispatch`) builds and stages the payload on a
Windows runner:

1. Builds Garnet from a pinned upstream commit with the pinned .NET 10 SDK
   (`10.0.405`, installed into an isolated SDK root so the runner's newer
   preinstalled SDK cannot be selected; published self-contained for win-x64),
   and downloads and sha256-verifies the remaining third-party archives pinned
   in `scripts/bundle-versions-windows.env` (python-build-standalone CPython,
   PostgreSQL). See
   [Garnet: built from pinned upstream source](#garnet-built-from-pinned-upstream-source-far-2323).
2. Builds the frontend (`frontend/dist`) and compiles the native launcher from
   `scripts/windows/modulo-launcher.c` with `scripts/windows/build-launcher.ps1`
   (MSVC by default, `-Compiler clang-cl` also supported).
3. Stages the layout with `Invoke-WindowsBundleStaging` (defined in
   `scripts/windows/build-launcher.ps1`): `runtime/python`, `runtime/bin`,
   `backend/src` plus the backend root files staged beside it -
   `backend/alembic.ini` (required; staging fails loudly if the source has none)
   and `backend/pyproject.toml` / `backend/uv.lock` when present in the backend
   root - then `frontend-dist` and `bin/modulo.exe`, writes the root
   `modulo-runtime.json` marker, then stages the runtime payload from
   `-PostgresSource` (a PostgreSQL install prefix: `bin`, `share`, `lib`),
   `-GarnetSource` (the Garnet self-contained publish directory: `GarnetServer.exe`
   plus the bundled .NET runtime and assemblies) and `-MxcSource` (the verified
   pinned MXC `mxc-windows-x64` artefact staged by
   `scripts/mxc_bundle_stage.py`). The PostgreSQL executables and the whole
   Garnet publish output join `bin/`, and `share/` and `lib/` sit beside it,
   because PostgreSQL finds them by trimming its own executable's `bin/`
   directory - see the payload contract below. The MXC tree lands at `mxc/`:
   `wxc-exec.exe`, `wxc-host-prep.exe`, `winhttp-proxy-shim.exe`, `plm.exe`,
   `LICENSE`, `SHA256SUMS`, `build-info.json` and `provider-def/`.
4. Runs `scripts/windows/check_windows_bundle_payload.py` against the produced
   tree (including the `mxc/` executor/licence/SHA256SUMS checks), smoke-tests
   the bundled MXC executor (`scripts/mxc_bundle_smoke.py`), boots the staged
   GarnetServer and proves it answers AUTH/PING and SET/GET over RESP, verifies
   the staged binaries (including the Docker client and launcher imports),
   writes `manifest.json` (including an `mxc` provenance record from
   `mxc/build-info.json`), and uploads the payload archive as the
   `windows-native-artifacts` artifact. The release's pinned runner image
   reference is injected into the staged `backend/src` first, so the archive
   carries the real pin - see the Bundled Runner section below.

## Garnet: built from pinned upstream source (FAR-2323)

The Windows bundle ships **Garnet** (`microsoft/garnet`, MIT, native Windows/
.NET, RESP-compatible) as its Redis-compatible server. It replaced the
MSYS2-built Valkey (which in turn replaced a third-party prebuilt ZIP): the
MSYS Valkey build failed on Windows first on config-path translation and then
on socket bind with EACCES on a free port. Memurai was rejected as commercial.
Garnet covers the commands SAQ and the rate bucket use (`EVAL`/`EVALSHA`,
pub/sub, `BRPOPLPUSH`, sorted sets, hashes, `SETEX`, `TIME`); Streams and
Functions are unused.

The pins live in `scripts/bundle-versions-windows.env`:

| Pin | Value |
|---|---|
| `GARNET_VERSION` | `v2.2.15` (declared by `Version.props` at the commit) |
| `GARNET_SOURCE_REPO` | `https://github.com/microsoft/garnet.git` |
| `GARNET_SOURCE_COMMIT` | `3cb3b51c8743f9d900cf9afb2870a5eee088a40f` (Garnet main commit, not the `v2.2.15` tag commit) |
| `GARNET_PROVENANCE_POLICY` | `source-built` |

`GARNET_SOURCE_COMMIT` is the Garnet main commit that carries the patched .NET
packages, **not** the `v2.2.15` tag commit
(`5d2fe0b28d59d6ba448aefa9a36fb1bb3879e8d9`). The tag's package pins carry two
high-severity advisories that fail `dotnet publish` restore (NU1903 raised as an
error):

- `GHSA-jhxf-6qff-p2jg` / `CVE-2026-128145`: `Microsoft.Bcl.Cryptography`
  `10.0.2` (fixed in `11.0.1`).
- `GHSA-mr7c-36pq-2g89` / `CVE-2026-136570`: `System.Text.Json` `11.0.0`
  (fixed in `11.0.1`).

The pinned main commit updates both to `11.0.1` and its `Version.props` still
declares `VersionPrefix` `2.2.15`. The NuGet audit is left enabled; the patched
packages pass restore on their own.

The `windows-artifacts.yml` build step does the work and fails closed:

1. Fetches the release tag by name to see whether it resolves to the pinned
   commit. If it does, that commit is the pinned source; if it resolves
   elsewhere (or the tag is not fetchable), it fetches the pinned commit
   directly instead of failing on the mismatch. Either way it checks out the
   pinned commit and asserts `HEAD` equals it, so a moved tag cannot change
   what is built.
2. Asserts the checked-out `Version.props` declares the pinned version.
3. Probes the SDK and publishes `main/GarnetServer/GarnetServer.csproj` from
   the Garnet source root (so Garnet's `global.json` is found), failing closed
   if `dotnet --version` is not the pinned 10.0.x SDK. The project multi-targets,
   so publish names one target framework: `dotnet publish -c Release -f net10.0
   -r win-x64 --self-contained true`. Garnet's `global.json` uses `rollForward:
   latestMajor`, so the job installs the pinned SDK into an isolated
   `DOTNET_INSTALL_DIR`. The bundle carries the .NET runtime beside
   `GarnetServer.exe`, so the operator host needs no installed .NET runtime.
4. Verifies `GarnetServer.exe` exists in the publish output.
5. Starts the published server with a loopback test config (`Address`
   `127.0.0.1`, `AuthenticationMode: Password`, `EnableLua: true`) and proves
   `AUTH`, `PING` and `SET`/`GET` over a raw RESP socket. A server that does not
   answer fails the build.

The workflow stages that publish directory through `-GarnetSource` (the whole
directory lands in `bin/`, preserving `GarnetServer.exe`, its .NET runtime and
dependent assemblies), runs a second AUTH/PING/SET/GET gate against the
**staged** `bin/GarnetServer.exe`, and only then packages the bundle. A binary
or runtime file that cannot run fails the build, not the operator's first boot.

**Why not Valkey or Memurai.** Upstream Valkey is POSIX-only and its MSYS2
port's binaries depend on `msys-2.0.dll` and hit the Windows config-path and
socket-bind failures above. Memurai is commercial. Garnet is MIT-licensed and
native Windows/.NET.

**Licence.** Garnet is MIT (`LICENSE` in the source tree). No third-party
redistribution terms beyond that apply, because we build the binaries ourselves
from upstream source.

**Provenance record.** `manifest.json` records the Garnet version, the
`provenance: source-built` marker, the source repo and commit, `win-x64`
`self_contained: true`, the SHA-256 of `GarnetServer.exe`, a deterministic
SHA-256 over the hash listing of every published file (`publish_sha256`), and
the .NET SDK version. This is the audit trail that replaces "trust a stranger's
ZIP".

**CI only.** The .NET build, the self-contained publish and both RESP smokes
run on the pinned `windows-2025` runner; they are not exercised on a Linux host. A local run
cannot prove them - a green Linux check proves only that the workflow and script
parse.

`scripts/create-windows-launcher.ps1` never fabricates a launcher. It only
validates an existing native `modulo.exe` (`-RequireBinary` makes an absent
binary a hard failure and executes it to check the commands the installer
depends on).

The staged directory satisfies the installer contract below directly: the
launcher is at `bin/modulo.exe` and `modulo-runtime.json` is at the root. The
launcher resolves the bundle root as the parent of its own directory
(`runtime/`, `backend/`, `bin/`, `share/` and `lib/` are siblings), which is why
the installer places it at `{app}\bin\modulo.exe` and not at the install root.
The marker holds `contract` (`native-windows-v1`), `arch` and, when the caller
passes `-Version`, `version`.

## Runtime payload contract

The launcher resolves every bundled executable from ONE directory: `bin/`, the
value it exports as `FARNA_CONTROL_BUNDLED_BIN_DIR`. On Windows the required
tuple is `farna.launcher.entry.WINDOWS_REQUIRED_BUNDLED_BINARIES` = `initdb`,
`postgres`, `pg_isready`, `GarnetServer` (POSIX keeps `redis-server` /
`redis-cli` via `POSIX_REQUIRED_BUNDLED_BINARIES`). PostgreSQL then locates its support
trees relative to its own executable: `initdb` trims the executable name and the
`bin` component from its path and appends `share` / `lib`, so with the
executables in `<bundle>\bin` the bundle must also carry `<bundle>\share`
(`postgres.bki`, `postgresql.conf.sample`, `extension\plpgsql.control`,
`timezone\`) and `<bundle>\lib` (the server-side modules, e.g. `plpgsql.dll`).

`windows-artifacts.yml` enforces this with
`scripts/windows/check_windows_bundle_payload.py`, run through the bundle's own
interpreter and source tree, so the tuple it checks is the one that ships. It
fails the build on any missing executable, on a missing `share` item and on a
`lib` directory with no modules. A bin-only payload stages cleanly and then
fails at `initdb` on the operator's host, which is the defect this gate exists to
prevent.

### Launcher child environment (FAR-3537)

`build_clean_environment` in the Windows launcher C source constructs the
Python child environment instead of inheriting the caller's. It keeps a fixed
Windows identity/service inherited allowlist (`SYSTEMROOT`, `WINDIR`, `TEMP`,
`TMP`, `USERPROFILE`, `APPDATA`, `LOCALAPPDATA`, `PROGRAMDATA`,
`ALLUSERSPROFILE`, `HOMEDRIVE`, `HOMEPATH`, `USERNAME`, `USERDOMAIN`,
`USERDOMAIN_ROAMINGPROFILE`, `COMPUTERNAME`, `LOGONSERVER`, `SESSIONNAME`,
`NUMBER_OF_PROCESSORS`, `PROCESSOR_ARCHITECTURE`, `PROCESSOR_IDENTIFIER`,
`PROCESSOR_LEVEL`, `PROCESSOR_REVISION`, `OS`, `PATHEXT`, `COMSPEC`,
`SERVICE_NAME`, `SERVICE_ID`, `SERVICE_INSTANCE_ID`), writes the fixed bundle
bindings (`PATH`, `PYTHONPATH`, `PYTHONHOME`, `FARNA_CONTROL_BUNDLED_BIN_DIR`,
`FARNA_CONTROL_INSTALL_ROOT`, `FARNA_CONTROL_SERVE_SPA`,
`FARNA_CONTROL_FRONTEND_DIST`) and forwards the explicit operator-safe
`FARNA_CONTROL_*` settings below from the launching process when set:

- `FARNA_CONTROL_LOG_LEVEL`, `FARNA_CONTROL_SLOW_CALLBACK_WARN_MS`,
  `FARNA_CONTROL_ENV`
- `FARNA_CONTROL_HEALTH_TIMEOUT_SECONDS`,
  `FARNA_CONTROL_HEALTH_DB_TIMEOUT_SECONDS`,
  `FARNA_CONTROL_HEALTH_REDIS_TIMEOUT_SECONDS`,
  `FARNA_CONTROL_HEALTH_CHECKPOINTER_TIMEOUT_SECONDS`,
  `FARNA_CONTROL_HEALTH_MIGRATIONS_TIMEOUT_SECONDS`,
  `FARNA_CONTROL_HEALTH_DB_HYGIENE_TIMEOUT_SECONDS`,
  `FARNA_CONTROL_HEALTH_DB_HYGIENE_MIN_DEAD_TUPLES`,
  `FARNA_CONTROL_HEALTH_DB_HYGIENE_DEAD_RATIO`
- `FARNA_CONTROL_WS_TOKEN_TTL_SECONDS`,
  `FARNA_CONTROL_ACCESS_TOKEN_MINUTES`,
  `FARNA_CONTROL_REFRESH_TOKEN_TTL_HOURS`,
  `FARNA_CONTROL_SSE_ZOMBIE_TIMEOUT_SECONDS`
- `FARNA_CONTROL_AUTH_RATE_LIMIT_ENABLED`,
  `FARNA_CONTROL_AUTH_MAX_ATTEMPTS`, `FARNA_CONTROL_AUTH_WINDOW_SECONDS`
- `FARNA_CONTROL_TELEMETRY_ENABLED`, `FARNA_CONTROL_OTLP_TRACES_ENDPOINT`,
  `FARNA_CONTROL_OTEL_SERVICE_NAME`

Anything not on those lists is dropped, deliberately: the clean environment is
intentional (it excludes interpreter/certificate controls such as
`PYTHONUSERBASE`, `OPENSSL_CONF`, `SSL_CERT_FILE`, `SSL_CERT_DIR`,
`REQUESTS_CA_BUNDLE` and `CURL_CA_BUNDLE`, plus every credential and secret such
as database URLs, signing/encryption keys, `FARNA_CONTROL_USERS`, admin/demo
passwords, API keys and tokens). `FARNA_CONTROL_FIRST_RUN_SETUP` is not
forwarded either: the launcher writes that default into `config.env` so a
persisted value wins (FAR-3085).
`backend/tests/unit/launcher/test_env_contract.py` pins both the allowlist and
the drop behaviour.

### MXC executor payload (FAR-3318)

`windows-artifacts.yml` calls the reusable `.github/workflows/mxc-build.yml`
for `windows-x64` in the same run, downloads the attested `mxc-windows-x64`
artefact, re-verifies it against `deploy/mxc/PIN.json` with
`scripts/mxc_bundle_stage.py` and passes it to `Invoke-WindowsBundleStaging` as
`-MxcSource`. The staged tree is `<bundle>\mxc\` with `wxc-exec.exe`,
`wxc-host-prep.exe`, `winhttp-proxy-shim.exe`, `plm.exe`, `LICENSE`,
`SHA256SUMS`, `build-info.json` and `provider-def/`. The compiled launcher
exports `FARNA_CONTROL_INSTALL_ROOT=<bundle root>`, so the product resolver
finds `<install_root>\mxc\wxc-exec.exe`; the installer copies the tree to
`{app}\mxc\`.

`Import-MxcPayload` (in `scripts/windows/build-launcher.ps1`),
`scripts/windows/check_windows_bundle_payload.py` and
`scripts/create-windows-launcher.ps1 -BundleRoot <staged>` all delegate the MXC
tree contract to the ONE shared verifier (`scripts/mxc_bundle_stage.py verify`
-> `mxc_gates.verify_platform_directory` against `deploy/mxc/PIN.json`): asset
names come from the pin/build-info, plus licence text, SHA256SUMS safe
paths/digests, symlink rejection and no unlisted files. The Windows Inno Setup
script keeps only a minimal compile-time existence guard (`mxc/build-info.json`).

**Signing (release only, Azure Trusted Signing).** `windows-installer.yml`'
build job signs the `.exe` assets recorded in `mxc/build-info.json` (derived
from the pin, not a hardcoded list) with the existing Azure Trusted Signing
account/profile BEFORE compiling the Inno installer. The staging step verifies
each copied-out binary's SHA-256 against the pre-sign manifest and refuses to
hand a mismatching binary to the signer. After signing it verifies each
Authenticode signature with `Get-AuthenticodeSignature`, then runs
`scripts/mxc_gates.py refresh-after-sign --method azure-trusted-signing --signed-assets <the verified signed
assets>` on the signed tree. Refresh hashes every on-disk file against the
prior manifest first (a changed non-signed file fails), re-verifies each
declared signed asset's Authenticode signature, recomputes `mxc/SHA256SUMS` and
`mxc/build-info.json` from the SIGNED bytes while keeping
the pre-sign digests (`pre_sign_sha256`) and the pre-sign gate evidence, records
the explicit `signed_assets` and both digest sets in the `signing` block with
`post_sign_verified: true` after re-running the full pin contract, and
regenerates the payload `manifest.json` in the extracted
`windows-native-payload` directory from the refreshed
build-info. The signed tree is then re-checked by
the payload contract gate + MXC verifier and smoke-tested (resolver, probe JSON
with `tier`, and a real sandboxed `cmd.exe` command; no unsupported downgrade).
The existing `sign` job then signs the installer executable itself. Dry-run and
payload validation builds do not sign; their payload manifest/digests describe
the pre-sign bytes.

The build is not byte-reproducible: `PIN.json` pins the upstream commit and
toolchain, not fixed output digests. The trust anchor is the build's
fail-closed gates and provenance attestation (when the checked-out commit
matches the run's source commit) plus the digests recorded from the verified
bytes, not an independent rebuild.

**Elevated host prep (manual, one-time).** The `processcontainer` backend's
Tier 3 fallback may need host-wide setup that requires an administrator token.
The installer is per-user (`PrivilegesRequired=lowest`) and never runs an
elevated command silently. If `wxc-exec --probe` / the runner status
recommends it, run these from an elevated prompt in the app's `mxc` folder:

```
wxc-host-prep.exe prepare-system-drive
wxc-host-prep.exe prepare-null-device
```

MXC is MIT licensed; the staged licence is shipped at `mxc\LICENSE`.

The bundle also carries the backend root files at `backend/alembic.ini` (and
`backend/pyproject.toml` / `backend/uv.lock` when present in the source), beside
`backend/src`. Both the API (`_resolve_alembic_ini`) and the launcher
(`health_checks.resolve_alembic_ini`) locate `alembic.ini` by walking parents of
the bundled module; with no `alembic.ini` in the bundle that walk falls through
to the working directory and `resolve_migration_script_location` resolves
`<cwd>/src/farna/db/migrations`, which does not exist in the bundle, so boot
fails with `FileNotFoundError: Alembic migration tree does not exist`
(FAR-2346). `Invoke-WindowsBundleStaging` copies these files from the backend
root (the parent of the `-BackendSource` src tree), fails loudly when
`alembic.ini` is missing, and `scripts/test-windows-installer.ps1` asserts them
in the staged-bundle contract.

## Bundled Runner: Docker client and pinned image

A Windows install with Docker Desktop running must be able to dispatch the
Bundled Runner, and neither half of that is automatic at build time. Both are
gated in `windows-artifacts.yml` the same way FAR-3045 gated the macOS app and
the Linux bundle:

- **The optional `docker` extra.** The locked backend sync installs it
  (`uv sync ... --extra docker`) and fails if `aiodocker` did not land in
  `backend/.venv/Lib/site-packages`. `Test-WindowsStagedRuntime` (run by
  `scripts/test-windows-installer.ps1 -StagedBundle <staged>`, before the payload
  is archived) then imports `aiodocker` from the bundle's own
  `runtime\bin\python3.exe` and its own `runtime\python\Lib\site-packages`, so
  the proof is about the shipped runtime and not about the lockfile. Without it
  the installed app reports `runner_workspace_reconcile` degraded with
  "No module named 'aiodocker'", which reads to the operator as a Docker engine
  that cannot be reached.
- **The release's pinned runner image.** The bundle is built from a tag/ref, so
  it does not carry `release-unified.yml`'s in-checkout rewrite of
  `BUNDLED_RUNNER_IMAGE_REF`; the committed all-zero placeholder would ship. The
  build injects the caller's `runner_image_ref` into the **staged** copy
  (`<staged>/backend/src/farna/db/bundled_runner_template.py`, the tree that is
  zipped and installed - never the build checkout) using the shared
  `scripts/inject_bundled_runner_image_ref.py`, then re-reads it with
  `--check`. The gate fails closed on the placeholder, on a mutable tag and on a
  reference outside `ghcr.io/farnalabs/farna-control/runner-opencode`.

`workflow_call` inputs:

| Input | Default | Meaning |
|---|---|---|
| `runner_image_ref` | `""` | The `ghcr.io/...@sha256:<64 hex>` reference to bake in |
| `require_runner_image_pin` | `true` | Fail the build when the staged reference is still the placeholder |

A release caller supplies the digest and keeps the pin gate (the default). A
validation build - push, pull request, schedule, `workflow_dispatch` - publishes
nothing, carries neither input, and prints an explicit `NOTICE` that the pin gate
did not apply rather than passing silently.

**Caller wiring is part of the contract.** The `windows-native-artifacts` job in
`release-unified.yml` must pass
`runner_image_ref: ${{ needs.release.outputs.runner_image_ref }}` (exactly as
`macos-installer` and `bundle` do). Until it does, an `include_windows=true`
release build fails closed with "received no runner_image_ref" instead of
shipping the placeholder.

## Release packaging path

`windows-artifacts.yml` is also a reusable workflow (`workflow_call` with a
`ref` input), so a release builds the payload from the RC tag rather than from
whatever main happened to produce.

`.github/workflows/release-unified.yml` calls it as `windows-native-artifacts`
for cut/recut only when `include_windows` is explicitly set to true - the
Beta-scope opt-in, which defaults to false so the ordinary Alpha release path
excludes Windows - then calls `.github/workflows/windows-installer.yml`
with that job as a dependency.

Inside `windows-installer.yml`:

1. Job `build` downloads the `windows-native-artifacts` payload from the same
   run and verifies its SHA-256 equals the digest `windows-artifacts.yml` exported
   through `workflow_call` (`payload_sha256`), then verifies the payload's build
   provenance attestation with `gh attestation verify`. Both checks fail closed
   before anything is staged. It extracts the payload and re-stages it with
   `Invoke-WindowsBundleStaging -Version <release version> -PostgresSource <payload>`
   so `modulo-runtime.json` records the release version and the runtime payload
   (`bin/`, `share/`, `lib/`) is carried over unchanged - the payload is itself
   shaped like the PostgreSQL install prefix the parameter consumes. It then
   compiles `modulo.iss` with
   `ISCC /DVERSION_NUM=<version> /DBUNDLE_ARCH=amd64 /DBUNDLE_DIR=<staged>`,
   writes `windows-installer-manifest.json` (release identity fields, attested
   payload digest, payload manifest digests/toolchain, installer toolchain) to
   its own `installer-manifest` directory, so the `native-installer` signing
   folder holds only the compiled executable, and uploads
   `windows-installer-unsigned-<version>` (the installer) and
   `windows-installer-manifest-<version>` (the manifest) as separate artefacts.
2. Job `sign` downloads both artefacts, signs the installer with the existing Azure
   Trusted Signing flow (`azure/login` OIDC with `AZURE_CLIENT_ID`,
   `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, then
   `Azure/trusted-signing-action` against the `farnasigning` account and the
   `farna-public-trust` certificate profile, using the same parameters as the
   verifier and canary workflows with no `files-folder-filter`), rewrites the
   manifest with the signed installer's SHA-256 and an Authenticode signature
   record and places it beside the signed installer, attests the signed
   installer with `actions/attest-build-provenance`, and uploads the public
   `windows-installer-<version>` artefact the release manifest consumes.
   No secret value is ever printed. There is no separate download-and-attest
   job.

### Installer provenance manifest (`windows-installer-provenance-v1`)

`windows-installer-manifest.json` travels beside the installer in the artifact.
Its top-level fields are:

| Field | Meaning |
|---|---|
| `schema` | `windows-installer-provenance-v1` |
| `version` | Release version, non-empty |
| `commit_sha` | 40-character lowercase commit SHA actually checked out and built |
| `installer_sha256` | 64-character lowercase SHA-256 of the installer file: the compiled unsigned installer from the build job, replaced with the signed installer digest by the sign job |
| `installer` | `{filename, sha256, signed}` for the installer file (`signed` becomes `true` in the sign job) |
| `program_files` | `[{path, sha256}]` for the key installed program files from the staged bundle: the launcher under `bin/`, the runtime marker, and `manifest.json` when the staged bundle carries it; `path` is POSIX-separated relative to the install root and `sha256` is lowercase hex |
| `signature` | `{"kind": "authenticode"}`, added by the sign job after Azure Trusted Signing (absent from the build job's manifest) |
| `payload` | Attested payload artifact identity, its verified `sha256`, and the embedded payload manifest |
| `toolchain` | Pinned installer and payload toolchain versions and runner image |

The Inno Setup compiler is pinned in `scripts/bundle-versions-windows.env`
(`INNO_SETUP_VERSION`, `INNO_SETUP_URL`, `INNO_SETUP_SHA256`): both
`compile-check` and `build` download that exact installer, verify its SHA-256
before running it, install silently and prove the resolved `ISCC.exe` reports
the pinned version. Windows runners are pinned to `windows-2025`; the payload
manifest records the runner image (`ImageOS`/`ImageVersion`), MSVC toolset,
Python, Node, uv, pnpm and .NET SDK, and the signed release manifest embeds the
installer provenance manifest (`windows_provenance`) when Windows is included.
Downloaded PostgreSQL and CPython archives are labelled
`external-release-pinned` with policy `disclosure-only` (a disclosure label, not
a provenance control); Garnet remains `source-built`.

Dry-run still skips the payload download, compile-against-real-payload, signing
and attestation. It runs `scripts/test-windows-installer.ps1 -RequireIscc`, so
the dry-run proves the installer contract compiles without publishing anything.

`final-release-manifest` depends on `windows-installer` when the Beta-only
`include_windows` opt-in is true, so the `windows-installer-<version>` artefact
exists before the manifest downloads and hashes it. With the default
`include_windows: false`, the Windows job and artifact are omitted from the
Alpha manifest.

## Installer bundle contract

`modulo.iss` requires, at compile time:

| Bundle path | Input |
|---|---|
| `<BUNDLE_DIR>\bin\modulo.exe` | Native Windows Farna Control launcher |
| `<BUNDLE_DIR>\modulo-runtime.json` | Native runtime marker |
| `<BUNDLE_DIR>\mxc\wxc-exec.exe`, `wxc-host-prep.exe`, `winhttp-proxy-shim.exe`, `plm.exe`, `LICENSE` | Pinned MXC executor tree (compile-time `#ifexist` required) |

Everything else under `BUNDLE_DIR` (including `mxc\` and its `SHA256SUMS`,
`build-info.json` and `provider-def\`) is copied into the install directory.
Required defines: `VERSION_NUM`, `BUNDLE_ARCH` (only `amd64` is accepted) and
`BUNDLE_DIR`; `FARNA_CONTROL_URL` is optional.

The install is **per-user** (ADR 031 Decision 9): `PrivilegesRequired=lowest`,
`DefaultDirName={localappdata}\Farna Control`, and a per-user desktop shortcut
(`{userdesktop}`). No path uses an all-users folder. The launcher keeps its data
(`config.env`, secrets, the Postgres data dir) under
`%LOCALAPPDATA%\Farna Control\data`, because the bundled PostgreSQL refuses to
run elevated and a machine-wide data root would expose the runtime credentials
to every local user. `scripts/test-windows-installer.ps1` fails the build if the
admin/`ProgramData` shape reappears.

## Compiling

```powershell
iscc /DVERSION_NUM=0.4.0 /DBUNDLE_ARCH=amd64 /DBUNDLE_DIR=C:\bundle deploy\windows\modulo.iss
```

## CI gate: `.iss` changes are compiled, not read

`.github/workflows/windows-installer.yml` runs its compile and redaction gates on
release invocations through `workflow_call` and on pull requests that touch
`deploy/windows/**`, `scripts/create-windows-launcher.ps1`,
`scripts/windows/build-launcher.ps1`, `scripts/test-windows-installer.ps1` or
`.github/workflows/windows-installer.yml` itself. The unified release pipeline
invokes it only when its Beta Windows input (`include_windows`) is enabled, so
Windows native packaging does not run on the Alpha release path. All proofs live
in `scripts/test-windows-installer.ps1`:

- Job `compile-check` (Windows runner, using the pinned Inno Setup 6.7.3
  installer verified against its recorded SHA-256) runs
  `./scripts/test-windows-installer.ps1 -RequireIscc`. It compiles `modulo.iss`
  against fixture bundles: a bundle missing `bin\modulo.exe` (or with the
  launcher at the bundle root) **must fail**, a bundle missing
  `modulo-runtime.json` **must fail**, and a complete bundle **must compile** and
  produce an installer. It then compiles against a bundle produced by the real
  `Invoke-WindowsBundleStaging` (placeholder payload, no signing secret), so the
  contract is proven against the producer too. On a non-zero exit ISCC's own output is
  printed and written to `iscc-<case>.log`, uploaded as the `iscc-output`
  artifact.
- Job `redaction-unit` (Ubuntu, Free Pascal) runs the script with `-RequireFpc`:
  it compiles and executes the extracted `Redact()` fixtures and checks that the
  whole `[Code]` section compiles against Inno support stubs.

`-RequireIscc` and `-RequireFpc` make a missing compiler a failure instead of a
skip: each job owns its proof, so it cannot pass without actually compiling. Run
without them (`pwsh scripts/test-windows-installer.ps1`), the script runs
whichever proofs the host supports and warns that the ISCC compile was not
verified if Inno Setup is not found.

This is a compile-level gate only: the payload is a placeholder, so it proves
the installer script and the staging layout agree and are fail-closed, not that
a runnable bundle exists.
