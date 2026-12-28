# Release Process

How we cut, validate and promote a release of Farna Control - and how to rehearse the whole thing without publishing anything.

---

## The single entry point

Every release action runs through `.github/workflows/release-unified.yml` ("Release: Unified Pipeline"). This is the only executable release entry point. The legacy `.github/workflows/release.yml` is a read-only, fail-closed migration wrapper that exists only to direct old callers here; it has no write permissions or release-mutating steps, so it cannot create a tag, release, freeze marker, or package, and operators using an old bookmark must re-run the command against the unified workflow. It is `workflow_dispatch` only - it never runs on a push - and takes the inputs below:

| Input | Meaning |
|-------|---------|
| `mode` | `cut`, `recut`, `promote`, or `dry-run` |
| `version` | The plain numeric version being released, e.g. `0.4.0` |
| `freeze` | When `true`, `cut`/`recut` establish the authoritative `release-freeze` branch. Defaults to `false` while the pipeline is being tested, so a default dispatch tags and publishes the RC without pausing the merge queue; `promote` still refuses to run without an active freeze. |
| `include_windows` | Beta-only opt-in for the signed Windows installer; defaults to `false`. |
| `target_sha` | Optional commit SHA to pin a recut or dry-run to, and required for a cut/recut resume. Must be reachable from `origin/main`; refused for a non-resume `cut` and for `promote` (promote resolves the validated RC marker itself, FAR-3090). |
| `resume` | When `true`, resume an existing publication instead of starting a new one: a cut/recut resume reuses the existing RC tag for `target_sha`; a promote resume re-derives the identity from the GA tag. Defaults to `false`. |

**The unified pipeline owns every publication.** `release-unified.yml` pushes the four container images (and their versioned tags) to GHCR, pushes the Helm chart to the OCI registry, builds and signs the Linux release bundle through `bundle-release.yml`, builds and notarizes separate native macOS arm64 and x86_64 `.dmg` artifacts on `macos-15` and `macos-15-intel`, builds the native Windows payload (`windows-artifacts.yml`), then compiles, signs (Azure Trusted Signing) and attests the Windows installer (`windows-installer.yml`) before generating the final `SHA256SUMS` and signed `RELEASE_MANIFEST.json`. Windows native installer support is Beta scope (delivered by FAR-2337 / FAR-2338) and is not built on the Alpha release path: it is included in the release manifest and `SHA256SUMS` only when the Beta-only `include_windows` input is explicitly set to true (it defaults to false); its publication depends on a release running (no signed Windows installer is published yet), and real-host validation under FAR-2250 is still outstanding. It creates the GitHub Release from that final manifest/checksum chain, pushes the `bundle-v*` tag, publishes `farna-control` to PyPI on `promote`, and dispatches `rc-validate`. On `promote` it also publishes the Linux single-install bundle for the promoted version (FAR-3105) by **dispatching** `bundle-release.yml` for the validated RC ref (FAR-3108: the reusable-workflow form of the promote wiring was reverted after the workflow failed to start with a `startup_failure`; the `promote-bundle` job dispatches the bundle run, resolves the run it created and awaits its conclusion), so on a successful promote the nightly canary has a `bundle-v<VERSION>` release to verify. If a version was promoted without a bundle, publish it with `uv run --project backend python scripts/publish_bundle_release.py --version <X.Y.Z>`. macOS arm64 and Intel x86_64 are supported as separate native artifacts; Rosetta is not required.

**The signed manifest is the provenance record.** The signed `RELEASE_MANIFEST.json` records the exact source commit the publishing job checked out and built from: schema v1's `generated_at` field carries that commit SHA, not a timestamp and not the workflow's dispatch ref. The immutable `bundle-v<VERSION>` tag is a version anchor, not a per-recut commit pointer - a recut republishes the signed manifest, so what was actually built is read from the signed manifest, never inferred from the tag's commit.

**Slow Apple notarization holds the release; it does not fail it.** A macOS DMG is published only once a notarization ticket is stapled to it and verified (FAR-2573). If Apple is still processing the submission when the macOS job's notary budget (a 90-minute `notarytool --wait` plus a 45-minute `notarytool info` poll) runs out, the job ends with a PENDING outcome instead of failing: the unstapled DMG still passes every non-ticket gate, publication is HELD, and `macos-staple-retry.yml` staples and publishes the release once Apple accepts it. The Apple submission id is kept in the run's `macos-notary-submission-<version>-<arch>` artifact. An `Invalid` or `Rejected` verdict is never retried: it fails the macOS job at build time, or fails the staple retry loudly (and stops its re-dispatch) if it arrives later (FAR-2577).

The workflow defaults to workflow-level `permissions: contents: read`, with write scopes granted only on the job that needs them: `release-prepare` carries `contents: write`, `pull-requests: write` and `actions: write` (version-bump PR and merge, RC tag and freeze marker, and the schema-freshness CI proof/dispatch); the `release` finalisation job carries `contents: write`, `pull-requests: write`, `actions: write`, `packages: write`, `id-token: write` and `attestations: write` (promote PR and CHANGELOG commit, GA tag and GitHub Release, GHCR image retag, and `gh workflow run rc-validate.yml`); the native image build and manifest-assembly jobs (`build-runner-image`, `assemble-runner-image`, `build-release-images`, `assemble-release-images`) carry `contents: read` and `packages: write` (push per-architecture digests and verify/assemble the manifest indexes). The `dry-run` rehearsal job carries only `contents: read`; jobs that only read add at most the specific read scope they need (for example `preflight` adds `actions: read` and `packages: read`, `air-gap-runner-verification` adds `packages: read`, and `resume-artefacts` adds `attestations: read`). A `release-unified-${{ github.ref }}` concurrency group with `cancel-in-progress: false` ensures two release actions can never interleave.

## The four modes

| Mode | What it does | Publishes? |
|------|--------------|------------|
| `cut` | Establishes a temporary publication hold, bumps the version on `main` through a protected PR, establishes the authoritative `release-freeze` at that bump merge commit when `freeze=true` (before the long schema proof and any publication work) and, when `freeze=true`, asserts `origin/main` still equals that commit, tags `vX.Y.Z-rcN`, publishes four RC-qualified container images (including `runner-opencode`), builds/signs the release bundle, pushes the bundle tag, creates the GitHub Release, and dispatches `rc-validate.yml` | Yes - RC tag, freeze (when `freeze=true`), four RC images, signed bundle/artifacts, GitHub Release, bundle tag, validation dispatch |
| `recut` | After a fix has been manually merged to `main`: when `freeze=true` and the target is not pinned, asserts `origin/main` still equals the resolved target both before the long schema proof and again immediately before tagging (a target that is no longer `origin/main` fails closed, naming both commits; a pinned target is an immutable validated commit and is tagged as resolved), tags the *next* RC, re-freezes when `freeze=true`, republishes the four RC-qualified images and signed release artifacts, and dispatches validation again | Yes - next RC tag, freeze (when `freeze=true`), four RC images, signed bundle/artifacts, GitHub Release, bundle tag, validation dispatch |
| `promote` | Promotes the validated RC to GA. The release target is the commit the validated RC points at - the `validated/vX.Y.Z-rcN` marker if present, else the `vX.Y.Z-rcN` tag - never whatever `origin/main` is at promote time (FAR-3090). It builds one `CHANGELOG.md` release-metadata commit directly on that target, lands it on `main` through the protected promote PR, then creates and pushes the `vX.Y.Z` GA tag at the **release-metadata commit** (not at the merge commit), retags all four images as `VERSION_NUM` and `latest`, pushes the stable Helm chart, creates or updates the GitHub Release, lifts the freeze, and publishes `farna-control` to PyPI. It also publishes the Linux single-install bundle by dispatching `bundle-release.yml` for the validated RC ref (FAR-3108); if that bundle is ever missing, publish it with `scripts/publish_bundle_release.py` | Yes - stable `VERSION_NUM`/`latest` images and Helm chart, GA tag, Release, PyPI package, and the single-install bundle |
| `dry-run` | Builds everything and resolves what a `cut` would have done, then stops | **No - no publication, tags, commits, registry pushes, Release, attestation, or deploy** |

### The freeze

