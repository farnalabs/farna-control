---
id: feat-native-single-install
prd: N/A
adr: [ADR 031 (single-install native distribution)]
code:
  - scripts/install.sh
  - backend/src/farna/api/routes/setup.py
  - backend/src/farna/launcher/env_contract.py
  - backend/src/farna/launcher/upgrade.py
  - backend/src/farna/launcher/manifest.py
  - backend/src/farna/launcher/entry.py
  - backend/src/farna/launcher/state.py
  - backend/src/farna/launcher/app_launch.py
  - backend/src/farna/launcher/ui.py
  - backend/src/farna/launcher/service.py
  - backend/src/farna/launcher/supervisor.py
  - backend/src/farna/launcher/initdb.py
  - scripts/bundle-versions.env
  - scripts/bundle-versions-windows.env
  - scripts/macos/build-native-bundle.sh
  - scripts/macos/install.sh
  - scripts/macos/notarize-and-verify.sh
  - scripts/macos/staple-and-verify.sh
  - scripts/macos/artefact-identity.sh
  - scripts/macos/macho-inventory.sh
  - scripts/macos/signature-diagnostics.sh
  - scripts/macos/install-pinned-shellcheck.sh
  - scripts/create-macos-info-plist.sh
  - scripts/windows/build-launcher.ps1
  - scripts/windows/modulo-launcher.c
  - scripts/linux/native-firstrun-smoke.sh
  - scripts/test-windows-installer.ps1
  - deploy/windows/modulo.iss
  - deploy/windows/INSTALLER-INFO.txt
  - deploy/windows/BUNDLE-BUILD.md
  - deploy/caddy/Caddyfile
  - deploy/caddy/README.md
  - deploy/fly/nginx.conf
  - deploy/nginx/all-in-one.conf
  - deploy/nginx/default.conf
  - deploy/helm/farna-control/templates/frontend-nginx-configmap.yaml
  - frontend/Dockerfile.prod
  - .github/workflows/bundle-release.yml
  - .github/workflows/macos-installer.yml
  - .github/workflows/macos-staple-retry.yml
  - .github/workflows/windows-artifacts.yml
  - .github/workflows/windows-installer.yml
  - .github/workflows/native-gate0.yml
  - .github/workflows/native-release-smoke.yml
  - .github/workflows/release-unified.yml
  - docs/system-requirements.md
  - docs/upgrade-process.md
unit-tests:
  - backend/tests/unit/scripts/test_install_manifest_verification.py
  - backend/tests/unit/scripts/test_install_activation_file.py
  - backend/tests/unit/scripts/test_install_support_block.py
  - backend/tests/unit/scripts/test_install_unreadable_cwd.py
  - backend/tests/unit/scripts/test_caddy_installer_url.py
  - backend/tests/unit/scripts/test_bundle_release_security.py
  - backend/tests/unit/scripts/test_windows_artifact_provenance.py
  - backend/tests/unit/scripts/test_windows_installer_service.py
  - backend/tests/unit/test_windows_installer_inno_setup_step.py
  - backend/tests/unit/test_macos_installer_normalize.py
  - backend/tests/unit/test_release_workflow_contract.py
  - backend/tests/unit/tools/test_gate0_paths.py
  - backend/tests/unit/launcher/test_manifest.py
  - backend/tests/unit/launcher/test_upgrade.py
  - backend/tests/unit/launcher/test_upgrade_matrix.py
  - backend/tests/unit/launcher/test_service.py
  - backend/tests/unit/launcher/test_supervisor.py
  - backend/tests/unit/launcher/test_native_shim_env_contract.py
  - backend/tests/unit/launcher/test_entry.py
  - backend/tests/unit/launcher/test_state.py
  - backend/tests/unit/launcher/test_app_launch.py
  - backend/tests/unit/launcher/test_ui.py
  - backend/tests/unit/scripts/test_install_start_flag.py
  - backend/tests/unit/scripts/test_linux_deb_contract.py
  - backend/tests/unit/cli/test_main_coverage_extra.py
bdd:
depends-on: []
status: partial
---

# Native Single-Install Distribution

Farna Control ships a native single-install path alongside Docker Compose and the
Debian package: a self-contained Linux tarball bundle installed by
`scripts/install.sh`, a signed and notarized macOS `.app` delivered in a `.dmg`,
and a Beta-only Windows payload plus Inno Setup installer. Each bundle carries
its own CPython runtime, PostgreSQL server and Redis/Valkey binaries, so no
host-level language or database runtime is required. The operator contract and
platform matrix live in `docs/system-requirements.md` and
`docs/upgrade-process.md`. This is an infra-only surface: the native install has
no manifest route and no in-product UI, so it is tracked here rather than in the
manifest `features:` registry.

## Windows service mode (user scope)

On Windows, `farna-control service install` resolves the installed launcher to
a real `.exe`: `sys.argv[0]` when it is an `.exe`, otherwise the bundle launcher
under `<FARNA_CONTROL_INSTALL_ROOT>\bin`, then `farna-control.exe` or the legacy
console script on PATH. A Python script or `-m` invocation is rejected. It then
registers a per-user Task Scheduler task named `Farna Control Launcher` from a
Task Scheduler XML definition under
`%LOCALAPPDATA%\Farna Control\service\farna-control-launcher.xml`. The XML
names the installing principal as `%USERDOMAIN%\%USERNAME%` (install fails
loudly if either variable is missing). The task runs the installed launcher with
`start` at the installing user's logon under an `InteractiveToken` and
`LeastPrivilege` principal. Its definition sets `ExecutionTimeLimit` to `PT0S`
(no default 72-hour kill), uses `MultipleInstancesPolicy` `IgnoreNew`, and
deliberately has no scheduler `RestartOnFailure`: the in-app supervisor owns
child restart and the launcher's crash cap, so a terminal-degraded exit 75
leaves the task process stopped until the operator runs `farna-control start
--clear-degraded` or starts the task again. Install refuses an elevated process
(the per-user ACL-poisoning guard). Install reports `linger: not_applicable`
because Task Scheduler needs no linger. A failed `schtasks /Create` removes the
rendered XML as best-effort cleanup and warns if that removal fails; a failed
`schtasks /Run` leaves the task registered and reports `started=false` with a
warning.

`farna-control service status` queries the task's non-localised state through
PowerShell `Get-ScheduledTask`. A clean missing-task answer reports
`enabled: disabled` / `active: inactive`; Running or Queued reports
`enabled: enabled` / `active: active`; Ready reports `enabled: enabled` /
`active: inactive`; Disabled reports `enabled: disabled` / `active: inactive`.
A failed, empty or unrecognised query reports `enabled: unknown` /
`active: unknown` and prints a `state error` detail, never a guessed missing
task. It also reports linger as
`not_applicable (Windows Task Scheduler runs at logon)` and the launcher health
block. `farna-control service uninstall` names the Windows Task Scheduler task
and XML in its output (not a systemd unit or linger state), ends the task,
deletes it with `schtasks /Delete /F`, and removes the XML file, reporting any
failure as a warning. This is a user-scope task only: a machine-scope Windows
SCM service is not implemented.

