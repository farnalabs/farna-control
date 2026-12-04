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

## [0.3.335] — 2026-12-04

### Features
- [#3978](https://github.com/farnalabs/farna-control/pull/3978) — feat(FAR-2935): deterministic licence and dependency gate with baseline waivers
- [#3980](https://github.com/farnalabs/farna-control/pull/3980) — feat(FAR-2937): weekly repository and governance digest over the activity report

### Fixes
- [#3988](https://github.com/farnalabs/farna-control/pull/3988) — fix(FAR-3003): inject model-backend credential bindings into the bundled runner
- [#3987](https://github.com/farnalabs/farna-control/pull/3987) — fix(FAR-3008): make the shipped venv interpreter link relocatable
- [#3986](https://github.com/farnalabs/farna-control/pull/3986) — fix(FAR-3009): bound offset on every list route so an oversized offset cannot 5xx

_Plus 5 internal changes and fixes._