`cut` first pushes a temporary `release-publication-hold` marker branch before its version-bump push; `publish-images.yml` observes that marker and refuses stable `latest` while allowing the immutable SHA publication to proceed. It pushes the authoritative `release-freeze` branch when the `freeze` input is `true` (the default is `false` while the pipeline is being tested), which the merge pipeline checks and does not merge while it is present, and removes the temporary hold once the RC tag step runs (the hold only covers the version-bump push), whether or not a freeze is established. **The freeze is established at the version-bump merge commit, straight after that PR merges and before the long exact-commit schema proof and every publication job** - that merge commit is the RC commit, so freezing it there is what stops `main` advancing past the RC while the proof runs. FAR-2831: on the first 0.3.331 cut another PR merged six minutes after the bump merge while the freeze only landed around 18:45, so the release could not be promoted as the validated commit and a later manual deploy shipped the newer commit to production mid-validation. (FAR-3090 later made `promote` publish the validated RC commit even when `main` has advanced; the early freeze and the cut asserts remain the guard that stops `main` moving under the long schema proof.) When `freeze=true`, the cut therefore asserts `origin/main` still equals the RC commit both when it freezes and immediately before it tags; if `main` moved, it fails closed with a message naming both commits, and the release must be re-cut. With `freeze=false` no freeze is established and no main-equality assert runs, so a default dispatch still tags and publishes an RC (which cannot be promoted). A `freeze=true` recut does not establish its freeze before the long proof (unlike a cut), so `main` can still advance during that window; the pre-tag assert then fails the recut closed rather than publishing an unpromotable RC, while a pinned target skips the assert and is tagged as resolved. Because `promote` requires an active freeze, a cut or recut dispatched with `freeze=false` can publish an RC but cannot be promoted; dispatch with `freeze=true` for a release intended to reach GA. A cut chooses the first free `vX.Y.Z-rcN`; a recut always chooses the next free RC number and tags the current `main` commit, so it cannot accidentally republish an older RC after a fix has landed. The freeze stops merges and nothing else. A cut or recut does not deploy: `control.farna.dev` tracks `main`, so an RC tag - an ancestor of `main` - would be a downgrade there, and the startup alignment guard refuses it because `main` has already migrated the database past the RC's head. Validation runs on the RC's own disposable stack instead (see the recut runbook). `deploy.yml` still accepts `release_ref`/`release_sha` so a human can deploy a release ref deliberately, but the release workflow never dispatches it. `promote` deletes the authoritative freeze branch, which lets the merge pipeline resume on its next tick. Do not add release-freeze awareness to `deploy.yml`.

Both markers are branches under `refs/heads/`, not tags, so the protected-tag ruleset no longer covers them. The repository must carry a branch ruleset protecting `release-freeze` and `release-publication-hold` that restricts force-push and deletion to the release-bot identity (and admins); without it any write collaborator could move or delete the freeze. A repository ruleset is GitHub configuration, not workflow code, so it has to be applied with the repository settings before a real cut - the workflows cannot create it.

If a `cut` or `recut` fails, a dedicated finalizer job clears `release-freeze` automatically so the merge pipeline does not remain stranded. The finalizer checks live ref state rather than upstream step outcomes: it confirms `bundle-v<VERSION>` is unpublished, proves the freeze points to one of this release's RC commits before touching it, and leaves any freeze belonging to another version alone. A `cut` that fails **before it tags** has no RC tag to prove identity from, so the `release-prepare` job records the commit it froze (re-exported by `release`) and the same finalizer job clears exactly that commit (a freeze that no longer sits at it is left alone, and a published bundle still wins); without that path the early freeze would pause every merge behind a release that never produced a tag.

A **cancelled** run is different: the finalizer is gated on `failure()`, so a cancelled `cut`/`recut` that established the freeze before it tags leaves it behind. The merge log names the marker commit and prints the delete command, and recovery is the manual escape below: confirm the ref with `git ls-remote --exit-code origin refs/heads/release-freeze`, then delete `refs/heads/release-freeze` once the release is abandoned, before dispatching the real cut again.

### How long a freeze may last

