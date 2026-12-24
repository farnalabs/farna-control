# MXC executor: pinned build and bundle path contract

MXC is Microsoft's execution container: the sandbox tooling behind the Local
OS-sandboxed runner (FAR-3279). The native bundles ship its executor binaries so
a Docker-less install can run sandboxed work on the host operating system. This
directory owns the pin for that build and the contract for where the binaries
live inside an installed bundle.

**Status: the pinned build feeds all three native bundles.** The build is a
reusable workflow (`workflow_call`) called by the Linux bundle build, the macOS
installer build and the Windows payload build in the SAME run, for the matching
platform(s). Each caller downloads the `mxc-<platform>` artefact, re-verifies it
against this pin with `scripts/mxc_bundle_stage.py` (the ONE shared
`mxc_gates.verify_platform_directory` contract) and stages it into the bundle's
`mxc/` directory; `scripts/mxc_bundle_smoke.py` then proves the product resolver
finds the bundled executor and that it answers the shared probe contract. The
FAR-3279 product adapter implements the executor resolver and fails closed: a
missing or non-executable executor is refused, never silently downgraded to
unsandboxed execution.

**Trust anchor and reproducibility limit.** This pin fixes the upstream commit,
toolchain and expected shape, NOT the output bytes: the Rust build is not
byte-reproducible, so `PIN.json` carries no fixed digests and two builds of the
same commit can differ. The trust anchor for a shipped executor is therefore the
build-provenance attestation on the downloaded artefact (when one was produced -
see "Provenance and signing"), the build's fail-closed telemetry/licence/smoke
gates and the reviewable build log, plus the digests recorded in the artefact's
`build-info.json`/`SHA256SUMS` from the verified bytes - not an independent
rebuild.

| File | What it is |
|---|---|
| `deploy/mxc/PIN.json` | The single source of truth: upstream commit, toolchain file/channel, licence file and required MIT notice text, telemetry posture to assert, and the per-platform containment type and asset list. |
| `.github/workflows/mxc-build.yml` | Builds every (or the caller-selected) platform from the pin, runs the gates, smoke-tests the result, attests build provenance (when the checked-out commit is the run's source commit) and uploads one artefact per platform; reusable via `workflow_call` (`platforms`, `ref` inputs; `matrix`, `platforms`, `artefacts` outputs). |
| `scripts/mxc_gates.py` | The gate implementation the workflow calls. Stdlib only; exit 0 pass, 1 gate failure, 2 could not run. Supports `--platforms` on `matrix`/`verify-artefacts`/`attest-subjects`, the single `verify_platform_directory` contract (manifest identity, digests, provider_def, licence, component/endpoint scans, safe SHA256SUMS paths, symlink rejection; with `exact_file_set` enabled for staged bundle and Windows payload trees it also rejects unlisted files outside the SHA256SUMS-covered set and the two manifests, while `verify-artefacts` tolerates accompanying build logs/evidence in a downloaded artefact that staging never copies), and `refresh-after-sign` (recompute post-sign manifests while retaining pre-sign digests and gate evidence, then re-verify). `refresh-after-sign` requires the explicit `--method` and `--signed-assets` list and a signature proof for each listed asset (Windows Authenticode via Get-AuthenticodeSignature, macOS `codesign --verify --strict`); it hashes every on-disk file against the prior manifest first and refuses any changed file that is not a declared signed asset, so tampered bytes cannot be laundered by rewriting the manifests. |
| `backend/src/farna/core/runtime_provider/mxc_request.py` | The ONE stdlib-only request and probe contract: request builder, per-platform command quoting, environment allowlists and per-platform probe argv/parse. Shared by the product adapter and the CI smoke. |
| `scripts/mxc_request.py` | CI CLI that loads the shared contract module by path; builds requests and runs the shared probe contract. Stdlib only. |
| `scripts/mxc_bundle_stage.py` | Bundle staging helper used by all three bundle builds: calls the shared verifier on the downloaded artefact, copies the verified tree (assets, `LICENSE`, `SHA256SUMS`, `build-info.json`, `provider-def/`) into the bundle `mxc/`, sets the POSIX executable bits and re-runs the same verifier on the copy. |
| `scripts/mxc_bundle_smoke.py` | Bundle smoke: resolves the bundled executor through the product resolver (no PATH fallback accepted), checks the MIT licence and runs the shared probe contract. Windows also executes a real sandboxed `cmd.exe` command and requires a `tier` in the probe JSON. The only unsupported-host classification is the STRUCTURED Linux capability response (valid `--available-backends` JSON with no usable `bubblewrap` backend), explicit `mxc_bundle_smoke=unsupported` (exit 3) only with `--allow-unsupported`; executor stderr never classifies as unsupported and Windows has no unsupported downgrade. |

## The pin

```json
{ "tag": "v1.0.0", "commit": "7bf210247986cb73b1b314df60c2f1109c479c0b", "licence": "MIT",
  "licence_file": "LICENSE.md", "notice_files": [],
  "licence_text_must_contain": ["MIT License", "Copyright (c) Microsoft Corporation.", "..."],
  "rust_channel": "1.93", "toolchain_file": "src/rust-toolchain.toml",
  "source_url": "https://github.com/microsoft/mxc" }
```

Every platform entry also declares `containment` (`processcontainer` on Windows,
`bubblewrap` on Linux, `seatbelt` on macOS) and `executor`. The workflow reads
the telemetry switch name and required state, the toolchain file/channel, the
executor name, the containment type and the asset list from the pin; none of
them is hardcoded in the workflow. The unit tests load the real pin, so bumping
MXC edits this file only.

Checked 2026-12-14: the annotated tag `v1.0.0` on `microsoft/mxc` object
`d119563ff7fa77c990c1b3762693d03dc763b605` peels to that commit. The workflow
re-proves the mapping on every runner by fetching `refs/tags/v1.0.0` rather than
the commit id, and by comparing the checked-out `HEAD` against the pin.

Builds use the toolchain the source pins: `src/rust-toolchain.toml` selects
`1.93`, and cargo is run from `mxc-src/src` so rustup discovers that file. The
`check-toolchain` gate asserts BOTH that the pinned `toolchain_file` names the
pin's `rust_channel` AND that the resolved active toolchain, `rustc --version`
and `cargo --version` actually match it. No other toolchain is involved: this
build produces Rust binaries only, so Node and the .NET SDK (which MXC's own
release scripts also build) are deliberately not used.

Default features only. `microvm` (NanVix), `wslc`, `hyperlight`,
`isolation_session` and `tier2_bfs` are all off, matching the upstream default
build and keeping the build free of build-time downloads.

## Request contract (shared with the product adapter)

MXC's executors take one JSON request per invocation at schema version `1.0.0`
through `--config <path> --log-file <path>`. The product adapter (FAR-3279,
`ProcessSandbox`) authors that request in production; the smoke tests must
test the same contract or the build proves a shape the product never sends.

`backend/src/farna/core/runtime_provider/mxc_request.py` is the ONE
implementation of that contract - a stdlib-only product module holding the
request builder, per-platform command quoting, child/executor environment
allowlists and the per-platform probe argv/parse helpers. The product adapter
(`ProcessSandbox`) delegates to it and re-exports the helpers; the CI CLI
`scripts/mxc_request.py` loads that exact file by path (no project install is
needed on a runner) and only adds pin lookup, file writing and subprocess
execution. There is no second implementation of quoting or request building.

The builder emits the adapter's request shape field for field: `version` (schema
`1.0.0`), `containerId`, `containment`, `process` (`commandLine`, `cwd`,
`timeout` in milliseconds, an explicit scrubbed `env` allowlist and
`inheritDefaultEnv: false`), `filesystem` (`readwritePaths`, `readonlyPaths`),
`fallback.allowDaclMutation`, and either `processContainer.capabilities`
(Windows) or directional `network` rules (Linux/macOS). The workflow invokes
every smoke probe through the same CLI shape the adapter uses (`--config <path>
--log-file <path>`), never a positional policy argument or command override.
`test_mxc_request.py` imports the real product adapter and asserts the builder's
output is equal to `build_sandbox_request` for every pin platform (a missing or
diverged adapter fails the test rather than skipping it), and pins the same
per-platform probe argv/parse contract the adapter uses.

