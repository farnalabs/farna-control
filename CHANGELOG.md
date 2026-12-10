# Changelog

All notable changes to Modulo are documented in this file.

Entries are generated automatically from merged pull requests, classified by
their `changelog:*` labels (see `scripts/generate_changelog.py`). The
`Release: Unified Pipeline` workflow runs the generator in `promote` mode via
`.github/workflows/release-unified.yml`:

| Label | Section |
| --- | --- |
| `changelog: breaking` | **Breaking Changes** |
| `changelog: feature` | **Features** |
| `changelog: fix` | **Fixes** |
| `changelog: none` | excluded (no entry) |

Pull requests without a `changelog:*` label are never listed individually;
they are only counted in a single trailing "Other" line.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and this project adheres to
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

<!-- Released version sections are prepended below this heading by the
     release workflow. Released history begins with the next release: this
     file did not exist before then, and no historical entries are
     backfilled. -->

## [0.4.8] — 2026-12-10

### Fixes
- [#4106](https://github.com/farnalabs/farna-control/pull/4106) — fix(FAR-3095): reap the old stack on stop and upgrade before the new one starts
- [#4089](https://github.com/farnalabs/farna-control/pull/4089) — fix(FAR-348): make the first human account a system admin

_Plus 16 internal changes and fixes._

## [0.4.7] — 2026-12-09

### Fixes
- [#4088](https://github.com/farnalabs/farna-control/pull/4088) — fix(FAR-3088): resolve the backup database URL from the data dir

_Plus 2 internal changes and fixes._

## [0.4.6] — 2026-12-09

### Fixes
- [#4080](https://github.com/farnalabs/farna-control/pull/4080) — fix(FAR-3073): make purchased licence keys work when installed for an organisation
- [#4082](https://github.com/farnalabs/farna-control/pull/4082) — fix(FAR-3040): take a pre-upgrade database snapshot on the macOS installer
- [#4078](https://github.com/farnalabs/farna-control/pull/4078) — fix(FAR-3072): include the public key in the licence email so a purchased licence can be activated

_Plus 1 internal changes and fixes._

## [0.4.0] — 2026-12-05

### Features
- [#4006](https://github.com/farnalabs/farna-control/pull/4006) — feat(FAR-2885): first-run surface ends on the audit line and eval result, and links the walkthrough
- [#4002](https://github.com/farnalabs/farna-control/pull/4002) — feat(FAR-2941): catalogue naming, prerequisites and count corrections
- [#4000](https://github.com/farnalabs/farna-control/pull/4000) — feat(FAR-2971): pinnable eval primitive on collections
- [#3991](https://github.com/farnalabs/farna-control/pull/3991) — feat(FAR-2939): continuous improvement entries with dedupe, coverage, caps and bug-hunter output
- [#3979](https://github.com/farnalabs/farna-control/pull/3979) — feat(FAR-2841): MCP install, preflight, install-read and agent-grant tools

### Fixes
- [#3989](https://github.com/farnalabs/farna-control/pull/3989) — fix(FAR-2957): reject undeclared query parameters, add Allow to API 405s, and answer 401 before validation
- [#3985](https://github.com/farnalabs/farna-control/pull/3985) — fix(FAR-3002): persist the organisation after an RLS failure in the seed path
- [#4004](https://github.com/farnalabs/farna-control/pull/4004) — fix(FAR-2949): build the backup archive from one exported PostgreSQL snapshot
- [#4001](https://github.com/farnalabs/farna-control/pull/4001) — fix(FAR-2876): use a UTC licence-start window with a one-day tolerance

_Plus 12 internal changes and fixes._

## [0.3.335] — 2026-12-04

### Features
- [#3978](https://github.com/farnalabs/farna-control/pull/3978) — feat(FAR-2935): deterministic licence and dependency gate with baseline waivers
- [#3980](https://github.com/farnalabs/farna-control/pull/3980) — feat(FAR-2937): weekly repository and governance digest over the activity report

### Fixes
- [#3988](https://github.com/farnalabs/farna-control/pull/3988) — fix(FAR-3003): inject model-backend credential bindings into the bundled runner
- [#3987](https://github.com/farnalabs/farna-control/pull/3987) — fix(FAR-3008): make the shipped venv interpreter link relocatable
- [#3986](https://github.com/farnalabs/farna-control/pull/3986) — fix(FAR-3009): bound offset on every list route so an oversized offset cannot 5xx

_Plus 5 internal changes and fixes._