## Installer entry point

A stable `/install.sh` entry point is published by the reverse proxies that
serve Farna Control, so operators are not pointed at a `raw.githubusercontent.com`
path:

- the bundled Caddy config (`deploy/caddy/Caddyfile`),
- the Fly nginx ingress (`deploy/fly/nginx.conf`), which fronts `control.farna.dev`
  and staging,
- the all-in-one self-hosted image (`deploy/nginx/all-in-one.conf`),
- the reference nginx config (`deploy/nginx/default.conf`), read by the RC
  validation fuzz filter and pinned by the runtime-config architecture gate, and
- the Helm frontend configmap
  (`deploy/helm/farna-control/templates/frontend-nginx-configmap.yaml`), whose
  embedded `default.conf` is a YAML block scalar, and
- the production frontend Dockerfile (`frontend/Dockerfile.prod`), whose nginx
  server block is baked into the image with a `COPY <<'EOF'` heredoc rather than
  a standalone file.

All six expose the same two forms: the installer at a stable URL, and the
installer as it shipped in a specific release.

```bash
# Stable: the installer on the default branch (main)
curl -fsSL https://<your-domain>/install.sh -o farna-control-install.sh
bash farna-control-install.sh

# Pinned: install a release selected from the release assets
curl -fsSL 'https://<your-domain>/install.sh?version=<X.Y.Z>' -o farna-control-install.sh
VERSION='bundle-v<X.Y.Z>' bash farna-control-install.sh
```

For any given release, the release assets are the authority on which versions
exist; substitute the `X.Y.Z` you want for the `<X.Y.Z>` placeholder rather than
copying a version out of this page. `version=X.Y.Z` maps to the release tag
`bundle-v<X.Y.Z>` - the convention the release pipeline creates and
`scripts/install.sh` consumes - and any other version shape (including a
present-but-empty `?version=`) is refused with `400` rather than silently served
from the default branch.

A pinned install needs **both** steps, because the two pin different things:

- the `?version=X.Y.Z` URL selects the installer **script as it shipped in that
  release** (fetched from the `bundle-v<X.Y.Z>` tag), and
- `VERSION=bundle-v<X.Y.Z>` selects the **bundle the script downloads**. The
  installer resolves the latest release at run time unless `VERSION` is set -
  its usage text reads `VERSION=<tag>  Install a specific bundle tag (default:
  latest release)` - so the tagged URL on its own still installs the latest
  bundle. The URL alone does not pin the install; the two together do.

The rule is an exact-path (`location =` / Caddy `path /install.sh`) match, so it
can only ever match the single URI `/install.sh`. It cannot shadow `/api`,
`/.well-known`, `/mcp`, `/ws`, `/healthz`, `/health`, `/robots.txt` or
`/runtime-config.js` where a given config declares them, nor the SPA catch-all.
The Fly, all-in-one, reference `default.conf` and Helm nginx surfaces also carry
a static-asset extension regex that cannot capture it (`.sh` is not one of its
extensions, and an exact match outranks a regex anyway); the production frontend
Dockerfile's smaller server block declares no static-asset regex at all, so
there is nothing there to capture it. In the nginx configs the version validation
uses an `if` in the documented safe form (the body only issues `return`); a `map`
is not an option there because a map must live in the `http` context and those
files are server-block includes.

The live URL is observable only after a deploy; these are the post-deploy checks,
with `X.Y.Z` standing in for a version the release assets actually name:

```bash
curl -sI https://<your-domain>/install.sh | grep -i '^location:.*/main/scripts/install.sh'
curl -sI 'https://<your-domain>/install.sh?version=<X.Y.Z>' | grep -i '^location:.*/bundle-v<X.Y.Z>/scripts/install.sh'
curl -s -o /dev/null -w '%{http_code}\n' 'https://<your-domain>/install.sh?version=nope'   # 400
```

## Behaviors

- [x] The Linux bundle is assembled from pinned upstream inputs, not host
      packages: python-build-standalone CPython 3.12.14, PostgreSQL 16.15 built
      from source, and Redis 8.0.2 built from source, with every download
      verified against its pinned SHA-256 before use. The resulting artifact has
      one top-level directory and ships `VERSION`, an internal `SHA256SUMS`, the
      exact executable `install.sh`, the launcher, and the `runtime/`, `pg/`,
      `redis/`, `backend/` and `frontend-dist/` trees
      (`scripts/bundle-versions.env`, `.github/workflows/bundle-release.yml`;
      `test_bundle_release_security.py::test_bundle_archive_urls_and_hashes_match_lockfile_exactly`,
      `::test_download_verified_checksum_mismatch_fails_without_consumable_destination`,
      `::test_bundle_assembles_the_exact_executable_installer_and_internal_checksum`).
      <!-- behaviour: native-single-install-01 | tests: backend/tests/unit/scripts/test_bundle_release_security.py::test_bundle_archive_urls_and_hashes_match_lockfile_exactly -->
- [x] The Linux installer verifies the release's ed25519-signed manifest over
      its exact bytes against an embedded current+next trust store, then verifies
      the tarball SHA-256 against that manifest before extracting anything. An
      unknown key id, malformed envelope, tampered manifest or unlisted artifact
      is refused. `--from-file` requires the operator to supply the adjacent
      manifest and `.sig`, and cannot add trust keys
      (`scripts/install.sh`, `backend/src/farna/launcher/manifest.py`;
      `test_install_manifest_verification.py::test_extracted_argv_verifies_a_signed_manifest`,
      `::test_extracted_argv_rejects_a_tampered_manifest`,
      `::test_extracted_argv_rejects_a_wrong_trust_key`,
      `::test_from_file_bare_filename_resolves_the_manifest_beside_the_tarball`,
      `test_manifest.py::test_shipped_trust_store_has_only_the_provisioned_current_key`,
      `::test_installer_embedded_store_matches_trust_rows`).
      <!-- behaviour: native-single-install-02 | tests: backend/tests/unit/scripts/test_install_manifest_verification.py::test_extracted_argv_verifies_a_signed_manifest, backend/tests/unit/launcher/test_manifest.py::test_shipped_trust_store_has_only_the_provisioned_current_key -->
