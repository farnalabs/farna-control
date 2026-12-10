---
id: feat-homebrew-cask
prd: N/A
adr: [ADR 003 (packaging and distribution strategy), ADR 031 (single-install native distribution)]
code:
  - docs/release-process.md
  - docs/upgrade-process.md
  - docs/system-requirements.md
  - scripts/create-macos-info-plist.sh
  - backend/src/farna/launcher/service.py
  - backend/src/farna/launcher/app_launch.py
unit-tests:
  - backend/tests/unit/launcher/test_app_launch.py
  - backend/tests/unit/launcher/test_service.py
  - backend/tests/unit/test_macos_installer_normalize.py
bdd:
depends-on: []
status: covered
---

# Homebrew Cask (macOS)

The Homebrew cask is a second macOS install channel: `brew install --cask
farnalabs/tap/farna-control` wraps the signed, notarized and stapled DMG the
release pipeline already publishes, so it adds no new artefact and no change to
the release pipeline. The cask copies `Farna Control.app` into `/Applications`
exactly as the drag-to-Applications path does, and the package manager then owns
the app bytes. This is an infra-only surface with no manifest route and no
in-product UI, so it is tracked here rather than in the manifest `features:`
registry.

## Behaviors

- [x] The macOS app ships the bundle identity `dev.farna.control` and the per-user LaunchAgent label `dev.farna.control.launcher`, so the cask's `uninstall launchctl:` and `quit:` targets name the app the DMG installs.
      <!-- behaviour: homebrew-cask-01 | tests: backend/tests/unit/launcher/test_service.py::test_launchd_label_is_the_farna_control_namespace, backend/tests/unit/test_macos_installer_normalize.py::test_macos_metadata_names_the_farna_control_bundle_identity -->
- [x] The supported macOS install is drag-to-Applications: the Finder launch refuses a DMG or an App-Translocation bundle with "Drag Farna Control to Applications", so the cask's `app "Farna Control.app"` copy is the same supported path.
      <!-- behaviour: homebrew-cask-02 | tests: backend/tests/unit/launcher/test_app_launch.py::test_ensure_application_location_rejects_dmg_and_translocation, backend/tests/unit/launcher/test_app_launch.py::test_ensure_application_location_accepts_an_installed_app -->
- [x] A first Finder launch with no existing install installs the per-user LaunchAgent itself and boots the bundle, so the cask needs no installer script; an already-healthy service opens without reinstalling.
      <!-- behaviour: homebrew-cask-03 | tests: backend/tests/unit/launcher/test_app_launch.py::test_main_first_launch_without_state_installs_then_opens, backend/tests/unit/launcher/test_app_launch.py::test_main_healthy_service_opens_without_installing -->

## Tap repository

The cask lives in the public `farnalabs/homebrew-tap` tap:

- `Casks/farna-control.rb` pins the version and both per-architecture sha256
  values from the release `SHA256SUMS`. Its `on_arm` and `on_intel` urls point
  at the two DMG assets on `bundle-v<version>`; it declares `app "Farna
  Control.app"`; its `uninstall launchctl: "dev.farna.control.launcher",
  quit: "dev.farna.control"`; and `zap trash: "~/Library/Application
  Support/Farna Control"` keeps a plain uninstall from deleting user data. Its
  `livecheck` follows the `bundle-v` tags, and the cask never uses `version
  :latest` or `sha256 :no_check`.
- `homebrew-tap/scripts/render_cask.py` renders the cask from `(version, arm_sha, intel_sha)`
  and supports a `--check` mode. The tap's own render unit test proves it against
  a fixture `SHA256SUMS`.
- `homebrew-tap/.github/workflows/bump-cask.yml` reads the public farna-control
  `releases/latest` with the tap repo's own `GITHUB_TOKEN`, requires a
  `bundle-v<X.Y.Z>` tag, downloads `SHA256SUMS`, HEAD-checks both assets for a
  200 response and a non-zero size, refuses a version that is not greater than
  the current pin, and commits only when the cask changes.
- `homebrew-tap/.github/workflows/validate.yml` runs the render test on ubuntu and, on
  `macos-latest`, a real `brew audit --cask --strict`, `brew style`, and an
  install/uninstall that proves user data survives.

## Known Gaps

- The tap is the early channel while an upstream `homebrew/cask` submission is
  pending.
- The cask wraps the existing stapled DMG and makes no change to the release
  pipeline.
- The render and bump logic is proved by the tap repository's own tests, which
  are outside this repository's binding gate.
- A physical-Mac `brew install --cask` and first launch is still to be
  validated.
