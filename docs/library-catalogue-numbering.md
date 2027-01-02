# Library catalogue: naming, prerequisites and numbering

This note records the decisions made in the FAR-2941 catalogue naming and
description pass. It is the reference for anyone editing the built-in library
seed data, the collection cards or the collection detail page.

## The shipped catalogue

At the time of this pass the built-in set (seeded in
`backend/src/farna/core/library_service/_seed_data.py`, with the Find and Fix
onboarding starter entries defined in
`backend/src/farna/core/library_service/onboarding_find_fix.py` and the Review a
Pull Request onboarding starter entries defined in
`backend/src/farna/core/library_service/onboarding_review_pr.py`, both appended
to the seed primitives in `_seed_data.py`, plus the Deliver a Ticket onboarding
starter entries registered from
`backend/src/farna/core/library_service/onboarding_deliver_ticket.py` through
`backend/src/farna/core/library_service/__init__.py`) is:

- **17 `library_collection` entries** (the Collections tab);
- **85 built-in primitives in total** across every primitive type, including
  the three stack-independent generic default roles (`implementer`,
  `reviewer`, `fixer`).

Simplest Workflow is a `workflow` primitive, not a collection. It is the
tutorial, the one-credential on-ramp, and it is never counted as a catalogue
entry.

The counts are pinned by
`backend/tests/unit/library_service/test_catalogue_naming.py`. The BDD browse
surface asserts the same total in
`backend/tests/bdd/features/library/browse.feature`. A change that adds or
removes a built-in updates the seed data, this note, the plan of record and the
BDD total in the same change.

## Names and descriptions are the public surface

A collection's `name` and `description` columns are shown on its card and its
detail page. Its `content_json` is also returned by the library API, so the
nested `name` and `description` keys are public too. Both copies therefore use
buyer language:

- no internal recipe numbers ("Entry 2", "Entry 3", "Entry 6");
- no ticket identifiers;
- no internal module names such as `branch-fixer`, `risk-tiered-review`,
  `licence-dependency-gate`, `improve-codebase` or `bug-hunter`.

The internal slug stays a stable API and install key. It is no longer rendered
on the collection detail page, so it is not part of the buyer-visible surface.

Where a builder entry has superseded a legacy collection for the same job, the
builder entry carries the catalogue name and the legacy entry keeps a narrower,
honest name. Today that is:

- pending review: **Review Every Pull Request** (risk-tiered) supersedes the
  narrower **Quick Pull Request Review for GitHub**;
- licences: **Block Forbidden and High-Severity Licences** (gate)
  supersedes the **Licence Compliance Report** (report).

## Prerequisites are part of the entry

Every collection entry declares its prerequisites in
`content_json.prerequisites`:

```json
"prerequisites": [
  {"kind": "connector", "label": "GitHub token with review write"},
  {"kind": "model_backend", "label": "One model backend"}
]
```

- `kind` is a stable machine-readable category: `connector`,
  `model_backend`, `sandbox_runner`, `run_input` or `trigger`.
- `label` is the short human-readable requirement shown to the user.

The card (`LibraryPrimitiveCard.vue`) and the collection detail page
(`CollectionDetailView.vue`) both render the list. An absent or malformed list
renders nothing, so a newly added entry does not break the page. The list
states the cost of that one entry; it is never an install order.

The shape is deliberately an extension of `content_json`, not a new database
column, so no migration is needed and the existing API payload carries it.

## Numbering is internal, and the start-here path is separate

**Decision: public numbering does not follow install order, and no entry card
carries a number.**

The catalogue is unordered. A reader pulls the entry that matches the job they
have, and every card states that entry's own prerequisites so the cost is
visible without implying a sequence.

Internal recipe numbers stay internal, for traceability in the source and in the
plan of record. They must not appear in the seed name, the description or the
nested `content_json` copy.

The one ordered path is a tutorial, not a catalogue sequence: **Simplest
Workflow** is the start-here path, one model backend and no connector, and it
produces one run that ends in a record. It is a `workflow`, not a collection.
From there a user picks any catalogue entry; the catalogue itself stays
unordered.

## Category-creating entries state what they are not

Two entries create a category rather than tracing to a competitor SKU:
**Improve the Codebase Continuously** and **Hunt for Bugs Continuously**. Their
descriptions name their closest comparison and say plainly that they are not
that shape:

- Improve the Codebase Continuously: code-health tools report but change
  nothing, and autonomous fixers respond to a failure; this changes working
  code and hands over the record of why.
- Hunt for Bugs Continuously: static analysis flags risk without reproducing
  it, and autonomous fixers need a reported failure; this reproduces the bug
  and shows a failing test before proposing a fix.

`backend/tests/unit/library_service/test_catalogue_naming.py` pins both
statements so a future copy edit cannot drop them silently.

## Starter Factory collection and recipes

The default starter package is the generic-role **Starter Factory** collection
(`starter-factory`). It pins the three non-executable role blueprints
(`implementer-base`, `reviewer-base`, `fixer-base`, v1) before the three
stack-independent executable generic roles (`implementer`, `reviewer`, `fixer`,
v1), which extend those bases. The collection carries only the shared role,
work, evidence, honesty, scope discipline, stop/safety, discover-first check
guidance and reviewer verdict-contract snippets. Stack-specialized Python and
TypeScript/Vue agents are optional separate catalogue primitives and are not
part of the default collection. The collection has no connector prerequisite:
installing it needs only a model backend.

Three pipeline-template recipes bind the generic roles by slug and version:

- **Starter Issue to Pull Request** (`starter-issue-to-pr-pipeline`): generic
  implementer, generic reviewer with a conditional request-changes branch,
  generic fixer loop and a HITL approval gate.