## What the workflow produces

One artefact per platform, named `mxc-<platform>`, retained 14 days and used for
nothing else (no release upload, no cache, no long-lived store). Each contains
the platform's binaries, `LICENSE`, `SHA256SUMS`, `build-info.json` (pinned
commit, sizes and digests, licence record, provider_def records, gate evidence),
the generated `provider_def.rs` copy under `provider-def/`, the resolved
toolchain and runner facts, the full cargo build log, the gate output and the
smoke-test report. Declared NOTICE files, if the pin lists any, are staged next
to `LICENSE`; upstream v1.0.0 has none.

| Platform | Runner | Cargo packages | Executor | Containment | Companion assets |
|---|---|---|---|---|---|
| `windows-x64` | `windows-2025` | `wxc`, `plm`, `wxc_host_prep`, `wxc_winhttp_proxy_shim` | `wxc-exec.exe` | `processcontainer` | `wxc-host-prep.exe`, `winhttp-proxy-shim.exe`, `plm.exe` |
| `linux-x64` | `ubuntu-22.04` | `lxc`, `unix_test_proxy`, `mxc_ffi` | `lxc-exec` | `bubblewrap` | `unix-test-proxy`, `libmxc_ffi.so` |
| `linux-arm64` | `ubuntu-22.04-arm` | `lxc`, `unix_test_proxy`, `mxc_ffi` | `lxc-exec` | `bubblewrap` | `unix-test-proxy`, `libmxc_ffi.so` |
| `macos-arm64` | `macos-15` | `mxc_darwin`, `unix_test_proxy`, `mxc_ffi` | `mxc-exec-mac` | `seatbelt` | `unix-test-proxy`, `libmxc_ffi.dylib` |
| `macos-x64` | `macos-15-intel` | `mxc_darwin`, `unix_test_proxy`, `mxc_ffi` | `mxc-exec-mac` | `seatbelt` | `unix-test-proxy`, `libmxc_ffi.dylib` |

The Linux runners are pinned to 22.04 because the Linux bundle is built against
glibc 2.35 (`scripts/bundle-versions.env`); building on 24.04 would raise the
executor's glibc floor above the bundle's.