- [x] A verified bundle installs under a user-writable versioned root
      (`~/.local/opt/farna-control/versions/<version>`), with `current` as the
      only version selector and a `~/.local/bin/farna-control` shim that points
      at it. The installer writes a path-only `env.sh` activation helper, prints
      the `source` command for the caller, and never edits the parent shell
      (`scripts/install.sh`; `test_install_activation_file.py::test_finalise_writes_a_usable_env_sh_under_set_u`).
      <!-- behaviour: native-single-install-03 | tests: backend/tests/unit/scripts/test_install_activation_file.py::test_finalise_writes_a_usable_env_sh_under_set_u -->
- [x] A pre-rename install (`~/.local/opt/modulo` plus the old shim) is migrated
      in place to the Farna Control root and marker, while an unrelated
      same-named shim is left alone and a host carrying both install roots is
      refused rather than guessed
      (`scripts/install.sh`; `test_install_activation_file.py::test_a_pre_rename_install_root_and_shim_are_migrated`,
      `::test_an_unrelated_modulo_shim_is_left_untouched`,
      `::test_two_install_roots_is_refused_rather_than_guessed`).
      <!-- behaviour: native-single-install-04 | tests: backend/tests/unit/scripts/test_install_activation_file.py::test_a_pre_rename_install_root_and_shim_are_migrated -->
- [x] `scripts/install.sh` refuses macOS with a pointer to the macOS installer
      and any other non-Linux host with an explicit unsupported-platform error.
      It anchors every caller-supplied relative path to the invocation directory
      and leaves that directory before running, so an unreadable working
      directory cannot break the install
      (`scripts/install.sh`; `test_install_unreadable_cwd.py::test_install_from_a_cwd_without_search_permission`,
      `::test_relative_from_file_resolves_against_the_invocation_directory`,
      `::test_install_sh_anchors_every_path_override`).
      <!-- behaviour: native-single-install-05 | tests: backend/tests/unit/scripts/test_install_unreadable_cwd.py::test_install_from_a_cwd_without_search_permission -->
- [x] Every installer failure prints one delimited support block last, naming the
      stage, the absolute log path and a stable support reference. The transcript
      is written with private permissions, capped while keeping its tail, and only
      the newest five logs are retained
      (`scripts/install.sh`; `test_install_support_block.py::test_support_block_names_target_stage_log_and_reference`,
      `::test_transcript_is_persisted_with_private_permissions`,
      `::test_only_the_newest_five_logs_are_kept`,
      `::test_oversized_transcript_is_capped_and_keeps_the_tail`).
      <!-- behaviour: native-single-install-06 | tests: backend/tests/unit/scripts/test_install_support_block.py::test_support_block_names_target_stage_log_and_reference -->
- [x] An upgrade enforces a pre-upgrade `pg_dump` through the old bundle's
      runtime: the dump goes to a versioned snapshot inside the data dir, must be
      non-empty, and any failure aborts before the binary swap. The dump is
      taken ONLY when a migration against the NEW bundle is actually pending -
      the shared helper owns that decision (`--target-bundle` names the bundle
      being upgraded TO, never the old install running the helper), so an
      installer re-run cannot rotate the recovery points for nothing and an
      unreadable target fails closed. The database
      password never appears in argv, a live holder on the data-dir lock is
      refused, and a stop-then-rerun flow requires `--skip-backup` as an explicit
      acknowledgement that a verified snapshot already exists. A failed boot
      reports the snapshot path and the exact manual restore command
      (`backend/src/farna/launcher/upgrade.py`, `scripts/install.sh`;
      `test_upgrade.py::test_pre_upgrade_dump_reports_snapshot`,
      `::test_dump_password_is_never_in_argv`,
      `::test_perform_upgrade_live_process_aborts`,
      `::test_perform_upgrade_skip_backup_runs_no_dump`,
      `::test_perform_upgrade_boot_failure_prints_snapshot_and_restore`,
      `test_upgrade_skip_backup.py::TestThePendingCheckCannotBeBypassed`,
      `test_compose_restore_wiring.py::TestTheInstallerCannotBypassThePendingCheck`).
      <!-- behaviour: native-single-install-07 | tests: backend/tests/unit/launcher/test_upgrade.py::test_pre_upgrade_dump_reports_snapshot -->
- [x] The in-product `farna-control upgrade <target-version>` performs the same
      verified flow: it stages and re-verifies the signed release, rejects a
      mismatched top-level identity, a tampered tarball, a PostgreSQL major
      mismatch and a full disk before swapping, reports a readable schema skew
      (direction and release distance) without refusing, atomically
      re-points `current`, writes an upgrade marker before boot, and prunes old
      versions without removing the referenced one
      (`backend/src/farna/launcher/upgrade.py`;
      `test_upgrade.py::test_perform_upgrade_full_flow`,
      `::test_extract_rejects_mismatched_top_level_identity`,
      `::test_verify_release_stage_refuses_a_tampered_tarball`,
      `::test_perform_upgrade_pg_major_mismatch_refuses`,
      `::test_perform_upgrade_reports_skew_without_refusing`,
      `::test_perform_upgrade_disk_preflight_refuses`,
      `::test_prune_versions_keeps_last_two_and_never_the_referenced`).
      <!-- behaviour: native-single-install-08 | tests: backend/tests/unit/launcher/test_upgrade.py::test_perform_upgrade_full_flow -->
- [x] The macOS builder produces a relocatable `.app` from verified inputs: it
      checks the downloaded Python is the expected Mach-O architecture and
      version, builds PostgreSQL and Redis into the bundle, ships the built SPA,
      creates the backend virtualenv with `--copies` and a relative `.pth`, and
      fails on any symlink that escapes the bundle. The build gate resolves the
      directory the compiled launcher actually exports and requires every bundled
      binary there (`scripts/macos/build-native-bundle.sh`;
      `test_macos_installer_normalize.py::test_macos_bundle_build_gate_passes_for_the_shipped_producer_contract`,
      `::test_macos_bundle_build_gate_fails_on_an_env_name_drift`,
      `::test_macos_bundle_build_gate_fails_when_a_required_binary_is_missing`,
      `::test_macos_bundle_layout_binaries_resolve_at_the_launcher_exported_directory`).
      <!-- behaviour: native-single-install-09 | tests: backend/tests/unit/test_macos_installer_normalize.py::test_macos_bundle_build_gate_passes_for_the_shipped_producer_contract -->
- [x] The macOS workflow signs the `.app` inside-out, notarizes the DMG and
      proves the verdict: the artifact identity is recorded before and after the
      submit and must not change, a non-`Accepted` verdict fails loudly with the
      notary log, and a `--wait` timeout is treated as `PENDING` (polling by
      submission id), never as success. Nothing re-signs or rewrites the DMG after
      notarization, and the published DMG is stapled and validated
      (`scripts/macos/notarize-and-verify.sh`, `scripts/macos/staple-and-verify.sh`,
      `scripts/macos/artefact-identity.sh`, `scripts/macos/macho-inventory.sh`;
      `test_macos_installer_normalize.py::test_macos_dmg_contract_structurally_preserves_signing_notarization_and_gatekeeper_order`,
      `::test_macos_notarization_fails_loudly_on_a_non_accepted_status`,
      `::test_macos_nothing_resigns_or_rewrites_the_dmg_after_notarization`,
      `test_release_workflow_contract.py::test_macos_staple_retry_invokes_the_idempotent_helper`).
      <!-- behaviour: native-single-install-10 | tests: backend/tests/unit/test_macos_installer_normalize.py::test_macos_dmg_contract_structurally_preserves_signing_notarization_and_gatekeeper_order, backend/tests/unit/test_release_workflow_contract.py::test_macos_staple_retry_invokes_the_idempotent_helper -->
