# MXC executor: pinned build and bundle path contract

MXC is Microsoft's execution container: the sandbox tooling behind the Local
OS-sandboxed runner (FAR-3279). The native bundles ship its executor binaries so
a Docker-less install can run sandboxed work on the host operating system. This
directory owns the pin for that build and the contract for where the binaries
live inside an installed bundle.

**Status: the build does not yet feed the bundles.** The pinned source build,
its telemetry gates and the per-platform artefacts are delivered here and run in
CI. Wiring the artefacts into the Linux, macOS and Windows native bundles is a
separate slice, and its remaining edits are listed under
[Bundle integration follow-ups](#bundle-integration-follow-ups). Until that
lands, an installed bundle has no `mxc/` directory and the resolver must fail
closed as described below.

| File | What it is |
|---|---|
| `deploy/mxc/PIN.json` | The single source of truth: upstream commit, toolchain channel, telemetry posture to assert, and the per-platform asset list. |
| `.github/workflows/mxc-build.yml` | Builds every platform from the pin, runs the gates, smoke-tests the result and uploads one artefact per platform. |
| `scripts/mxc_gates.py` | The gate implementation the workflow calls. Stdlib only; exit 0 pass, 1 gate failure, 2 could not run. |
| `backend/tests/unit/scripts/test_mxc_gates.py` | Proves each gate fails when the thing it guards is broken. |

## The pin

```json
{ "tag": "v1.0.0", "commit": "7bf210247986cb73b1b314df60c2f1109c479c0b", "licence": "MIT",
  "rust_channel": "1.93", "source_url": "https://github.com/microsoft/mxc" }
```

Checked 2026-12-14: the annotated tag `v1.0.0` on `microsoft/mxc` object
`d119563ff7fa77c990c1b3762693d03dc763b605` peels to that commit. The workflow
re-proves the mapping on every runner by fetching `refs/tags/v1.0.0` rather than
the commit id, and by comparing the checked-out `HEAD` against the pin.

Builds use the toolchain the source pins: `src/rust-toolchain.toml` selects
`1.93`, and cargo is run from `mxc-src/src` so rustup discovers that file. No
other toolchain is involved: this build produces Rust binaries only, so Node and
the .NET SDK (which MXC's own release scripts also build) are deliberately not
used.

Default features only. `microvm` (NanVix), `wslc`, `hyperlight`,
`isolation_session` and `tier2_bfs` are all off, matching the upstream default
build and keeping the build free of build-time downloads.

## What the workflow produces

One artefact per platform, named `mxc-<platform>`, retained 14 days and used for
nothing else (no release upload, no cache, no long-lived store). Each contains
the platform's binaries, `SHA256SUMS`, `build-info.json` (pinned commit, sizes
and digests), the resolved toolchain and runner facts, the full cargo build log,
the gate output and the smoke-test report.

| Platform | Runner | Cargo packages | Executor | Companion assets |
|---|---|---|---|---|
| `windows-x64` | `windows-2025` | `wxc`, `plm`, `wxc_host_prep`, `wxc_winhttp_proxy_shim` | `wxc-exec.exe` | `wxc-host-prep.exe`, `winhttp-proxy-shim.exe`, `plm.exe` |
| `linux-x64` | `ubuntu-22.04` | `lxc`, `unix_test_proxy`, `mxc_ffi` | `lxc-exec` | `unix-test-proxy`, `libmxc_ffi.so` |
| `linux-arm64` | `ubuntu-22.04-arm` | `lxc`, `unix_test_proxy`, `mxc_ffi` | `lxc-exec` | `unix-test-proxy`, `libmxc_ffi.so` |
| `macos-arm64` | `macos-15` | `mxc_darwin`, `unix_test_proxy`, `mxc_ffi` | `mxc-exec-mac` | `unix-test-proxy`, `libmxc_ffi.dylib` |
| `macos-x64` | `macos-15-intel` | `mxc_darwin`, `unix_test_proxy`, `mxc_ffi` | `mxc-exec-mac` | `unix-test-proxy`, `libmxc_ffi.dylib` |

The Linux runners are pinned to 22.04 because the Linux bundle is built against
glibc 2.35 (`scripts/bundle-versions.env`); building on 24.04 would raise the
executor's glibc floor above the bundle's.

The artefact upload does not preserve the POSIX executable bit, so a consumer
must `chmod 0755` the Linux and macOS binaries after download.

**The binaries are unsigned.** macOS code signing and notarization, and Windows
code signing, are release-time steps that this workflow does not perform; MXC's
own `build-mac.sh` states the same for its output. The bundle integration slice
must put these assets through the existing signing paths, or the bundle must
record the gap. Treat the artefacts here as build inputs, not as shippable
signed files.

## Telemetry posture

MXC's Windows ETW provider is routed to Microsoft's telemetry pipeline only when
the build sets `MXC_TELEMETRY_PROVIDER_GROUP_GUID`. This build never sets it, and
the workflow fails if the variable is present in the runner environment. With the
variable unset, the generated `provider_def.rs` is the local-only form:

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
   target directory must contain the three lines above and must not contain
   `group_id(`. No generated file at all is a failure, not a pass.
2. `stage` — no output component may carry `telemetry` in its file name.
3. `stage` — no built binary may contain `vortex`,
   `events.data.microsoft.com`, `self.events.data.microsoft.com`,
   `settings-win.data.microsoft.com` or `watson.telemetry`. The scan decodes the
   raw bytes as UTF-8 and as UTF-16 in both endiannesses at both byte offsets; a
   wide string does not have to start on an even byte, and a Latin1-only pass
   finds neither encoding.
4. `stage` — every asset the pin lists for the platform must exist and be
   non-empty.

The endpoint strings and the expected lines live in `PIN.json`, so an MXC bump
edits one file rather than the code.

## Bundle path contract

The executor is a bundled binary. It is never downloaded at first run, and a
missing or unverifiable executor fails closed with a message naming the paths it
tried.

```
<install_root>/mxc/<executor>        e.g. <install_root>/mxc/wxc-exec.exe
<install_root>/mxc/<companions>      the other assets for that platform
<install_root>/mxc/SHA256SUMS        digests of the assets as built
<install_root>/mxc/LICENSE           MXC's MIT licence text (must be added)
```

`<install_root>` is the bundle root the launcher already resolves, per platform:

| Platform | `<install_root>` |
|---|---|
| Linux | `~/.local/opt/farna-control/current` (a symlink to `versions/<version>`; `FARNA_CONTROL_INSTALL_ROOT` overrides the parent). Written by `scripts/install.sh`. |
| macOS | `FarnaControl.app/Contents/Resources/bundle`, the directory `build-native-bundle.sh` populates and the launcher exports as the bundle root. |
| Windows | `%LOCALAPPDATA%\Farna Control` (the installer's `{app}`; the launcher is `{app}\bin\modulo.exe`). |

Binary names are the ones in the table above and the pin: `wxc-exec.exe` on
Windows, `lxc-exec` on both Linux architectures, `mxc-exec-mac` on both macOS
architectures.

### Resolver order

Shared with FAR-3279:

1. `FARNA_CONTROL_MXC_EXECUTOR` — an explicit absolute path to an executor
   binary. Use this for a development or an externally managed MXC.
2. `<install_root>/mxc/<executor>` — the bundled binary for this platform.
3. `PATH` — the first `<executor>` on `PATH`.

A resolver must verify the chosen file exists and is executable before use, and
fail closed with a message naming the environment variable, the bundled path and
the `PATH` name it looked for. Never fall back to "no sandbox": a run that cannot
get an executor is refused, not downgraded to unsandboxed execution.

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
- **Elevated host prep is a one-time host-wide step.** `wxc-host-prep.exe`
  carries `requireAdministrator` in its manifest and its subcommands refuse to
  run without an elevated token. On a Tier 3 host the relevant ones are
  `prepare-system-drive` (adds non-inheriting ACEs for the AppContainer SIDs to
  the system-drive root) and `prepare-null-device` (the null device's security
  descriptor resets at every boot). `wxc-exec --probe` recommends them when they
  are missing and suppresses the recommendation once detected. `wxc-exec.exe`
  never elevates itself, so an install must either run the prep as an
  administrator during setup or surface the probe's recommendation to the
  operator.
- **The UI subsystem is locked down by default.** `ui.disable` defaults to
  `true`, which blocks Win32k system calls and isolates the atom table, so a
  program that needs the GUI subsystem fails to initialise inside the sandbox:
  `powershell.exe` exits with `STATUS_DLL_INIT_FAILED (0xC0000142)` before it can
  run a single statement (observed on the CI runner). A policy that needs such a
  program sets `ui: { "disable": false }`, which grants no network capability and
  does not widen file access. The CI egress probe avoids the issue by using
  `cmd.exe` and `curl.exe` rather than PowerShell.

### Linux

- The backend drives the LXC command line, so the host needs LXC installed
  (`lxc-utils`, which provides `lxc-ls`, `lxc-attach` and friends; `lxc` 5.0 or
  newer). `lxc-exec` reports itself unavailable when `lxc-ls --version` does not
  exit cleanly.
- **Filtering egress or ingress requires root**: MXC installs iptables rules in
  the container's network namespace. A policy that permits nothing and asks for
  no proxy can run unprivileged, provided user namespaces work on the host.
- **Ubuntu 24.04 caveat.** Ubuntu's kernel restricts unprivileged user
  namespaces through AppArmor, and the default profile denies the use of
  capabilities inside the namespace. A non-root LXC run can therefore be refused
  even though `/proc/sys/kernel/unprivileged_userns_clone` says user namespaces
  are enabled. Options are to run the executor elevated, to give the executor an
  AppArmor profile that permits namespaces and capabilities, or to boot with
  `kernel.apparmor_restrict_unprivileged_userns=0`. The CI smoke test runs the
  executor through `sudo` for this reason.
- Creating a container needs a rootfs for the requested distribution and
  release, which MXC fetches on first use (`lxc-create`). The no-runtime-download
  promise covers the executor binary, not the container image; an air-gapped
  host must pre-seed the container image or use a policy that reuses an existing
  container.
- **A release can drop out of the image index.** `images.linuxcontainers.org`
  lists only the releases it still builds: `alpine` `3.20` was gone on
  2026-12-14 and `lxc-create` answered `Couldn't find a matching image` for it.
  The executor is unaffected; only a policy that names a retired release fails,
  and it fails at container creation. The CI smoke test names `alpine` `3.21`
  and records the releases the index carries for that distribution, so an
  ageing pin is visible in the run rather than unexplained.

### macOS

- The macOS executor is the Seatbelt backend (`mxc-exec-mac`). Apple's sandbox is
  enforced by the kernel per process, so no host preparation step exists.
- The `network.ingress.hostLoopback` and `runtimeConfig.networkProxy` surface is
  loopback-only on Seatbelt; there is no supported equivalent for a remote proxy
  URL. LXC rejects `runtimeConfig.networkProxy` outright.
- The binary this workflow produces is unsigned. Signing with the Developer ID
  and notarizing is required before it can run on a customer machine, and belongs
  to the bundle integration slice.

## Licence

MXC is MIT licensed (Microsoft Corporation). The bundle must ship the upstream
licence text at `<install_root>/mxc/LICENSE` and include MXC in the bundle's
third-party notices. This slice does not add the file: the repository has no
third-party licence aggregation to attach it to yet.

## CI behaviour

- Triggers: `workflow_dispatch`, and a push touching `deploy/mxc/**`,
  `scripts/mxc_gates.py` or the workflow itself. A pin bump therefore rebuilds
  automatically, which is the point.
- `permissions: contents: read`; no secrets are referenced.
- One job per platform, `fail-fast: false`, so a single-platform failure still
  leaves the other four's evidence intact.
- Smoke tests run on the built binaries before upload, and the negative probe
  matches how each backend contains paths:
  - `windows-x64` (AppContainer + DACL): a trivial command succeeds, a write
    inside the granted workspace succeeds, a write outside it is refused
    (`Access is denied.`), and egress without `internetClient` is refused. Both
    denials are asserted against a host control that first proves the same
    operation succeeds outside the sandbox.
  - `linux-x64` and `linux-arm64` (LXC, run through `sudo`): a trivial command
    succeeds, a write to the granted directory succeeds, a write aimed at a host
    path outside the grant leaves that host file unchanged, and an ungranted
    host file is absent from the container. LXC mounts only the granted paths,
    so a write to an ungranted host path lands in the container's own rootfs
    rather than being refused; the host file being untouched and the ungranted
    file being invisible are the enforceable negatives.
  - `macos-arm64` and `macos-x64` (Seatbelt): a trivial command succeeds, a
    write inside the grant succeeds, and a write outside it is refused
    (`Operation not permitted`).
  - A smoke that cannot run the backend tier on its runner records
    `backend_unavailable` with the probe and the backend's own error, emits a
    warning and stays green, because a runner limitation is not a product
    defect. It never reports a pass.
- The final `artefacts` job downloads every artefact and re-verifies it against
  the pin (names, sizes, digests, commit), so the uploaded bytes - not the build
  log - are what the contract is checked against. It runs even when a platform
  failed.

## Bumping MXC

1. Resolve the new tag: `git ls-remote --tags https://github.com/microsoft/mxc`.
2. Update `tag`, `commit` and, if upstream moves it, `rust_channel` in `PIN.json`.
   Leave `telemetry_posture` alone unless the generated `provider_def.rs` shape
   genuinely changed; if it did, that is a decision, not an edit.
3. Update the asset lists if upstream renames a binary; the gate fails on a
   missing asset, so a rename cannot pass silently.
4. Push. The push trigger builds every platform and re-proves the posture.

## Bundle integration follow-ups

Not in this slice, and each one is required before a bundle can claim a working
Local OS-sandboxed runner:

1. `scripts/install.sh` (Linux): download the `mxc-<platform>` release asset,
   verify it against the published digests, extract to
   `<install_root>/current/mxc/`, `chmod 0755` the executables, and place the
   MIT licence text at `<install_root>/current/mxc/LICENSE`. Size: S.
2. `scripts/macos/build-native-bundle.sh`: stage the `macos-arm64` and
   `macos-x64` assets into `${BUNDLE_ROOT}/mxc/`, sign each Mach-O with the
   Developer ID and hardened runtime, and include them in the notarization and
   the escaping-symlink assertion. Size: S.
3. The Windows installer (`deploy/windows/modulo.iss` and its bundle staging):
   stage `wxc-exec.exe`, `wxc-host-prep.exe`, `winhttp-proxy-shim.exe` and
   `plm.exe` into `{app}\mxc\`, sign them through the existing signing path, and
   run `wxc-host-prep prepare-system-drive` / `prepare-null-device` from the
   elevated installer, reporting the probe's recommendation when skipped. Size:
   M.
4. The bundle integrity/upgrade machinery: add the `mxc/` tree to the bundled-file
   manifest so an upgrade replaces it and a digest mismatch is caught. Size: S.
5. The daemon resolver (FAR-3279): implement the three-step order above with a
   fail-closed error, and record which path was used in the run's evidence.
   Size: M.

Together these are comfortably more than one further slice: item 3 alone needs
installer work and signing, and item 5 is the adapter's own change. A reasonable
split is (1 + 2 + 4) as the next slice and (3 + 5) after it.