The artefact upload does not preserve the POSIX executable bit, so a consumer
must `chmod 0755` the Linux and macOS binaries after download.

### Provenance and signing

The build job attests every staged artefact file (assets, `LICENSE`, notice
files, `provider_def.rs` copies, `SHA256SUMS` and `build-info.json`) with GitHub
build-provenance attestations (`actions/attest-build-provenance`) ONLY when the
checked-out commit equals the run's own source commit (`GITHUB_SHA`). A called
workflow sees the caller's `GITHUB_SHA`/`GITHUB_REF`, so when a caller passes a
different `ref` (for example a release RC tag that does not point at the run's
source commit) the job does NOT mint provenance for the wrong commit: the
attestation step is skipped explicitly with a warning and a job-summary note,
and the staged `build-info.json` records the true checked-out source commit/ref
under `build_source` (`repository`, `commit`, `ref`). The `artefacts` job applies
the same rule to verification and skips it with an explicit warning for the same
reason. A `pull_request` validation run also skips attestation (no OIDC identity,
unmerged commit).

When attestation runs, the `artefacts` job verifies each downloaded subject with
`gh attestation verify` pinned to this repository (`--repo`), the exact signing
workflow path (`--signer-workflow farnalabs/farna-control/.github/workflows/mxc-build.yml`),
the run's source commit digest (`--source-digest ${GITHUB_SHA}`) and the run's
full git ref (`--source-ref ${GITHUB_REF}`, e.g. `refs/heads/main`). What that
proves, exactly: the attested subject bytes were produced by a run of that
workflow in this repository at that source commit and ref. It does NOT prove the
binary is code-signed, does not make the build reproducible, and the artefact
upload/download transport is not by itself tamper detection. `verify-artefacts`
additionally re-runs the substantive gates on the downloaded bytes rather than
trusting the manifest. The verification step keeps `set -euo pipefail` and has
no `|| true` or other swallow: a failed or missing attestation fails the job.

**Signing status.** The artefacts this workflow uploads are build inputs and
are not code-signed here: the bundle builds perform the platform signing.

- **macOS:** `scripts/macos/build-native-bundle.sh` stages the verified tree at
  `Contents/Resources/bundle/mxc/`; the existing macOS signing step proves the
  staged tree still matches its pre-sign manifest (`mxc_bundle_stage.py verify`)
  BEFORE any binary is handed to codesign, discovers every Mach-O under
  `Contents` (including `mxc/mxc-exec-mac`, `mxc/unix-test-proxy` and
  `mxc/libmxc_ffi.dylib`), signs each with the Developer ID identity, hardened
  runtime and secure timestamp, and deep-signs the app. It then proves each
  signed MXC asset with `codesign --verify --strict` and runs
  `scripts/mxc_gates.py refresh-after-sign --method macos-codesign --signed-assets <the manifest asset
  list>` on the SIGNED tree. Refresh re-hashes every file against the prior
  manifest, refuses any changed non-signed file, re-verifies the signatures,
  recomputes `mxc/SHA256SUMS` and the asset digests (and sizes) in
  `mxc/build-info.json` from the signed bytes while retaining the pre-sign
  digests (`pre_sign_sha256`) and the pre-sign gate evidence (`gates`), records
  the explicit `signed_assets` and both digest sets in a `signing` block with
  `post_sign_verified: true`, and re-runs the full pin contract on the signed
  tree. Because the refresh
  rewrites sealed bundle resources, the app seal is then re-applied WITHOUT
  `--deep` (nested Mach-O signatures and their bytes stay as refreshed) and
  verified deep-strict, followed by the macho-inventory audit, notarisation and
  stapling. The signed manifests are what the app seal, macho-inventory audit,
  notarisation and stapling cover. `scripts/macos/install.sh` verifies the app
  seal (`codesign --verify --deep --strict`), explicitly verifies
  `mxc/mxc-exec-mac` with `codesign --verify --strict`, and requires the
  executor and `mxc/LICENSE`.