- [x] `scripts/macos/install.sh` verifies the DMG with `hdiutil verify` and
      `codesign`, requires exactly one non-symlink `.app`, checks the mounted
      launcher's Mach-O architecture against both the host and the artifact name,
      assesses it with Gatekeeper, then copies it and proves the copied bundle can
      import the supervisor in a clean environment. It writes and loads the
      per-user LaunchAgent plist, and normalizes a duplicated `.dmg` extension
      (`scripts/macos/install.sh`; `test_macos_installer_normalize.py::test_install_sh_normalizes_duplicate_dmg_extension`,
      `::test_macos_dmg_contract_structurally_verifies_staging_and_post_mount_gates`,
      `::test_macos_mounted_app_codesign_agrees_with_gatekeeper_strictness`).
      <!-- behaviour: native-single-install-11 | tests: backend/tests/unit/test_macos_installer_normalize.py::test_install_sh_normalizes_duplicate_dmg_extension -->
- [x] The Windows payload is staged from pinned Windows inputs (CPython, the
      PostgreSQL Windows build, and a pinned Valkey release) and is
      byte-identical when staged twice without nesting, with the runtime marker
      the installer requires. The launcher runs with a scrubbed environment and
      its command-line size accounting includes the fixed invocation
      (`scripts/bundle-versions-windows.env`, `scripts/windows/build-launcher.ps1`,
      `scripts/windows/modulo-launcher.c`, `.github/workflows/windows-artifacts.yml`;
      `test_windows_artifact_provenance.py::test_pins_are_strict_and_consistent`,
      `::test_staged_bundle_writes_the_runtime_marker_the_installer_requires`,
      `::test_staging_twice_is_byte_identical_and_never_nests`,
      `::test_launcher_clean_environment_contract`).
      <!-- behaviour: native-single-install-12 | tests: backend/tests/unit/scripts/test_windows_artifact_provenance.py::test_pins_are_strict_and_consistent -->
- [x] The Windows launcher builds the packaged runtime's child environment
      from a fixed allowlist rather than inheriting the launching process's
      environment: it forwards only an explicit operator-safe
      `FARNA_CONTROL_*` passthrough allowlist (logging, readiness health
      timeouts and hygiene thresholds, token/session and stream timeouts, auth
      throttling and observability) and drops every other inherited variable,
      including secrets and `FARNA_CONTROL_FIRST_RUN_SETUP`
      (`test_env_contract.py::test_windows_launcher_forwards_operator_env_allowlist_and_drops_other_env`,
      `test_native_shim_env_contract.py::test_shim_extractors_find_the_shipped_names`).
      <!-- behaviour: native-single-install-29 | tests: backend/tests/unit/launcher/test_env_contract.py::test_windows_launcher_forwards_operator_env_allowlist_and_drops_other_env, backend/tests/unit/launcher/test_native_shim_env_contract.py::test_shim_extractors_find_the_shipped_names -->
- [x] The Windows Inno Setup installer copies the bundle launcher, creates
      Start Menu and optional desktop shortcuts, and deliberately registers no
      Windows service (`sc.exe` is never invoked and there is no uninstall run
      section). Its post-install stage records the Beta limitation without
      offering it as a tickable task or aborting, and architecture identifiers use
      the non-deprecated, 6.3-gated form. The workflow compiles the installer on a
      pinned Inno Setup 6.7.3 after verifying the installer's SHA-256 (silent
      install, no preinstalled/Chocolatey compiler), signs it with Azure
      Trusted Signing, and attests the final signed installer in the signing job
      (`deploy/windows/modulo.iss`, `deploy/windows/INSTALLER-INFO.txt`,
      `.github/workflows/windows-installer.yml`;
      `test_windows_installer_service.py::test_the_installer_never_invokes_sc_exe`,
      `::test_the_installer_declares_and_copies_the_bundle_launcher`,
      `::test_the_info_file_states_the_coming_soon_limitation`,
      `::test_architecture_identifiers_are_gated_on_the_6_3_boundary`,
      `test_windows_installer_inno_setup_step.py::test_both_jobs_have_an_inno_setup_install_step`).
      <!-- behaviour: native-single-install-13 | tests: backend/tests/unit/scripts/test_windows_installer_service.py::test_the_installer_never_invokes_sc_exe, backend/tests/unit/test_windows_installer_inno_setup_step.py::test_both_jobs_have_an_inno_setup_install_step -->
- [x] Each first-run install offers an OPTIONAL product-analytics opt-in, ONCE,
      defaulting to OFF: the Linux and macOS installers ask on an interactive
      terminal (and take the default silently when stdin is not a terminal or
      `--no-telemetry-prompt` is passed), and the Windows wizard shows one
      custom page with the decline option pre-selected (skipped once a decision
      is already recorded in `config.env`; on an upgrade from a build that
      predates the opt-in it appends the two keys to the launcher's existing
      file). Accepting on Linux or
      macOS writes `FARNA_CONTROL_PRODUCT_ANALYTICS_ENDPOINT_URL`,
      `FARNA_CONTROL_PRODUCT_ANALYTICS_INSTANCE_SECRET` (a freshly generated
      secret) and `FARNA_CONTROL_PRODUCT_ANALYTICS_ENABLED=true` into the
      launcher's `config.env` (owner-only mode 600 on POSIX); accepting on
      Windows writes the endpoint and the ON switch and leaves the secret to
      the launcher, which mints a 32-byte hex secret on first boot when an
      endpoint is configured and no secret exists; declining writes
      none of them, so "no telemetry by default" holds
      (`scripts/install.sh`, `scripts/macos/install.sh`,
      `deploy/windows/`, `backend/src/farna/launcher/config_source.py`;
      `scripts/test-windows-installer.ps1` compiles the installer `[Code]`
       against Inno support stubs and asserts the default-OFF contract).
      <!-- behaviour: native-single-install-16 | tests: none -->