- **Starter Pull Request Review** (`starter-pr-review-pipeline`): generic
  reviewer, read-only.
- **Starter Fix CI** (`starter-fix-ci-pipeline`): generic fixer.

Each recipe declares its GitHub connector requirements as install-time metadata
without requiring a connector to install, and each is installable on a fresh
organisation with only a model backend. On install, a recipe's agent references
resolve to an already-installed org agent version when one matches, or
materialise the role chain with each base before its child; preflight validates
the same planned-parent chain without writing and uses the same assigned-slug
(including org collision suffix) semantics as install. The recipes are a
working configured starter factory; no benchmark-efficacy superiority claim is
made here. Efficacy measurement is a separate gate.

## Reviewer Starter optional stack pack

The optional reviewer-only stack pack **Reviewer Starter** (`reviewer-starter`)
ships the reviewer slice only. It is an optional stack pack, not the default
starter package (Starter Factory is the default), and it makes no efficacy claim.
It contains the non-executable `reviewer-base` v1 blueprint, the
`python-reviewer` v1 and `vue-typescript-reviewer` v1 specializations (shared
reviewer role/work/evidence/safety/verdict-contract snippets plus the Python and
TypeScript/Vue stack presets and scoped migration safety guidance) and the
`reviewer-starter-review-pipeline` template. A fresh organisation with only a
model backend preflights and installs it idempotently; the base materialises
before the children with parent links resolved and is never bound to a node; the
review node binds `python-reviewer` by default and both reviewers are installed so
a TypeScript/Vue repository can repoint the node to `vue-typescript-reviewer`
(see the `reviewer_picker` mapping). The bundle declares no connector requirement,
secret reference or hosted endpoint. Preflight keys each planned parent on the
slug install will assign (including an org collision suffix), so preflight and
install agree. The pack is the reviewer-only slice backed by the FAR-3705
per-target evidence (each reviewer passed the paired A/B gate individually), not a
claim that the full six-agent roster is publishable.

## Onboarding starter entries

**Find and Fix a Bug** (`onboarding-find-fix`) is the onboarding starter job for
the "Find a bug" goal (onboarding card wiring is tracked separately in
FAR-3588). Its workflow is a sandbox agent pipeline with a versioned result
schema (the platform outcome contract), an inline agent proposal output schema
on the sandbox node, and the `find-and-fix` onboarding policy (`repository.read`,
`contents.write`, `branch.create`, `commit.create`, plus `push` and `pr.create`
only when a pull request is permitted; never `merge`). It inspects the selected
forge repository or local host workspace, optionally focused by a bug
description, identifies one confident defect, writes a failing test first, fixes
it and re-runs the test and checks. It leaves the change on a dedicated branch
and opens a pull request only when the selected forge capability and write
credentials permit; otherwise it reports the local branch and worktree path. A
no-confident-bug outcome is valid and carries evidence. The job keeps observed
facts separate from agent claims, applies a bounded time and cost budget, treats
repository and focus text as untrusted data, redacts secrets, and makes recorded
run, branch/push and PR operations idempotent. See
`backend/src/farna/core/library_service/onboarding_find_fix.py`,
`backend/src/farna/core/onboarding_jobs/find_and_fix.py`,
`backend/tests/unit/library_service/test_onboarding_find_fix_bundle.py` and
`backend/tests/unit/core/onboarding_jobs/test_find_and_fix.py`.

**Deliver a Ticket** (`onboarding-deliver-ticket`) is the onboarding starter
job for turning a freeform task description, PRD or ticket text into a code
change. It requires the task text and a selected code source (GitHub, GitLab,
Gitea, Bitbucket, Azure Repos or an allowlisted local host run directory), a model
backend and a host with the local OS sandbox executor for check execution, and pins a result schema
(`onboarding-deliver-ticket-result`) and a pipeline template
(`onboarding-deliver-ticket-pipeline`). The task text is untrusted data; an
optional tracker reference is accepted as untrusted text, and an optional
supported tracker connector selection (`tracker_provider` with `tracker_issue`)
lets the runtime read the referenced ticket as untrusted data without creating
issues or changing tracker state. The job creates a dedicated branch, implements the change, runs
checks and opens a pull request or merge request, pushes a branch without a
pull request, or (for a local run directory) leaves a local branch and worktree
path; it never merges, tags, releases, force-pushes, changes workflow/CI
settings or `.git` paths, or accesses secrets. Failures preserve the branch and
diff and report the last successful step; retries detect an existing pull
request or reuse an existing branch. The bundle contract is covered by
`backend/tests/unit/library_service/test_onboarding_deliver_ticket_bundle.py`
and the job behaviour by
`backend/tests/unit/core/onboarding_jobs/test_deliver_ticket.py`.

**Review a Pull Request** (`onboarding-review-pr`) is the onboarding starter job
for reviewing an existing pull request. Its first artefact is the posted forge
review, not a code change: it reads the selected PR/MR diff, relevant files and
available checks through the common code-source contract, produces findings
with file and line evidence and posts an approve, request-changes or comment
review. Its pipeline template carries a manual placeholder node executed by the
onboarding job runtime (`backend/src/farna/core/onboarding_jobs/review_pr_runtime.py`)
from the pipeline executor rather than an agent node. It requires pull-request
review permission only (no code write, branch push, issue mutation or merge). A
forge without review posting is refused with a typed capability error; Azure
Repos is not listed for this entry. A retry does not post a duplicate review,
and a review that fails to post is preserved as generated-but-not-posted
evidence. The runtime and executor wiring are exercised by
`backend/tests/unit/core/onboarding_jobs/test_review_pr_runtime.py` and
`backend/tests/unit/core/onboarding_jobs/test_review_pr_dispatch.py`.