A freeze is deliberate, but it is **not unbounded**: the intended maximum is **4 hours** from the moment `release-freeze` is pushed until `promote` deletes it. That window covers the RC validation (`rc-validate`); a `recut` starts it again from the new RC. It exists because the marker is the one piece of release state with no expiry - on 2026-11-02/03 a release failed four times on an unrelated CI flag and the marker survived for about 12 hours, during which 20 approved green PRs sat unmerged while every merge run still concluded success (the train's jobs are skipped while the marker exists).

**Nothing opens the gate when the maximum is exceeded.** A release that legitimately overruns must not be un-frozen mid-flight: merging into `main` while an RC is being validated would change the commit that gets promoted. An overrun instead becomes visible, and the decision stays with a human:

- The merge pipeline's freeze gate reports the marker's commit and age on every tick (a `::notice::` plus a run-summary block) and adds a `::warning::` once the marker is older than the maximum. The gate still fails closed and never lifts a freeze by itself.
- The release-coordination watchdog raises an operator alert through the existing watchdog escalation path - one deduplicated Linear ticket per condition, `RELEASE FREEZE STALE`, naming the marker commit, its age and the threshold. The alert fires on the **watchdog** run, never on the merge tick: a halt somebody chose is not a merge failure, and failing the tick would make every frozen pass look like a broken merge.
- The threshold defaults to 4 hours and is overridden with the `RELEASE_FREEZE_MAX_HOURS` repository variable; the watchdog also accepts a `max_freeze_hours` `workflow_dispatch` input for a one-off re-check.
- The reported age is measured from the commit the marker points at, because GitHub exposes no ref-creation time. It is therefore a **lower bound**: an alert can arrive late, never early.

**The manual escape is deleting the branch, and it is the only escape:**

```bash
git ls-remote --exit-code origin refs/heads/release-freeze   # confirm it exists
git push origin --delete refs/heads/release-freeze            # lift the freeze
```

Do that only when the freeze is genuinely abandoned - a `cut`/`recut` that failed in a way the finalizer above could not clear, or a `promote` that was abandoned. Deleting a live freeze lets the merge pipeline land commits on `main` mid-release, and the GA tag then points at a commit nobody validated. Do **not** promote a release just to clear a stale marker, and do not add an automatic lift: a late merge is recoverable, a wrongly-lifted freeze is a wrong release.

### Recut runbook

The unified workflow is the canonical entry point. Its `recut` mode publishes from the new RC tag created at current `main`; it never checks out or reuses the previous RC tag.

A recut is **idempotent for a version that already published a bundle**. The bundle release is keyed on the version alone (`bundle-v<X.Y.Z>`, never on the RC tag), so when a recut finds the release already present it replaces its assets in place instead of refusing. The replacement is ordered: every portable/binary asset first, then `SHA256SUMS`, then `RELEASE_MANIFEST.json`, then `RELEASE_MANIFEST.json.sig` **last**, and a post-upload step then verifies that every expected asset is on the release at the local byte size and that the *published* manifest and signature verify against the checked-in trust store. The release is never deleted or hidden, so the public artefact is never briefly absent, and **no manual deletion of a published release is required** - deleting one is not part of the recovery path. The manifest covers every asset except `openapi.json` (which is generated after the manifest is built, so neither it nor `SHA256SUMS` covers it; the post-upload step verifies `openapi.json` by published byte size only), and the signature covers the manifest, so a verifiable manifest can only exist once the whole replacement has landed: an interrupted recut fails verification instead of certifying a half-replaced release. A recut whose inventory shrinks, specifically one that drops the conditional Windows installer by setting `include_windows` to false, removes that stale asset from the release before replacing the rest, so the post-upload inventory check still passes; any other unexplained asset remains a hard failure.

The bundle tag itself is **immutable**. `bundle-v<X.Y.Z>` identifies the *first* published commit for that version, and the repository ruleset `release-tag-protection` targets `refs/tags/bundle-v*` with `deletion` and `update` rules at `active` enforcement, so the workflow never moves or deletes it. A recut of an already-published version therefore publishes new assets and a new signed manifest against that same release identity, and the manifest plus the release notes name the exact built commit the recut published. A recut is **refused once the GA tag `v<X.Y.Z>` exists**: a promoted version's bundle is immutable and is never republished.

The GA release (`v<X.Y.Z>`) is the release record and is **never** Latest. Both `gh release edit` and `gh release create` for the GA tag pass `--latest=false`, because `gh release create` otherwise defaults to automatic latest selection and a GA release created after the bundle release would take the `/releases/latest` pointer. That pointer must always resolve to `bundle-v<X.Y.Z>`, the install artefact that `scripts/install.sh` and the marketing website consume; both reject a non-bundle tag, so a GA release at `/releases/latest` breaks installs and leaves the site silently serving its previous release.

Why there is one stable bundle tag and not one per RC: the marketing website resolves `https://api.github.com/repos/farnalabs/farna-control/releases/latest`, rejects any draft or prerelease, strips the `bundle-v` prefix and then requires the resulting version to match `^\d+\.\d+\.\d+$` (the marketing website's release validation, which requires a strict X.Y.Z version). An RC-qualified tag (`bundle-v0.3.330-rc3`) would make an RC the latest non-prerelease release, fail that check, and leave the site silently serving its previous release for the whole RC window; it would also stop the newest-bundle selection in `release-unified.yml` from recognising the release (its filter only matches `bundle-v<X.Y.Z>`) and break every installer URL that resolves `/releases/latest`. Do not re-open "key the bundle tag on the RC" without that constraint.

Use `recut` after a fix has been merged to `main` while the release freeze is active:

1. Confirm the fix is on `main` and the previous RC remains identifiable.
2. Dispatch `recut` for the same `X.Y.Z` version. The workflow selects the next free `vX.Y.Z-rcN`, tags the current `main` commit with it, and force-moves `release-freeze` to that new RC commit.
3. The workflow then dispatches `rc-validate.yml` for the new RC. It does not deploy the RC; validation stands the RC up on its own disposable stack (step 4).
4. `rc-validate.yml` runs the coexistence rehearsal for the previous published stable release and this immutable RC tag (`compose-coexistence`, FAR-3151) before its other legs, so a non-additive migration pair fails validation rather than reaching promotion. It then boots the RC's own disposable compose stack (its own Postgres, its own generated secrets, its own seeded account), runs the read-only Schemathesis checks against it, and pushes `validated/vX.Y.Z-rcN` at the RC commit only on success. It never depends on a deployed environment: the production deployment tracks `main`, so an RC tag - an ancestor of `main` - would be a downgrade there and could not start on a database `main` has already migrated past. On v0.4.6-rc1 the leg's single blocking finding was a `414` on `GET /api/v1/metrics/web-vitals/timeseries`: Schemathesis generated a pathological query string whose request line exceeded nginx's header buffer in the all-in-one image, and nginx answers `414` before proxying to uvicorn, so the application never sees the request and no route-level bound can change the status. The status policy (`scripts/rc_fuzz_policy.py`) therefore treats a `414` as a transport-enforced bounded-input rejection while still failing on a `5xx` or a `401` with the credential presented. The same change also tightened the plan-gate allowance as hardening, not as the fix: a `402` is accepted only when the response body's problem type is `urn:problem:modulo:feature_required`, so a genuine payment/entitlement defect is not hidden behind the plan-gate row.
5. Promote only after the validation marker exists and points at the latest RC commit. If validation fails, fix the issue on `main` and repeat this recut sequence; do not move the marker by hand.

## What `promote` requires (the four promote invariants)

Promotion is the irreversible step, so the `release` job refuses to run unless all four of these hold. Each is a separate, loud `::error::` and a non-zero exit:

1. **A freeze is active.** The `release-freeze` branch must exist - you cannot promote out of nothing.
2. **The GA tag does not already exist.** `vX.Y.Z` must not be present; a release is never overwritten.
3. **The target is the validated RC commit, and it is on `main`.** `resolve-target` resolves it once from `validated/vX.Y.Z-rcN` when that marker exists, else from the `vX.Y.Z-rcN` tag, and refuses when the marker and the tag point at different commits, when neither exists, or when the commit is not reachable from `origin/main`. `main` may legitimately be **ahead** of that commit: promotion publishes the commit the RC validation proved, not the newer `main` tip (FAR-3090; on v0.4.6 the GA tag landed four commits past the validated RC and shipped a tree validation never saw).
4. **The RC was actually validated.** The `validated/<rc_tag>` marker - pushed by `rc-validate.yml` on success - must exist *and* point at that same RC commit.

Only when all four pass does the job create and push the annotated GA tag.

### Which tree the GA tag carries

The GA tag is created at the **release-metadata commit**: exactly one commit on top of the validated RC commit whose only change is the generated `CHANGELOG.md`. The workflow proves that parent and that single-path diff before tagging, so the GA tag's tree is always the validated tree plus release metadata - never `main`'s later commits. The same metadata commit is landed on `main` through the protected promote PR (so the changelog is reviewed and merged normally), but the tag is not the merge commit: a merge onto an advanced `main` would carry every later commit into the GA tree. `promote_sha` (and therefore the GitHub Release target) is that release-metadata commit.

The generated section is guarded against duplicating an earlier release: `scripts/generate_changelog.py` refuses to render a section that re-lists a pull request already published in an earlier `CHANGELOG.md` section. The guard compares against the validated RC's committed changelog (read from the RC commit, excluding the release's own version section, so a regeneration stays idempotent) and fails the promote loudly when an earlier section's PR reappears - the observable symptom of a wrong changelog base that would otherwise publish a duplicate. It runs on both the `--body-only` expected-section generation and the `--output` write, and a missing guard input fails closed rather than skipping the check.

### After the tag

The GA tag is the release identity, so it is created and pushed before the remaining GA publication steps run. The following step regenerates the release notes from the merged metadata and creates or updates the GitHub Release. Its failure handling is deliberate:

- A failed CHANGELOG commit/push (or a promote PR that does not merge) turns the job **red** - it is a required deliverable, and the GA tag is not created until the metadata is on `main`.
- Failed release-notes generation or a failed `gh release create` also turns the job **red**: the step runs under `set -euo pipefail` with no `continue-on-error`, so the failure is visible even though the tag itself already exists and is intact. Recover it with the promote resume (if the freeze is still active) or by re-running the failed jobs.

### Resuming a failed promote

`promote` pushes the `vX.Y.Z` GA tag before the rest of the `release` job's GA publication steps run (the Helm chart, the GitHub Release, and the freeze lift at the end of that job). If the `release` job fails after the tag - but before it lifts `release-freeze` - a plain re-dispatch of `promote` cannot finish the release: safety 2 refuses because the GA tag already exists. The release is then stranded with the GA tag pushed but GA publication incomplete.

The explicit resume path completes that release instead. Dispatch `promote` again with `resume=true`:

```bash
gh workflow run "Release: Unified Pipeline" -f mode=promote -f version=0.4.0 -f resume=true
```

The promote resume is only valid with `mode=promote`; the workflow refuses `resume` for `dry-run` at the first input-validation step. Resuming a failed cut or recut publication is a different path, documented in [Resuming a failed cut or recut publication](#resuming-a-failed-cut-or-recut-publication). The release identity is re-derived from the frozen state, never from `main`:

- the GA tag `vX.Y.Z` must exist on origin - it is the release commit, and its commit is what every downstream job checks out and attests;
- `release-freeze` on origin must resolve to that exact GA commit. A missing freeze and a failed query both fail closed: a resume never treats an unknown state as absent;
- the GA commit must have exactly one parent. A current promote creates that commit as the release-metadata commit (validated tree plus `CHANGELOG.md`); a legacy promote created it as the squash-merged promote PR, which also has exactly one parent. A merge commit, a root commit or an unreadable parent listing is a hard failure, so a release promoted by a non-squash merge cannot be resumed;
- that single parent is the RC commit. A `vX.Y.Z-rc*` tag must point at it (the highest rc wins when several share the commit), and the `validated/<rc>` marker must exist on origin and point at the same commit.

A resume creates, moves and deletes nothing. It skips safety 2 and safety 4, the freeze/publication-hold swap, the promote PR creation and merge, and the tag push, and it never creates, moves or deletes the GA tag or `release-freeze`. It checks out the GA commit and re-runs only the publication steps **inside the `release` job**. If the resume fails, the freeze is left where it is - at the GA commit - so another resume can re-verify and try again.

### Re-dispatching a promote whose metadata PR merged (FAR-3100)

A promote can fail while it waits for its own metadata PR to merge (`Timed out waiting for promote PR ... to merge through CI, review, and merge queue`). The PR may then be approved and merged by hand. Before FAR-3100 a plain re-dispatch of `mode=promote` refused with `Promote branch ... has a closed PR ...; refusing to create a duplicate`, because GitHub reports a **merged** PR as state `MERGED`, which the open-PR lookup misses - so a validated RC could never be promoted. `resume=true` cannot help either: it is only for a promote that already pushed the GA tag, and this one did not.

A plain re-dispatch of `mode=promote` now recognises the merged metadata PR and continues from tagging instead of refusing. It re-proves the metadata before tagging, exactly as the normal promote contract does: the tag target is a direct child of the validated RC commit, differs from it only in `CHANGELOG.md`, and the merge commit carries that same `CHANGELOG.md` blob. It then creates the GA tag at that **release-metadata commit** - the merged metadata commit when the merge commit itself is that commit (a squash or fast-forward merge, as on 0.4.7), or the PR head the merge carried when the merge is a true merge commit. The tag is never created at `main`'s later commits, and `promote_sha` (the GitHub Release target) is that commit. A PR that was closed **without** merging still refuses with the duplicate-guard error: re-open it or delete the branch, then re-dispatch.

> **Two different recovery paths.** `resume=true` completes a promote that already pushed the GA tag. A re-dispatch of `mode=promote` completes a promote that timed out *before* the metadata PR merged. Use the one that matches the failure: the timeout leaves no GA tag, so `resume=true` would refuse it.

> **The resume covers the `release` job, not the downstream publication jobs.** The `release-prepare` job is cut/recut-only and is skipped for `promote`, so a promote resume never runs it. The PyPI upload (`publish-pypi`), the GA compose bundle (`promote-compose`), the single-install bundle dispatch (`promote-bundle`) and the attestation (`attest-artefacts`) are separate jobs that run with `needs: release` - after the `release` job has already lifted `release-freeze`. A `resume=true` dispatch cannot reach them: it fails closed at preflight (and at the resume guard above) because the freeze is absent. Recover a failure in those jobs by re-running the failed jobs on the same workflow run (Actions -> Re-run failed jobs). The publication jobs are idempotent and never read `release-freeze`, so a re-run succeeds with the freeze already gone (a re-run of `promote-bundle` dispatches a fresh `bundle-release.yml` run, which verifies an already-published bundle instead of rebuilding it). A resume dispatch and a re-run of failed jobs are different recovery paths: neither can substitute for the other.

The publication steps are idempotent, so a resume (or a re-run of the failed downstream jobs) is safe after a partial publish and never overwrites anything already published:

- **Helm chart** - before pushing, the workflow pulls `oci://ghcr.io/farnalabs/farna-control/charts/farna-control` at the target version. If that version is already published, the pulled `Chart.yaml` must report the same `version` and `appVersion`, and the push is skipped with a notice. Only a not-found error means "safe to push"; any other pull error is a hard failure. An existing chart version is never overwritten.
- **PyPI** - runs as the downstream `publish-pypi` job, so a failure is recovered by re-running the failed job, not by a resume. Before uploading, the workflow runs `scripts/pypi_publication_state.py`, which queries BOTH `https://pypi.org/pypi/farna-control/<version>/json` and `https://pypi.org/simple/farna-control/` and retries a bounded number of times. The JSON endpoint can lag the simple index: on the 0.4.0 promote the upload succeeded while the JSON API returned 404 for a short window and the simple index already listed 0.4.0. A single 404 is therefore never treated as absence. The helper reports PUBLISHED (exit 0), ABSENT only when both endpoints agree (exit 1, then the upload proceeds) or UNKNOWN (exit 2, which fails closed and never uploads). When the version is already published, the published filenames must exactly match the built `backend/dist/*.whl` and `backend/dist/*.tar.gz` filenames and the upload is skipped; a different file set is a hard failure. After an upload, a bounded post-upload poll (10 attempts over about 5 minutes) confirms the version surfaced on PyPI and that its file set matches this build. Wheels are not byte-reproducible, so the comparison is by filename, never by hash.
- **Container images** - the GA retags are immutable SHA-derived tags, so re-running them is naturally idempotent.
- **Freeze lift** - the final `release`-job step remains the only place that lifts the freeze, and it tolerates the freeze already being absent (it queries first; a genuinely unknown state still fails closed).

### Resuming a failed cut or recut publication

A `cut`/`recut` that fails **after the immutable artefact set has been attested and cached** must not rebuild those immutable outputs. The reusable cache entry is written part-way through the `attest-artefacts` job (its cache-save step). A failure in `bundle`, `linux-deb`, `macos-installer`, `produce-sbom`, `final-release-manifest`, or inside `attest-artefacts` **before** its cache-save step - including a failure of the save step itself, which is a required step with no tolerated failure, so a transient cache-service error fails the job - leaves **no cache entry and is NOT resumable**: the resume fails closed at the cache-miss guard, and the remedy is a new `cut`/`recut` that rebuilds. A failure **after** the cache-save step is resumable only once all four image attestations exist: a failure in the job's final **Verify image attestations** step, or downstream at the notarization-ticket gate or the publication (`publish-release`) stage, leaves the cache entry in place and **is resumable**. Dispatch the same mode again with `resume=true` and the exact cut commit:

```bash
gh workflow run "Release: Unified Pipeline" -f mode=cut -f version=0.4.0 -f target_sha=<cut-commit> -f resume=true

# or, after a fix was merged and the next RC was cut:
gh workflow run "Release: Unified Pipeline" -f mode=recut -f version=0.4.0 -f target_sha=<cut-commit> -f resume=true
```

A failure in the image digest validation or in any of the four image-attestation steps themselves also leaves the cache entry in place, but it is **not** resumable by a `resume=true` dispatch: the resume re-proves every reused image with `gh attestation verify` in the `release` job, and the missing image attestations (created only by those later steps) make that proof fail closed before publication is reached. Recover those failures by re-running the failed jobs on the same workflow run (Actions -> Re-run failed jobs); the cached artefact set and the already-pushed RC images make that re-run idempotent. Only a failure in the final **Verify image attestations** step, or downstream, has all four image attestations in place and is genuinely resumable.

The resume identity is **version + cut commit + the existing RC tag**, nothing else:

- `target_sha` is required and must be the cut commit - a full 40-character commit reachable from `origin/main`.
- An annotated `v<version>-rcN` tag must point at `target_sha`, and exactly one such tag may do so. RC tags at *other* commits are ignored: an earlier recut or version bump leaves `rc1`, `rc2`, ... on origin, and those belong to different releases, so they never block a resume of this commit. No annotated RC tag at `target_sha` fails closed, and two tags at that *same* commit fail closed as ambiguous (the resume could not say which tag it is reusing).
- The GA tag `v<version>` must be absent. A promoted version is never resumed, and a resume never crosses a version bump or a recut: a different cut commit is a different release and is refused.
- `resume=true` is refused for `dry-run`, which publishes nothing and never resumes.

**A resume never mints a new tag.** It skips the version-bump PR, the RC tag creation and the freeze move entirely, and reuses the existing RC. It never creates, moves or deletes the RC tag or `release-freeze`: a resume creates, moves and deletes no cut-identity ref and no freeze state - even a FAILED resume leaves the freeze exactly where it was, because freeze state is mutated only by a normal `cut`/`recut`. It does complete the publication, so like a first cut it creates the GitHub Release and pushes the immutable `bundle-v*` tag. Publication and freeze logic are otherwise unchanged: a resume still runs the manifest, notarization-ticket gate, attestation and publication chain, and still ends with the post-condition that the release and the bundle tag exist.

**What is reused, and how it is proved.** Nothing is reused on trust; every reused byte must prove it came from this release:

- **Container images** - the four `ghcr.io/farnalabs/farna-control` images at the existing RC tag must already exist. Each is resolved with `docker buildx imagetools inspect` of the immutable `v<version>-rcN` tag (whose identity the resume re-proves), its manifest index must contain both `linux/amd64` and `linux/arm64`, and then it is proved with `gh attestation verify oci://<image>@<digest> --repo farnalabs/farna-control --signer-workflow farnalabs/farna-control/.github/workflows/release-unified.yml`. What binds the bytes is the pair: the digest is read from the immutable RC tag, and `--signer-workflow` proves `release-unified.yml` produced the attestation for exactly that digest. There is deliberately no `--source-digest` pin, because the source digest an attestation records is the **attesting run's** `github.sha` - the main commit at dispatch time - not the version-bump merge commit that becomes the cut commit, so a cut-commit match is never possible. A missing image, an unreadable digest, a single-architecture manifest or an unverifiable attestation fails the resume closed; the images are never rebuilt on a resume.
- **Release artefacts** - the already-built immutable set (the Linux bundle tarball, the `.deb`, both notarized macOS DMGs, the self-hosted compose bundle, the cross-platform `SHA256SUMS` plus signed `RELEASE_MANIFEST.json`/`.sig`, and - when the cached bundle itself carries it (a fresh post-FAR-3216 cut does; a pre-branch cache may not) - the standalone `verify_evidence_pack.py`) is restored from the GitHub Actions cache. The single cache key is `release-final-artefacts-<version>-<cut-sha>`, and the attestation job saves it once per `(version, cut commit)` after the bytes are attested. Cache keys are immutable, so a second run can never overwrite the first run's bytes; the saving run probes the exact key first and keeps the original entry when it already exists. The cache entry is one archive of that exact file set, on the order of 1 GB (the two ~400 MB notarized DMGs dominate), and it is restored by exact key only - never with `restore-keys`, so an approximate match can never substitute another release's bytes. The restoring job then re-uploads the restored files under the exact artefact names the downstream jobs download (`bundle-artefacts-amd64`, `farna-control-deb-<version>-amd64`, `macos-installer-<version>-arm64`, `macos-installer-<version>-x86_64`), so the manifest, notarization-ticket, attestation and publication jobs run unchanged. The self-hosted compose bundle is **not** republished byte-for-byte from the cache: its cached copy is used only as part of the proof that the restored set matches the restored signed manifest, and the compose tarball that is actually published is re-packaged fresh by `final-release-manifest` from `scripts/package_compose_release.py` at the RC image tag (exactly as on a first cut), then covered by the freshly rebuilt `SHA256SUMS` and re-signed manifest. So the bytes that are published are: the restored Linux tarball, both restored macOS DMGs and the restored `.deb` (each re-uploaded and re-hashed against the freshly built `SHA256SUMS`), plus a freshly re-packaged compose bundle. A resume with `include_windows=true` is refused: the cached set covers the Alpha Linux + macOS artefacts, so a Beta Windows installer cannot be reused. Before any reused file is accepted, all four of these must hold:
  1. it verifies with `gh attestation verify <file> --repo farnalabs/farna-control --signer-workflow farnalabs/farna-control/.github/workflows/release-unified.yml`;
  2. the `generated_at` field in the restored signed manifest equals the resume's cut commit (`target_sha`);
  3. it hashes to the entry recorded in that manifest (the signed manifest is re-verified against the checked-in trust store, and `SHA256SUMS` must agree with it before `sha256sum --check` runs);
   4. the restored set is complete - every file in the cached immutable set (the Linux tarball, both macOS DMGs, the `.deb`, the compose tarball, `SHA256SUMS` and the signed manifest plus its `.sig`, plus the standalone `verify_evidence_pack.py` when the cached bundle carries it) is present and non-empty. That is not every file the release publishes: `openapi.json` is generated later by `publish-release` and is not part of the cache, so it is absent from the restored set by design.

  A restore that cannot prove all four fails closed - it never falls back to rebuilding silently.

**Every verification still runs on the exact bytes.** A resume skips work, never proof. The notarization-ticket validation and the digest cross-check between the ticket job and the publisher, `sha256sum --check`, the manifest signature against the checked-in trust store, the published-asset inventory, the `gh attestation verify` checks, and the "assert the release and bundle tag exist" post-condition all re-run for the resumed artefacts exactly as they do for a first cut.

**The cache has a 10 GB repository limit, and eviction fails closed.** The release-artefact cache lives in the same 10 GB GitHub Actions cache budget as every other cache in the repository, and it can be evicted under pressure. One release-artefact archive is on the order of 1 GB, so it is a significant share of that budget and unrelated cache growth can push it out. An evicted (or otherwise unrestorable) cache entry makes the resume fail with a specific error naming the key, the version and the cut commit, rather than silently rebuilding the notarized DMGs. A resume never runs any builder - `bundle`, `linux-deb`, `macos-installer` and the Windows pair are skipped on every resume, proved or not - so there is no rebuild fallback at all: a failed resume leaves the artefacts built by the original run untouched. The only remedy is a new `cut`/`recut`, which mints a new RC and rebuilds - a resume is deliberately not allowed to become a rebuild.

**A HELD release is still owned by `macos-staple-retry.yml`.** When publication is HELD because Apple has not yet made a notarization ticket fetchable, the run is green, the release is owned by the staple retry, and `resume=true` is not the recovery path. Do not resume a held release; let `macos-staple-retry.yml` staple the DMGs and publish, as described above. The workflow enforces this: a resume is refused outright when a GitHub Release (draft or published) already exists for `bundle-v<version>`, or when a `macos-staple-retry.yml` run for this version is queued or in progress - so a resume can never race the publisher, and an unknown publication or staple state fails closed rather than proceeding.

### Publishing the single-install bundle for an already-promoted version (FAR-3105)

`promote` publishes the single-install bundle for the promoted version: the `promote-bundle` job dispatches `bundle-release.yml` for the validated RC ref (FAR-3108), so a normal promote needs no manual step. If a version was promoted without its bundle - for example a version promoted before that wiring landed - publish it by running the script below. The script publishes **without cutting a new RC**: it resolves the version's validated RC tag and GA tag from origin and the pinned runner-opencode digest from the GA image, then either verifies the published release or dispatches `bundle-release.yml` directly:

```bash
# From a clone with `gh` authenticated, under the backend environment (the
# verify path needs the checked-in trust store, farna.launcher.manifest).
# Resolves RC + GA refs and the runner pin.
uv run --project backend python scripts/publish_bundle_release.py --version 0.4.7
```

Equivalent raw command, if you prefer to pass every input yourself:

```bash
VERSION=0.4.7
RC_TAG=v0.4.7-rc1
# The digest the retagged GA runner image resolves to (same image the cut pinned).
RUNNER_DIGEST="$(docker buildx imagetools inspect \
  ghcr.io/farnalabs/farna-control/runner-opencode:v${VERSION} \
  --format '{{json .Manifest.Digest}}' | tr -d '"')"
gh workflow run bundle-release.yml --ref main \
  -f version="${VERSION}" \
  -f rc_tag="${RC_TAG}" \
  -f ref="${RC_TAG}" \
  -f runner_image_ref="ghcr.io/farnalabs/farna-control/runner-opencode@${RUNNER_DIGEST}" \
  -f require_runner_image_pin=true \
  -f publish_release=true
```

Use `--dry-run` on the script to print the resolved RC tag, GA tag, build ref and the exact dispatch command without touching GitHub.

**Prerequisites (the verifying path).** The already-published path downloads the release's assets and runs the shipped auditor, `scripts/verify_release_checksums.sh`, so the machine that verifies needs a POSIX shell (`bash`), GNU `coreutils` for `sha256sum` (macOS ships `shasum` instead, so install `coreutils`) and **minisign 2.0.0 or later**. The published key is a minisign2 (SLH-DSA) key, so the 0.11/0.12 builds most distributions ship reject a valid signature; the auditor reads `minisign -v` itself and exits 3 rather than misreporting a good release as tampered.

**A re-run of an old run executes that run's own workflow file.** Actions -> Re-run failed jobs replays the workflow definition the original run used, so if that file is itself old - it predates a fix in the current workflow - the re-run inherits the defect and this route cannot rescue it. The script below dispatches the workflow from `--ref` (default `main`), which is why it, not a re-run, is the recovery path for a workflow-level defect.

The workflow is **idempotent**. Before building, it checks whether `bundle-v<VERSION>` exists:

- **Already published:** the build is skipped and the published release is verified instead - the tag exists, the tarball matches `SHA256SUMS`, the signed manifest verifies against the checked-in trust store and covers the tarball, and a build-provenance attestation exists for the tarball. Whether the release is *signed* is decided from the verifying checkout's committed `release/minisign.pub`, never from the release's own asset inventory or from what happens to be on disk: the committed key is the same predicate every CI verification uses. The release's asset inventory is only a cross-check: a release that carries one of `SHA256SUMS.minisig` and `minisign.pub` without the other is refused as half-signed, and an inventory that disagrees with the committed key fails the verification, so a signed release whose signature and key pair was deleted from the release is refused as inconsistent rather than run as unsigned. On the signed path, **every file its `SHA256SUMS` covers** (the tarball, both DMGs, the compose tarball and the `.deb` on a real bundle release) is downloaded, the published `minisign.pub` is proven byte-identical to the committed `release/minisign.pub` before the auditor runs (so a release re-signed under a throwaway key is rejected exactly as CI rejects it), and the shipped auditor proves the signature over `SHA256SUMS` first and then each listed checksum; an asset the inventory says exists must download, or the recovery fails. The unsigned path applies only from a keyless checkout (a pre-FAR-3268 checkout with no committed `release/minisign.pub`) whose release carries neither the signature nor the key: the auditor is not run, the tarball digest, the signed manifest and the attestation are the proof, and the run logs which path it took. Re-running the command is therefore safe and never rebuilds or overwrites a published bundle.
- **Absent:** the bundle is built once (`bundle-release.yml`, the same build the cut uses) and published with the same signed asset set the cut path produces: the tarball, `SHA256SUMS`, `SHA256SUMS.minisig`, `minisign.pub`, `RELEASE_MANIFEST.json` and its signature. The signing steps are **inlined** in the workflow rather than a shared action, because this route checks out a tag that may predate any local action: the `# >>> far-3268 minisign install` block installs the pinned minisign 2.0.1 (a separate install step), and the `# >>> far-3268 sign and verify` block signs `SHA256SUMS` and proves the signature against the committed `release/minisign.pub`; a structural test pins every copy of each block identical. The tarball and the regenerated metadata are attested before publication (the nightly canary fail-closes on `gh attestation verify` before it installs anything), and after upload the published bytes are re-verified in the auditor's trust order - the signature over `SHA256SUMS` first, then every checksum it lists. This route previously shipped no signature at all; a recovery against a tag that predates the committed key (pre-FAR-3268) has nothing to sign with and stays unsigned, with a warning saying so.

The recovery builds the Linux single-install bundle only; it does not build or notarize the macOS DMGs or the `.deb` (those are separate cut-path jobs on `macos-15` / `ubuntu-22.04` and are not needed by the Linux canary). The `require_runner_image_pin` gate stays on: the build fails closed rather than shipping the all-zero runner placeholder. Re-running `scripts/publish_bundle_release.py` for a version whose bundle already published verifies rather than rebuilds.

A release is eligible as the canary's N-1 predecessor only when it carries the complete asset set the upgrade path consumes (bundle tarball, compose asset, signed manifest and `SHA256SUMS`). The canary resolves the nearest earlier published `bundle-v*` release that is complete, skips an incomplete earlier release with a `::notice::` naming what it lacks, and fails closed naming what is missing when no earlier complete release exists. A recovery-published bundle (no compose asset) therefore cannot serve as the next release's N-1.

The leg then runs a real cross-release upgrade, not an upgrade of the release under test to itself: it installs the RESOLVED predecessor from that release's own artifact into its own `HOME`, proves the installed `current` symlink and the bundle's reported version are the predecessor, and only then upgrades that install to the tag under test. Both versions are named separately in the log (`predecessor bundle-vX -> target bundle-vY`, then `upgraded X -> Y`), and a predecessor equal to the tag under test fails closed because there is no cross-release upgrade to run.

### Website rebuild hook (optional)

The marketing website reads the latest GitHub Release at build time. As the last step of `Create GitHub Release` (modes `cut` and `recut`), the workflow POSTs to a Cloudflare Pages deploy hook so the website rebuilds with the new version and installer links. It is controlled by the repository secret `WEBSITE_DEPLOY_HOOK_URL`:

- The secret is **optional**. If it is unset the step prints a notice and skips.
- The step can never fail a release: it retries three times and then only warns. If it warns, trigger the website deploy by hand.
- To rotate it, create a new deploy hook in Cloudflare Pages for the website project, update the `WEBSITE_DEPLOY_HOOK_URL` secret, then delete the old hook.
- `dry-run` does not call it.

### Release instance recreate (optional)

After a successful promote, the review instance `release-control.farna.dev` is rebuilt from the version that was just published. The `recreate-release-instance` job runs once `release`, `promote-compose` and `publish-pypi` have all succeeded, and dispatches `farnalabs/devtools/.github/workflows/release-instance.yml` with `action=recreate`, `instance_name=release-control` and `confirm=BUY`.

- It is controlled by the repository secret `DEVTOOLS_DISPATCH_TOKEN` - a PAT that can dispatch a workflow in `farnalabs/devtools`. The provider credentials stay in that repository, so this repository needs only the dispatch token. If the secret is unset, the step reports the failure explicitly (an `::error::` annotation, a job-summary entry and an operator email) rather than dispatching.
- It is **deliberately non-gating**: every GA artefact is already published before it runs, so a review instance that fails to boot must not fail the promotion. A dispatch that cannot be confirmed is still reported loudly - the job never claims a success it cannot verify.
- To rotate it, issue a new PAT with workflow-dispatch access to `farnalabs/devtools`, update the `DEVTOOLS_DISPATCH_TOKEN` secret, then revoke the old token.
- Only `promote` dispatches it; `dry-run`, `cut` and `recut` do not.

## `dry-run` - rehearse without publishing

`dry-run` is the safe way to answer "what would this release actually do?" before committing to it. It:

- validates the version input (must be semver `X.Y.Z`);
- resolves the version, the next RC tag, and the artifacts a `cut` would produce, and writes them to the job summary;
- builds every container image (see below);
- generates the CycloneDX SBOM and uploads it as the `sbom-cyclonedx` workflow artifact (building a file inside the run is not publishing - it reaches no registry and no release).

It does **not** publish anything. It does not create a tag or marker branch of any kind - not the RC, not `release-freeze`, not `release-publication-hold`, not `validated/*`, not GA - does not push to any registry, and does not create a Release, commit a CHANGELOG, publish a package, create an attestation, or deploy. It is therefore safe to run during an active freeze.

### Why the "no marker at all" guarantee is structural, not a convention

A tag push is not a private act: a separate tag-triggered publication path could publish images if one were configured. The current `publish-images.yml` trigger is limited to `main` pushes and manual dispatch, while Release: Unified Pipeline publishes release images explicitly. So the dry-run path takes no git or registry tag action whatsoever rather than "a harmless local tag".

The rule that keeps this true as the workflow grows: **publish-shaped work belongs in `release-unified.yml`, and every job that publishes must be explicitly gated so it cannot run under `dry-run`.** Publish-shaped jobs carry `if: inputs.mode != 'dry-run'` (or a narrower mode gate). This is documented in the workflow header so the next author cannot miss it. The legacy `release.yml` wrapper must remain fail-closed and read-only: do not add tags, releases, freeze changes, registry publishes, package publishes, changelog commits, or release dispatches to it.

## Container images and platform scope

The `dry-run` build job builds the four images the release and deployments consume:

| Image | Context | Dockerfile |
|-------|---------|------------|
| all-in-one | `.` | `deploy/docker/Dockerfile.all-in-one` |
| backend | `backend` | `backend/Dockerfile` |
| frontend | `frontend` | `frontend/Dockerfile.prod` |
| runner-opencode | `.` | `deploy/docker/runner-opencode.Dockerfile` |

The `dry-run` rehearsal builds the same four images amd64-only with `push: false`, pushes nothing and creates no release or registry tag. Publishing happens only in `cut`/`recut`: a native build matrix builds each image for `linux/amd64` and `linux/arm64` on its matching runner, pushes each architecture by digest, smoke-checks that digest (`import farna` for all-in-one and backend, `nginx -t` for all-in-one and frontend, an all-in-one boot check for each architecture, and `opencode --version` for runner-opencode), then assembles and verifies the two-architecture manifest index and tags it with the RC tag (`vX.Y.Z-rcN`) alone. A failing build, smoke check or manifest check fails the job - never `|| true`. `promote` then preflight-verifies every source RC manifest contains both architectures before moving any stable tag, retags those verified RC manifest indexes to `vX.Y.Z`, `X.Y.Z` and `latest` via `docker buildx imagetools`, and fails closed if a source or retagged index does not contain both architectures (it never falls back to pull, tag and push); it does not rerun the smoke checks, which already passed against the same image digests.

Versioned release images built by `release-unified.yml` are multi-architecture manifest indexes covering `linux/amd64` and `linux/arm64` for all four images (`all-in-one`, `backend`, `frontend`, `runner-opencode`). Each architecture is built on its matching native runner (`ubicloud-standard-2` for amd64 and `ubuntu-24.04-arm` for arm64), with no QEMU emulation; each per-architecture digest is smoke-tested, the all-in-one image is boot-tested, and the two digests are assembled with `docker buildx imagetools create` before the RC tag is published. `promote` preflight-verifies every source RC manifest contains both architectures before moving any stable tag, retags those verified manifest indexes to `vX.Y.Z`, `X.Y.Z` and `latest`, and fails closed if a source or retagged index is incomplete. The main-branch `publish-images.yml` path provides the same native two-architecture contract for `all-in-one`, `backend` and `frontend`; it does not publish `runner-opencode`. The native macOS installers are separate `macos-arm64` and `macos-x86_64` artifacts built and validated on `macos-15` and `macos-15-intel`; neither is a universal or Rosetta bundle. Linux arm64 remains planned for the native server bundle. `docs/system-requirements.md` lists the multi-architecture container path alongside `linux-amd64 (x86_64)` and the native macOS arm64 and x86_64 `.dmg` artifacts as supported, while `linux-arm64` for the native bundle is Planned (pins exist; no native bundle artifact published yet) and Windows native is Beta scope, opt-in only (FAR-2337 / FAR-2338; earlier tracking: FAR-1873), with the release pipeline building, signing and attesting the installer when the Beta-only `include_windows` input is enabled. `bundle-release.yml` carries the same deferral for the server bundle ("linux-amd64 only for now; the matrix structure below is where linux-arm64 slots in; `scripts/bundle-versions.env` already carries the arm64 pins"). The native Windows installer is a Beta deliverable, built only on the explicit `include_windows` opt-in; its publication depends on a release running, so no signed Windows installer is published yet, validation on the real Windows installer host is still outstanding under FAR-2250, and how its bundle directory is built and how the installer is compiled is in [`deploy/windows/BUNDLE-BUILD.md`](../deploy/windows/BUNDLE-BUILD.md).

`dry-run` builds each image amd64-only with `push: false`, so it validates that every Dockerfile still builds on a clean runner without producing a loadable image. The per-architecture smoke checks that guard against the 2026-07-06 stale-image regression (a `:latest` that did not even contain the `farna` package) run on every built release digest in `release-unified.yml`'s `cut`/`recut` native build matrix and in `publish-images.yml`; `dry-run` does not repeat them on its amd64-only `push: false` build. Extending the dry-run rehearsal to both native architectures is future work.

### Upgrade and rollback acceptance evidence

A release is not upgrade-proof because its image builds. The Alpha acceptance
matrix must be run for both supported targets: Linux native on a supported
glibc host, and Docker using the shipped `docker-compose.prod.yml` bundle. For
each target, capture one repeatable transcript for:

`clean install -> upgrade (verified pre-upgrade snapshot) -> intentionally failed upgrade -> startup-guard refusal on the forward-migrated database -> restore the pre-upgrade snapshot -> start the previous release with the pre-upgrade data intact`.

The native release smoke workflow already performs the native install, refusal,
N-1 upgrade, doctor, backup and rollback-target checks against the published
Linux bundle. The Docker leg is the companion
`scripts/verify_compose_upgrade_rollback.py` harness, which runs against the
extracted release compose asset and writes `metadata.json`, `commands.jsonl`,
per-command stdout/stderr, and a final `RESULT` marker. Its failed-upgrade step
must leave readiness unavailable; the documented recovery then restores the
pre-upgrade snapshot before the previous release is started on the restored
database.

`rc-validate.yml` also runs the FAR-3129 coexistence rehearsal for the previous
published stable release and the RC tag before the acceptance legs below, and
its failure blocks the `validated/<rc_tag>` marker; the weekly
`coexistence-rehearsal.yml` schedule remains drift detection (see
[`operations/coexistence-rehearsal.md`](operations/coexistence-rehearsal.md)).

`rc-validate.yml` runs the Docker upgrade/rollback leg after the anonymous
clean-host compose check and before the fuzz leg (which boots and fuzzes the
RC's own disposable stack). That leg resolves the previous published
`bundle-v*` release as the rollback target, refuses to claim coverage when no
previous release exists, and uploads the evidence directory as the
`alpha-docker-upgrade-rollback-*` workflow artifact. The predecessor is the
greatest already-published version below the RC's version: the RC's own bundle
is published after this validation is dispatched, so it does not need to exist
in the release history for the matrix to run. A green build without that
transcript is not a claim of rollback coverage. The same matrix remains
available locally with the command in `docs/upgrade-process.md`.

The matrix is intentionally limited to Linux native and Docker. Windows is
not covered by this acceptance claim, and macOS native validation is recorded
separately.

### How images are actually published

The unified workflow owns release publication directly. `cut` and `recut` publish four RC-qualified images (`all-in-one`, `backend`, `frontend`, and `runner-opencode`) alongside the signed bundle and release artifacts. `promote` is the only path that publishes stable `VERSION_NUM` and `latest` image tags and the stable Helm chart.

`publish-images.yml` remains the ordinary `main` publication path. It always publishes the immutable short-SHA image; it publishes `latest` only when neither the authoritative `release-freeze` nor the cut-only `release-publication-hold` marker exists. A failed or unknown marker lookup fails closed. The temporary hold closes the race between the cut's version-bump push and creation of `release-freeze`; the freeze remains the authoritative release boundary after that point.

If a cut fails between pushing `release-publication-hold` and removing it, the hold stays behind and every later cut refuses to start while `publish-images.yml` keeps stable publication suppressed. Nothing in the pipeline clears a stale hold automatically (including `promote`), so the recovery is manual once the failed cut is understood:

```bash
git ls-remote --exit-code origin refs/heads/release-publication-hold   # confirm it exists
git push origin --delete refs/heads/release-publication-hold            # release the suppression
```

The dry-run's no-publication guarantee stays structural: it performs no marker action, registry push, Release creation, commit, attestation, or deploy. A human or another credential pushing a tag or branch marker is a separate event and is outside the dry-run path.

### Post-release air-gap runner verification

Publishing the runner image is not evidence that it works. The `v0.3.332-rc1` image declared `ENTRYPOINT ["/usr/bin/tini", "--", "sleep", "infinity"]` while the runtime provider also sets `Cmd=["sleep", "infinity"]`, so Docker appended the two, every workspace container exited 1, and the release smoke check (which overrides the entrypoint) still passed.

After a release publishes the runner image, dispatch `.github/workflows/air-gap-runner-verification.yml` ("Air-gap runner verification") with the RC tag it just published:

```bash
gh workflow run "Air-gap runner verification" -f tag=v0.3.332-rc2
```

The workflow is also callable from the release pipeline (`workflow_call` with the same `tag`/`digest` inputs), so a later release can chain it without changing `release-unified.yml`. A `digest` may be supplied instead of, or alongside, the tag; when both are given they must resolve to the same digest.

It checks out the requested tag so the acceptance rig matches that release, and passes only when all three criteria hold:

1. the image contract - `ENTRYPOINT` exactly `["/usr/bin/tini", "--"]` with no `sleep` entry, and `CMD` exactly `["sleep", "infinity"]`;
2. the six docker-marked tests of the merged deny-all-egress acceptance rigs (`backend/tests/docker/test_air_gap_acceptance.py` and `backend/tests/docker/test_air_gap_llm_mode.py`, the latter proving a real LLM turn against a loopback stub under deny-all) pass against the digest-pinned published image. The run writes a JUnit report and the workflow requires exactly six passing tests, not merely a zero exit code: `pytest -m docker -q` still exits 0 when a test is renamed, removed, xfailed or deselected, so the pass count is asserted to catch a partial collection;
3. the image bakes none of the LLM-mode rig's test-only artefacts - a bounded `docker run --rm --network none --entrypoint /bin/sh <image>` probe fails if the image contains the stub server (`/home/user/stub/server.js`), the injected OpenCode config (`/home/user/.config/opencode/opencode.json`) or the observer script (`/home/user/observe.js`). These are written into the workspace at run time, never baked into the image (design: `docs/architecture/air-gap-llm-mode-proof.md`, section 7).

The workflow checks out the requested tag, so it can only verify tags that contain the verification tooling - that is, tags cut after this script and the acceptance rig landed. A tag older than that, including the motivating `v0.3.332-rc1`, has no `scripts/verify_air_gap_runner_release.py` in its tree; the workflow fails fast with an explicit message rather than a bare file-not-found. To check the contract of an image that predates the tooling, run the script from a newer checkout against the published digest with `--contract-only` (the contract check inspects the published image and needs no release tree):

```bash
python scripts/verify_air_gap_runner_release.py --tag v0.3.332-rc1 --contract-only
```

The workflow uploads `air-gap-runner-verification.json` as the `air-gap-runner-verification` artifact. It records the image reference, digest, the observed entrypoint and CMD, the image-content result (whether any test-only artefact was baked in), the acceptance exit code, command and passed/collected test counts, the git commit and a UTC timestamp. That record is the artifact published next to an air-gap claim; a run that fails - or that was never dispatched - blocks the unqualified claim, and the failure names the observed values so the image defect is diagnosable from the run log alone.

The same check runs locally, and the acceptance leg needs only a Docker engine and the backend environment:

```bash
python scripts/verify_air_gap_runner_release.py --tag v0.3.332-rc2
python scripts/verify_air_gap_runner_release.py --tag v0.3.332-rc2 --contract-only   # contract check only
```

## Legacy workflow migration

`release.yml` is retained only so an old bookmarked workflow name produces a loud, actionable failure. It is deliberately read-only and contains no release-mutating job. A failed wrapper run is safe: it creates no tag, moves no freeze marker, creates no GitHub Release, publishes no package, commits no changelog, and dispatches no release workflow. Re-run the intended operation through `Release: Unified Pipeline` using the commands above.

## Not implemented yet

`release-unified.yml` owns the RC/GA lifecycle, RC publication, GA publication, the rehearsal, the deterministic RC validation dispatch, and PyPI publication. The legacy `release.yml` is not a second release implementation: its release jobs were removed outright in favor of a single fail-closed refusal, and it must stay that way. Only the explicitly listed future publication surfaces remain out of scope; they are not executable release steps and must not be described as active stubs.

| Future surface | Ticket | Scope |
|----------------|--------|-------|
| `pin-release-docs` | FAR-1872 | Pinning the released version in the docs |

SBOM production and file-artifact attestation are **no longer stubs** (FAR-1868). `produce-sbom` runs for every action, dry-run included, and uploads a validated CycloneDX SBOM as the `sbom-cyclonedx` artifact. `attest-artefacts` runs for every action except `dry-run` and creates SLSA build provenance with `actions/attest-build-provenance` over the release file artefacts (including the SBOM); it is the producer for the fail-closed `gh attestation verify` gate in `native-release-smoke.yml`. Container images are attested as well: for `cut`, `recut` and `promote`, the `attest-artefacts` job attests all four images with `actions/attest-build-provenance` (a `subject-name`/`subject-digest` per image) and proves each one with `gh attestation verify oci://<image>@<digest> --repo farnalabs/farna-control`, and a resume re-proves the same digests the same way. The container attestation is **not** produced by the `release` job, which runs earlier and only resolves the assembled digests it verifies; the attestation itself belongs to `attest-artefacts`.

Until `pin-release-docs` lands, a GA release still gets its tag, its GitHub Release, its CHANGELOG section, stable container/chart publication and the release bundle. It also produces an SBOM for the run, plus build-provenance attestations for the release file artefacts and the four container images on non-`dry-run` actions.

## Attestation scope: `gh attestation verify`, not cosign

The repository enforces build provenance with `gh attestation verify`, fail-closed, before any release artifact is installed (`native-release-smoke.yml`). cosign/Sigstore is explicitly **out of scope**: no consumer in the repo verifies a cosign signature or bundle, and `gh attestation verify` needs neither, so a cosign producer would be a second, unreferenced signing path.

## Automated channel publications validate in the same run

A push or a release made with `GITHUB_TOKEN` creates no run for any other workflow. So a workflow that publishes a distribution channel with `GITHUB_TOKEN` must either run its validation in that same run, or explicitly dispatch its validator. Otherwise nothing is ever scheduled to check the publication, and a broken channel can sit unvalidated indefinitely.

Two reference shapes do this:

- `.github/workflows/apt-repo.yml` runs on `release` and on `workflow_dispatch`. Its `verify` job installs the repository from scratch on ubuntu 22.04, ubuntu 24.04 and debian 12 in the same run, after `deploy`, and `release-unified.yml`'s `dispatch-apt-repo` job dispatches it once `publish-release` succeeds. `macos-staple-retry.yml` carries the same `dispatch-apt-repo` job for the held-publication path (its cron runs with `publish_release=false`, so it never re-dispatches apt). In both, if the dispatch cannot be issued after its retries it fails the run, because `apt-repo.yml` has no scheduled backstop: the release stays published, but a silent failure would leave the apt index stale until someone reruns it by hand.
- The `farnalabs/homebrew-tap` repository's `bump-cask.yml` commits the cask bump with the workflow token and then dispatches its own `validate.yml` against `main` for the new head, which is why `validate.yml` declares `workflow_dispatch`.

## Release signing secrets and GitHub Environments (FAR-3432)

Release signing secrets are not repository-scoped. They live in protected GitHub Environments, so a same-repo `pull_request` workflow that edits a workflow file cannot read them: a job receives an environment secret only when it declares that environment, and the environment's protection rules must pass first.

| Secret(s) | Environment | Protection rules | Reader jobs |
|-----------|-------------|------------------|-------------|
| `PYPI_TOKEN` | `pypi` | `main`-only, required reviewers `farnalabs` and `farna-reviewbot`, self-review prevented | `release-unified.yml` `publish-pypi`, `verifier-release.yml` `publish-pypi` (both jobs pause for approval) |
| `MINISIGN_SECRET_KEY`, `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, `AZURE_SUBSCRIPTION_ID`, `MACOS_DEVELOPER_ID_CERTIFICATE_P12`, `MACOS_DEVELOPER_ID_CERTIFICATE_PASSWORD`, `MACOS_NOTARY_API_KEY_P8`, `MACOS_NOTARY_KEY_ID`, `MACOS_NOTARY_ISSUER_ID` | `release` | `main`-only, required reviewers `farnalabs` and `farna-reviewbot`, self-review prevented | `release-unified.yml` `final-release-manifest`, `promote-compose`; `bundle-release.yml` `publish-release`; `windows-installer.yml` `build` and `sign`; `macos-installer.yml` `build` |
| the same nine signing secrets as `release` | `release-automation` | `main`-only, no required reviewers | `release-unified.yml` `preflight`; `macos-staple-retry.yml` `staple` and `publish-stapled`; `signing-canary.yml` `sign-and-verify` |
| the same nine signing secrets as `release` | `verifier-release` | `main`-only, no required reviewers | `verifier-release.yml` `release`; `verifier-binaries.yml` `build-and-smoke` when `require_signing` is true (called by `verifier-release.yml` `build`) |
| none | `verifier-release-approval` | `main`-only, required reviewers `farnalabs` and `farna-reviewbot`, self-review prevented | `verifier-release.yml` `approve` (the single release approval gate) |
| none | `verifier-ci` | unprotected | `verifier-binaries.yml` `build-and-smoke` for unsigned PR CI (`require_signing: false`) |

The scheduled and unattended jobs (`signing-canary`, `macos-staple-retry`, the read-only `release-unified.yml` preflight, and the verifier build/release after `approve`) deliberately declare environments WITHOUT required reviewers: a pending approval would stall a scheduled run or add multiple approvals per release. The `main`-only deployment branch policy is their security boundary - it stops a same-repo `pull_request` workflow from deploying into the environment even without a reviewer gate. Required reviewers stay on the interactive release and publish jobs (`release`, `pypi`, `verifier-release-approval`); a job that declares one of those environments pauses for approval before it runs.

Other repository secrets (for example `BUNDLE_MANIFEST_SIGNING_KEY`, `WEBSITE_DEPLOY_HOOK_URL`, `DEVTOOLS_DISPATCH_TOKEN`) are unchanged by this move.

A reusable-workflow calling job cannot declare `environment`; GitHub rejects the key on a `uses` job. The caller passes the secret names (`secrets: inherit` or an explicit mapping), the called job declares the environment, and the environment secret takes precedence over any repository secret with the same name. `verifier-binaries.yml` therefore binds `build-and-smoke` to `verifier-release` when `require_signing` is true and to the unprotected `verifier-ci` environment when it is false.

### Operator steps

The move is complete: the repository-level copies of these secrets are deleted, and every environment rule and secret list in the table above is in place. The order below is the procedure that was followed; keep it as the reference if the setup is ever rebuilt.

The order is mandatory: protect every environment BEFORE any secret is moved into it, and delete the repository-level copies only after protection and the environment secrets are in place. Moving a secret into an unprotected environment leaves it readable by a same-repo PR workflow declaring that environment.

1. Create all six environments and apply their protection rules: deployment branch policy restricted to `main` on `pypi`, `release`, `release-automation`, `verifier-release` and `verifier-release-approval`; required reviewers `farnalabs` and `farna-reviewbot` on `pypi`, `release` and `verifier-release-approval` (prevent self-review); NO required reviewers on `release-automation` and `verifier-release`; leave `verifier-ci` unprotected. Confirm every branch restriction and reviewer rule is active before step 2.
2. Add the environment secrets with the same names and values the repository-level copies held before the move, per the table above: `PYPI_TOKEN` in `pypi`; the same nine signing secrets in `release`, `release-automation` and `verifier-release`. Do NOT delete the repository-level copies yet.
3. Add Azure federated credentials for the new environment OIDC subjects on the `farna-signing-ci` app registration - issuer `https://token.actions.githubusercontent.com`, audience `api://AzureADTokenExchange`:
   - `repo:farnalabs@295734645/farna-control@1355129421:environment:release`
   - `repo:farnalabs@295734645/farna-control@1355129421:environment:release-automation`
   - `repo:farnalabs@295734645/farna-control@1355129421:environment:verifier-release`

   The existing main-branch federated credential stays for reference and rollback; the signing jobs now mint the environment subjects. Without these credentials, `azure/login` in the Windows installer, signing canary and verifier binary jobs fails.
4. Only after steps 1-3 pass, delete the repository-level copies of those names. Verify the repository secret list no longer contains any of them and each environment secret list does.
5. Read the environment secret lists, the repository secret list and a signed run's Azure login back to confirm the move. The interactive `release`, `pypi` and `verifier-release-approval` jobs pause for approval; the scheduled signing canary, staple-retry backstop and release preflight (including dry-run) run unattended.

## Running a release

```bash
# Rehearse first - builds everything, publishes nothing.
gh workflow run "Release: Unified Pipeline" -f mode=dry-run -f version=0.4.0

# Cut an RC and freeze.
gh workflow run "Release: Unified Pipeline" -f mode=cut -f version=0.4.0

# After a fix has been merged to main, cut the next RC and re-run the validation.
gh workflow run "Release: Unified Pipeline" -f mode=recut -f version=0.4.0

# Once the RC has validated, promote to GA (tag, Release, CHANGELOG, PyPI).
gh workflow run "Release: Unified Pipeline" -f mode=promote -f version=0.4.0
```

The deprecated `Release: Legacy Entry Point (Deprecated)` workflow still accepts the same arguments under its `action` input, but every run now fails closed with an instruction to re-run here; it performs no release action.

## Version numbering

The version is a plain `X.Y.Z`. A pre-release suffix (`-rc1`) lives in the git tag only and is never written into any file. See [upgrade-process.md](upgrade-process.md) for the version source of truth (`backend/pyproject.toml`) and how to bump it.

**Legacy tags already on origin:** 42 `v*` tags predate this process (`v0.1.1`-`v0.1.41` and `v0.2.0`, committed June-August 2026, all predating `publish-images.yml`). The promote invariant that refuses to create a GA tag which already exists means none of those version numbers can be released through this process.

## Breaking-change checklist

Any change to the HTTP API follows the policy in [api-versioning.md](api-versioning.md). Before a change lands, work through this checklist:

1. **Classify the change.** Decide whether it is a MAJOR (breaking), MINOR (additive) or PATCH (fix) change, using the definitions in [api-versioning.md](api-versioning.md).
2. **If the change is breaking, announce the deprecation.** Name the replacement and the last compatible version in the release that announces it, at least one MINOR release and 90 days before the sunset. Register the deprecated path with `DeprecationHeaderMiddleware.deprecate(...)` in `backend/src/farna/api/main.py` so its responses carry the `Deprecation`, `Sunset` and `Link` headers.
3. **Keep the old shape for the window.** Both the old and the new shape work until the sunset date. After sunset the path answers `410 Gone` for a 30-day grace period, then is removed. Never remove a breaking change in a PATCH or MINOR release.
4. **Regenerate and commit the schema.** Regenerate `frontend/src/lib/api/schema.ts` and commit it in the same pull request, so the "Schema freshness" job stays green.
5. **Add or update a test.** Where both the old and the new behaviour exist during the window, add or update a test that proves both work.
6. **Add the migration note.** Add each breaking change, its replacement and how to adapt to the release notes of the MAJOR release that removes it.