- [x] The release pipeline gates the native artifacts end to end: the Linux
      bundle and `.deb` are built, the macOS DMGs are built on both native
      architectures, and the Windows installer is included only when the
      Beta-only `include_windows` input is true. Publication fails when a
      dependency did not succeed, and the final release manifest hashes each
      artifact without loading it into memory
      (`.github/workflows/release-unified.yml`, `.github/workflows/bundle-release.yml`;
      `test_release_workflow_contract.py::test_publish_release_refuses_when_a_dependency_did_not_succeed`,
      `::test_final_release_manifest_hashes_each_artefact_without_loading_it_into_memory`,
      `::test_release_builds_the_deb_from_the_release_bundle`).
      <!-- behaviour: native-single-install-14 | tests: backend/tests/unit/test_release_workflow_contract.py::test_publish_release_refuses_when_a_dependency_did_not_succeed -->
- [x] Native-specific verification runs against the real artifacts: Gate 0
      proves an offline `uv` resolution and a no-egress boot import in a
      minimum-glibc container on pull requests, and the release smoke test
      installs the exact artifact through the signed installer, boots it, checks
      health/SPA/API/MCP/WebSocket, runs `doctor`, proves zero egress, round-trips
      a backup and restore, and verifies orphan reaping and recovery
      (`.github/workflows/native-gate0.yml`, `.github/workflows/native-release-smoke.yml`,
      `scripts/linux/native-firstrun-smoke.sh`;
      `test_gate0_paths.py::test_gate0_covers_bundled_boot_critical_modules`,
      `::test_gate0_covers_bundled_boot_critical_directories`).
      <!-- behaviour: native-single-install-15 | tests: backend/tests/unit/tools/test_gate0_paths.py::test_gate0_covers_bundled_boot_critical_modules -->

- [x] The macOS app ships the canonical Farna Control square icon and a branded
      DMG: the build renders `scripts/macos/assets/farna-control-icon.svg` into
      `FarnaControl.icns`, the Info.plist names `FarnaControl` for both
      `CFBundleIconFile` and `CFBundleIconName`, and the DMG uses the checked-in
      800x500 `dmg-background.png` (copied, dimension-checked, and attached to the
      Finder icon view so the drag-to-Applications instruction is visible).
      (`scripts/macos/build-native-bundle.sh`, `scripts/create-macos-info-plist.sh`,
      `scripts/macos/assets/dmg-background.png`, `.github/workflows/macos-installer.yml`;
      `test_macos_installer_normalize.py::test_macos_metadata_names_the_farna_control_bundle_identity`,
      `::test_macos_dmg_uses_dmgbuild_with_the_branded_background_and_layout`,
      `::test_macos_dmg_background_png_is_800x500`).
      <!-- behaviour: native-single-install-17 | tests: backend/tests/unit/test_macos_installer_normalize.py::test_macos_metadata_names_the_farna_control_bundle_identity, backend/tests/unit/test_macos_installer_normalize.py::test_macos_dmg_uses_dmgbuild_with_the_branded_background_and_layout, backend/tests/unit/test_macos_installer_normalize.py::test_macos_dmg_background_png_is_800x500 -->
- [x] A Finder double-click works without `install.sh`: a no-argument launch
      resolves the app root from the launcher's bundle exports, proves the
      `Contents/MacOS/FarnaControl` executable exists, reads the HMAC-verified
      API port, installs the LaunchAgent when the stack is not running, waits
      for `/healthz/ready`, and opens the UI. A startup failure shows a native
      dialog naming `<data dir>/launcher.log`; a DMG or translated bundle is
      refused with "Drag Farna Control to Applications".
      (`backend/src/farna/launcher/app_launch.py`, `.github/workflows/macos-installer.yml`;
      `test_app_launch.py::test_bundle_launcher_resolves_the_real_app_root`,
      `::test_main_healthy_service_opens_without_installing`,
      `::test_main_first_launch_without_state_installs_then_opens`,
      `::test_main_start_failure_shows_the_dialog_and_returns_nonzero`,
      `test_macos_installer_normalize.py::test_macos_smoke_exercises_the_no_argument_finder_launch`).
      <!-- behaviour: native-single-install-18 | tests: backend/tests/unit/launcher/test_app_launch.py::test_bundle_launcher_resolves_the_real_app_root, backend/tests/unit/launcher/test_app_launch.py::test_main_healthy_service_opens_without_installing, backend/tests/unit/launcher/test_app_launch.py::test_main_first_launch_without_state_installs_then_opens, backend/tests/unit/launcher/test_app_launch.py::test_main_start_failure_shows_the_dialog_and_returns_nonzero, backend/tests/unit/test_macos_installer_normalize.py::test_macos_smoke_exercises_the_no_argument_finder_launch -->
- [x] The code signature survives the first run: the build purges
      `__pycache__`/`*.pyc`, the compiled launcher exports
      `PYTHONDONTWRITEBYTECODE=1`, the scripted installer sets it and runs the
      bundled interpreter with `-B`, and the workflow's pre-sign and
      post-first-run bytecode gates fail closed when the scan errors and verify
      the installed bundle is still sealed.
      (`scripts/macos/build-native-bundle.sh`, `scripts/macos/install.sh`,
      `.github/workflows/macos-installer.yml`;
      `test_macos_installer_normalize.py::test_macos_bundle_purges_bytecode_before_the_version_stamp`,
      `::test_macos_bundle_seal_is_guarded_before_signing_and_after_first_run`,
      `::test_macos_installer_never_writes_bytecode_and_bounds_launchctl`).
      <!-- behaviour: native-single-install-19 | tests: backend/tests/unit/test_macos_installer_normalize.py::test_macos_bundle_purges_bytecode_before_the_version_stamp, backend/tests/unit/test_macos_installer_normalize.py::test_macos_bundle_seal_is_guarded_before_signing_and_after_first_run, backend/tests/unit/test_macos_installer_normalize.py::test_macos_installer_never_writes_bytecode_and_bounds_launchctl -->
- [x] The macOS surface uses the Farna Control name and migrates a pre-rebrand
      install on both paths: the bundle executable is
      `Contents/MacOS/FarnaControl`, the LaunchAgent label is
      `dev.farna.control.launcher`, and the default data root is
      `~/Library/Application Support/Farna Control/data`. The drag path and the
      scripted installer both unload and remove the pre-rebrand LaunchAgent, fail
      closed if it is still loaded, and move the old Application Support root
      only when the new root is absent. `FARNA_CONTROL_DATA_DIR` suppresses the
      migration. The Linux unit name and the console-script name are unchanged.
      (`backend/src/farna/launcher/platform.py`, `backend/src/farna/launcher/service.py`,
      `backend/src/farna/launcher/app_launch.py`, `scripts/macos/install.sh`;
      `test_platform.py::test_macos_data_dir_uses_the_farna_control_root`,
      `test_service.py::test_launchd_label_is_the_farna_control_namespace`,
      `test_app_launch.py::test_migrate_legacy_data_dir_moves_and_removes_the_plist`,
      `::test_main_honours_the_data_dir_env`).
      <!-- behaviour: native-single-install-20 | tests: backend/tests/unit/launcher/test_platform.py::test_macos_data_dir_uses_the_farna_control_root, backend/tests/unit/launcher/test_service.py::test_launchd_label_is_the_farna_control_namespace, backend/tests/unit/launcher/test_app_launch.py::test_migrate_legacy_data_dir_moves_and_removes_the_plist, backend/tests/unit/launcher/test_app_launch.py::test_main_honours_the_data_dir_env -->