- **Windows:** `windows-installer.yml` re-stages the verified payload
  (`{app}\mxc\`), verifies each `.exe` asset's SHA-256 against the pre-sign
  manifest BEFORE copying it out to the signer, and signs the `.exe` assets
  listed in the build-info with the existing Azure Trusted Signing
  account/profile before compiling the Inno installer. It verifies each signed
  binary's Authenticode signature with `Get-AuthenticodeSignature`, then runs
  `scripts/mxc_gates.py refresh-after-sign --method azure-trusted-signing --signed-assets <the verified
  signed-asset list>` on the signed tree (recomputing `mxc/SHA256SUMS` and
  `mxc/build-info.json` from the signed bytes, keeping the pre-sign digests and
  gate evidence, re-verifying each signed asset's Authenticode signature and
  refusing any changed non-signed file), regenerates the Windows payload
  `manifest.json` in the extracted `windows-native-payload` directory from the
  refreshed signed build-info, and re-runs the payload contract gate and the MXC verifier on
  the signed tree. The installer itself is then signed through the existing
  sign job. `windows-artifacts.yml` still uploads unsigned payload binaries
  (validation/PR builds): that unsigned payload's `manifest.json`/`mxc/`
  digests describe the pre-sign bytes; release signing happens in
  `windows-installer.yml`, which replaces them with the signed manifests.
- **Linux:** the executables are unsigned ELF files (there is no platform code
  signing convention for these bundled binaries); integrity comes from the
  signed release manifest, the bundle `SHA256SUMS`, the `mxc/SHA256SUMS`
  artefact manifest and, when produced, the GitHub build-provenance attestation
  verified for the downloaded `mxc-<platform>` artefact.

## Telemetry posture

MXC's Windows ETW provider is routed to Microsoft's telemetry pipeline only when
the build sets `MXC_TELEMETRY_PROVIDER_GROUP_GUID`. This build never sets it, and
the workflow fails if the variable named by the pin's
`telemetry_posture.switch` is present in the runner environment (and refuses a
pin whose `switch_must_be` is not `unset`). With the variable unset, the
generated `provider_def.rs` is the local-only form:

```
tracelogging::define_provider!(MXC_PROVIDER, "Microsoft.MXC");
pub const IS_UTC_ROUTED: bool = false;
pub(crate) const MXC_EVENT_KEYWORD: u64 = 0x1; // provider-local, no UTC meaning
pub(crate) const MXC_PRIVACY_TAG: u64 = 0x0;   // not telemetry-classified
```

The statement this build supports, and nothing stronger:

- The shipped executors are built with `IS_UTC_ROUTED: false`, no `group_id(...)`,
  the provider-local event keyword `0x1` and privacy tag `0x0`. Every gate below
  is asserted in CI on every build; a bump that changes the posture fails the
  build rather than shipping.
- MXC's own telemetry documentation defines collection as
  `policy_permits AND user_consented AND build_has_telemetry_enabled`. A build
  without the group GUID has the third term false, so no event can be routed
  regardless of the other two.
- Because there is no routing, the Windows administrative policy
  (`HKLM\SOFTWARE\Policies\Mxc\AllowTelemetry`) and the user consent state have
  nothing to enable. The provider still exists as a local ETW source, so a host
  that subscribes to the `Microsoft.MXC` provider with its own ETW session sees
  events. That is local tracing, not egress.
- Linux and macOS executors have no telemetry sink at all in this version.

The gates that enforce this, all failing the build:

1. `check-provider-def` — every generated `provider_def.rs` under the cargo
   target directory (any crate path, not only `mxc-sdk` paths) must contain the
   three lines above and must not contain `group_id(`. No generated file at all
   is a failure, not a pass.
2. `stage` — no output entry anywhere in the release tree, at any depth, may
   carry a forbidden component name fragment from the pin (`telemetry` plus
   known telemetry component names such as `diagtrack`, `onecollector` and
   `vortex`). Cargo's intermediate trees (`build/`, `deps/`, `examples/`,
   `incremental/`, `.fingerprint/`) are compiler bookkeeping, not output
   components, and are skipped below their own name; mxc-sdk's build script
   legitimately generates `telemetry_consent_resource.rs` in `build/`. The
   downloaded-artefact scan has no such intermediates and recurses over the
   whole artefact tree.
3. `stage` — no built binary may contain `vortex`,
   `events.data.microsoft.com`, `self.events.data.microsoft.com`,
   `settings-win.data.microsoft.com` or `watson.telemetry`. The scan decodes the
   raw bytes as UTF-8, as UTF-16 in both endiannesses at byte offsets 0 and 1,
   and as UTF-32 in both endiannesses at byte offsets 0 through 3; a wide string
   does not have to start on an aligned byte, and a Latin1-only pass finds none
   of those encodings. `build-info.json` records the exact decoding views used.
4. `stage` — every asset the pin lists for the platform must exist and be
   non-empty (a zero-byte file fails).
5. `stage` — `LICENSE` must exist in the pinned source at `licence_file`,
   be non-empty, and contain every required MIT notice phrase in the pin
   (copyright notice and permission notice); any declared NOTICE file must be
   present too. The licence is staged into every artefact and recorded in
   `build-info.json`.

The endpoint strings, the expected lines and the forbidden component names live
in `PIN.json`, so an MXC bump edits one file rather than the code.

### Decoding limits

The endpoint-string scan is a build-time posture check on the produced bytes,
not proof of absence. It cannot decode base64-encoded, compressed or encrypted
copies of a string (they are opaque without the transform), and it does not
follow runtime-constructed strings. Those forms are outside the scan's
coverage and are stated here rather than claimed as covered.

## Bundle path contract

The executor is a bundled binary: it is never downloaded at first run, and a
missing or unverifiable executor fails closed with a message naming the paths it
tried. That promise covers the executor binary only, not every runtime download:
the LXC containment backend fetches a container rootfs on first use
(`lxc-create`), as the Linux caveats below record.

```
<install_root>/mxc/<executor>        e.g. <install_root>/mxc/wxc-exec.exe
<install_root>/mxc/<companions>      the other assets for that platform
<install_root>/mxc/SHA256SUMS        digests of the assets as built
<install_root>/mxc/LICENSE           MXC's MIT licence text, staged in the artefact
<install_root>/mxc/build-info.json   pinned commit, digests, licence and gate record
<install_root>/mxc/provider-def/     generated provider_def.rs copies (provenance)
```

`<install_root>` for the resolver is the single value
`farna.launcher.env_contract.default_install_root()` returns:

| Source | `<install_root>` |
|---|---|
| `FARNA_CONTROL_INSTALL_ROOT` (`INSTALL_ROOT_ENV`) set and non-empty | that path, with `~` expanded |
| unset / empty | `~/.local/opt/farna-control` (the default) |

The adapter reads no other install-root variable. Each native bundle makes the
resolver land on its staged tree:

| Platform | Bundle location | Launcher exports / installer publishes |
|---|---|---|
| Linux (tarball + `.deb`) | bundle root `mxc/`; `install.sh` copies the verified tree to `<install_root>/mxc/` | `install.sh` sets `INSTALL_ROOT` (default `~/.local/opt/farna-control`) and exports `FARNA_CONTROL_INSTALL_ROOT`. The launcher resolves its own PHYSICAL path (`cd -P -- ... && pwd -P`), so invoked as `<root>/current/launcher` the symlink resolves to `<root>/versions/<version>` and the install root is `<root>` (two levels up from the physical location). |
| macOS | `FarnaControl.app/Contents/Resources/bundle/mxc/` | the compiled launcher sets `FARNA_CONTROL_INSTALL_ROOT` to the app's `Contents/Resources/bundle`; `scripts/macos/install.sh` verifies the app seal (`codesign --verify --deep --strict`), verifies `mxc/mxc-exec-mac` with `codesign --verify --strict`, and requires the executor + `mxc/LICENSE` |
| Windows | `{app}\mxc\` | the compiled launcher appends `FARNA_CONTROL_INSTALL_ROOT=<bundle root>` to the child environment; the installer copies the verified tree to `{app}\mxc` |

For a bundle that carries `mxc/` (or declares it in the bundle `SHA256SUMS`),
the Linux installer verifies both the bundle `SHA256SUMS` and the MXC tree's
own `mxc/SHA256SUMS`, requires the `lxc-exec` executor executable and
`mxc/LICENSE`. A pre-MXC bundle without `mxc/` still installs, leaving any
existing `<install_root>/mxc/` untouched. Ordering on install/upgrade: the new
tree is copied to a staging sibling and verified BEFORE any live path changes;
it is then swapped into `<install_root>/mxc` immediately before the `current`
symlink swap, and if the symlink swap fails the previous MXC tree is restored.
The two renames are not a single atomic operation, so a process killed in
between leaves `current` on the old version with the new `mxc/` tree in place;
re-running the installer (or `farna-control upgrade`) re-publishes the matching
tree and repairs the pair. A missing or tampered executor (in a bundle that
carries or declares `mxc/`) fails before `current` is touched. The same
ordering and rollback apply to the in-app upgrade (`farna-control upgrade`),
whose manual-rollback guidance also restores the matching MXC tree from the
previous version directory (or removes a newly installed one when the previous
version predates MXC). The `.deb` package mirrors the same layout at
`/opt/farna-control/mxc/`; its NEEDED/glibc and bundled-soname scans include
that tree. On macOS/Windows, code signing changes the asset bytes, so the
shipped `mxc/SHA256SUMS` and `build-info.json` are refreshed from the SIGNED
bytes (keeping the pre-sign digests and pre-sign gate evidence in `build-info.json`)
before the app seal / installer compile; the app signature seal plus explicit
executor signature check, and Authenticode verification plus the payload
contract gate, verify the installed bytes. The Windows payload check, bundle
staging and `create-windows-launcher.ps1 -BundleRoot` all call the ONE shared
verifier (`mxc_gates.verify_platform_directory`), deriving required asset names
from the pin/build-info; the Windows Inno Setup script keeps only a minimal
compile-time existence guard (`mxc/build-info.json`).

Binary names are the ones in the table above and the pin: `wxc-exec.exe` on
Windows, `lxc-exec` on both Linux architectures, `mxc-exec-mac` on both macOS
architectures.

### Resolver order (implemented by the FAR-3279 adapter)

The product adapter (`ProcessSandbox` / `resolve_mxc_executor`) implements this
three-step order and fails closed with a typed
`SandboxExecutorUnavailableError` naming the environment variable, the bundled
path and the `PATH` name it looked for:

1. `FARNA_CONTROL_MXC_EXECUTOR` (`MXC_EXECUTOR_ENV`) - an explicit path to an
   executor binary. It wins outright: if set, the path must exist, be a regular
   file and be executable, otherwise resolution fails typed (`missing` or
   `unusable`) rather than falling through to a different binary.
2. `<install_root>/mxc/<executor>` - the bundled binary for this platform,
   using the `default_install_root()` contract above (`FARNA_CONTROL_INSTALL_ROOT`
   or `~/.local/opt/farna-control`). If the candidate exists it must be a
   regular executable file or resolution fails typed.
3. `PATH` - the first `<executor>` on `PATH` (`shutil.which`), validated the
   same way.

Never fall back to "no sandbox": a run that cannot get an executor is refused,
not downgraded to unsandboxed execution.

## Platform caveats

### Windows

- **Floor: Windows 11 24H2 (build 26100)** for the `processcontainer` backend.
  MXC's own code build-gates individual capabilities down to 23H2 (build 22631),
  but that is not a support commitment; 24H2 is the documented minimum. The CI
  runner is `windows-2025` (build 26100) for exactly this reason, and the job
  records the real build in `runner.txt`.
- The backend picks an isolation tier at run time. AppContainer + DACL (Tier 3)
  is the universal fallback and is what a stock 24H2 host gets; BaseContainer
  (Tier 1) needs a 25H2+ process-model contract, and AppContainer + BFS (Tier 2)
  is compiled out of shipping builds because `bfscfg.exe` can deadlock a 25H2
  host. `wxc-exec --probe` reports what the host can actually enforce.
- **Elevated host prep is a one-time, documented manual step.** `wxc-host-prep.exe`
  carries `requireAdministrator` in its manifest and its subcommands refuse to
  run without an elevated token. On a Tier 3 host the relevant ones are
  `prepare-system-drive` (adds non-inheriting ACEs for the AppContainer SIDs to
  the system-drive root) and `prepare-null-device` (the null device's security
  descriptor resets at every boot). `wxc-exec --probe` recommends them when they
  are missing and suppresses the recommendation once detected. `wxc-exec.exe`
  never elevates itself, and the installer is per-user (`PrivilegesRequired=lowest`)
  and never runs an elevated command silently: `deploy/windows/INSTALLER-INFO.txt`
  and `deploy/windows/BUNDLE-BUILD.md` document the manual step. When the probe
  recommends it, an administrator runs the two commands from the app's `mxc`
  folder:
  ```
  wxc-host-prep.exe prepare-system-drive
  wxc-host-prep.exe prepare-null-device
  ```
- **The UI subsystem is locked down by default.** `ui.disable` defaults to
  `true`, which blocks Win32k system calls and isolates the atom table, so a
  program that needs the GUI subsystem fails to initialise inside the sandbox:
  `powershell.exe` exits with `STATUS_DLL_INIT_FAILED (0xC0000142)` before it can
  run a single statement (observed on the CI runner). A policy that needs such a
  program sets `ui: { "disable": false }`, which grants no network capability and
  does not widen file access. The CI egress probe avoids the issue by using
  `cmd.exe` and `curl.exe` rather than PowerShell.

### Linux

- The Linux executor binary is `lxc-exec`, and it serves BOTH Linux containment
  backends. The product adapter (FAR-3279) authors `containment: "bubblewrap"`,
  the stable default Linux backend. Bubblewrap requires `bwrap` 0.5.0 or newer
  on `PATH` and enabled unprivileged user namespaces; it needs no root and no
  container rootfs. Ruleless `egress.default: "deny"` uses `--unshare-net` and
  fetches nothing at runtime. The CI smoke test installs and uses `bubblewrap`.
- A policy may instead select the `lxc` containment backend compiled into the
  same binary. That backend drives the LXC command line, so the host needs LXC
  installed (`lxc-utils`, which provides `lxc-ls`, `lxc-attach` and friends;
  `lxc` 5.0 or newer). `lxc-exec` reports the backend unavailable when
  `lxc-ls --version` does not exit cleanly.
- **The LXC backend's container rootfs is downloaded on first use.** Creating an
  LXC container needs a rootfs for the requested distribution and release, which
  MXC fetches (`lxc-create` from `images.linuxcontainers.org`). This is why the
  "nothing is downloaded at runtime" statement is scoped to the executor binary
  only: an air-gapped host using LXC must pre-seed the container image or use a
  policy that reuses an existing container. A bubblewrap policy downloads no
  rootfs.
- **LXC filtering egress or ingress requires root**: MXC installs iptables rules
  in the container's network namespace. A policy that permits nothing and asks
  for no proxy can run unprivileged where user namespaces work.
- **Ubuntu 24.04 caveat (LXC unprivileged runs).** Ubuntu's kernel restricts
  unprivileged user namespaces through AppArmor, and the default profile denies
  the use of capabilities inside the namespace. A non-root LXC run can therefore
  be refused even though unprivileged user namespaces are enabled. Options are
  to run the executor elevated, give it an AppArmor profile that permits
  namespaces and capabilities, or boot with
  `kernel.apparmor_restrict_unprivileged_userns=0`.
- **LXC images can drop out of the image index.** `images.linuxcontainers.org`
  lists only the releases it still builds; a policy naming a retired release
  fails at container creation with `Couldn't find a matching image`. The
  executor is unaffected and the CI smoke no longer creates an LXC container.

### macOS

- The macOS executor is the Seatbelt backend (`mxc-exec-mac`). Apple's sandbox is
  enforced by the kernel per process, so no host preparation step exists.
- The `network.ingress.hostLoopback` and `runtimeConfig.networkProxy` surface is
  loopback-only on Seatbelt; there is no supported equivalent for a remote proxy
  URL. LXC rejects `runtimeConfig.networkProxy` outright.
- The binary this workflow produces is unsigned; the macOS bundle build signs
  every Mach-O under `Contents` (including the staged `mxc/` assets) with the
  Developer ID identity and hardened runtime, audits the signatures, and
  includes them in the notarised DMG.

## Licence

MXC is MIT licensed (Microsoft Corporation). The workflow stages the upstream
licence text from the pinned source commit (`PIN.json` `licence_file`,
`LICENSE.md` at v1.0.0) into every artefact as `LICENSE`, gates it for the MIT
copyright and permission notice phrases, and records its digest in
`build-info.json`. The bundle integration places that staged file at
`<install_root>/mxc/LICENSE` in each native bundle (the bundle's third-party
notice for MXC); `scripts/mxc_bundle_stage.py` refuses an artefact without it.

## CI behaviour

- Reusable entry point: `workflow_call` with `platforms` (empty = all pin
  platforms) and `ref` (empty = triggering ref), exposing `matrix`,
  `platforms` and `artefacts` outputs. Called in the same run by
  `.github/workflows/bundle-release.yml` (`linux-x64`),
  `.github/workflows/macos-installer.yml` (`macos-arm64`/`macos-x64`) and
  `.github/workflows/windows-artifacts.yml` (`windows-x64`). Every caller job
  requests the `contents: read`, `actions: read`, `id-token: write`,
  `attestations: write` permission ceiling the reusable workflow declares.
- Concurrency: the group is `mxc-build-${{ github.run_id }}-${{ inputs.platforms || 'all' }}`
  with `cancel-in-progress: false`. A reusable workflow sees the CALLER's
  `github` context, so `github.event_name` is never `workflow_call` there and
  keying on it would cancel concurrent callers; the per-run + per-platform-set
  group keeps same-run per-platform calls from colliding and never cancels
  another caller's build (a newer run queues instead).
- Triggers: `workflow_dispatch`, and a push touching `deploy/mxc/**`,
  `scripts/mxc_gates.py`, `scripts/mxc_request.py`,
  `backend/src/farna/core/runtime_provider/mxc_request.py` or the workflow
  itself. A pin bump therefore rebuilds automatically, which is the point.
- `permissions: contents: read` at workflow level; the build job adds
  `id-token: write` and `attestations: write` for build-provenance attestation,
  and the `artefacts` job adds `attestations: read` and `actions: read` for
  `gh attestation verify`. No user secrets are referenced.
- One job per platform, `fail-fast: false`, so a single-platform failure still
  leaves the other four's evidence intact.
- Smoke tests run on the built binaries before upload. Every probe uses a
  request built by the shared `mxc_request` module (via `scripts/mxc_request.py`)
  and the adapter's CLI shape (`--config <path> --log-file <path>`). A failed
  probe, unavailable backend or unobserved denial FAILS the job; there is no
  exit-0 unavailable result and `unverified` never passes.
  - Probe CLI contract (shared with the adapter and invoked by the smoke via
    `scripts/mxc_request.py probe`, which uses the shared per-platform argv and
    parse helpers and fails on a non-zero executor exit, invalid output or a
    missing marker):
    - Windows `wxc-exec.exe`: `--probe` must exit 0 and emit a JSON object the
      shared parser accepts - it must carry a non-empty `tier` string.
    - Linux `lxc-exec`: `--available-backends` must exit 0 and emit a JSON array
      containing a usable `bubblewrap` backend entry, followed by a trivial
      `--config` execution probe (`/bin/sh -c "printf %s MXC_PROBE_OK"`) that
      must exit 0 and print `MXC_PROBE_OK`.
    - macOS `mxc-exec-mac`: no `--probe` or `--available-backends` flag (the
      binary rejects them); the probe is the trivial `--config` execution probe
      only, which must exit 0 and print `MXC_PROBE_OK`.
  - `windows-x64` (AppContainer + DACL): the `--probe` JSON object with its
    `tier` is asserted; a trivial command succeeds; a write inside the granted
    workspace succeeds; an outside write is refused with `Access is denied.`
    (attempt marker, non-zero exit, no host file, refusal reason), and egress
    without `internetClient` is refused (curl non-zero exit with a curl error
    reason). Both negatives require a host control proving the same operation
    works outside the sandbox.
  - `linux-x64` and `linux-arm64` (`lxc-exec`, `containment: bubblewrap`):
    `--available-backends` must exit 0 and list `bubblewrap`; the shared trivial
    `--config` execution probe passes; `--dry-run` validation must exit 0 and
    report `validation passed`; a trivial command succeeds; a write inside the
    granted workspace succeeds; a write to the granted read-only path is refused
    with a specific reason; a write to a host path outside the grant leaves the
    host file untouched after the probe ran to completion; a host secret outside
    the grant is unreadable (attempt marker, refusal reason, non-zero exit, no
    secret content); and egress is denied (host control must succeed, then curl
    exit must be non-zero with a reason).
  - `macos-arm64` and `macos-x64` (Seatbelt): the trivial `--config` execution
    probe passes (no `--probe` flag is sent); `--dry-run` validation passes; a
    trivial command succeeds; a write inside the grant succeeds; a write
    outside it is refused (`Operation not permitted`) with an attempt and
    refusal marker; a write to the read-only path is refused; a host secret is
    unreadable; and egress is denied with a successful host control.
- The `pin` job also asserts the pinned tag still resolves to the pinned commit.
  Attestation (build and verify) is skipped, explicitly and with a warning +
  summary note, on a `pull_request` call (no OIDC identity, unmerged commit)
  and whenever the checked-out source commit differs from the run's source
  commit `GITHUB_SHA` (a caller passed another `ref`). In the latter case the
  true source commit/ref is recorded in `build-info.json`'s `build_source`; the
  telemetry/licence/smoke gates and the downloaded-byte verification still run.
- The final `artefacts` job downloads every selected artefact, re-verifies it
  against the pin (names, sizes, digests, commit, licence, provider_def records)
  and re-runs the provider_def, component, endpoint and licence gates on the
  downloaded bytes; when eligible it then verifies every subject's GitHub
  build-provenance attestation with `gh attestation verify --repo ...
  --signer-workflow farnalabs/farna-control/.github/workflows/mxc-build.yml
  --source-digest ${GITHUB_SHA} --source-ref ${GITHUB_REF}`. It runs even when
  a platform failed. `scripts/mxc_bundle_stage.py` and
  `scripts/mxc_bundle_smoke.py` run on each bundle build: the former
  re-verifies the downloaded bytes, the latter proves the bundled executor
  resolves at `<install_root>/mxc/<executor>` and answers the shared probe
  (on Windows that includes a real sandboxed command; no unsupported
  downgrade).

## Bumping MXC

1. Resolve the new tag: `git ls-remote --tags https://github.com/microsoft/mxc`.
2. Update `tag`, `commit` and, if upstream moves it, `rust_channel` /
   `toolchain_file` / `licence_file` / `licence_text_must_contain` in
   `PIN.json`. Add any upstream NOTICE path to `notice_files`. Leave
   `telemetry_posture` alone unless the generated `provider_def.rs` shape
   genuinely changed; if it did, that is a decision, not an edit.
3. Update the asset lists if upstream renames a binary; the gate fails on a
   missing or empty asset, so a rename cannot pass silently. A containment
   change is a contract change with FAR-3279, not a pin bump.
4. Push. The push trigger builds every platform and re-proves the posture. The
   tests load the real pin, so no test edits are needed for a plain bump.

## Bundle integration (delivered)

The bundle integration is delivered in this slice; the artefacts are built in
the same run as each bundle and verified by its staging/smoke helpers. The
tests for these contracts live with the pin-owning modules under
`backend/tests/unit/` (the scripts and launcher suites; no static list is
restated here).

1. **Linux:** `.github/workflows/bundle-release.yml` calls the reusable MXC
   build for `linux-x64`, re-verifies the downloaded artefact and stages it
   into the bundle `mxc/` (executable bits set, `LICENSE`, `SHA256SUMS`,
   `build-info.json`, `provider-def/`). `scripts/linux/build-deb.sh` packages
   the same tree at `/opt/farna-control/mxc/` and includes that tree in its
   NEEDED/glibc/bundled-soname scans. `scripts/install.sh` verifies both
   checksum manifests, stages the verified tree before any live swap, publishes
   it paired with the `current` swap (rolling it back if the swap fails) and
   requires `mxc/lxc-exec` executable and `mxc/LICENSE`. The bundle job
   smoke-tests the staged tree (`mxc_bundle_smoke.py`) with bubblewrap
   installed. The in-app upgrade publishes the new bundle's `mxc/` tree the
   same way; its manual-rollback guidance restores the matching MXC tree.
2. **macOS:** `.github/workflows/macos-installer.yml` calls the reusable MXC
   build for the selected architecture, downloads and stages the artefact into
   `Contents/Resources/bundle/mxc/` via `scripts/macos/build-native-bundle.sh`,
   proves the launcher's `FARNA_CONTROL_INSTALL_ROOT` export resolves the
   executor (bundle contract gate, reusing `mxc_gates`' Mach-O parser), runs
   the bundle smoke, signs every Mach-O, refreshes `mxc/SHA256SUMS` +
   `build-info.json` from the SIGNED bytes (keeping the pre-sign digests and
   gate evidence) and re-verifies the pin contract before sealing the app, then
   runs notarisation/stapling and macho-inventory over the tree.
   `scripts/macos/install.sh` checks the app seal, explicitly verifies the
   signed executor and requires the executor and licence before installing.
3. **Windows:** `.github/workflows/windows-artifacts.yml` calls the reusable MXC
   build for `windows-x64`, stages the verified tree into the payload's `mxc/`,
   records it in the payload `manifest.json` and gates it in
   `check_windows_bundle_payload.py` (which delegates the MXC tree to the ONE
   shared verifier). `windows-installer.yml` signs the `.exe` assets listed in
   the build-info through Azure Trusted Signing before compiling the Inno
   installer, verifies Authenticode, refreshes `mxc/SHA256SUMS` +
   `mxc/build-info.json` from the signed bytes, regenerates the payload
   `manifest.json`, re-runs the payload contract gate on the signed tree, and
   smoke-tests it (resolver + probe JSON with `tier` + a real sandboxed
   `cmd.exe` command; no unsupported downgrade). The Windows Inno Setup script
   keeps only a minimal compile-time existence guard (`mxc/build-info.json`).
   The elevated `wxc-host-prep.exe prepare-system-drive` / `prepare-null-device`
   step is documented as a manual administrator action, never run silently by
   the per-user installer.
4. **Integrity/upgrade:** each platform's bundle manifest/checksum tree includes
   `mxc/` (outer `SHA256SUMS` on Linux, `mxc/SHA256SUMS` + `build-info.json` on
   all three - refreshed from the signed bytes on macOS/Windows - code-signature
   seal on macOS, `manifest.json` + `SHA256SUMS` + the verifier on Windows), so
   a missing or modified executor fails closed and an upgrade replaces the tree
   at `<install_root>/mxc/`.