- [x] A Finder launch that has to start (or reload) the service posts a
      best-effort macOS notification ("Starting Farna Control. The first run can
      take a minute.") immediately before installing the LaunchAgent, and posts
      none when the HMAC-state API port already answers healthy. A missing,
      denied or timed-out `osascript` is swallowed so a failed notification can
      never fail the launch; the Dock icon stays the primary progress indicator.
      (`backend/src/farna/launcher/app_launch.py`;
      `test_app_launch.py::test_main_notifies_before_starting_the_service`,
      `::test_main_already_healthy_does_not_notify`,
      `::test_main_notification_failure_does_not_change_the_exit_code`,
      `::test_show_starting_notification_swallows_an_osascript_failure`).
      <!-- behaviour: native-single-install-21 | tests: backend/tests/unit/launcher/test_app_launch.py::test_main_notifies_before_starting_the_service, backend/tests/unit/launcher/test_app_launch.py::test_main_already_healthy_does_not_notify, backend/tests/unit/launcher/test_app_launch.py::test_main_notification_failure_does_not_change_the_exit_code, backend/tests/unit/launcher/test_app_launch.py::test_show_starting_notification_swallows_an_osascript_failure -->
- [x] On a later boot, a stored Postgres/Redis/API port that another process
      has since taken (a developer's own listener) is re-picked to the next free
      port instead of failing the 300s startup. `reconcile_ports` re-scans each
      stored port with the already-chosen siblings excluded, so the three stay
      distinct, and preserves `schema_version` and `last_backup_at` exactly;
      `_load_or_init_state` re-saves the HMAC-signed state and logs the old and
      new ports to stderr (`launcher.log`). A boot whose ports are all still
      free is unchanged and silent. The data-dir lock is held first, so a running
      service is never re-picked.
      (`backend/src/farna/launcher/state.py`, `backend/src/farna/launcher/entry.py`;
      `test_state.py::test_reconcile_ports_repicks_a_busy_stored_port`,
      `::test_reconcile_ports_is_a_noop_when_every_stored_port_is_free`,
      `::test_reconcile_ports_keeps_the_three_ports_distinct`,
      `test_entry.py::test_load_or_init_state_reconciles_a_port_taken_after_first_boot`,
      `::test_load_or_init_state_existing`).
      <!-- behaviour: native-single-install-22 | tests: backend/tests/unit/launcher/test_state.py::test_reconcile_ports_repicks_a_busy_stored_port, backend/tests/unit/launcher/test_state.py::test_reconcile_ports_is_a_noop_when_every_stored_port_is_free, backend/tests/unit/launcher/test_state.py::test_reconcile_ports_keeps_the_three_ports_distinct, backend/tests/unit/launcher/test_entry.py::test_load_or_init_state_reconciles_a_port_taken_after_first_boot, backend/tests/unit/launcher/test_entry.py::test_load_or_init_state_existing -->
- [x] `farna-control service install` runs the INSTALLED launcher, not a temp or
      dev path: a wheel/venv install resolves the executing console script from
      `sys.argv[0]`, while the native Linux tarball and `.deb` - whose bundle
      launcher runs `python3 -c`, so `sys.argv[0]` is `-c` - resolve
      `$FARNA_CONTROL_INSTALL_ROOT/current/launcher`. A stale install root whose
      launcher is gone falls through to the `farna-control` shim on PATH, then
      the legacy console script, and only then raises the loud not-found error.
      (`backend/src/farna/launcher/service.py`;
      `test_service.py::test_resolve_executable_uses_the_install_root_launcher_when_argv0_is_dash_c`,
      `::test_resolve_executable_skips_a_missing_install_root_launcher`,
      `::test_resolve_executable_skips_a_non_executable_install_root_launcher`,
      `::test_resolve_executable_falls_back_to_the_farna_control_shim`).
      <!-- behaviour: native-single-install-23 | tests: backend/tests/unit/launcher/test_service.py::test_resolve_executable_uses_the_install_root_launcher_when_argv0_is_dash_c, backend/tests/unit/launcher/test_service.py::test_resolve_executable_skips_a_missing_install_root_launcher, backend/tests/unit/launcher/test_service.py::test_resolve_executable_skips_a_non_executable_install_root_launcher, backend/tests/unit/launcher/test_service.py::test_resolve_executable_falls_back_to_the_farna_control_shim -->
- [x] `farna-control start` tells the operator where the UI is: a foreground
      start prints `Farna Control is running at http://127.0.0.1:<port>/` from
      the API's one-shot ready signal, and a `--detach` start prints the same
      line from the waiting parent once the grandchild reports ready. A detached
      boot failure appends the ABSOLUTE `<data dir>/launcher.log` path (even for
      a relative `--data-dir`) and the `farna-control logs` hint to the error.
      The announcement is best-effort: an unreadable `state.json` or a raising
      ready callback never fails the boot.
      (`backend/src/farna/launcher/entry.py`;
      `test_entry.py::test_announce_url_prints_the_ready_url`,
      `::test_detached_failure_hint_names_the_absolute_log_and_logs_command`,
      `::test_detached_failure_hint_uses_an_absolute_log_path_with_a_relative_data_dir`,
      `::test_serve_api_runs_the_ready_callback_in_foreground`,
      `::test_detach_intermediate_parent_announces_ready_and_exits_zero`).
      <!-- behaviour: native-single-install-24 | tests: backend/tests/unit/launcher/test_entry.py::test_announce_url_prints_the_ready_url, backend/tests/unit/launcher/test_entry.py::test_detached_failure_hint_names_the_absolute_log_and_logs_command, backend/tests/unit/launcher/test_entry.py::test_detached_failure_hint_uses_an_absolute_log_path_with_a_relative_data_dir, backend/tests/unit/launcher/test_entry.py::test_serve_api_runs_the_ready_callback_in_foreground, backend/tests/unit/launcher/test_entry.py::test_detach_intermediate_parent_announces_ready_and_exits_zero -->
- [x] `farna-control open` opens the running UI in the platform browser: it
      reads the HMAC-verified API port from `state.json`, then runs a fast TCP
      liveness check (`ui.port_open`) before the UI-root poll. A port that is not
      accepting connections is reported as "not running" (exit 1) with the
      `start --detach` hint only when no live launcher holds the data-dir lock;
      the launcher takes the lock and writes `api_port` before uvicorn binds the
      socket, so while a live launcher holds the lock (a booting stack with no
      listening port yet) it is reported as "starting up" (exit 1). A listening
      port whose UI root is not serving yet is polled (`ui.probe_ui`, retrying
      for up to 15s) and then also reported as "starting up" (exit 1). A serving
      UI prints the URL and opens
      it with `/usr/bin/open` on macOS or `xdg-open`/`sensible-browser` on Linux
      (overridable with `FARNA_CONTROL_OPEN_COMMAND`). An opener failure prints
      one line naming the specific cause - a missing opener reads as "no desktop
      browser was found", an opener that exits non-zero names its exit code, and
      a timeout or malformed override reports that - and stays exit 0.
      (`backend/src/farna/cli/main.py`, `backend/src/farna/launcher/ui.py`;
      `test_main_coverage_extra.py::test_open_command_prints_the_url_and_opens_it`,
      `::test_open_command_a_closed_port_reports_not_running`,
      `::test_open_command_a_live_launcher_with_no_port_yet_is_starting_up`,
      `::test_open_command_starting_up_exits_one`,
      `::test_open_command_opener_failure_prints_one_quiet_line_and_exits_zero`,
      `::test_open_command_opener_failure_reports_the_specific_cause`).
      <!-- behaviour: native-single-install-25 | tests: backend/tests/unit/cli/test_main_coverage_extra.py::test_open_command_prints_the_url_and_opens_it, backend/tests/unit/cli/test_main_coverage_extra.py::test_open_command_a_closed_port_reports_not_running, backend/tests/unit/cli/test_main_coverage_extra.py::test_open_command_a_live_launcher_with_no_port_yet_is_starting_up, backend/tests/unit/cli/test_main_coverage_extra.py::test_open_command_starting_up_exits_one, backend/tests/unit/cli/test_main_coverage_extra.py::test_open_command_opener_failure_prints_one_quiet_line_and_exits_zero, backend/tests/unit/cli/test_main_coverage_extra.py::test_open_command_opener_failure_reports_the_specific_cause -->
- [x] `farna-control status` shows the UI URL for the running API (marked
      `(not running)` when the API component is dead) and, before the first
      boot, a first-run hint pointing at `farna-control start --detach`. The
      `--json` payload is unchanged.
      (`backend/src/farna/cli/main.py`;
      `test_main_coverage_extra.py::test_status_shows_the_url_when_the_api_is_alive`,
      `::test_status_marks_the_url_not_running_when_the_api_is_dead`,
      `::test_status_hints_when_not_initialized`,
      `::test_status_json_is_unchanged_by_the_url_hint`).
      <!-- behaviour: native-single-install-26 | tests: backend/tests/unit/cli/test_main_coverage_extra.py::test_status_shows_the_url_when_the_api_is_alive, backend/tests/unit/cli/test_main_coverage_extra.py::test_status_marks_the_url_not_running_when_the_api_is_dead, backend/tests/unit/cli/test_main_coverage_extra.py::test_status_hints_when_not_initialized, backend/tests/unit/cli/test_main_coverage_extra.py::test_status_json_is_unchanged_by_the_url_hint -->
- [x] `scripts/install.sh --start` optionally starts the installed stack after a
      successful install by running the new shim's `start --detach` once, so the
      UI URL is printed. The start is never automatic, a start failure warns and
      leaves the install's exit code 0, and the closing summary always names
      `farna-control service install`.
      (`scripts/install.sh`;
      `test_install_start_flag.py::test_start_flag_sets_the_opt_in_variable`,
      `::test_start_runs_the_installed_shim_with_detach`,
      `::test_a_start_failure_warns_but_does_not_fail_the_install`,
      `::test_usage_documents_the_start_flag`).
      <!-- behaviour: native-single-install-27 | tests: backend/tests/unit/scripts/test_install_start_flag.py::test_start_flag_sets_the_opt_in_variable, backend/tests/unit/scripts/test_install_start_flag.py::test_start_runs_the_installed_shim_with_detach, backend/tests/unit/scripts/test_install_start_flag.py::test_a_start_failure_warns_but_does_not_fail_the_install, backend/tests/unit/scripts/test_install_start_flag.py::test_usage_documents_the_start_flag -->
- [x] The `.deb` `postinst` starts no service and touches no user data: it
      prints the normal-user next steps (start, the first admin account, and
      `service install`), and the package description and man page name `open`
      and `service`.
      (`scripts/linux/build-deb.sh`;
      `test_linux_deb_contract.py::test_postinst_prints_next_steps_and_touches_no_user_data`,
      `::test_man_page_lists_service_and_open`,
      `::test_control_description_says_no_root_service`).
      <!-- behaviour: native-single-install-28 | tests: backend/tests/unit/scripts/test_linux_deb_contract.py::test_postinst_prints_next_steps_and_touches_no_user_data, backend/tests/unit/scripts/test_linux_deb_contract.py::test_man_page_lists_service_and_open, backend/tests/unit/scripts/test_linux_deb_contract.py::test_control_description_says_no_root_service -->

## First-run administrator

A fresh native install has no human account, so the login page cannot sign
anyone in. The native launcher enables browser first-run setup for every
single-user native install — macOS, Linux and the Windows Beta launcher — by
writing `FARNA_CONTROL_FIRST_RUN_SETUP=1` into the `config.env` it composes on
start (FAR-3080/FAR-3082), never by forcing it into the process environment.
That default is not a lock: a persisted `config.env` value wins, and on macOS
and Linux an operator's exported `FARNA_CONTROL_FIRST_RUN_SETUP` wins too (the
Windows launcher builds a clean child environment, so set it in `config.env`
there). Setting it to `0` leaves the operator to bootstrap with
`FARNA_CONTROL_USERS` or `farna-control users add <email> --admin`. A deployment
that does not use a native bundle keeps the flag off (browser setup is opt-in via
`FARNA_CONTROL_FIRST_RUN_SETUP`, default off) and bootstraps the same way, unless
it sets the flag explicitly.

When the flag is on and the launcher opens the UI on the machine itself
(`http://127.0.0.1:<port>/`, including `farna-control open`), an unauthenticated
bootstrap asks `GET /api/v1/setup/status` and routes to `/setup`, where the
operator creates the first administrator and is signed in to the dashboard.

The setup route is an additional gate, not a replacement for the client and
origin checks: alongside the flag it requires zero human accounts AND a loopback
or RFC1918 client AND a passing browser-origin check. A forwarded request is
trusted only from the bundled loopback proxy (exactly one forwarded hop); behind
any other reverse proxy, a public client, or a multi-hop forwarded chain setup
answers 403. An https `Origin` is refused by design, so a TLS-proxied private
host uses the seed. The setup POST and the env seed share the same creation
path, so the first human account becomes the organisation admin and the instance
system administrator regardless of its email; a later account keeps the legacy
rule, and the demo account is created without the flag.

`FARNA_CONTROL_USERS` and `farna-control users add <email> --admin` remain the
supported bootstrap for proxied, TLS-fronted or headless deployments. The
installer and the Windows finished page point at `/setup` for a fresh local
install, while the `.deb` postinst prints the equivalent
`farna-control users add` step.

## Known Gaps

- The Linux installer requires `python3` (to read the signed manifest), OpenSSL
  3.0+ (for ed25519 `pkeyutl -rawin`) and `sha256sum` on the host. A minimal
  host without them is refused rather than falling back to an unverified install.
- The macOS installer verifies the DMG and `.app` through `hdiutil`, `codesign`
  and Gatekeeper, not the ed25519 release manifest. A macOS install therefore
  depends on Apple signing/notarization rather than the cross-platform manifest
  trust chain.
- The Windows path is Beta scope and opt-in only (`include_windows`, default
  false). No signed Windows installer is published yet. `farna-control service
  install|status|uninstall` supports a per-user Windows Task Scheduler task
  (FAR-2347), but the remaining Windows service work is outstanding:
  machine-scope SCM service mode, installer integration (RegisterService; the
  installer still registers no service), and elevated real-host acceptance of
  the Task Scheduler task registration. A native Windows install is not a
  supported production target.
- The native single-install supports Linux amd64, macOS arm64 and macOS
  x86_64. Linux arm64 is planned for the native bundle (the arm64 pins already
  exist in `scripts/bundle-versions.env` and the build matrix is structured to
  accept them), but `bundle-release.yml` builds only `amd64`, so no
  `linux-arm64` tarball is published yet. The Linux bundle targets a glibc 2.35
  floor and is not a musl distribution; Alpine and other musl hosts need the
  container path.
- The native install has no in-product installer download or update-check UI.
  Upgrades are run through `scripts/install.sh` or `farna-control upgrade`, and
  a failed boot is reported with a manual restore command rather than an
  automatic rollback.
- The macOS x86_64 DMG is built and smoke-tested by its workflow, while the
  default release path still centres on the amd64 Linux bundle and both macOS
  architectures; there is no universal macOS artifact and no `linux-arm64`
  native bundle yet. Main-branch and versioned container images are published
  as multi-architecture indexes for `linux/amd64` and `linux/arm64`, built
  natively without QEMU.

## QA History

- 2026-12-31: FAR-2347 hardened the Windows service slice before PR: install
  resolves only a real `.exe` (the install-root `bin` launcher or PATH), names
  the task principal as `%USERDOMAIN%\%USERNAME%`, clears the XML on a failed
  `/Create`, surfaces a failed `/Run` without rollback, reports cleanly missing
  tasks separately from failed/empty/unrecognised status queries (`state_error`),
  and uses Task Scheduler wording on uninstall. No real Task Scheduler task was
  registered on the dev host; machine-scope SCM service, installer
  RegisterService integration and elevated real-host acceptance remain
  outstanding.
- 2026-12-30: FAR-2347 added the first Windows service slice: per-user Task
  Scheduler lifecycle in `farna-control service install|status|uninstall`,
  rendering a deterministic Task Scheduler XML (`InteractiveToken` /
  `LeastPrivilege`, `PT0S`, `IgnoreNew`, no `RestartOnFailure`), refusing an
  elevated install, and unit-tested through the command-runner seam. No real
  Task Scheduler task was registered on the dev host. Machine-scope SCM service,
  installer integration (RegisterService) and elevated real-host acceptance
  remain outstanding.
- 2026-12-06: FAR-3029 closed the Linux post-install quality gaps and recorded
  them here: `service install` now resolves the tarball/.deb launcher (with a
  PATH fall-through for a stale install root), `start` announces the UI URL in
  both foreground and detached mode and names an absolute `launcher.log` on a
  detached failure, `farna-control open` opens the running UI, `status` shows the
  URL and a first-run hint, `install.sh --start` optionally starts the stack, and
  the `.deb` `postinst` prints next steps without touching user data. Bound each
  behaviour to its proving test. The `test_app_launch.py` Windows skip was
  narrowed from whole-module to the tests that genuinely need POSIX/macOS.
- 2026-12-05: FAR-3027 added visible progress and a port-conflict recovery to
  the macOS Finder launch. The launcher now posts a best-effort starting
  notification only when it has to install the LaunchAgent, and a stored
  Postgres/Redis/API port taken by a later-boot listener is re-picked (state.json
  re-saved, all three kept distinct, `last_backup_at`/`schema_version`
  preserved) instead of a 300s startup failure. Added the notification and
  reconcile unit tests and regenerated the behaviour bindings baseline and
  unbound report. The macOS bundle build was not run locally.
- 2026-11-24: FAR-2741 added the install-time product-analytics opt-in to all
  three install paths, extended `scripts/test-windows-installer.ps1` with the
  default-OFF contract checks, and documented the three variables in both
  `.env.prod.example` files and `docs/configuration-reference.md`. Verified the
  Linux installer end to end in a throwaway HOME (decline writes nothing,
  accept writes all three with a mode-600 file) and the Windows `[Code]`
  section compiles under Free Pascal; the Windows path writes only the endpoint
  and the ON switch, leaving the instance secret to the launcher (FAR-2747),
  and ISCC cannot run on the Linux host.
- 2026-11-22: Added this tracker after walking the product map and finding the
  shipped native single-install distribution (ADR 031) had no entry in either
  product-map layer, even though the Linux bundle installer, macOS DMG pipeline,
  Windows Beta payload and the launcher/upgrade machinery all ship. Verified
  each behaviour against the installer, launcher, macOS and Windows scripts, the
  four build/release workflows, `docs/system-requirements.md` and
  `docs/upgrade-process.md`, then cited the contract tests that pin them. No
  product code changed in this pass.

## Recovery state machine model (verification)

The native upgrade and rollback recovery protocol is modelled in
`docs/architecture/install-upgrade-recovery-model.md` and checked by
`backend/tests/architecture/test_install_upgrade_recovery_model.py` with the
conformance pins in
`backend/tests/unit/launcher/test_recovery_boot_wiring.py`. The native path is
the one that can fall back to the previous release after an uncommitted swap:
by decision the native fallback is recorded in the marker and status, runs the
previous release exactly once, and blocks the next upgrade until the failure is
acknowledged, while an orchestrator (containers run an image, not the symlink)
refuses legibly instead (property S6 and the native fallback decision). A
completed restore pins the restored schema as a migration ceiling, cleared only
by an explicit forward upgrade command. The uncommitted-marker fallback and pin
behaviour themselves land in separate behaviour deliveries; this pass is the
model and its pins only.
