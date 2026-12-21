"""Architecture tests: workflow-structure invariants for the autonomous PR
lifecycle (FAR-1843, FAR-1939, FAR-1940, FAR-2001).

CI never exercises ``.github/workflows/`` itself, so structural drift in the
wiring is invisible to every other suite. These tests pin the load-bearing
invariants of the PR-reviewer / Branch-Fixer / merge-queue triangle:

- **Reviewer dispatch decoupling** — the PR-reviewer webhook dispatch lives in
  ``pr-review.yml`` (driven by a ``workflow_run`` completion trigger), NOT as a
  job inside ``ci.yml``. When the dispatch lived inside ``CI: Fast Validation``
  (job ``notify-pr-review``), a dispatch outage (e.g. an app HTTP 429) marked
  the whole CI run failed, which the merge-queue CI gate could not distinguish
  from a product-CI failure — blocking every merge while red CI fanned Branch
  Fixer runs into the org sandbox cap, starving the reviewer itself
  (self-amplifying outage, 2026-10-15). Re-coupling the dispatch into
  ``ci.yml`` reintroduces that failure mode; this test fails if it returns.
- **Reviewer dispatch is independent of CI colour** — the ``pr-review.yml`` job
  gate must never require a ``success`` product-CI conclusion. Review is a
  quality gate over the diff: a red-CI PR is reviewed while the Branch Fixer
  fixes its checks concurrently, and the reviewer reports the failing checks in
  its body instead of mirroring CI into a second CHANGES_REQUESTED. Only a
  ``cancelled`` (superseded) run may be skipped.
- **Merge-queue CI gate is product-CI-only** — every per-branch CI gate in
  ``merge-queue.yml`` must query only the product-CI workflow
  (``CI: Fast Validation``), never the review workflow, so a review-dispatch
  outage can never block merges again.
- **An undelivered Branch Fixer notification is never silent** — every webhook
  POST in ``merge-queue.yml`` must name the affected PR(s) and comment on them
  when the dispatch ultimately fails (FAR-1939).
- **A saturated Branch Fixer trigger is retried, never terminally dropped** —
  both ``ci.yml`` notify steps share one byte-identical retry policy that
  classifies HTTP 429 as capacity saturation, honours ``Retry-After``, is
  bounded by a wall-clock budget, and leaves a durable signal when it gives up
  (2026-10-20).
- **The git credential is configured exactly once** — one mechanism
  (``url.<base>.insteadOf``), never a second ``http.<url>.extraheader``
  Authorization header, or pushes are rejected with a duplicate header
  (FAR-1940).
- **The validated train is the tree that lands** — the merge train's base SHA is
  recorded at build time and re-checked before merging (a moved ``main`` refuses
  the train without merging anything), and the landed ``main`` tree is proven
  equal to the validated train tree, certified with a ``merge-train/validated``
  status, before any deploy is auto-dispatched (FAR-2915).
- **A notification cannot be silently unpostable** — across ``ci.yml``,
  ``merge-queue.yml`` and ``pr-conflict-reconcile.yml``, a repo-context
  notification (``gh pr comment`` / ``gh pr edit`` / a repo-scoped ``gh api``)
  in a job with no checkout, a no-op ``||`` fallback attached to it, or a
  notification step whose failure cannot fail the job, is a hard failure
  (FAR-2001).
- **Every product job reaches every notifier** — each notifier's ``needs:`` list
  must name every product job (every job except the notifiers themselves), so a
  failing job is never invisible to the Branch Fixer guard
  (FAR-2308). The few genuine per-notifier exceptions are an explicit,
  verified allowlist.
- **A from-zero deploy creates the worker first** — both deploy legs must
  pre-create the worker process group when the app has zero app/worker
  machines, before the main ``fly deploy`` whose ``/healthz/ready`` gate would
  otherwise time out waiting for a worker that never gets created
  (FAR-2656).

Every lens reports actionable diagnostics instead of a bare failure, mirroring
the sibling architecture tests.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import NamedTuple

import yaml

from tests.architecture._ci_gate_pins import (
    NOOP_FALLBACK,
    continue_on_error_enabled,
    gate_step_violations,
    shell_statements,
)

BACKEND = Path(__file__).resolve().parent.parent.parent
REPO = BACKEND.parent
WORKFLOWS = REPO / ".github" / "workflows"

CI_YML = WORKFLOWS / "ci.yml"
PR_REVIEW_YML = WORKFLOWS / "pr-review.yml"
MERGE_QUEUE_YML = WORKFLOWS / "merge-queue.yml"
PR_CONFLICT_YML = WORKFLOWS / "pr-conflict-reconcile.yml"
MERGE_TRAIN_ADMIT_PY = REPO / ".github" / "scripts" / "merge_train_admit.py"
MERGE_TRAIN_ELIGIBILITY_PY = REPO / ".github" / "scripts" / "merge_train_eligibility.py"
MERGE_TRAIN_BUILD_PY = REPO / ".github" / "scripts" / "merge_train_build.py"
PROMOTION_MODULE = REPO / ".github" / "scripts" / "batch_promotion.py"
PROMOTION_COMMAND = ".github/scripts/batch_promotion.py promote"
TRANSFER_COMMAND = ".github/scripts/batch_promotion.py transfer"


def _promotion_source() -> str:
    return _code(PROMOTION_MODULE.read_text(encoding="utf-8"))


def _promotion_function_source(function_name: str, next_marker: str) -> str:
    raw = PROMOTION_MODULE.read_text(encoding="utf-8")
    start = raw.index(f"def {function_name}(")
    end = raw.index(next_marker, start)
    return _code(raw[start:end])


def _promote_and_merge_source() -> str:
    """The promotion entrypoint plus the helper it delegates the post-gate merge to.

    ``promote_batch`` keeps the approval/head/status gates and delegates the
    post-verdict mergeability poll and one protected merge call to
    ``_execute_promotion_merge``; the landing-integrity contracts span both.
    """
    return _promotion_function_source("promote_batch", "def _add_state_args(") + _promotion_function_source("_execute_promotion_merge", "def promote_batch(")


#: The product-CI workflow's display name — the only workflow the merge
#: queue's per-branch CI gate may consult.
PRODUCT_CI_WORKFLOW_NAME = "CI: Fast Validation"

#: ``gh run list --workflow`` / ``gh workflow run`` values that are legitimate
#: inside merge-queue.yml. Anything else (in particular the PR-reviewer
#: workflow) must never be consulted as a merge gate.
ALLOWED_MERGE_QUEUE_WORKFLOW_REFS = frozenset(
    {
        PRODUCT_CI_WORKFLOW_NAME,
        "ci.yml",  # filename form of the same product-CI workflow
        "deploy.yml",  # post-merge dispatch, never a merge gate
        "merge-queue.yml",  # the queue's own run bookkeeping
    }
)


def _load_yaml(path: Path) -> dict:
    assert path.exists(), f"Workflow file missing: {path}"
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"YAML root of {path.name} is not a mapping"
    return data


def _on_block(workflow: dict) -> dict:
    """Return the trigger mapping — PyYAML parses the bare key ``on`` as True."""
    on = workflow.get("on", workflow.get(True))
    assert isinstance(on, dict), "Top-level 'on' block is not a mapping"
    return on


def _job_keys(workflow: dict) -> set[str]:
    jobs = workflow.get("jobs") or {}
    return set(jobs.keys())


def _job_names(workflow: dict) -> set[str]:
    jobs = workflow.get("jobs") or {}
    return {job.get("name", "") for job in jobs.values() if isinstance(job, dict)}


def _workflow_refs(raw: str) -> list[str]:
    """All ``gh ... --workflow <ref>`` argument values in the file."""
    pattern = re.compile(r"--workflow\s+(?:\"([^\"]+)\"|'([^']+)'|(\S+))")
    return [next(group for group in match.groups() if group is not None) for match in pattern.finditer(raw)]


def _code(raw: str) -> str:
    """The file with full-line comments stripped — structure assertions key
    on live YAML/script content, never on explanatory comments (a comment may
    legitimately name the decoupled workflow while documenting the invariant)."""
    return "\n".join(line for line in raw.splitlines() if not line.lstrip().startswith("#"))


# --- D1/D5: reviewer dispatch must not live inside ci.yml -------------------


def test_ci_yml_has_no_pr_reviewer_dispatch_job() -> None:
    """``ci.yml`` must not re-couple the PR-reviewer dispatch.

    FAR-1843: job ``notify-pr-review`` (name "Trigger PR Reviewer") lived in
    ``CI: Fast Validation`` with ``always()`` + ``needs:`` every failing-capable
    job, so a webhook dispatch failure (HTTP 429 backpressure) concluded the
    whole CI run as ``failure`` — indistinguishable from product-CI failure to
    the merge-queue gate, blocking every merge. The dispatch now lives in
    ``pr-review.yml``, driven by a ``workflow_run: completed`` trigger; a
    dispatch failure there fails only that workflow's own run."""
    raw = _code(CI_YML.read_text(encoding="utf-8"))
    wf = _load_yaml(CI_YML)
    violations: list[str] = []
    if "notify-pr-review" in _job_keys(wf):
        violations.append("  ci.yml: job key 'notify-pr-review' present — reviewer dispatch must live in pr-review.yml")
    if "Trigger PR Reviewer" in _job_names(wf):
        violations.append("  ci.yml: a job named 'Trigger PR Reviewer' present — reviewer dispatch must live in pr-review.yml")
    if "pr-review.yml" in raw:
        violations.append("  ci.yml: references pr-review.yml — ci.yml must not dispatch the reviewer workflow")
    if "FARNA_CONTROL_PR_REVIEW_WEBHOOK_URL" in raw:
        violations.append("  ci.yml: embeds the PR-review webhook secret — that dispatch belongs in pr-review.yml")
    assert not violations, "ci.yml has re-coupled the PR-reviewer dispatch into product CI (FAR-1843):\n" + "\n".join(violations)


def test_pr_review_yml_dispatches_on_product_ci_completion() -> None:
    """``pr-review.yml`` must keep a ``workflow_run`` completion trigger on the
    product-CI workflow, plus ``workflow_dispatch`` for manual re-triggers."""
    wf = _load_yaml(PR_REVIEW_YML)
    on = _on_block(wf)
    violations: list[str] = []
    if "workflow_dispatch" not in on:
        violations.append("  pr-review.yml: workflow_dispatch trigger missing (operational manual re-trigger)")
    workflow_run = on.get("workflow_run")
    if not isinstance(workflow_run, dict):
        violations.append("  pr-review.yml: workflow_run trigger missing — the reviewer is no longer driven by CI completion")
    else:
        workflows = workflow_run.get("workflows") or []
        if PRODUCT_CI_WORKFLOW_NAME not in workflows:
            violations.append(f"  pr-review.yml: workflow_run.workflows must include {PRODUCT_CI_WORKFLOW_NAME!r} (got {workflows!r})")
        types = workflow_run.get("types") or []
        if "completed" not in types:
            violations.append(f"  pr-review.yml: workflow_run.types must include 'completed' (got {types!r})")
    assert not violations, "pr-review.yml no longer dispatches on product-CI completion (FAR-1843):\n" + "\n".join(violations)


# --- Reviewer dispatch is independent of CI colour --------------------------


def _job_named(workflow: dict, name: str) -> dict:
    """The job whose ``name:`` is ``name`` (jobs are keyed by id, not by name)."""
    jobs = workflow.get("jobs") or {}
    for job in jobs.values():
        if isinstance(job, dict) and job.get("name") == name:
            return job
    raise AssertionError(f"no job named {name!r} — the job moved; update this test deliberately")


def test_pr_review_dispatches_on_red_ci_too() -> None:
    """The reviewer job gate must skip ONLY a cancelled product-CI run.

    Review is a quality gate over the diff, independent of CI colour: a red-CI
    PR is still reviewed, while the Branch Fixer fixes its checks concurrently
    (the reviewer reports the failing checks in its body rather than mirroring
    CI into a second CHANGES_REQUESTED). ``cancelled`` is the one conclusion
    that must not dispatch — that run was superseded, and the newer run for the
    same head SHA owns the dispatch. ``timed_out`` and ``action_required`` are
    FAILURE conclusions and must dispatch.

    A revert to ``== 'success'`` withholds every red-CI review again: a PR that
    never goes green would never be quality-reviewed, and the gate re-couples
    the reviewer to CI colour.
    """
    job = _job_named(_load_yaml(PR_REVIEW_YML), "Trigger Farna Control PR Review")
    condition = job.get("if")
    assert isinstance(condition, str), "pr-review.yml: the 'Trigger Farna Control PR Review' job has no scalar `if:` gate — reviewer dispatch is no longer conditioned on the product-CI conclusion"
    assert condition.strip(), "pr-review.yml: the 'Trigger Farna Control PR Review' job has a blank `if:` gate — the product-CI conclusion is no longer inspected"
    code = condition.replace('"', "'")
    violations: list[str] = []
    if "workflow_run" not in code:
        violations.append("  the job gate does not reference github.event.workflow_run — it no longer inspects the product-CI conclusion, so a cancelled (superseded) run could dispatch a review")
    if "conclusion ==" in code:
        violations.append("  the job gate compares the conclusion for EQUALITY — an inclusion list silently withholds the review from every conclusion it omits (timed_out, action_required, neutral, ...); exclude only 'cancelled'")
    if "== 'success'" in code:
        violations.append("  the job gate requires the 'success' conclusion — a red-CI PR is no longer reviewed; only 'cancelled' may be excluded")
    if "!= 'cancelled'" not in code:
        violations.append("  the job gate does not exclude the 'cancelled' conclusion — a superseded product-CI run would dispatch a review for a head SHA the newer run owns")
    assert not violations, "pr-review.yml no longer dispatches the reviewer for a red (but completed) product-CI run:\n" + "\n".join(violations)


# --- FAR-2111: the review STARTS when the PR is ready, not when CI finishes --
#
# 2026-10-23/24: `Test (Backend)` inside "CI: Fast Validation" measured 48-53
# min (PR #2153 52m36s, PR #2246 48m), and the reviewer was dispatched ONLY on
# that workflow's completion. PR #2246 opened 18:55, CI completed ~19:53, the
# review arrived 20:00 — 67 min in which nothing about the PR changed — and the
# merge queue idled at APPROVED_COUNT=0. Review is a quality gate independent of
# CI colour (the workflow header), so gating its START on CI completion is
# stricter than the stated design.
#
# The early trigger is only half the change: every gate that the CI-completion
# path applies must also hold on the early path. The tests below pin the trigger
# AND those gates, because the naive "just add the trigger" edit bypasses the
# manual-delivery gate (it lived inside the workflow_run branch only).

#: The early dispatch's ``workflow_run`` activity type — ``in_progress`` is
#: product CI STARTING (~seconds after the PR opens), which starts the review in
#: parallel with the ~50-min run instead of behind it. ``completed`` keeps the
#: post-CI dispatch. NOT ``pull_request_target``/``pull_request``: those are PR
#: events whose check runs land on the PR head (``pull_request``) or never
#: started at all (``pull_request_target`` — FAR-3067: a zero-second
#: ``startup_failure`` on every PR). ``workflow_run`` is a proven start and
#: keeps checks on the default branch SHA.
EARLY_WORKFLOW_RUN_ACTION = "in_progress"
POST_CI_WORKFLOW_RUN_ACTION = "completed"


def _trigger_block() -> dict:
    """The workflow's ``on:`` mapping (PyYAML parses the bare key ``on`` as True)."""
    return _on_block(_load_yaml(PR_REVIEW_YML))


def _job_steps(job_name: str) -> list[dict]:
    job = _job_named(_load_yaml(PR_REVIEW_YML), job_name)
    steps = job.get("steps") or []
    assert isinstance(steps, list), f"pr-review.yml: job {job_name!r} steps are not a list"
    return [step for step in steps if isinstance(step, dict)]


def _step(job_name: str, step_name: str) -> dict:
    matches = [step for step in _job_steps(job_name) if step.get("name") == step_name]
    assert len(matches) == 1, f"pr-review.yml: expected exactly one {step_name!r} step in job {job_name!r}, found {len(matches)} — the gate moved; update this test deliberately"
    return matches[0]


def _unquoted(line: str) -> str:
    """``line`` with the contents of every quoted string removed.

    Shell keywords are matched only where the shell would see them, so a notice
    message containing the word "if" cannot fake an extra nesting level.
    """
    out: list[str] = []
    quote = ""
    for char in line:
        if quote:
            if char == quote:
                quote = ""
            continue
        if char in ("'", '"'):
            quote = char
            continue
        out.append(char)
    return "".join(out)


def _top_level_block_end(lines: list[str], start: int) -> int:
    """Index of the ``fi`` that closes the ``if`` opened at ``lines[start]``.

    ``elif`` neither opens nor closes a level (it swaps arms of the same ``if``),
    so only ``if`` and ``fi`` tokens move the counter. Quoted-string contents are
    blanked first, so a notice message containing the word "if" cannot fake an
    extra nesting level.
    """
    depth = 0
    for index in range(start, len(lines)):
        code = _unquoted(lines[index]).strip()
        if not code or code.startswith("#"):
            continue
        for token in re.split(r"[\s;()]+", code):
            if token == "if":
                depth += 1
            elif token == "fi":
                depth -= 1
                if depth == 0:
                    return index
    raise AssertionError("pr-review.yml: the event-dispatch `if` in 'Set PR details' is unterminated — cannot locate the block end")


def test_pr_review_yml_dispatches_the_review_when_the_pr_is_ready() -> None:
    """A PR must be reviewed without waiting ~50 min for product CI to COMPLETE.

    The early dispatch is a ``workflow_run`` on ``in_progress``: the product-CI
    run starts within seconds of the PR opening, so the review starts then, in
    parallel with the ~50-minute CI run — not behind it (#2246 opened 18:55,
    reviewed 20:00). ``completed`` keeps the post-CI dispatch for a PR whose
    early run was skipped (e.g. a draft); the head-SHA dedup coalesces the two.

    FAR-3067: this is deliberately NOT ``pull_request_target`` (or
    ``pull_request``). The old ``pull_request_target`` early trigger never
    started — every PR got a zero-second ``startup_failure`` on it — while
    ``workflow_run`` does start. Dropping ``in_progress`` (so the review waits
    for completion again) or reintroducing a PR-event trigger fails here.
    """
    on = _trigger_block()
    product_ci = on.get("workflow_run")
    assert isinstance(product_ci, dict), "pr-review.yml: no `workflow_run` trigger — the review would only run on manual dispatch; the early dispatch is gone"
    violations: list[str] = []
    workflows = product_ci.get("workflows") or []
    if PRODUCT_CI_WORKFLOW_NAME not in workflows:
        violations.append(f"  workflow_run.workflows must include {PRODUCT_CI_WORKFLOW_NAME!r} (got {workflows!r}) — the early dispatch is not driven by product CI starting")
    types = product_ci.get("types") or []
    if EARLY_WORKFLOW_RUN_ACTION not in types:
        violations.append(
            f"  workflow_run.types must include {EARLY_WORKFLOW_RUN_ACTION!r} (got {types!r}) — without it the review waits the whole ~50-min product-CI run (Test (Backend) alone is 48-53 min), so every PR waits an hour before it can be approved and the merge queue idles at APPROVED_COUNT=0"
        )
    if POST_CI_WORKFLOW_RUN_ACTION not in types:
        violations.append(f"  workflow_run.types must include {POST_CI_WORKFLOW_RUN_ACTION!r} (got {types!r}) — the post-CI dispatch for a PR whose early run was skipped (a draft) is lost")
    for plain in ("pull_request", "pull_request_target"):
        if plain in on:
            violations.append(f"  a `{plain}` trigger is present — the early path must be the `workflow_run` on {EARLY_WORKFLOW_RUN_ACTION!r}, which is proven to START and keeps checks off the PR head (FAR-3067)")
    assert not violations, "pr-review.yml no longer reviews a PR without waiting for product-CI completion (FAR-2111/FAR-3067):\n" + "\n".join(violations)


def test_pr_review_early_trigger_keeps_its_checks_off_the_pr_head() -> None:
    """The early dispatch must not attach a check run to the PR head.

    A ``pull_request``-triggered workflow attaches its check run to the PR HEAD.
    The app-leg merge queue requires EVERY check run on a PR's head SHA to be
    ``completed``/``success`` (``dogfood/pipeline-scripts/merge-queue.py``
    ``checks_pass``), so a failed review dispatch would then block that PR's
    merge — the exact FAR-1843 regression the decoupling exists to prevent
    ("a review-dispatch outage can never block merges").

    Both the early (``in_progress``) and post-CI (``completed``) paths are
    ``workflow_run``, whose check runs attach to the DEFAULT branch SHA, so the
    PR's own checks stay untouched. The gate-script checkout also checks out the
    default branch (no ``ref:`` to the PR head), so the dedup and fork gates
    always run trusted code — never the PR's own copy. A switch to
    ``pull_request`` (which attaches to the head), a reinstatement of the never-
    starting ``pull_request_target``, or a checkout of the PR head fails here.
    """
    on = _trigger_block()
    assert "pull_request" not in on, (
        "pr-review.yml: a plain `pull_request` trigger is present. Its check run lands on the PR HEAD, and "
        "the app-leg merge queue requires every head check run to be success — a failed review dispatch "
        "would block that PR's merge (FAR-1843). Use `workflow_run`: its check runs attach to the default "
        "branch SHA."
    )
    assert "pull_request_target" not in on, f"pr-review.yml: the retired `pull_request_target` trigger is back — it never started (FAR-3067: a zero-second `startup_failure` on every PR). The early path must stay on the `workflow_run` {EARLY_WORKFLOW_RUN_ACTION!r} trigger."
    assert "workflow_run" in on, "pr-review.yml: no `workflow_run` trigger — the early dispatch, and its check-runs-off-the-head property, is gone"
    checkout = _step("Trigger Farna Control PR Review", "Checkout repository (for the gate scripts)")
    ref = str((checkout.get("with") or {}).get("ref") or "")
    assert "pull_request" not in ref, "pr-review.yml: the gate-script checkout names a `pull_request` ref (the PR head). The dedup and fork gates must run trusted default-branch code, never the PR's own copy — drop `ref:` so it checks out the default branch."
    assert "head.sha" not in ref, "pr-review.yml: the gate-script checkout pins the PR head SHA. The dedup and fork gates must run trusted default-branch code, never the PR's own copy — drop `ref:` so it checks out the default branch."


def test_pr_review_manual_delivery_gate_is_not_bypassed_on_the_early_path() -> None:
    """The ``manual-delivery`` gate must apply to the early path too.

    This is the defect the naive "add the trigger" edit ships: the gate lived
    inside the ``workflow_run`` branch of ``Set PR details``, so a labelled PR a
    human is driving manually would have been auto-reviewed the moment it
    opened. The gate is now ONE shared block that runs for EVERY non-
    ``workflow_dispatch`` path; this pins that it is at the top level of the
    script (``if`` depth 0), not nested inside the per-event ``workflow_run``
    resolution block — which now serves BOTH the early ``in_progress`` and the
    post-CI ``completed`` dispatch.
    """
    step = _step("Trigger Farna Control PR Review", "Set PR details")
    run = step.get("run") or ""
    lines = run.splitlines()
    arms = [index for index, line in enumerate(lines) if "*,manual-delivery,*" in line]
    assert len(arms) == 1, f"pr-review.yml: expected exactly ONE manual-delivery case arm in 'Set PR details', found {len(arms)} — a duplicated or missing gate means the dispatch paths can diverge"
    dispatch = [index for index, line in enumerate(lines) if 'if [ "$EVENT_NAME" = "workflow_run" ]; then' in line]
    assert len(dispatch) == 1, f"pr-review.yml: expected one per-event (`workflow_run`) PR resolution block in 'Set PR details', found {len(dispatch)} — the resolution must be a single shared block the gate sits after"
    block_end = _top_level_block_end(lines, dispatch[0])
    assert arms[0] > block_end, (
        f"pr-review.yml: the manual-delivery gate runs INSIDE the per-event `workflow_run` dispatch block (it ends at line {block_end + 1} of the script) — it is therefore restricted to one path, so a labelled PR is auto-reviewed on the other. Move the gate after the block so every path shares it."
    )
    assert 'if [ "$EVENT_NAME" != "workflow_dispatch" ]' in run, 'pr-review.yml: the manual-delivery gate must be guarded by `!= "workflow_dispatch"` so it covers the early `in_progress` AND the `completed` paths while a manual operator re-trigger still bypasses it'


def test_pr_review_fork_gate_is_not_bypassed_on_the_early_path() -> None:
    """The same-repo author gate must run on the early path as well.

    A fork / external-author PR is never auto-reviewed (FAR-264): its review
    needs a human path, and under the early trigger secrets are in scope before
    the gate runs, so a bypass would dispatch a review for an untrusted PR. The
    gate's ``if:`` must therefore stay event-agnostic (``ready`` only), and the
    checkout that provides the versioned guard script must not be event-gated.
    """
    step = _step("Trigger Farna Control PR Review", "Same-repo author gate (FAR-264)")
    condition = str(step.get("if") or "")
    assert "github.event_name" not in condition, "pr-review.yml: the same-repo author gate is restricted by event name — the early path would dispatch a review for a fork / external-author PR (FAR-264)"
    assert "same-repo-author-guard.py" in (step.get("run") or ""), "pr-review.yml: the same-repo author gate no longer calls the shared versioned guard script"
    checkout = _step("Trigger Farna Control PR Review", "Checkout repository (for the gate scripts)")
    assert "github.event_name" not in str(checkout.get("if") or ""), "pr-review.yml: the gate-script checkout is event-gated — the dedup and fork gates cannot run on the early path without it"


def test_pr_review_early_path_is_deduplicated_per_head_sha() -> None:
    """One review per head SHA: the early dispatch must be coalesced, not doubled.

    The CI-completion dispatch for the same head SHA arrives ~50 min after the
    early one. Two mechanical layers coalesce it (the app-side prior-review skip
    is a third backstop, but it is timestamp-based by design — see the reviewer
    prompt): (1) the ``workflow_run`` path's superseded-run guard, and (2) the
    head-SHA dedup step. The dedup must therefore run on BOTH paths — a gate
    expressed as ``== 'workflow_run'`` leaves the early path undeduplicated, so a
    draft marked ready (or a second ``ready_for_review`` on an unchanged head)
    would review the same SHA twice.
    """
    step = _step("Trigger Farna Control PR Review", "Skip when head already reviewed (dedup)")
    condition = str(step.get("if") or "")
    violations: list[str] = []
    if "workflow_dispatch" not in condition:
        violations.append("  the dedup gate no longer names workflow_dispatch — a manual operator re-trigger must stay explicit and bypass dedup, as it always has")
    if "== 'workflow_run'" in condition:
        violations.append("  the dedup gate is still restricted to workflow_run — the early dispatch is never coalesced, so the same head SHA can be reviewed twice (e.g. a draft marked ready after its completion review, or a repeated ready_for_review)")
    if "steps.pr-details.outputs.ready == 'true'" not in condition:
        violations.append("  the dedup gate no longer requires a resolved PR (ready == 'true')")
    if "pr-review-dedup.py" not in (step.get("run") or ""):
        violations.append("  the dedup step no longer calls the versioned .github/scripts/pr-review-dedup.py")
    assert not violations, "pr-review.yml cannot guarantee one review per head SHA (FAR-2111):\n" + "\n".join(violations)


def test_ci_yml_dispatches_no_reviewer_webhook() -> None:
    """``ci.yml`` must not merely rename the job — the reviewer webhook body
    (payload construction or HMAC signing against the review secret) must be
    gone from product CI too."""
    raw = _code(CI_YML.read_text(encoding="utf-8"))
    # The secret name is FARNA_CONTROL_PR_REVIEW_WEBHOOK_SECRET.
    assert "FARNA_CONTROL_PR_REVIEW_WEBHOOK_SECRET" not in raw, "ci.yml signs PR-review webhooks (FARNA_CONTROL_PR_REVIEW_WEBHOOK_SECRET) — reviewer dispatch must live only in pr-review.yml (FAR-1843)"


# --- D2/D5: merge-queue CI gate is product-CI-only -------------------------


def test_merge_queue_ci_gate_references_only_product_ci() -> None:
    """Every ``--workflow`` reference in ``merge-queue.yml`` must be a
    product-CI / queue / post-merge workflow — never the reviewer workflow.

    FAR-1843: the merge gate ``gh run list --branch ... --workflow "CI: Fast
    Validation"`` must reflect product CI alone. If the reviewer dispatch job
    is re-added to ``ci.yml`` (see the test above) or the gate is pointed at
    another workflow, a non-product failure can again block every merge."""
    raw = _code(MERGE_QUEUE_YML.read_text(encoding="utf-8"))
    violations: list[str] = []
    for ref in _workflow_refs(raw):
        if ref not in ALLOWED_MERGE_QUEUE_WORKFLOW_REFS:
            violations.append(f"  merge-queue.yml: --workflow {ref!r} is not in the allowed set {sorted(ALLOWED_MERGE_QUEUE_WORKFLOW_REFS)} — the merge gate may consult product CI only")
    if "pr-review" in raw or "Review: Farna Control Agent" in raw:
        violations.append("  merge-queue.yml: references the PR-reviewer workflow — a review outage must not gate merges")
    assert not violations, "merge-queue.yml CI gate is no longer product-CI-only (FAR-1843):\n" + "\n".join(violations)


def test_merge_train_admission_gate_uses_product_ci_name() -> None:
    """The per-branch admission gate must query the product-CI workflow by its
    display name (the stable identifier across renames of the file).

    The per-PR fast-tier gate is applied during admission, so it lives in
    ``.github/scripts/merge_train_admit.py``. The script must name the product
    CI workflow by its display name; the workflow YAML must never consult the
    PR-reviewer workflow as a gate (pinned by the test above)."""
    raw = _code(MERGE_TRAIN_ADMIT_PY.read_text(encoding="utf-8"))
    violations: list[str] = []
    if f'FAST_TIER_WORKFLOW = "{PRODUCT_CI_WORKFLOW_NAME}"' not in raw:
        violations.append(f"  merge_train_admit.py: FAST_TIER_WORKFLOW is not {PRODUCT_CI_WORKFLOW_NAME!r}")
    if "--workflow" not in raw:
        violations.append("  merge_train_admit.py: the fast-tier gate does not pass --workflow at all")
    if "FAST_TIER_WORKFLOW" not in raw.split("--workflow", 1)[-1].split("--commit", 1)[0]:
        violations.append("  merge_train_admit.py: the fast-tier `gh run list` does not query by FAST_TIER_WORKFLOW")
    assert not violations, "the merge train's admission gate no longer queries product CI by name (FAR-1843):\n" + "\n".join(violations)


def test_merge_train_admission_gate_is_pinned_to_the_pr_head_sha() -> None:
    """The per-branch product-CI query must be pinned to the PR head SHA (FAR-2341).

    Taking the latest run on the branch lets a green run for an OLDER commit
    read as green for a newer, untested one. The admission gate must filter on
    ``--commit``, request ``headSha``, and re-check the returned run's head so a
    mismatch or missing run falls into the waiting path."""
    raw = _code(MERGE_TRAIN_ADMIT_PY.read_text(encoding="utf-8"))
    violations: list[str] = []
    if '"--commit"' not in raw:
        violations.append("  merge_train_admit.py: the fast-tier gate does not pass --commit")
    if '"--commit",\n                head_sha,' not in raw:
        violations.append("  merge_train_admit.py: the fast-tier gate is not pinned to the PR head SHA")
    if "headSha" not in raw:
        violations.append("  merge_train_admit.py: the fast-tier gate does not request headSha")
    if 'r.get("headSha") == head_sha' not in raw:
        violations.append("  merge_train_admit.py: a run for an older head can still count - the returned headSha is not compared")
    assert not violations, "the merge train's admission gate is not pinned to the PR head SHA (FAR-2341):\n" + "\n".join(violations)


# --- Merge-queue concurrency serialises the WHOLE train ----------------------
#
# A merge train is a multi-JOB sequence (admit -> build -> validate -> merge),
# and job-level concurrency cannot serialise a sequence: each job releases the
# group when it finishes. So the group must be declared at WORKFLOW level.
# It must ALSO be the only place it is declared: GitHub keeps workflow-run and
# job concurrency in one shared repository-wide group namespace, so a job that
# re-declares the run's `merge-queue` group queues behind its own run and can
# never start (permanently, since cancel-in-progress is false). This test fails
# CI if the workflow-level group is missing or if any job re-declares it.


def test_merge_queue_serialises_the_whole_train_at_workflow_level() -> None:
    """The ``merge-queue`` group must be declared at WORKFLOW level ONLY.

    Only a workflow-level group spans the train's jobs (admit -> build ->
    validate -> merge); scoping it to the merging job alone leaves
    ``admit``/``build``/``validate`` unserialised, so overlapping runs build
    and validate concurrently and race for the merge lock.

    ``cancel-in-progress`` must be ``false`` so a later run never cancels an
    in-flight train. And NO job may re-declare the group: GitHub keeps
    workflow-run and job concurrency in one shared repository-wide namespace,
    so a job that repeats the run's own group queues behind its own run's
    workflow-level lock and never starts — permanently, stalling the merge
    queue.
    """
    workflow = _load_yaml(MERGE_QUEUE_YML)
    jobs = workflow.get("jobs") or {}

    violations: list[str] = []

    workflow_concurrency = workflow.get("concurrency")
    if not isinstance(workflow_concurrency, dict):
        violations.append("  merge-queue.yml: missing workflow-level `concurrency` — the merge train (admit -> build -> validate -> merge) is no longer serialised across runs, so overlapping runs build/validate concurrently and a stale train can merge after a newer one")
    else:
        if workflow_concurrency.get("group") != "merge-queue":
            violations.append(f"  merge-queue.yml: workflow-level concurrency.group must be 'merge-queue' (got {workflow_concurrency.get('group')!r})")
        if workflow_concurrency.get("cancel-in-progress") is not False:
            violations.append(f"  merge-queue.yml: workflow-level concurrency.cancel-in-progress must be false (got {workflow_concurrency.get('cancel-in-progress')!r}) — a later run must never cancel an in-flight train")

    def _merges_to_main(job: object) -> bool:
        if not isinstance(job, dict):
            return False
        return any(isinstance(step, dict) and ("gh pr merge" in (step.get("run") or "") or PROMOTION_COMMAND in (step.get("run") or "")) for step in (job.get("steps") or []))

    merging_jobs = {name: job for name, job in jobs.items() if _merges_to_main(job)}
    assert merging_jobs, "merge-queue.yml: no job runs `gh pr merge` — the merge jobs moved; update this test deliberately"

    # No job may re-declare the workflow-level group: workflow-run and job
    # concurrency share one repository-wide namespace, so a job that repeats the
    # group queues behind its own run and never starts.
    for name, job in jobs.items():
        job_concurrency = job.get("concurrency") if isinstance(job, dict) else None
        if not isinstance(job_concurrency, dict):
            continue
        job_group = job_concurrency.get("group")
        if job_group == "merge-queue":
            violations.append(f"  merge-queue.yml: jobs.{name}.concurrency.group re-declares the workflow-level group {job_group!r} — GitHub shares one concurrency namespace across workflow runs and jobs, so this job queues behind its own run and never starts")
    assert not violations, "merge-queue.yml no longer serialises the merge train on the workflow-level merge-queue group:\n" + "\n".join(violations)


# --- The queue's verdict is a required gate on every landing path -----------
#
# `merge-gate/verified` is a commit status the merge queue posts on a PR's head
# SHA immediately before it runs `gh pr merge`, and it is a REQUIRED status
# check on main. That is what makes the queue the ONLY path that can land a PR:
# a direct `gh pr merge`, or a `gh pr merge --admin` bypass by a human or an
# agent, fails the required check unless the queue posted the status. The queue
# already refuses to merge unless every check run on the PR head is completed
# and successful; this status turns that refusal into a repository-wide gate
# instead of an honour system (2026-11-26: a direct merge landed a commit with
# two failing Sonar checks while branch protection required only one review).
#
# The post is load-bearing, so three things hold structurally:
#   1. every path that runs `gh pr merge` posts it (today only the merge
#      train's `merge` job) - a new merge path without it reopens the bypass;
#   2. it is pinned to the PR head SHA the guards approved, never to main or a
#      merge commit - a status on the wrong SHA certifies nothing;
#   3. it is posted immediately before the merge, after the review-decision,
#      same-repo and SHA-pin guards, and it fails the job when the post fails -
#      an early or swallowed post either certifies an unverified PR or lets the
#      merge run without the gate.

#: The status context name a repository required check will match.
MERGE_GATE_STATUS_CONTEXT = "merge-gate/verified"

#: The status must be pinned to the RECORDED validated head (``$VALIDATED_HEAD``)
#: - the commit the train composed, which the head-pin check has just proven is
#: still the PR's head (FAR-3032). Never a freshly resolved SHA.
MERGE_GATE_STATUS_URL_FRAGMENT = "/statuses/${VALIDATED_HEAD}"

#: The only landing path this workflow owns: the merge train's `merge` job.
REQUIRED_LANDING_JOBS = frozenset({"merge"})

#: A real `gh pr merge` invocation, not a mention in a comment or an echo. The
#: command is written as `if GH_TOKEN="$MERGE_TOKEN" gh pr merge --squash ...`.
_MERGE_COMMAND_RE = re.compile(
    r"^\s*(?:if\s+)?(?:GH_TOKEN=\"[^\"]*\"\s+)?gh\s+pr\s+merge\b",
    re.MULTILINE,
)


def _landing_steps(workflow: dict) -> list[tuple[str, str, dict]]:
    """``(job_id, step_name, step)`` for every step that lands a validated batch."""
    found: list[tuple[str, str, dict]] = []
    for job_id, job in (workflow.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        for step in job.get("steps") or []:
            if not isinstance(step, dict):
                continue
            run = step.get("run") or ""
            if _MERGE_COMMAND_RE.search(run) or PROMOTION_COMMAND in run:
                found.append((job_id, step.get("name") or "<unnamed>", step))
    return found


def test_merge_queue_required_verdict_gates_every_landing_path() -> None:
    """Every landing path must be the protected batch promotion and post merge-gate/verified first.

    FAR-3472: the single landing path calls ``batch_promotion.py promote``; the
    module posts ``merge-gate/verified`` on the exact combined batch head only
    after the fresh independent approval and required checks pass and
    immediately before the one protected merge call (which carries the expected
    batch-head SHA precondition and no bypass flag). The merge job grants
    ``statuses: write`` so the verdict can be posted.
    """
    workflow = _load_yaml(MERGE_QUEUE_YML)
    landing = _landing_steps(workflow)
    assert landing, "merge-queue.yml: no step promotes/merges the validated batch - the landing paths moved; update this test deliberately"

    landing_jobs = {job_id for job_id, _name, _step in landing}
    missing_jobs = sorted(REQUIRED_LANDING_JOBS - landing_jobs)
    assert not missing_jobs, f"merge-queue.yml: the expected landing job(s) no longer land the batch: {missing_jobs}. The train's merge job is the sole merge-to-main path; if it was renamed or removed, update this test deliberately."

    jobs = workflow.get("jobs") or {}
    module = _promotion_source()
    promote = _promote_and_merge_source()
    status_call = '_post_commit_status(repo, batch_head, MERGE_GATE_CONTEXT, "success"'
    merge_call = "execute_merge(repo=repo"
    status_index = promote.find(status_call)
    merge_index = promote.find(merge_call)
    approval_index = promote.find("evaluate_independent_approval(")
    head_index = promote.find("_verify_batch_pr(")
    violations: list[str] = []
    for job_id, step_name, step in landing:
        run = step.get("run") or ""
        permissions = jobs[job_id].get("permissions")
        if not isinstance(permissions, dict) or permissions.get("statuses") != "write":
            violations.append(f"  jobs.{job_id}: lands a batch PR but does not grant `statuses: write`, so it cannot create the merge-gate/verified status")
        if PROMOTION_COMMAND not in run:
            violations.append(f"  jobs.{job_id} / {step_name!r}: lands without the protected batch promotion module - another merge path is reachable")
        if _MERGE_COMMAND_RE.search(run):
            violations.append(f"  jobs.{job_id} / {step_name!r}: runs `gh pr merge` directly instead of the protected promotion module")
        if "batch_promotion.py promote" not in run or '--batch-id "$MERGE_BATCH_ID"' not in run:
            violations.append(f"  jobs.{job_id} / {step_name!r}: does not invoke batch_promotion.py promote with the durable batch id")
    if status_index == -1:
        violations.append("  batch_promotion.py: promote does not post merge-gate/verified on the exact batch head")
    if merge_index == -1:
        violations.append("  batch_promotion.py: promote has no protected merge call")
    if status_index != -1 and merge_index != -1 and status_index > merge_index:
        violations.append("  batch_promotion.py: merge-gate/verified is posted after the merge call - the status must gate the merge")
    if approval_index == -1 or (status_index != -1 and approval_index > status_index):
        violations.append("  batch_promotion.py: merge-gate/verified is posted before the independent approval gate")
    if head_index == -1 or (status_index != -1 and head_index > status_index):
        violations.append("  batch_promotion.py: merge-gate/verified is posted before the batch-head verification")
    if "repos/{repo}/statuses/{sha}" not in module:
        violations.append("  batch_promotion.py: merge-gate/verified is not posted through the exact-SHA status endpoint")
    if "Merge queue refused promotion" not in module:
        violations.append("  batch_promotion.py: a failed post-gate check does not clear the gate fail-closed")
    if "--match-head-commit" not in module:
        violations.append("  batch_promotion.py: the merge call carries no expected-head SHA precondition")
    if "--admin" in module:
        violations.append("  batch_promotion.py: contains an administrator bypass flag")
    assert not violations, "merge-queue.yml no longer makes its own verification a required gate on every landing path:\n" + "\n".join(violations)


def test_merge_gate_status_is_never_posted_outside_a_landing_step() -> None:
    """The status is posted only at the point of no return.

    A post anywhere earlier than the landing step would certify a PR that has
    not yet passed the merge-time guards (review decision, same-repo author,
    SHA-pin, and - on the train path - a successful build+validate job).
    """
    workflow = _load_yaml(MERGE_QUEUE_YML)
    strays: list[str] = []
    for job_id, job in (workflow.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        for step in job.get("steps") or []:
            if not isinstance(step, dict):
                continue
            run = step.get("run") or ""
            if MERGE_GATE_STATUS_CONTEXT in run and not _MERGE_COMMAND_RE.search(run):
                strays.append(f"{job_id} / {step.get('name') or '<unnamed>'}")
    assert not strays, "merge-queue.yml references merge-gate/verified in a step that does not merge - it must be posted only immediately before `gh pr merge`:\n  " + "\n  ".join(strays)


# --- Admission only collects PRs that target main --------------------------


def test_merge_train_admission_collects_only_prs_targeting_main() -> None:
    """A stacked PR must never enter the train.

    The train squash-merges each admitted PR's head onto a branch cut from
    main. A stacked PR (its base is another, still-unmerged feature branch)
    carries that whole base branch in its head, which conflicts with whatever
    main has taken since the base was cut. 2026-10-20: PR #2029 (stacked on
    unmerged #2017) was approved and GREEN, was collected, conflicted on
    ``classify.py`` / ``trigger-engine.md`` / ``manifest.yaml``, and failed
    every pass, starving the queue of all merges. It becomes eligible only when
    its base lands and it is retargeted to main.
    """
    raw = _code(MERGE_TRAIN_ADMIT_PY.read_text(encoding="utf-8"))
    violations: list[str] = []
    if "baseRefName" not in raw:
        violations.append("  merge_train_admit.py does not request `baseRefName` — it cannot filter stacked PRs")
    if 'pr.get("baseRefName") != "main"' not in raw:
        violations.append("  merge_train_admit.py has no gate that rejects a PR whose base branch is not main")
    if '"skip"' not in raw:
        violations.append("  merge_train_admit.py does not skip a non-main PR (it would still be admitted)")
    assert not violations, "the merge train can admit a stacked PR and deadlock every pass on its base-branch conflict:\n" + "\n".join(violations)


# --- FAR-1939: an undelivered Branch Fixer notification is never silent -----

#: The shared-policy invocation every Branch Fixer webhook POST funnels
#: through. Both triage steps (excluded PRs, build/validation failure) dispatch
#: with exactly this call.
BRANCH_FIXER_POST = "bash scripts/dispatch_with_retry.sh"


def _train_steps(workflow: dict) -> list[dict]:
    """Every step across the train's jobs (admit -> build -> validate -> merge)."""
    steps: list[dict] = []
    for job in (workflow.get("jobs") or {}).values():
        if isinstance(job, dict):
            steps.extend(step for step in job.get("steps") or [] if isinstance(step, dict))
    assert steps, "merge-queue.yml: the merge train declares no steps"
    return steps


def _failure_branch(run: str) -> str:
    """Text after the LAST ``else`` in a run block — a step's failure arm."""
    return run.rsplit("else", 1)[-1]


def test_merge_queue_branch_fixer_dispatch_failures_are_attributable() -> None:
    """An undelivered Branch Fixer notification must be attributable and durable.

    FAR-1939: on 2026-10-13 (run ``39026353546``) every retry of the
    merge-conflict webhook POST failed with HTTP 429 ("Concurrent run limit of 5
    reached"). The only trace was an ``::error::`` line inside an
    already-failing run's log, so PR #1925 sat conflicted with nothing on the PR
    (or anywhere durable) saying the Branch Fixer had never been asked to
    reconcile it.

    The train's two triage steps own this contract now. Each labels and
    comments every affected PR first, then dispatches the fixer through the
    shared retry script; when the dispatch is undelivered the failure arm must
    warn loudly and name the durable PR comments that remain the signal, and it
    must NOT fail the pass for a notification-only failure (a dispatch failure
    must never discard a train that already landed PRs).
    """
    steps = _train_steps(_load_yaml(MERGE_QUEUE_YML))
    posting = [step for step in steps if BRANCH_FIXER_POST in (step.get("run") or "")]
    assert len(posting) >= 2, f"merge-queue.yml: expected the two shared-script triage steps (excluded PRs, build/validation failure); found {len(posting)} — the notification surface moved; update this test deliberately"
    violations: list[str] = []
    for step in posting:
        name = step.get("name", "<unnamed>")
        env = step.get("env") or {}
        run = step.get("run") or ""
        arm = _failure_branch(run)
        if "GH_TOKEN" not in env:
            violations.append(f"  {name!r}: env has no GH_TOKEN — the durable `gh pr comment` cannot authenticate")
        if 'gh pr comment "$NUM"' not in run:
            violations.append(f'  {name!r}: no `gh pr comment "$NUM"` — an undelivered notification leaves no durable signal on the PR')
        attributed = [line.strip() for line in arm.splitlines() if "::warning::" in line or "::error::" in line]
        if not attributed:
            violations.append(f"  {name!r}: the dispatch failure arm has no ::warning::/::error:: annotation")
        if not any("durable" in line.lower() for line in attributed):
            violations.append(f"  {name!r}: the dispatch failure arm does not name the durable PR comments as the remaining signal")
        if "exit 1" in arm:
            violations.append(f"  {name!r}: the dispatch failure arm fails the pass - a notification failure must not discard a train that already landed PRs")
    assert not violations, "merge-queue.yml Branch Fixer notifications can be dropped silently (FAR-1939):\n" + "\n".join(violations)


# --- FAR-1940: the git credential is configured exactly once ----------------

#: The two credential mechanisms that must never coexist: the env-driven
#: ``url.<base>.insteadOf`` rewrite (token in the remote URL) and a persisted
#: ``http.<url>.extraheader`` Authorization header.
CREDENTIAL_MECHANISMS = ("insteadOf", "extraheader")

#: The push that puts the train branch on origin. It carries the admitted PRs'
#: merged content, which may include ``.github/workflows/*`` changes, so it must
#: use the workflows-scoped PAT.
BRANCH_PUSH_FRAGMENT = 'git push origin "${{ steps.build.outputs.branch_ref }}:'


def test_merge_queue_configures_the_git_credential_exactly_once() -> None:
    """One credential mechanism, or GitHub rejects the push outright.

    FAR-1940: ``merge-queue.yml`` configured the same PAT twice — the
    ``GIT_CONFIG`` ``insteadOf`` rewrite (token embedded in the push URL) AND a
    persisted ``http.https://github.com/.extraheader`` Authorization header.
    Git then sent two Authorization headers and GitHub's receive-pack rejected
    the push with ``remote: Duplicate header: "Authorization"`` (2026-10-13,
    run ``39026353546``), which is why neither branch push could complete. The
    surviving mechanism is the ``insteadOf`` rewrite.
    """
    raw = _code(MERGE_QUEUE_YML.read_text(encoding="utf-8"))
    workflow = _load_yaml(MERGE_QUEUE_YML)
    steps = _train_steps(workflow)
    violations: list[str] = []

    present = [name for name in CREDENTIAL_MECHANISMS if name in raw]
    if len(present) != 1:
        violations.append(f"  merge-queue.yml: expected exactly ONE git-credential mechanism, found {present} — two mechanisms put two Authorization headers on the push (FAR-1940)")
    if "extraheader" in present:
        violations.append("  merge-queue.yml: the eliminated http.<url>.extraheader Authorization header is back; keep the url.<base>.insteadOf rewrite only (FAR-1940)")

    env = workflow.get("env") or {}
    if "insteadOf" in present and str(env.get("GIT_CONFIG_COUNT", "")) != "1":
        violations.append(f"  merge-queue.yml: workflow-level GIT_CONFIG_COUNT must inject exactly one url rewrite (got {env.get('GIT_CONFIG_COUNT')!r}) — a second entry is a second credential mechanism")

    checkouts = [step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@")]
    if not checkouts:
        violations.append("  merge-queue.yml: the merge train has no actions/checkout step")
    for step in checkouts:
        if (step.get("with") or {}).get("persist-credentials") is not False:
            violations.append("  merge-queue.yml: actions/checkout must set `persist-credentials: false` — otherwise it re-persists an http.extraheader Authorization header and the duplicate returns (FAR-1940)")

    pushes = [step for step in steps if BRANCH_PUSH_FRAGMENT in (step.get("run") or "")]
    assert len(pushes) >= 1, f"merge-queue.yml: expected the train branch push; found {len(pushes)} — the push surface moved; update this test deliberately"
    for step in pushes:
        name = step.get("name", "<unnamed>")
        step_env = step.get("env") or {}
        key0 = str(step_env.get("GIT_CONFIG_KEY_0", ""))
        if "FARNA_CONTROL_REVIEWBOT_TOKEN" not in key0 or "insteadOf" not in key0:
            violations.append(f"  {name!r}: does not route the push through the single insteadOf rewrite carrying secrets.FARNA_CONTROL_REVIEWBOT_TOKEN — a branch containing .github/workflows/* needs the workflows-scoped PAT (FAR-1940)")
        if "|| true" in (step.get("run") or "") or "|| :" in (step.get("run") or ""):
            violations.append(f"  {name!r}: the push failure is swallowed - a silently-swallowed push failure is exactly how the duplicate-header breakage hid (FAR-1940)")

    assert not violations, "merge-queue.yml no longer configures the git credential exactly once (FAR-1940):\n" + "\n".join(violations)


# --- FAR-2915: the validated train is the tree that lands -------------------
#
# The train branch is validated as ONE composed tree, then each admitted PR is
# squash-merged onto main individually. Nothing structurally tied those two
# trees together, so a main advance during validation, a differently resolved
# squash merge, or a PR skipped in the merge loop could land a tree that was
# never validated. Two steps close the gap:
#   * "Refuse to merge a stale train" runs BEFORE the merge: it compares the
#     recorded base_sha with a freshly fetched origin/main and refuses the train
#     without merging anything when main moved (the PRs are not at fault).
#   * "Verify the landed tree ..." runs AFTER the merge: it requires every
#     validated PR to have landed, compares origin/main^{tree} with the train
#     branch's tree, and posts a `merge-train/validated` status on the landed
#     main SHA so the landing is certified, not assumed.
# The deploy dispatch is gated on that certification; main CI is not (a landing
# that cannot be certified must still be built).

STALE_TRAIN_STEP_NAME = "Refuse to merge a stale train (main moved since build)"
TREE_PROOF_STEP_NAME = "Verify the landed tree matches the validated train tree"
MERGE_STEP_NAME = "Promote the validated batch via protected batch promotion"
TRANSFER_STEP_NAME = "Record authority transfer for the validated batch"
TRAIN_VALIDATED_STATUS_CONTEXT = "merge-train/validated"


def _merge_job_steps() -> list[dict]:
    """Every step of the train's `merge` job, in declaration order."""
    workflow = _load_yaml(MERGE_QUEUE_YML)
    job = (workflow.get("jobs") or {}).get("merge")
    assert isinstance(job, dict), "merge-queue.yml: no `merge` job — the train's landing jobs moved; update this test deliberately"
    steps = [step for step in job.get("steps") or [] if isinstance(step, dict)]
    assert steps, "merge-queue.yml: the `merge` job declares no steps"
    return steps


def _merge_step_index(steps: list[dict], name: str) -> int:
    for index, step in enumerate(steps):
        if step.get("name") == name:
            return index
    raise AssertionError(f"merge-queue.yml: no step named {name!r} — it moved or was removed; update this test deliberately")


def _merge_step_named(steps: list[dict], name: str) -> dict:
    return steps[_merge_step_index(steps, name)]


def test_landing_integrity_stale_train_guard_precedes_the_merge() -> None:
    """A train whose base moved during validation must be refused, not merged.

    The train branch is cut from origin/main at build time. If main advances
    while the train validates, the individual squash merges compose onto a
    different base than the one that was validated. The guard fails closed
    (no merge), records stale=true, tells every admitted PR it stays open and is
    not at fault, and must NOT apply the merge-queue-failed failed-revision hold label.
    """
    steps = _merge_job_steps()
    stale = _merge_step_named(steps, STALE_TRAIN_STEP_NAME)
    merge_index = _merge_step_index(steps, MERGE_STEP_NAME)
    stale_index = _merge_step_index(steps, STALE_TRAIN_STEP_NAME)

    assert stale_index < merge_index, "merge-queue.yml: the stale-train guard runs after the merge step — a stale train could merge before the base is re-checked"

    run = stale.get("run") or ""
    condition = stale.get("if") or ""
    violations: list[str] = []
    if stale.get("id") != "stale_train":
        violations.append(f"  {STALE_TRAIN_STEP_NAME!r}: id is {stale.get('id')!r}, expected 'stale_train'")
    if "needs.build.result == 'success'" not in condition or "needs.validate.result == 'success'" not in condition:
        violations.append(f"  {STALE_TRAIN_STEP_NAME!r}: `if:` does not gate on build+validate success ({condition!r})")
    if ".base_sha" not in run:
        violations.append(f"  {STALE_TRAIN_STEP_NAME!r}: does not read the recorded base_sha from train-state")
    if "git fetch --no-tags origin main" not in run:
        violations.append(f"  {STALE_TRAIN_STEP_NAME!r}: does not re-fetch origin/main before comparing")
    if "git rev-parse origin/main" not in run:
        violations.append(f"  {STALE_TRAIN_STEP_NAME!r}: does not resolve the live origin/main SHA")
    if "stale=true" not in run or "stale=false" not in run:
        violations.append(f"  {STALE_TRAIN_STEP_NAME!r}: does not set stale=true on refusal and stale=false on success")
    if "::error::" not in run:
        violations.append(f"  {STALE_TRAIN_STEP_NAME!r}: a refusal does not emit an ::error:: annotation")
    if 'gh pr comment "$NUM"' not in run:
        violations.append(f"  {STALE_TRAIN_STEP_NAME!r}: does not comment on the admitted PRs when the train is discarded")
    if "merge-queue-failed" in run:
        violations.append(f"  {STALE_TRAIN_STEP_NAME!r}: applies the merge-queue-failed label — the PR is not at fault and must not be held as a failed revision")
    assert not violations, "merge-queue.yml can merge a train whose base moved since build (FAR-2915):\n" + "\n".join(violations)


def test_landing_integrity_merge_chain_is_gated_on_the_stale_train_guard() -> None:
    """Neither the freeze re-check nor the merge may run for a stale train."""
    steps = _merge_job_steps()
    merge_condition = _merge_step_named(steps, MERGE_STEP_NAME).get("if") or ""
    toctou = _merge_step_named(steps, "Re-verify freeze before merging (TOCTOU guard)")
    toctou_condition = toctou.get("if") or ""
    violations: list[str] = []
    for label, condition in ((MERGE_STEP_NAME, merge_condition), ("Re-verify freeze before merging (TOCTOU guard)", toctou_condition)):
        if "steps.stale_train.outputs.stale != 'true'" not in condition:
            violations.append(f"  {label!r}: `if:` is not gated on steps.stale_train.outputs.stale != 'true' ({condition!r})")
    assert not violations, "the merge chain is not gated on the stale-train guard (FAR-2915):\n" + "\n".join(violations)


def test_landing_integrity_polls_mergeability_between_verdict_and_merge() -> None:
    """The mergeability race poll sits between the verdict and the merge (FAR-2943, FAR-3472).

    GitHub recomputes a PR's mergeability asynchronously, so a
    `merge-gate/verified` status posted immediately before the merge can be
    invisible to the very next call: the merge then fails with "the base branch
    policy prohibits the merge" for a PR that is in fact mergeable (observed on
    #3732, which merged unchanged on the next cycle). The protected promotion
    module therefore posts merge-gate/verified on the exact batch head, polls
    mergeability between the verdict and the one merge call (bounded retry with
    back-off), and fails closed on a conflict or uncertain mergeability -
    unknown state never merges.
    """
    promote = _promote_and_merge_source()
    poller = _promotion_function_source("_observe_mergeability", "def _post_commit_status(")
    status_index = promote.find('_post_commit_status(repo, batch_head, MERGE_GATE_CONTEXT, "success"')
    poll_index = promote.find("_observe_mergeability(repo, batch_pr)")
    merge_index = promote.find("execute_merge(repo=repo")
    violations: list[str] = []
    if status_index == -1:
        violations.append("  batch_promotion.py/promote: does not post merge-gate/verified on the exact batch head")
    if poll_index == -1:
        violations.append("  batch_promotion.py/promote: does not poll mergeability before the merge")
    if merge_index == -1:
        violations.append("  batch_promotion.py/promote: has no protected merge call")
    if status_index != -1 and poll_index != -1 and merge_index != -1 and not status_index < poll_index < merge_index:
        violations.append("  batch_promotion.py/promote: the mergeability poll does not sit between the merge-gate/verified post and the merge call")
    if "A mergeability poll" in poller or "for attempt in range(1, MERGEABILITY_POLL_ATTEMPTS + 1)" not in poller:
        violations.append("  batch_promotion.py/_observe_mergeability: not a bounded retry loop")
    if "get_mergeability(repo, number)" not in poller:
        violations.append("  batch_promotion.py/_observe_mergeability: does not observe mergeable/mergeStateStatus")
    if "_sleep(MERGEABILITY_POLL_SLEEP_SECONDS)" not in poller:
        violations.append("  batch_promotion.py/_observe_mergeability: has no back-off sleep between attempts")
    if "def _mergeability_conflicting(" not in _promotion_source() or "def _mergeability_acceptable(" not in _promotion_source():
        violations.append("  batch_promotion.py: missing mergeability classification helpers")
    if "has a merge conflict" not in promote or "mergeability is uncertain" not in promote:
        violations.append("  batch_promotion.py/promote: does not fail closed on a conflict or uncertain mergeability")
    if "failing closed" not in promote:
        violations.append("  batch_promotion.py/promote: uncertain mergeability does not fail closed")
    assert not violations, "merge-queue.yml can fail to handle the asynchronous mergeability window safely (FAR-2943/FAR-3472):\n" + "\n".join(violations)


def test_landing_integrity_retries_only_transient_post_status_merge_refusal() -> None:
    """The protected merge retries only a transient refusal, bounded and fail-closed.

    FAR-3472: the one merge call is built with the expected batch-head SHA
    precondition and no administrator bypass flag; transient post-status
    refusals are retried a bounded number of times, while a non-transient
    refusal (for example a moved head) fails closed on its first attempt.
    """
    module = _promotion_source()
    command_source = _promotion_function_source("build_merge_command", "def _mergeability_acceptable(")
    execute_source = _promotion_function_source("execute_merge", "# ---------------------------------------------------------------------------\n# Durable-state orchestration")
    violations: list[str] = []
    if '"--squash"' not in command_source:
        violations.append("  batch_promotion.py/build_merge_command: merge command is not a squash merge")
    if '"--match-head-commit", head' not in command_source:
        violations.append("  batch_promotion.py/build_merge_command: merge command carries no expected batch-head SHA precondition")
    if "--admin" in module:
        violations.append("  batch_promotion.py: uses an administrator bypass flag")
    if module.count('"pr", "merge"') != 1:
        violations.append("  batch_promotion.py: expected exactly ONE merge command definition")
    if "MERGE_ATTEMPTS = 5" not in module:
        violations.append("  batch_promotion.py: no bounded merge attempt count (MERGE_ATTEMPTS = 5)")
    if "for attempt in range(1, MERGE_ATTEMPTS + 1)" not in execute_source:
        violations.append("  batch_promotion.py/execute_merge: has no bounded retry loop around the merge command")
    if "TRANSIENT_MERGE_REFUSAL_RE.search(last_error)" not in execute_source:
        violations.append("  batch_promotion.py/execute_merge: does not classify transient refusals before retrying")
    if "base branch policy prohibits the merge|not mergeable" not in module:
        violations.append("  batch_promotion.py: transient refusal pattern lost its known messages")
    if "_sleep(MERGE_RETRY_SLEEP_SECONDS)" not in execute_source:
        violations.append("  batch_promotion.py/execute_merge: does not sleep between transient retries")
    if "batch merge refused after" not in execute_source:
        violations.append("  batch_promotion.py/execute_merge: a non-transient refusal does not fail closed")
    assert not violations, "batch_promotion.py no longer retries a transient merge refusal safely:\n" + "\n".join(violations)


# --- FAR-2949: a batch of four, repaired in place on failure -----------------
#
# A run admits up to TRAIN_BATCH_SIZE (default 4) eligible PRs. A failed batch is
# repaired, not re-selected: the triage parses the failing log for file paths,
# implicates the admitted PRs that touch them (or the whole batch when none
# match), posts one durable comment per implicated PR and dispatches the Branch
# Fixer at the SAME batch so the fix is pushed onto the PR branches. No hold
# label is applied on a first failure; it is recorded with a retry marker. Only a
# SECOND failure of the same batch halves it: the newer half is marked
# `<!-- merge-train-halve -->`, which admission treats as a one-hour deferral so
# a permanently incompatible pair cannot stall the queue.

TRIAGE_FAILURE_STEP_NAME = "Triage build/validation failure"
FAILURE_FILES_HELPER = ".github/scripts/merge_train_failure_files.py"
TRAIN_EVIDENCE_HELPER = ".github/scripts/merge_train_triage.py"


def test_merge_train_admits_a_batch_of_four_by_default() -> None:
    """Admission is one named knob (`TRAIN_BATCH_SIZE`, default 4), not three."""
    source = _code(MERGE_TRAIN_ADMIT_PY.read_text(encoding="utf-8"))
    workflow_raw = MERGE_QUEUE_YML.read_text(encoding="utf-8")
    violations: list[str] = []
    if "DEFAULT_BATCH_SIZE = 4" not in source:
        violations.append("  merge_train_admit.py: the default batch size is not 4")
    if '"TRAIN_BATCH_SIZE"' not in source:
        violations.append("  merge_train_admit.py: does not read the TRAIN_BATCH_SIZE repository variable")
    if "eligible[:batch_size]" not in source:
        violations.append("  merge_train_admit.py: does not admit the oldest `batch_size` eligible PRs")
    for field in ('"admitted": admitted', '"waiting"', '"skipped": skipped', '"eligible_count"', '"deferred_count"', '"batch_size": batch_size'):
        if field not in source:
            violations.append(f"  merge_train_admit.py: the manifest no longer exposes {field}")
    if "vars.TRAIN_BATCH_SIZE" not in workflow_raw:
        violations.append("  merge-queue.yml: the admit job does not pass the TRAIN_BATCH_SIZE variable")
    for knob in ("--target", "--max", "--window-minutes"):
        if knob in source:
            violations.append(f"  merge_train_admit.py: sizing grew a second knob ({knob}); TRAIN_BATCH_SIZE is the only one")
    assert not violations, "the merge train is no longer a batch of four (FAR-2949):\n" + "\n".join(violations)


def test_merge_queue_accepts_a_nominated_pr_set() -> None:
    """FAR-3024: the merge queue can be triggered with a nominated PR set.

    An OPT-IN ``nominated_prs`` input on ``workflow_dispatch`` and the same field
    on the ``repository_dispatch`` ``client_payload`` feed ``NOMINATED_PRS`` into
    the eligibility gate and admission. Empty/absent keeps today's auto-selection
    (oldest approved up to TRAIN_BATCH_SIZE). The nomination selects only WHICH
    approved PRs are admitted; every authoritative gate still runs.
    """
    workflow = _load_yaml(MERGE_QUEUE_YML)
    on = _on_block(workflow)
    raw = _code(MERGE_QUEUE_YML.read_text(encoding="utf-8"))
    admit_source = _code(MERGE_TRAIN_ADMIT_PY.read_text(encoding="utf-8"))
    eligibility_source = _code(MERGE_TRAIN_ELIGIBILITY_PY.read_text(encoding="utf-8"))
    violations: list[str] = []

    workflow_dispatch = on.get("workflow_dispatch")
    if not isinstance(workflow_dispatch, dict):
        violations.append("  merge-queue.yml: workflow_dispatch is no longer a mapping (the nominated_prs input moved)")
    else:
        inputs = workflow_dispatch.get("inputs") or {}
        if "nominated_prs" not in inputs:
            violations.append("  merge-queue.yml: workflow_dispatch has no nominated_prs input")

    if "client_payload.nominated_prs" not in raw:
        violations.append("  merge-queue.yml: does not honour nominated_prs from the repository_dispatch client_payload")

    jobs = workflow.get("jobs") or {}

    def _step_env(job_name: str, step_name: str) -> dict:
        job = jobs.get(job_name) or {}
        for step in job.get("steps") or []:
            if isinstance(step, dict) and step.get("name") == step_name:
                return step.get("env") or {}
        return {}

    eligibility_env = _step_env("eligibility-gate", "Decide whether any open PR is eligible for the merge train")
    if "NOMINATED_PRS" not in eligibility_env:
        violations.append("  merge-queue.yml: the eligibility gate does not receive NOMINATED_PRS, so a nomination cannot force the train to run")
    admit_env = _step_env("admit", "Admit a batch of PRs onto the train manifest")
    if "NOMINATED_PRS" not in admit_env:
        violations.append("  merge-queue.yml: the admit job does not pass NOMINATED_PRS into admission")

    if "NOMINATED_PRS" not in admit_source:
        violations.append("  merge_train_admit.py: does not read the NOMINATED_PRS nomination")
    if "def parse_nominated_prs" not in eligibility_source:
        violations.append("  merge_train_eligibility.py: the single nomination parser (parse_nominated_prs) is missing")
    if "parse_nominated_prs" not in admit_source:
        violations.append("  merge_train_admit.py: does not use the shared nomination parser (parse_nominated_prs)")

    # A nominated run that defers PRs must carry the remaining nomination into the
    # self-chain, never silently fall back to auto-selection on the follow-up pass.
    admit_outputs = (jobs.get("admit") or {}).get("outputs") or {}
    if "remaining_nominated" not in admit_outputs:
        violations.append("  merge-queue.yml: the admit job exposes no remaining_nominated output for the self-chain")
    chain_steps = [step for step in (jobs.get("merge") or {}).get("steps") or [] if "merge-queue-chain" in (step.get("run") or "")]
    for chain in chain_steps:
        run = chain.get("run") or ""
        if "nominated_prs" not in run:
            violations.append(f"  merge-queue.yml: {chain.get('name')!r} dispatches a chain without carrying nominated_prs")
        if "REMAINING_NOMINATED" not in run:
            violations.append(f"  merge-queue.yml: {chain.get('name')!r} does not pass the remaining nominated set into the chained payload")

    assert not violations, "merge-queue.yml lost the nominated-PR-set surface (FAR-3024):\n" + "\n".join(violations)


# --- FAR-3032: head pinning, pre-merge tree equality, one locked merge path ---
#
# The merge train is becoming the SOLE full-suite validator of the exact
# composed tree, so three invariants are pinned here:
#   * HEAD PINNING - the build records the head it validated, and the merge job
#     refuses a PR whose head moved and posts `merge-gate/verified` on the
#     RECORDED validated commit, never a freshly resolved one.
#   * PRE-MERGE TREE EQUALITY - a gate before `gh pr merge` recomposes base +
#     validated heads and refuses to merge unless the result is the validated
#     train tree. The post-merge proof remains as a redundant backstop.
#   * ONE LOCKED MERGE PATH - exactly one job runs `gh pr merge`, and it does so
#     inside the workflow-level `merge-queue` lock, so the base-SHA
#     check-to-merge window is closed.

PRE_MERGE_TREE_GATE_STEP_NAME = "Verify the composed tree matches the validated train tree (pre-merge gate)"


def test_merge_train_has_a_single_locked_merge_path() -> None:
    """Exactly one job merges, and it runs under the workflow-level lock (FAR-3032).

    A second `gh pr merge` path (another job, or a merge outside the lock) would
    reopen the window between the base-SHA check and the merge, letting a stale
    or unvalidated tree land. The workflow-level group is the only lock; a job
    that re-declares it queues behind its own run and never starts.
    """
    workflow = _load_yaml(MERGE_QUEUE_YML)
    landing = _landing_steps(workflow)
    landing_jobs = sorted({job_id for job_id, _name, _step in landing})
    assert landing_jobs == ["merge"], f"merge-queue.yml: `gh pr merge` runs in {landing_jobs}, expected only the 'merge' job - the single locked merge path (FAR-3032) was duplicated"

    concurrency = workflow.get("concurrency") or {}
    assert isinstance(concurrency, dict), "merge-queue.yml: no workflow-level concurrency block"
    assert concurrency.get("group") == "merge-queue"
    assert concurrency.get("cancel-in-progress") is False

    jobs = workflow.get("jobs") or {}
    assert "concurrency" not in (jobs.get("merge") or {}), "merge-queue.yml: the merge job re-declares concurrency - it would queue behind its own run's workflow-level lock"


def test_merge_train_pins_the_validated_head_at_merge_time() -> None:
    """A moved batch head is refused, and the verdict is pinned to the batch head.

    FAR-3472: the build records the combined batch head. At promotion time the
    protected module verifies the batch PR and remote batch branch still point
    at that exact head and refuses an outdated head before any status post or
    merge. It posts merge-gate/verified against the exact batch head and the
    one merge call carries the expected-head SHA precondition.
    """
    steps = _merge_job_steps()
    merge = _merge_step_named(steps, MERGE_STEP_NAME)
    run = _code(merge.get("run") or "")
    module = _promotion_source()
    promote = _promotion_function_source("promote_batch", "def _add_state_args(")
    verify = _promotion_function_source("_verify_batch_pr", "def _observe_mergeability(")
    command = _promotion_function_source("build_merge_command", "def _mergeability_acceptable(")
    violations: list[str] = []
    if PROMOTION_COMMAND not in run:
        violations.append(f"  {MERGE_STEP_NAME!r}: does not invoke the protected batch promotion module")
    if '--batch-id "$MERGE_BATCH_ID"' not in run:
        violations.append(f"  {MERGE_STEP_NAME!r}: does not pass the durable batch id")
    if "outdated batch head" not in verify:
        violations.append("  batch_promotion.py: does not refuse a batch PR whose head differs from the recorded combined head")
    if "outdated batch branch head" not in verify:
        violations.append("  batch_promotion.py: does not refuse a batch branch whose remote head differs from the recorded combined head")
    if 'pull["head_sha"] != batch_head' not in verify:
        violations.append("  batch_promotion.py: missing the explicit batch PR head equality pin")
    if '"--match-head-commit", head' not in command:
        violations.append("  batch_promotion.py: merge command lost the expected batch-head SHA precondition")
    if '_post_commit_status(repo, batch_head, MERGE_GATE_CONTEXT, "success"' not in promote:
        violations.append("  batch_promotion.py: merge-gate/verified is not pinned to the exact batch head")
    if "repos/{repo}/statuses/{sha}" not in module:
        violations.append("  batch_promotion.py: status endpoint is not pinned to the exact SHA parameter")
    assert not violations, "merge-queue.yml no longer pins the merge to the validated batch head (FAR-3032/FAR-3472):\n" + "\n".join(violations)


def test_premerge_tree_equality_gate_precedes_the_merge() -> None:
    """The composed tree is proven equal to the validated tree BEFORE the merge.

    FAR-3032: the pre-merge gate recomposes base + recorded validated heads and
    refuses to merge when the result differs from the validated train tree. It
    fails closed (non-zero exit, so the merge step's `success()` gate skips it),
    comments on every admitted PR, and applies no hold label.
    """
    steps = _merge_job_steps()
    gate = _merge_step_named(steps, PRE_MERGE_TREE_GATE_STEP_NAME)
    gate_index = _merge_step_index(steps, PRE_MERGE_TREE_GATE_STEP_NAME)
    merge_index = _merge_step_index(steps, MERGE_STEP_NAME)
    assert gate_index < merge_index, "merge-queue.yml: the pre-merge tree gate runs after the merge - it would be a postcondition alarm, not a gate"

    run = _code(gate.get("run") or "")
    condition = gate.get("if") or ""
    merge_condition = _merge_step_named(steps, MERGE_STEP_NAME).get("if") or ""
    violations: list[str] = []
    if gate.get("id") != "tree_gate":
        violations.append(f"  {PRE_MERGE_TREE_GATE_STEP_NAME!r}: id is {gate.get('id')!r}, expected 'tree_gate'")
    if "steps.stale_train.outputs.stale != 'true'" not in condition:
        violations.append(f"  {PRE_MERGE_TREE_GATE_STEP_NAME!r}: `if:` is not gated on the stale-train guard ({condition!r})")
    if "--verify-composed-tree" not in run:
        violations.append(f"  {PRE_MERGE_TREE_GATE_STEP_NAME!r}: does not run the composition verifier")
    if "equal=true" not in run or "equal=false" not in run:
        violations.append(f"  {PRE_MERGE_TREE_GATE_STEP_NAME!r}: does not emit equal=true/false")
    if "exit 1" not in run:
        violations.append(f"  {PRE_MERGE_TREE_GATE_STEP_NAME!r}: does not fail closed on a tree mismatch")
    if 'gh pr comment "$NUM"' not in run:
        violations.append(f"  {PRE_MERGE_TREE_GATE_STEP_NAME!r}: does not tell the admitted PRs why the merge was refused")
    if "merge-queue-failed" in run:
        violations.append(f"  {PRE_MERGE_TREE_GATE_STEP_NAME!r}: applies the hold label - the PRs are not at fault and must not be held as a failed revision")
    if "steps.tree_gate.outputs.equal == 'true'" not in merge_condition:
        violations.append(f"  {MERGE_STEP_NAME!r}: `if:` is not gated on steps.tree_gate.outputs.equal == 'true' ({merge_condition!r})")
    assert not violations, "merge-queue.yml can merge a tree it never proved was the validated one (FAR-3032):\n" + "\n".join(violations)


def test_merge_train_build_records_the_validated_head_and_offers_the_compose_gate() -> None:
    """The build is the source of the pin, and it can run the compose gate.

    FAR-3032: `merge_train_build.py` records the head it actually composed for
    each accepted PR (`validated_heads` in train-state), refuses a PR whose head
    moved between admission and composition, and exposes `--verify-composed-tree`
    so the workflow's pre-merge gate reuses the same composition logic instead of
    a second implementation.
    """
    source = _code(MERGE_TRAIN_BUILD_PY.read_text(encoding="utf-8"))
    violations: list[str] = []
    if "validated_heads" not in source:
        violations.append("  merge_train_build.py: does not record validated_heads in the train state")
    if "head moved between admission and build" not in source:
        violations.append("  merge_train_build.py: does not refuse a head that moved between admission and composition")
    if "--verify-composed-tree" not in source:
        violations.append("  merge_train_build.py: has no --verify-composed-tree gate")
    if "def verify_composed_tree" not in source:
        violations.append("  merge_train_build.py: the composition verifier is missing")
    assert not violations, "merge_train_build.py lost the head pin / compose gate (FAR-3032):\n" + "\n".join(violations)


def test_merge_train_admission_records_the_head_and_audits_a_nominated_override() -> None:
    """Admission records the head at admission and audits a nominated override.

    FAR-3032: an admitted record carries the head SHA read at admission so the
    build can detect a moved head, and a nomination that admits a held/hotfix PR
    is audited (a PR comment plus a run notice) instead of being silent.
    """
    source = _code(MERGE_TRAIN_ADMIT_PY.read_text(encoding="utf-8"))
    violations: list[str] = []
    if "head_sha" not in source:
        violations.append("  merge_train_admit.py: does not record the head SHA on an admitted record")
    if "_nominated_override" not in source:
        violations.append("  merge_train_admit.py: has no nominated-override helper")
    if "post_nominated_override_audit" not in source:
        violations.append("  merge_train_admit.py: does not post the nominated-override audit")
    if "::notice::" not in source:
        violations.append("  merge_train_admit.py: the override has no run note")
    assert not violations, "merge_train_admit.py lost the head record / override audit (FAR-3032):\n" + "\n".join(violations)


def test_failed_train_triage_repairs_the_batch_instead_of_reselecting() -> None:
    """A failed batch is triaged in place from sanitized evidence: no hold.

    The triage consumes the uploaded sanitized train-evidence artifacts (never a
    scraped console log), implicates the admitted PRs whose changed files
    intersect the failing test files conservatively, posts the failing jobs +
    run URL per implicated PR, and dispatches the Branch Fixer with both the
    batch and the implicated set ONLY when attribution is conclusive - an
    unknown attribution notifies the batch but never dispatches a blanket repair.
    """
    steps = _merge_job_steps()
    triage = _merge_step_named(steps, TRIAGE_FAILURE_STEP_NAME)
    run = triage.get("run") or ""
    condition = triage.get("if") or ""
    violations: list[str] = []
    if "needs.build.result" not in condition or "needs.validate.result" not in condition:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: no longer triggers on a failed build/validate ({condition!r})")
    if 'for NUM in "${ADMITTED_ARR[@]}"; do' not in run:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: does not iterate the admitted batch")
    if TRAIN_EVIDENCE_HELPER not in run:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: does not consume sanitized evidence with {TRAIN_EVIDENCE_HELPER}")
    if "--argjson" in run:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: passes large JSON inline with --argjson instead of a file-based jq read")
    if "gh run view" in run or "--log-failed" in run:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: scrapes the run console log instead of consuming uploaded train-evidence artifacts")
    if 'ATTRIBUTION_CONCLUSIVE" = "true"' not in run:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: does not gate the Branch Fixer dispatch on conclusive attribution (never a blanket repair on unknowns)")
    if '"repos/$REPO/pulls/$NUM/files' not in run or "--slurp" not in run:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: does not read each admitted PR's changed files (paginated with --slurp) to implicate it")
    if "IMPLICATED=" not in run or 'IMPLICATED="$ADMITTED"' not in run:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: does not name the whole batch for notification when no PR touches a failing file")
    if 'gh pr comment "$NUM"' not in run:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: does not post a durable comment on the implicated PR(s)")
    if "FAILING" not in run or "/actions/runs/" not in run:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: the PR comment does not carry the failing job names and the run URL")
    if "merge-queue-failed" in _code(run):
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: applies the merge-queue-failed hold label on a failed batch - a first failure must repair, not hold")
    if '--arg merged_prs "$ADMITTED"' not in run:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: the Branch Fixer dispatch does not carry the batch")
    if '--arg implicated_prs "$IMPLICATED"' not in run or "implicatedPrs:" not in run:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: the Branch Fixer dispatch does not carry the implicated set")
    if "mergedPrs:" not in run or "failureDescription:" not in run or "runUrl:" not in run:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: the dispatch payload lost a field the receiving pipeline expects (mergedPrs / failureDescription / runUrl)")
    assert not violations, "merge-queue.yml does not repair a failed batch in place (FAR-2949):\n" + "\n".join(violations)


def test_failed_train_triage_halves_on_the_second_failure() -> None:
    """A second failure of the same batch halves it instead of looping forever.

    The first failure records `merge-train-retry:1`. When every admitted PR
    already carries it, the triage writes `merge-train-retry:2`, marks the newer
    half with `merge-train-halve` (a one-hour deferral admission honours) and sets
    a `halved` step output. No hold label is applied either way.
    """
    steps = _merge_job_steps()
    triage = _merge_step_named(steps, TRIAGE_FAILURE_STEP_NAME)
    run = triage.get("run") or ""
    # The marker literals live in the step env and are referenced by name in the
    # run block, so pin the whole step text, not just the shell body.
    step_text = run + "\n" + "\n".join(str(value) for value in (triage.get("env") or {}).values())
    violations: list[str] = []
    if "merge-train-retry:1" not in step_text:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: does not record the first retry with the merge-train-retry:1 marker")
    if "merge-train-retry:2" not in step_text:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: does not record the second retry with the merge-train-retry:2 marker")
    if "merge-train-halve" not in step_text:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: does not write the merge-train-halve marker")
    if 'RETRIED" -ge' not in run:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: does not key the halve on the admitted PRs already carrying retry:1")
    if "halved=" not in run:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: does not set a halved step output")
    assert not violations, "merge-queue.yml cannot halve a batch that failed twice (FAR-2949):\n" + "\n".join(violations)


# --- Excluded / conflicting PRs: repair first, cool down only as a last resort
#
# Owner's directive: a conflicting PR whose combined batch cannot be composed is
# REPAIRED inline (the Branch Fixer is dispatched at the same batch) and
# re-composed. It must NOT be labelled `merge-queue-failed` (a failed-revision
# hold) on the first exclusion - that stalls the fix the fixer is about to
# push. The label is a last resort, applied only once the SAME PR has been
# excluded MAX_EXCLUSIONS times, counted from `<!-- merge-train-excluded:N -->`
# marker comments.

TRIAGE_EXCLUDED_STEP_NAME = "Triage excluded PRs (migration collisions / conflicts)"
EXCLUSION_LIMIT = 3


def test_excluded_prs_are_repaired_before_being_cooled_down() -> None:
    """The hold label is gated on the exclusion count, not applied unconditionally.

    Exclusions 1 and 2 post a repair-and-recompose comment plus the next
    ``<!-- merge-train-excluded:N -->`` marker and apply NO label; only a PR
    excluded ``MAX_EXCLUSIONS`` times is cooled down. This fails against the old
    unconditional label (there is no exclusion-count gate at all then).
    """
    steps = _merge_job_steps()
    step = _merge_step_named(steps, TRIAGE_EXCLUDED_STEP_NAME)
    run = step.get("run") or ""
    env = step.get("env") or {}
    violations: list[str] = []

    if str(env.get("MAX_EXCLUSIONS")) != str(EXCLUSION_LIMIT):
        violations.append(f"  {TRIAGE_EXCLUDED_STEP_NAME!r}: MAX_EXCLUSIONS is {env.get('MAX_EXCLUSIONS')!r}, expected {EXCLUSION_LIMIT}")
    if "<!-- merge-train-excluded:" not in run:
        violations.append(f"  {TRIAGE_EXCLUDED_STEP_NAME!r}: does not read the merge-train-excluded marker comments")
    if "issues/$NUM/comments" not in run:
        violations.append(f"  {TRIAGE_EXCLUDED_STEP_NAME!r}: does not read the PR's comments to count prior exclusions")
    if "EXCLUSION_COUNT=$((PRIOR_EXCLUSIONS + 1))" not in run:
        violations.append(f"  {TRIAGE_EXCLUDED_STEP_NAME!r}: does not derive EXCLUSION_COUNT from the prior count")

    gate = 'if [ "$EXCLUSION_COUNT" -ge "$MAX_EXCLUSIONS" ]; then'
    marker = "<!-- merge-train-excluded:$EXCLUSION_COUNT -->"
    label_call = "/issues/$NUM/labels"
    if gate not in run:
        violations.append(f"  {TRIAGE_EXCLUDED_STEP_NAME!r}: the merge-queue-failed label is not gated on the exclusion count")
    if run.count(label_call) != 1:
        violations.append(f"  {TRIAGE_EXCLUDED_STEP_NAME!r}: expected exactly ONE label application, found {run.count(label_call)}")
    if marker not in run:
        violations.append(f"  {TRIAGE_EXCLUDED_STEP_NAME!r}: the repair path does not record the next merge-train-excluded marker")
    if not violations:
        gate_index = run.index(gate)
        label_index = run.index(label_call)
        marker_index = run.index(marker)
        # The label lives inside the gate's `then` arm (after the gate header,
        # before the repair `else` arm that records the marker). A label moved
        # before the gate, or back to unconditional after it, breaks this order.
        if gate_index > label_index:
            violations.append(f"  {TRIAGE_EXCLUDED_STEP_NAME!r}: the merge-queue-failed label is applied before the exclusion-count gate")
        if label_index > marker_index:
            violations.append(f"  {TRIAGE_EXCLUDED_STEP_NAME!r}: the repair marker precedes the gated label - the label is no longer inside the last-resort arm")
    if "repair and re-compose" not in run:
        violations.append(f"  {TRIAGE_EXCLUDED_STEP_NAME!r}: the first-exclusion comment does not say the train repairs and re-composes")

    assert not violations, "merge-queue.yml cools down an excluded PR on the first occurrence instead of repairing it:\n" + "\n".join(violations)


# --- No-change PRs: close as landed, never livelock -------------------------
#
# A squash that produces no diff means the PR's content is already on main. The
# build records it in `no_changes_prs` (a list of ints, NOT `excluded_prs` -
# nothing is wrong with the PR). Before this guard the build silently `continue`d,
# leaving the PR open with no label, so every run re-admitted it and the train
# livelocked (PR #3851, run 46595546277). The merge job must close it as landed,
# never apply the hold label, count it as progress for the self-chain, and fail
# closed when a successful build produced no branch for an unknown reason.

NO_CHANGES_STEP_NAME = "Close admitted PRs that have no changes to merge"


def test_no_change_pr_is_closed_as_landed_not_livelocked() -> None:
    """A no-diff PR is closed as landed, never silently skipped.

    A squash that produces no diff means the PR's content is already on main.
    Silently skipping it left the PR open with no label, so every run re-admitted
    it and the train livelocked (PR #3851, run 46595546277). The step must close
    it as already-landed (never applying the merge-queue-failed hold label,
    because nothing is wrong with it), record the count in the step summary, and
    fail closed when a successful build produced no branch for an unknown reason.
    A no-change close also counts as progress for the existing self-chain.
    """
    steps = _merge_job_steps()
    step = _merge_step_named(steps, NO_CHANGES_STEP_NAME)
    run = step.get("run") or ""
    condition = step.get("if") or ""
    violations: list[str] = []

    if step.get("id") != "no_changes":
        violations.append(f"  {NO_CHANGES_STEP_NAME!r}: id is {step.get('id')!r}, expected 'no_changes'")
    if "needs.build.result == 'success'" not in condition:
        violations.append(f"  {NO_CHANGES_STEP_NAME!r}: `if:` does not require a successful build ({condition!r})")
    if "needs.build.outputs.should_validate != 'true'" not in condition:
        violations.append(f"  {NO_CHANGES_STEP_NAME!r}: `if:` does not restrict to the no-branch path (should_validate != 'true') ({condition!r})")

    # It must run BEFORE the exclusion triage: a no-change PR is closed as
    # landed, separately from a genuine exclusion.
    no_changes_index = _merge_step_index(steps, NO_CHANGES_STEP_NAME)
    exclusion_index = _merge_step_index(steps, "Triage excluded PRs (migration collisions / conflicts)")
    if no_changes_index > exclusion_index:
        violations.append(f"  {NO_CHANGES_STEP_NAME!r}: runs after the exclusion triage — a no-change PR must be closed before, and separately from, genuine exclusions")

    if "no_changes_prs" not in run:
        violations.append(f"  {NO_CHANGES_STEP_NAME!r}: does not read `no_changes_prs` from train-state")
    if 'gh pr comment "$NUM"' not in run:
        violations.append(f"  {NO_CHANGES_STEP_NAME!r}: does not comment on the no-change PR")
    if "/actions/runs/" not in run:
        violations.append(f"  {NO_CHANGES_STEP_NAME!r}: the PR comment does not name the train run URL")
    if 'gh pr close "$NUM" --delete-branch=false' not in run:
        violations.append(f"  {NO_CHANGES_STEP_NAME!r}: does not close the PR with `gh pr close --delete-branch=false`")
    if "merge-queue-failed" in _code(run):
        violations.append(f"  {NO_CHANGES_STEP_NAME!r}: applies the merge-queue-failed hold label — a no-change PR is not an exclusion and must never be held")
    if "GITHUB_STEP_SUMMARY" not in run:
        violations.append(f"  {NO_CHANGES_STEP_NAME!r}: does not write the count / outcome to $GITHUB_STEP_SUMMARY")
    if "already-landed" not in run:
        violations.append(f"  {NO_CHANGES_STEP_NAME!r}: the summary/comment does not say plainly the PR was closed as already-landed")

    # Fail-closed arm: a successful build that produced no branch for an unknown
    # reason must FAIL, not end green. A genuine exclusion (excluded_prs) is the
    # one legitimate no-branch outcome and must not trip it.
    if "::error::" not in run:
        violations.append(f"  {NO_CHANGES_STEP_NAME!r}: has no ::error:: for the unknown-no-branch case")
    fail_closed_arm = run.split("no_changes_prs", 1)[-1]
    if "excluded_prs" not in fail_closed_arm:
        violations.append(f"  {NO_CHANGES_STEP_NAME!r}: the fail-closed arm does not distinguish a genuine exclusion (excluded_prs) from an unknown no-branch build")
    if "exit 1" not in run:
        violations.append(f"  {NO_CHANGES_STEP_NAME!r}: the fail-closed arm does not exit 1")

    # Chaining: the ONE existing chain step counts a no-change close as progress.
    chain_steps = [s for s in steps if "merge-queue-chain" in (s.get("run") or "")]
    assert chain_steps, "merge-queue.yml: no step dispatches merge-queue-chain - a made-progress run will not chain"
    if len(chain_steps) != 1:
        violations.append(f"  expected exactly ONE chain-dispatch step, found {len(chain_steps)} — reuse the existing step, do not add a second chain")
    for chain in chain_steps:
        chain_condition = chain.get("if") or ""
        if "steps.no_changes.outputs.closed_count" not in chain_condition:
            violations.append(f"  {chain.get('name')!r}: the chain does not count a no-change close as progress ({chain_condition!r})")
        if "needs.admit.outputs.deferred != '0'" not in chain_condition:
            violations.append(f"  {chain.get('name')!r}: the chain does not require a deferred PR to be waiting ({chain_condition!r})")

    assert not violations, "merge-queue.yml livelocks on a PR whose content is already on main (PR #3851):\n" + "\n".join(violations)


# --- FAR-3065: a train-state READ failure fails CLOSED and is never blamed on
# the base or the composition --------------------------------------------------
#
# The "Download train state" step used to turn ANY download failure into a bare
# ::warning:: and continue, discarding the command's stderr. The real cause was
# then unknowable and later steps misdiagnosed it: the stale-train guard's
# missing-state branch exited 0, and the tree-proof / merge steps blamed "main
# moved" or a composition mismatch. On the merge path (build AND validate both
# succeeded) the train state is a hard prerequisite - an unreadable artifact is
# a READ failure that must abort the train, not evidence about the base or the
# composition. These tests pin the fail-closed exit AND the wording so a revert
# of either is caught HERE, not by a production incident.

DOWNLOAD_TRAIN_STATE_STEP_NAME = "Download train state"

#: The exact missing-state opener shared by the merge-job guards. The stale-train
#: guard's branch is the one FAR-3065 changed from exit 0 to exit 1.
MISSING_TRAIN_STATE_OPENER = "if [ ! -f /tmp/train_state.json ]; then"


def _first_if_body(run: str, opener: str) -> str:
    """The body of the FIRST ``opener`` block, up to its closing ``fi``.

    Indentation-agnostic (the step body is nested under ``run: |``): it ends at
    the first line whose trimmed content is exactly ``fi``. Callers only use it
    on a branch with no nested ``if`` (the stale-train missing-state branch).
    """
    start = run.find(opener)
    if start == -1:
        return ""
    body: list[str] = []
    for line in run[start + len(opener) :].splitlines():
        if line.strip() == "fi":
            break
        body.append(line)
    return "\n".join(body)


def test_train_state_read_failure_fails_closed_and_is_not_misdiagnosed() -> None:
    """A train-state READ failure must abort the merge path and say so.

    FAR-3065: the download step silently warned and continued on any failure, so
    the cause was unknowable and downstream steps blamed the base / composition.
    Three invariants pin the fix (each fails against the pre-change workflow):
    the download step exits non-zero on the merge path, the stale-train guard's
    missing-state branch exits 1 (not the old 0), and both name a READ failure
    rather than a moved ``main`` or a composition mismatch.
    """
    steps = _merge_job_steps()
    download = _merge_step_named(steps, DOWNLOAD_TRAIN_STATE_STEP_NAME)
    run = download.get("run") or ""
    violations: list[str] = []

    # The download step must record and name the read-failure state it reports onward.
    if "state_present=false" not in run:
        violations.append(f"  {DOWNLOAD_TRAIN_STATE_STEP_NAME!r}: does not record state_present=false when the state cannot be read")
    if "could NOT read the train state" not in run:
        violations.append(f"  {DOWNLOAD_TRAIN_STATE_STEP_NAME!r}: does not say the train state could NOT be read")

    # Fail CLOSED on the merge path: an exit 1 gated on build+validate success.
    gate = run.find("needs.build.result")
    exit_one = run.find("exit 1", gate) if gate != -1 else -1
    if gate == -1:
        violations.append(f"  {DOWNLOAD_TRAIN_STATE_STEP_NAME!r}: has no merge-path (needs.build.result) gate")
    elif exit_one == -1:
        violations.append(f"  {DOWNLOAD_TRAIN_STATE_STEP_NAME!r}: does NOT exit non-zero after the build+validate gate - a failed train-state read silently continues on the merge path")
    else:
        gate_block = run[gate:exit_one]
        if "needs.validate.result" not in gate_block or "success" not in gate_block:
            violations.append(f"  {DOWNLOAD_TRAIN_STATE_STEP_NAME!r}: the exit is not gated on BOTH build and validate succeeding")
        warn = run.find("did not both succeed", gate)
        if warn != -1 and warn < exit_one:
            violations.append(f"  {DOWNLOAD_TRAIN_STATE_STEP_NAME!r}: warns-and-continues BEFORE the merge-path abort")

    # The stale-train guard's missing-state branch must fail CLOSED and never
    # claim the base moved or the composition failed.
    stale_run = _merge_step_named(steps, STALE_TRAIN_STEP_NAME).get("run") or ""
    branch = _first_if_body(stale_run, MISSING_TRAIN_STATE_OPENER)
    if not branch:
        violations.append(f"  {STALE_TRAIN_STEP_NAME!r}: no `{MISSING_TRAIN_STATE_OPENER}` missing-state branch")
    else:
        if "exit 1" not in branch:
            violations.append(f"  {STALE_TRAIN_STEP_NAME!r}: the missing-state branch does not exit non-zero")
        if "exit 0" in branch:
            violations.append(f"  {STALE_TRAIN_STEP_NAME!r}: the missing-state branch exits 0 - a missing train state must fail CLOSED")
        if "could NOT read the train state" not in branch:
            violations.append(f"  {STALE_TRAIN_STEP_NAME!r}: the missing-state branch does not say the train state could NOT be read")
        if "main moved" in branch:
            violations.append(f"  {STALE_TRAIN_STEP_NAME!r}: the missing-state branch claims `main moved` - a missing state is a READ failure, not a moved base")
        if "composition" in branch.lower():
            violations.append(f"  {STALE_TRAIN_STEP_NAME!r}: the missing-state branch blames the composition - a missing state is a READ failure")

    assert not violations, "a train-state read failure can fail open or be misdiagnosed as a moved base/composition (FAR-3065):\n" + "\n".join(violations)


def test_no_changes_path_names_a_train_state_read_failure() -> None:
    """The no-validation path must not blame the build for a train-state READ failure.

    FAR-3065: off the merge path the download step only warns and continues, so
    the no_changes step saw an empty train state and reported "the build produced
    no branch for an unknown reason" - blaming the build for a READ failure. It
    must consult the read-failure signal (state_present / a missing state file)
    and report the READ failure instead.
    """
    step = _merge_step_named(_merge_job_steps(), NO_CHANGES_STEP_NAME)
    run = step.get("run") or ""
    violations: list[str] = []
    if "state_present" not in run:
        violations.append(f"  {NO_CHANGES_STEP_NAME!r}: does not consult the state_present read-failure signal")
    read_failure = run.find("could NOT read the train state")
    if read_failure == -1:
        violations.append(f"  {NO_CHANGES_STEP_NAME!r}: never reports a train-state READ failure")
    no_branch = run.find("the build produced no branch for an unknown reason")
    if no_branch == -1:
        violations.append(f"  {NO_CHANGES_STEP_NAME!r}: lost the genuine unknown-no-branch message")
    if read_failure != -1 and no_branch != -1 and read_failure > no_branch:
        violations.append(f"  {NO_CHANGES_STEP_NAME!r}: the train-state READ failure is reported after (only as) the build-produced-no-branch message")
    assert not violations, "the no_changes path misdiagnoses a train-state read failure as a build failure (FAR-3065):\n" + "\n".join(violations)


def test_merge_queue_chains_the_next_batch_run() -> None:
    """A landed batch with another eligible PR waiting chains the next run.

    Throughput is recovered by chaining: when the run landed at least one PR and
    `deferred_count > 0`, it dispatches the next `merge-queue-chain` run
    immediately. The dispatch is gated on a successful landing so a failing run
    never spins the chain.
    """
    steps = _merge_job_steps()
    chain_steps = [step for step in steps if "merge-queue-chain" in (step.get("run") or "")]
    assert chain_steps, "merge-queue.yml: no step dispatches merge-queue-chain - a landed PR with more approved PRs waiting will not chain"
    violations: list[str] = []
    for step in chain_steps:
        condition = step.get("if") or ""
        run = step.get("run") or ""
        if "steps.ghmerge.outputs.gh_merged_pr_nums != ''" not in condition:
            violations.append(f"  {step.get('name')!r}: chains without requiring a landed PR ({condition!r})")
        if "needs.admit.outputs.deferred != '0'" not in condition:
            violations.append(f"  {step.get('name')!r}: chains without checking that an eligible PR is deferred ({condition!r})")
        if "dispatches" not in run:
            violations.append(f"  {step.get('name')!r}: does not POST to the repository dispatches API")
        if "ready_at" not in run:
            violations.append(f"  {step.get('name')!r}: does not carry the ready_at payload field the event gate reads")
    assert not violations, "merge-queue.yml cannot chain the next merge-train batch run (FAR-2949):\n" + "\n".join(violations)


def test_landing_integrity_tree_proof_certifies_the_landed_tree() -> None:
    """The landed main tree must be proven equal to the validated train tree.

    The proof requires every validated PR to have landed (set equality - not
    just count equality, since a skipped validated PR plus an unexpected merged
    PR keeps the count equal while the landed set differs), then compares
    ``origin/main^{tree}`` with the train branch's tree, certifies the landed
    main SHA with ``merge-train/validated``, and fails closed when the trees
    differ or the status cannot be posted. A skipped PR must never be reported
    as verified: on a set mismatch it only warns and stops comparing.
    """
    steps = _merge_job_steps()
    proof = _merge_step_named(steps, TREE_PROOF_STEP_NAME)
    merge_index = _merge_step_index(steps, MERGE_STEP_NAME)
    proof_index = _merge_step_index(steps, TREE_PROOF_STEP_NAME)

    assert proof_index > merge_index, "merge-queue.yml: the tree proof runs before the merge — it would certify a tree that has not landed yet"

    run = proof.get("run") or ""
    condition = proof.get("if") or ""
    violations: list[str] = []
    if proof.get("id") != "tree_proof":
        violations.append(f"  {TREE_PROOF_STEP_NAME!r}: id is {proof.get('id')!r}, expected 'tree_proof'")
    if "steps.ghmerge.outputs.gh_merged_pr_nums != ''" not in condition:
        violations.append(f"  {TREE_PROOF_STEP_NAME!r}: `if:` does not require a non-empty merged PR list ({condition!r})")
    if "steps.stale_train.outputs.stale != 'true'" not in condition:
        violations.append(f"  {TREE_PROOF_STEP_NAME!r}: `if:` is not gated on the stale-train guard ({condition!r})")
    if ".merged_prs" not in run:
        violations.append(f"  {TREE_PROOF_STEP_NAME!r}: does not read the validated PR list from train-state")
    if 'MAIN_REF="origin/main"' not in run or '"${MAIN_REF}^{tree}"' not in run:
        violations.append(f"  {TREE_PROOF_STEP_NAME!r}: does not compare origin/main's tree")
    if 'TRAIN_REF="origin/${{ needs.build.outputs.branch_ref }}"' not in run or '"${TRAIN_REF}^{tree}"' not in run:
        violations.append(f"  {TREE_PROOF_STEP_NAME!r}: does not compare the validated train branch's tree")
    if TRAIN_VALIDATED_STATUS_CONTEXT not in run:
        violations.append(f"  {TREE_PROOF_STEP_NAME!r}: does not post the {TRAIN_VALIDATED_STATUS_CONTEXT} status")
    if "/statuses/$MAIN_SHA" not in run:
        violations.append(f"  {TREE_PROOF_STEP_NAME!r}: certifies the wrong SHA — the status must be pinned to the landed main SHA")
    if "verified=true" not in run or "verified=false" not in run:
        violations.append(f"  {TREE_PROOF_STEP_NAME!r}: does not emit verified=true/false")

    # A skipped PR changes the composition: warn, mark unverified, do NOT assert
    # equality (and never reach the certification status post).
    mismatch_arm = run.split("git fetch --no-tags origin main", 1)[0]
    if "::warning::" not in mismatch_arm:
        violations.append(f"  {TREE_PROOF_STEP_NAME!r}: the PR-count mismatch arm does not warn")
    if "verified=false" not in mismatch_arm:
        violations.append(f"  {TREE_PROOF_STEP_NAME!r}: the PR-count mismatch arm does not mark the landing unverified")
    if "exit 1" in mismatch_arm:
        violations.append(f"  {TREE_PROOF_STEP_NAME!r}: the PR-count mismatch arm fails the run instead of reporting skipped PR(s)")
    # The composition guard must compare the PR SETS, not merely their counts: a
    # skipped validated PR plus an unexpected merged PR keeps the counts equal
    # while the landed set differs, and that must never be certified.
    if "comm -23" not in mismatch_arm or "comm -13" not in mismatch_arm:
        violations.append(f"  {TREE_PROOF_STEP_NAME!r}: the composition arm does not diff the PR sets into SKIPPED/EXTRA (comm -23 / comm -13)")
    compares_sets = "cmp -s /tmp/train_proof_prs.txt /tmp/landed_proof_prs.txt" in mismatch_arm or ("diff" in mismatch_arm and "landed_proof_prs.txt" in mismatch_arm and "train_proof_prs.txt" in mismatch_arm)
    if not compares_sets:
        violations.append(f"  {TREE_PROOF_STEP_NAME!r}: the composition arm does not decide on a set diff of the validated vs merged PRs — an equal-count but different set would be certified")

    # Neither a tree mismatch nor a failed certification may end green.
    for marker, label in (("Landed tree does not match the validated train tree", "tree mismatch"), ("Could not post merge-train/validated", "status post failure")):
        arm = run.split(marker, 1)[1] if marker in run else ""
        if "exit 1" not in arm:
            violations.append(f"  {TREE_PROOF_STEP_NAME!r}: the {label} arm does not fail closed (exit 1)")

    assert not violations, "merge-queue.yml can land a tree it never proved was the validated one (FAR-2915):\n" + "\n".join(violations)


def test_landing_integrity_deploy_dispatch_requires_a_certified_landing() -> None:
    """A deploy is auto-dispatched only for a certified landing; main CI still runs.

    The old combined step dispatched `deploy.yml` unconditionally once PRs
    merged. A landing the tree proof could not certify must not auto-deploy —
    but main CI must still run for it, so `ci.yml` is dispatched on any landing
    and `deploy.yml` only when ``tree_proof.outputs.verified == 'true'``. The
    CI dispatch is `!cancelled()` (not `success()`) so a failed tree proof
    cannot skip it.
    """
    steps = _merge_job_steps()
    ci_dispatches = [step for step in steps if "gh workflow run ci.yml" in (step.get("run") or "")]
    deploy_dispatches = [step for step in steps if "gh workflow run deploy.yml" in (step.get("run") or "")]
    violations: list[str] = []
    if not ci_dispatches:
        violations.append("  no step dispatches `gh workflow run ci.yml` — a landing no longer runs main CI")
    if len(deploy_dispatches) != 1:
        violations.append(f"  expected exactly one deploy dispatch step, found {len(deploy_dispatches)}")
    for step in deploy_dispatches:
        condition = step.get("if") or ""
        if "steps.tree_proof.outputs.verified == 'true'" not in condition:
            violations.append(f"  {step.get('name')!r}: deploy is auto-dispatched without steps.tree_proof.outputs.verified == 'true' ({condition!r})")
        if "gh workflow run ci.yml" in (step.get("run") or ""):
            violations.append(f"  {step.get('name')!r}: the deploy step also dispatches CI — the two must be split so main CI runs even for an uncertified landing")
    for step in ci_dispatches:
        condition = step.get("if") or ""
        if "steps.tree_proof.outputs.verified" in condition:
            violations.append(f"  {step.get('name')!r}: the CI dispatch is gated on the tree proof — main CI must run for every landing")
        # `success()` is the cumulative result of the earlier steps, so a failed
        # tree proof would skip the CI dispatch and silently leave main CI unrun
        # for a real landing. The dispatch is gated only by the explicit
        # build/validate/merge conditions, not by prior-step success.
        if "!cancelled()" not in condition and "always()" not in condition:
            violations.append(f"  {step.get('name')!r}: the CI dispatch is not decoupled from prior-step failure (!cancelled()/always()) — a failed tree proof would skip main CI ({condition!r})")
    assert not violations, "merge-queue.yml auto-deploys an uncertified landing (FAR-2915):\n" + "\n".join(violations)


# --- FAR-2001: a notification that cannot post, or whose failure is silently
# --- swallowed, is caught structurally instead of being noticed by its absence.
#
# The class this guards — not one instance:
#   1. a repo-context notification (`gh pr comment` / `gh pr edit`, and a
#      repo-scoped `gh api`) in a job that performs NO `actions/checkout`, where
#      `gh` cannot infer the repository from a git remote and dies with
#      "fatal: not a git repository" before reaching the API;
#   2. a no-op fallback (`|| echo` / `|| true` / `|| :`) attached to the
#      notification, which converts a failed notification into an unread log
#      line;
#   3. a notification step whose failure cannot fail the job
#      (`continue-on-error: true`, or the no-op fallback in 2).
#
# This is exactly how FAR-1997 survived in `ci.yml`'s `notify-pr-failure` job
# (no checkout): `gh pr comment "$PR_NUM" ... || echo "::warning::..."` could
# never post, and the fallback swallowed the failure, so the only signal that
# the fix loop was dead for that PR went nowhere. `merge-queue.yml` (FAR-1939)
# and `pr-conflict-reconcile.yml` (FAR-1949) are covered by the same scan.

#: Shell commands that POST a durable notification to a PR/issue. They infer
#: the repository from a git remote unless `--repo` / `GH_REPO` supplies it.
_NOTIFICATION_COMMANDS = (
    "gh pr comment",
    "gh pr edit",
    "gh issue comment",
    "gh issue edit",
    "gh issue create",
    "gh issue close",
)

#: `gh` placeholders that make a `gh api` call repository-scoped — `gh` fills
#: them from the inferred repo, which needs a checkout or `--repo` / `GH_REPO`.
_REPO_PLACEHOLDER = re.compile(r"\{owner\}|\{repo\}")

#: The `||` no-op matcher and the shell-statement splitter live in
#: ``tests/architecture/_ci_gate_pins.py`` so every CI gate-step pin shares one
#: implementation (FAR-3257). The notification guard also uses them, so the
#: patterns cannot drift (FAR-3202). The private aliases keep the call sites in
#: this module unchanged.
_NOOP_FALLBACK = NOOP_FALLBACK
_continue_on_error_enabled = continue_on_error_enabled
_shell_statements = shell_statements


def _notification_command(raw: str, code: str) -> str | None:
    """The repo-context notification a shell statement POSTs, or ``None``.

    ``code`` carries the unquoted tokens (for `gh pr`/`gh issue` commands);
    ``raw`` is consulted for ``gh api`` placeholders, which live inside the
    quoted URL argument.
    """
    for command in _NOTIFICATION_COMMANDS:
        if re.search(rf"(?<![\w-]){re.escape(command)}(?![\w-])", code):
            return command
    if "gh api" in code and _REPO_PLACEHOLDER.search(raw):
        return "gh api (repo-scoped)"
    return None


class _NotificationViolation(NamedTuple):
    """One notification-can't-post / silently-swallowed violation.

    ``workflow``/``job``/``step``/``kind`` locate the offending construct so the
    failure message names the exact place to fix.
    """

    workflow: str
    job: str
    step: str
    kind: str
    detail: str

    def __str__(self) -> str:
        return f"  {self.workflow} job {self.job!r} step {self.step!r}: {self.detail} (FAR-2001)"


def _notification_violations(name: str, workflow: dict) -> list[_NotificationViolation]:
    """Every notification-can't-post / silently-swallowed violation in a workflow."""
    violations: list[_NotificationViolation] = []
    jobs = workflow.get("jobs") or {}
    for job_id, job in jobs.items():
        if not isinstance(job, dict):
            continue
        steps = [step for step in (job.get("steps") or []) if isinstance(step, dict)]
        has_checkout = any(str(step.get("uses", "")).startswith("actions/checkout@") for step in steps)
        job_env = job.get("env") or {}
        job_continue_on_error = _continue_on_error_enabled(job.get("continue-on-error"))
        for step in steps:
            run = step.get("run") or ""
            if not run:
                continue
            step_env = step.get("env") or {}
            has_repo_context = has_checkout or "GH_REPO" in job_env or "GH_REPO" in step_env
            step_name = str(step.get("name", "<unnamed>"))
            step_notification = False
            for raw_stmt, code_stmt in _shell_statements(run):
                command = _notification_command(raw_stmt, code_stmt)
                if command is None:
                    continue
                step_notification = True
                if not has_repo_context and "--repo" not in code_stmt:
                    violations.append(
                        _NotificationViolation(
                            name,
                            str(job_id),
                            step_name,
                            "repo-context",
                            f"{command!r} has no --repo in a job with no checkout — `gh` cannot infer the repository and the notification dies before posting",
                        )
                    )
                fallback = _NOOP_FALLBACK.search(code_stmt)
                if fallback is not None:
                    violations.append(
                        _NotificationViolation(
                            name,
                            str(job_id),
                            step_name,
                            "no-op-fallback",
                            f"{command!r} is wrapped in a no-op fallback {fallback.group(0)!r} — a failed notification becomes a log line instead of failing the step",
                        )
                    )
            if step_notification and (job_continue_on_error or _continue_on_error_enabled(step.get("continue-on-error"))):
                violations.append(
                    _NotificationViolation(
                        name,
                        str(job_id),
                        step_name,
                        "continue-on-error",
                        "continue-on-error is set on a notification step — its failure can no longer fail the job, so an undelivered notification is invisible",
                    )
                )
    return violations


def _write_workflow(tmp_path: Path, body: str) -> dict:
    """Materialise an inline workflow fixture and parse it."""
    path = tmp_path / "wf.yml"
    path.write_text(body, encoding="utf-8")
    return _load_yaml(path)


# The pre-FAR-1997 form exactly as it shipped in ci.yml's notify-pr-failure job
# (no checkout): an unqualified `gh pr comment` whose failure `|| echo` swallows.
_PRE_FIX_STEP = (
    "\n"
    "jobs:\n"
    "  notify-pr-failure:\n"
    "    name: Trigger Branch Fixer\n"
    "    steps:\n"
    "      - name: Trigger Farna Control Branch Fixer\n"
    "        shell: bash\n"
    "        env:\n"
    "          GH_TOKEN: ${{ secrets.FARNA_CONTROL_REVIEWBOT_TOKEN || github.token }}\n"
    "          PR_NUM: ${{ github.event.pull_request.number }}\n"
    "        run: |\n"
    '          if [ "$DISPATCHED" != "true" ]; then\n'
    '            echo "::error::Branch Fixer webhook dispatch failed"\n'
    '            gh pr comment "$PR_NUM" --body "## Branch Fixer Dispatch Failed\n'
    "\n"
    '            The automated fix loop is **not active** for this PR. Manual investigation may be needed." '
    '|| echo "::warning::Failed to post dispatch-failure comment on PR #${PR_NUM}"\n'
    "            exit 1\n"
    "          fi\n"
)

# The FAR-1997 fix: repo passed explicitly, and the notice's own failure is a
# hard error (its own non-zero exit), never a warning annotation.
_FIXED_STEP = """
jobs:
  notify-pr-failure:
    name: Trigger Branch Fixer
    steps:
      - name: Trigger Farna Control Branch Fixer
        shell: bash
        env:
          GH_TOKEN: ${{ secrets.FARNA_CONTROL_REVIEWBOT_TOKEN || github.token }}
          PR_NUM: ${{ github.event.pull_request.number }}
        run: |
          if [ "$DISPATCHED" != "true" ]; then
            if ! gh pr comment "$PR_NUM" --repo "${{ github.repository }}" --body "## Branch Fixer Dispatch Failed

            The automated fix loop is **not active** for this PR."; then
              echo "::error::Failed to post dispatch-failure comment on PR #${PR_NUM}"
              exit 2
            fi
            exit 1
          fi
"""


def test_notification_guard_flags_the_pre_far_1997_form(tmp_path: Path) -> None:
    """The guard is red against the form that shipped: an unqualified
    `gh pr comment` in a no-checkout job, wrapped in a `|| echo` no-op."""
    violations = _notification_violations("wf.yml", _write_workflow(tmp_path, _PRE_FIX_STEP))
    kinds = {violation.kind for violation in violations}
    assert "repo-context" in kinds, f"guard did not flag the repo-context gap: {violations}"
    assert "no-op-fallback" in kinds, f"guard did not flag the swallowed failure: {violations}"


def test_notification_guard_accepts_the_far_1997_fix(tmp_path: Path) -> None:
    """The fixed form passes: `--repo` supplies context and the notice's
    failure is a hard error, so there is nothing to flag."""
    violations = _notification_violations("wf.yml", _write_workflow(tmp_path, _FIXED_STEP))
    assert not violations, "guard must pass on the fixed form:\n" + "\n".join(str(v) for v in violations)


def test_notification_guard_accepts_a_checkout_job(tmp_path: Path) -> None:
    """A checkout makes the repository inferable, so an unqualified command is
    legitimate and must NOT be flagged."""
    body = """
jobs:
  notify:
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
      - name: Comment
        run: gh pr comment "$PR_NUM" --body "done"
"""
    violations = _notification_violations("wf.yml", _write_workflow(tmp_path, body))
    assert not violations, "a checkout job must not be flagged:\n" + "\n".join(str(v) for v in violations)


def test_notification_guard_honours_gh_repo_env(tmp_path: Path) -> None:
    """`GH_REPO` also supplies the repository, so it satisfies the
    repo-context requirement without a checkout."""
    body = """
jobs:
  notify:
    env:
      GH_REPO: farnalabs/farna-control
    steps:
      - name: Comment
        run: gh pr comment "$PR_NUM" --body "done"
"""
    violations = _notification_violations("wf.yml", _write_workflow(tmp_path, body))
    assert not violations, "GH_REPO must satisfy the repo-context requirement:\n" + "\n".join(str(v) for v in violations)


def test_notification_guard_flags_continue_on_error(tmp_path: Path) -> None:
    """A notification step whose failure cannot fail the job is the third arm
    of the class — flagged even when `--repo` is supplied."""
    body = """
jobs:
  notify:
    steps:
      - name: Comment
        continue-on-error: true
        run: gh pr comment "$PR_NUM" --repo farnalabs/farna-control --body "done"
"""
    violations = _notification_violations("wf.yml", _write_workflow(tmp_path, body))
    assert any(violation.kind == "continue-on-error" for violation in violations), "guard did not flag continue-on-error on a notification step:\n" + "\n".join(str(v) for v in violations)


def test_notification_guard_flags_repo_scoped_gh_api_placeholder(tmp_path: Path) -> None:
    """A repo-scoped `gh api` (`{owner}`/`{repo}`) needs the same context."""
    body = """
jobs:
  notify:
    steps:
      - name: Comment
        run: gh api "repos/{owner}/{repo}/issues/1/comments" -f body=hi
"""
    violations = _notification_violations("wf.yml", _write_workflow(tmp_path, body))
    assert any("gh api" in violation.detail for violation in violations), "guard did not flag a repo-scoped gh api placeholder:\n" + "\n".join(str(v) for v in violations)


def test_notification_guard_ignores_non_notification_gh_calls(tmp_path: Path) -> None:
    """Reading commands (`gh pr list`, `gh run list`) and explicitly-addressed
    `gh api` calls are not notifications and must not be flagged."""
    body = """
jobs:
  notify:
    steps:
      - name: Read
        run: |
          gh pr list --state open
          gh run list --workflow "CI: Fast Validation"
          gh api "/repos/${REPO}/pulls/1" --jq '.head.sha' 2>/dev/null || echo ""
          gh api "repos/farnalabs/farna-control/branches" --paginate
"""
    violations = _notification_violations("wf.yml", _write_workflow(tmp_path, body))
    assert not violations, "non-notification gh calls must not be flagged:\n" + "\n".join(str(v) for v in violations)


def test_workflow_notifications_cannot_be_silently_unpostable() -> None:
    """Every workflow in the autonomous lifecycle must pass the class scan.

    FAR-2001: `ci.yml`'s notify arms were not covered and FAR-1997 survived —
    a `gh pr comment` in a no-checkout job that could never post, whose failure
    a `|| echo` swallowed. `merge-queue.yml` (FAR-1939) and
    `pr-conflict-reconcile.yml` (FAR-1949) are scanned here in the same pass so
    the coverage cannot silently regress.
    """
    violations: list[_NotificationViolation] = []
    for path in (CI_YML, MERGE_QUEUE_YML, PR_CONFLICT_YML):
        violations.extend(_notification_violations(path.name, _load_yaml(path)))
    assert not violations, "A workflow notification can be silently undeliverable (FAR-2001):\n" + "\n".join(str(violation) for violation in violations)


# --- A saturated Branch Fixer trigger is retried, never terminally dropped ---
#
# 2026-10-20: the "Trigger Branch Fixer" job failed with "dispatch failed after
# 3 attempt(s) (last HTTP 429: Concurrent run limit of 8 reached)". The retry
# loop treated a saturated trigger - the state the fix loop is MOST needed in,
# because it means many runs are in flight - as a terminal dispatch failure
# after ~40s, so a red CI run never reached the fixer and the only trace was a
# PR comment. The fixes at the time were a longer/backoff retry that honours
# `Retry-After` and is bounded by a wall-clock budget, a 429 class distinct from
# a broken webhook, and a durable signal when the budget runs out.
#
# The policy used to be duplicated across ci.yml's two Branch Fixer notify steps
# (GitHub Actions has no YAML include; a structure test pinned the two copies
# byte-identically). It is now ONE definition in
# scripts/dispatch_with_retry.sh, so these assertions check that each step
# actually CALLS it, carries no re-inlined copy, and checks the script out —
# both jobs were deliberately checkout-free before (FAR-1997), so the checkout
# is the migration's one intentional structural change and is pinned here.

#: The ci.yml jobs that hand a CI failure to the Branch Fixer.
BRANCH_FIXER_NOTIFY_JOBS = ("notify-pr-failure", "notify-main-failure")

#: The call into the single shared policy definition.
SHARED_DISPATCH_MARKER = "bash scripts/dispatch_with_retry.sh"

#: Definitions that mean a copy of the policy has been re-inlined in some shape
#: (the RETIRED_FIXED_SCHEDULE / marker-pair checks this test used to make are
#: subsumed: any copy needs at least one of these helpers).
INLINE_POLICY_DEFINITIONS = ("classify_http() {", "parse_retry_after() {", "retry_delay() {")


def _branch_fixer_dispatch_runs(workflow: dict) -> dict[str, str]:
    """The ``run`` block of each Branch Fixer dispatch step, keyed by job id."""
    runs: dict[str, str] = {}
    jobs = workflow.get("jobs") or {}
    for job_id in BRANCH_FIXER_NOTIFY_JOBS:
        job = jobs.get(job_id)
        assert isinstance(job, dict), f"ci.yml: job {job_id!r} is missing — the Branch Fixer dispatch moved"
        dispatch = [step for step in (job.get("steps") or []) if isinstance(step, dict) and step.get("name") == "Trigger Farna Control Branch Fixer"]
        assert len(dispatch) == 1, f"ci.yml job {job_id!r}: expected exactly one 'Trigger Farna Control Branch Fixer' step, found {len(dispatch)}"
        runs[job_id] = dispatch[0].get("run") or ""
    return runs


def test_branch_fixer_dispatch_uses_the_one_shared_policy() -> None:
    """Both CI dispatch steps must call the shared policy, never inline a copy.

    429 stays a bounded, retried capacity condition because the SHARED script
    owns the classification, the budget and the Retry-After handling; its own
    suite (``test_dispatch_with_retry_sh.py``) pins that behaviour. What this
    test pins is that ci.yml cannot drift back to a second copy.
    """
    workflow = _load_yaml(CI_YML)
    runs = _branch_fixer_dispatch_runs(workflow)
    jobs = workflow.get("jobs") or {}
    violations: list[str] = []
    for job_id, run in runs.items():
        if SHARED_DISPATCH_MARKER not in run:
            violations.append(f"  {job_id}: does not call {SHARED_DISPATCH_MARKER!r} — the dispatch policy must have ONE definition")
        if "DISPATCH_BODY=" not in run:
            violations.append(f"  {job_id}: does not pass DISPATCH_BODY to the shared script")
        if "DISPATCH_RESULT_FILE" not in run:
            violations.append(f"  {job_id}: does not read DISPATCH_RESULT_FILE — its own durable signal would be composed from guessed values rather than the observed last HTTP status / attempt count")
        for definition in INLINE_POLICY_DEFINITIONS:
            if definition in run:
                violations.append(f"  {job_id}: re-inlines the policy ({definition!r}) — call the shared script instead")
        if "GITHUB_STEP_SUMMARY" not in run:
            violations.append(f"  {job_id}: no job-specific run-summary line when the dispatch is not delivered")

        # Calling a repo script requires a checkout. Both jobs were
        # deliberately checkout-free before the migration (FAR-1997), so pin
        # exactly one shallow, credential-free checkout and the contents: read
        # permission it needs.
        job = jobs.get(job_id) or {}
        checkouts = [step for step in (job.get("steps") or []) if isinstance(step, dict) and str(step.get("uses", "")).startswith("actions/checkout@")]
        if len(checkouts) != 1:
            violations.append(f"  {job_id}: expected exactly one actions/checkout (for the script), found {len(checkouts)}")
        else:
            with_ = checkouts[0].get("with") or {}
            if with_.get("persist-credentials") is not False:
                violations.append(f"  {job_id}: the script checkout must set `persist-credentials: false`")
            if str(with_.get("fetch-depth")) != "1":
                violations.append(f"  {job_id}: the script checkout must be shallow (`fetch-depth: 1`)")
        permissions = job.get("permissions") or {}
        if str(permissions.get("contents", "")) != "read":
            violations.append(f"  {job_id}: job permissions must grant `contents: read` for the script checkout")
    assert not violations, "ci.yml Branch Fixer dispatch no longer uses the one shared policy:\n" + "\n".join(violations)


# --- Signing canary: identity is read from the EMBEDDED signature -----------
#
# The canary signs a throwaway COPY of whoami.exe. `Get-AuthenticodeSignature`
# reported the Windows SECURITY CATALOG signature of that file (SignatureType
# = Catalog, subject CN=Microsoft Windows..., thumbprint 3B77DB29...), because a
# catalog hash covers a PE except its certificate table - so a signed copy still
# matches the original's catalog entry, and the embedded Azure signature is
# never inspected. The original check asserted only on that catalog subject, so
# it could not pass for any correct signing run (observed run 39366248825).
#
# The fix reads the embedded signature from the PE certificate table, verifies
# it cryptographically, and collects the certificate of every SignerInfo -
# envelope plus nested (Azure Artifact Signing may dual-sign, carrying the
# customer identity in the SPC_NESTED_SIGNATURE attribute,
# OID 1.3.6.1.4.1.311.2.4.1). These tests pin the structural invariants.

SIGNING_CANARY_YML = WORKFLOWS / "signing-canary.yml"
SPC_NESTED_SIGNATURE_OID = "1.3.6.1.4.1.311.2.4.1"


def _verify_step_run_text() -> str:
    """Return the `run:` script of the 'Verify Authenticode signature' step."""
    wf = _load_yaml(SIGNING_CANARY_YML)
    steps = next(iter(wf["jobs"].values()))["steps"]
    step = next(s for s in steps if str(s.get("name", "")).startswith("Verify Authenticode signature"))
    return step["run"]


def test_signing_canary_does_not_assert_on_envelope_subject_alone() -> None:
    """The verification step must NOT contain the old predicate
    `$subject -notlike '*FARNA LABS LTD*'`, where `$subject` is the certificate
    `Get-AuthenticodeSignature` reported. That is the Windows catalog signature
    of a copy of whoami.exe, so the predicate could never pass."""
    run = _verify_step_run_text()
    violations: list[str] = []
    if "$subject -notlike" in run:
        violations.append("  signing-canary.yml: still uses the envelope-only `$subject -notlike` check; Get-AuthenticodeSignature reports the Windows catalog signer of a copied system file")
    if "*FARNA LABS LTD*" in run:
        violations.append("  signing-canary.yml: still uses the old literal '*FARNA LABS LTD*' pattern")
    assert not violations, "signing-canary.yml still asserts on the certificate Get-AuthenticodeSignature reported:\n" + "\n".join(violations)


def test_signing_canary_reads_and_verifies_the_embedded_signature() -> None:
    """The step must parse the PE certificate table itself and verify each
    embedded signature cryptographically, rather than trusting the certificate
    `Get-AuthenticodeSignature` returned (which is the catalog's)."""
    run = _verify_step_run_text()
    violations: list[str] = []
    if "Get-PeSignedDataBlobs" not in run:
        violations.append("  signing-canary.yml: does not walk the PE certificate table (WIN_CERTIFICATE entries)")
    if "CheckSignature" not in run:
        violations.append("  signing-canary.yml: does not verify the embedded signature (CheckSignature)")
    assert not violations, "signing-canary.yml does not read/verify the embedded signature:\n" + "\n".join(violations)


def test_signing_canary_traverses_nested_signatures() -> None:
    """The step must collect signer certificates from nested signatures by
    walking the SPC_NESTED_SIGNATURE attribute (OID 1.3.6.1.4.1.311.2.4.1)."""
    run = _verify_step_run_text()
    violations: list[str] = []
    if SPC_NESTED_SIGNATURE_OID not in run:
        violations.append(f"  signing-canary.yml: missing nested signature OID {SPC_NESTED_SIGNATURE_OID}")
    if "UnauthenticatedAttributes" not in run:
        violations.append("  signing-canary.yml: does not inspect SignerInfo.UnauthenticatedAttributes")
    if "SignedCms" not in run or ".Decode(" not in run:
        violations.append("  signing-canary.yml: does not decode nested SignedCms")
    assert not violations, "signing-canary.yml does not traverse nested signatures to find the company identity:\n" + "\n".join(violations)


def _company_pattern_from_workflow() -> str:
    """The company-identity regex the workflow matches signer subjects with."""
    run = _verify_step_run_text()
    match = re.search(r"\$companyPattern\s*=\s*'([^']+)'", run)
    assert match, "signing-canary.yml: `$companyPattern = '...'` assignment not found — update this test deliberately"
    return match.group(1)


def test_signing_canary_company_pattern_matches_identity() -> None:
    """The company pattern must match the identity-validation forms and must NOT
    match the Windows certificate the failing runs reported (run 39366248825)."""
    pattern = _company_pattern_from_workflow()
    for subject in (
        "CN=FARNA LABS LTD, O=FARNA LABS LTD, L=London, C=GB",
        "CN=Farnalabs Ltd, O=Farnalabs Ltd, L=London, C=GB",
        "CN=FARNALABS LTD",
    ):
        assert re.search(pattern, subject), f"company pattern {pattern!r} does not match {subject!r}"
    windows_subject = "CN=Microsoft Windows, O=Microsoft Corporation, L=Redmond, S=Washington, C=US"
    assert not re.search(pattern, windows_subject), f"company pattern {pattern!r} would accept the Windows certificate {windows_subject!r}"


def test_signing_canary_status_gate_remains() -> None:
    """The Authenticode status must still be validated as Valid."""
    run = _verify_step_run_text()
    violations: list[str] = []
    if "Valid" not in run or "Status" not in run:
        violations.append("  signing-canary.yml: missing Authenticode status check")
    assert not violations, "signing-canary.yml dropped the Authenticode status validation:\n" + "\n".join(violations)


# --- Sonar new-issues gate: blocking policy --------------------------------

#: The PR-scoped Sonar new-issues gate left the PR tier on 2026-11-27: ci.yml no
#: longer runs a SonarCloud analysis on a pull request, so there is no PR
#: analysis to query. The gate itself (and the blocking policy it enforces) moved
#: with the analysis into the merge-train validation, which is where these pins
#: now follow it. The train leaves `pr_number` empty and the gate reports a
#: notice instead of a false pass; a manual dispatch with a PR number gets the
#: full check.
VALIDATE_YML = WORKFLOWS / "merge-validate.yml"


def _sonar_new_issues_gate_step() -> dict:
    """Return the gate step dict from the merge-train validation workflow."""
    wf = _load_yaml(VALIDATE_YML)
    jobs = wf.get("jobs") or {}
    job = jobs.get("sonar-new-issues")
    assert isinstance(job, dict), "merge-validate.yml: sonar-new-issues job missing"
    steps = job.get("steps") or []
    target_name = "Gate on new blocking SonarCloud issues (PR only)"
    step = next(
        (s for s in steps if isinstance(s, dict) and s.get("name") == target_name),
        None,
    )
    assert step is not None, "merge-validate.yml: sonar-new-issues gate step not found"
    return step


def _run_script(step: dict) -> str:
    run = step.get("run") or ""
    assert isinstance(run, str), "run is not a string"
    assert run.strip(), "step has no run script"
    return run


def test_sonar_new_issues_gate_queries_bug_and_vulnerability() -> None:
    """The blocking query must include types=BUG,VULNERABILITY.

    A revert to a single unfiltered count (total > 0) would re-introduce the
    false-positive problem that this gate was designed to eliminate (MINOR
    TypeScript style rules and MAJOR parameter-count rules blocking PRs
    while zero bugs/vulnerabilities were present).
    """
    step = _sonar_new_issues_gate_step()
    run = _run_script(step)
    violations: list[str] = []
    if "types=BUG,VULNERABILITY" not in run:
        violations.append("  merge-validate.yml: sonar-new-issues step does not query types=BUG,VULNERABILITY")
    assert not violations, "sonar-new-issues no longer queries BUG+VULNERABILITY:\n" + "\n".join(violations)


def test_sonar_new_issues_gate_queries_critical_code_smells() -> None:
    """The blocking query must include types=CODE_SMELL with severities=BLOCKER,CRITICAL.

    The policy gates CODE_SMELL only at BLOCKER or CRITICAL severity. All
    other severities (INFO, MINOR, MAJOR) are non-blocking. A revert to a
    single unfiltered count or to a query without the severity filter would
    re-introduce false positives.
    """
    step = _sonar_new_issues_gate_step()
    run = _run_script(step)
    violations: list[str] = []
    if "types=CODE_SMELL" not in run:
        violations.append("  merge-validate.yml: sonar-new-issues step does not query types=CODE_SMELL")
    if "severities=BLOCKER,CRITICAL" not in run:
        violations.append("  merge-validate.yml: sonar-new-issues step does not filter CODE_SMELL to BLOCKER,CRITICAL")
    assert not violations, "sonar-new-issues no longer queries critical CODE_SMELL:\n" + "\n".join(violations)


def test_sonar_new_issues_gate_fail_closed_on_api_error() -> None:
    """The gate must still treat a non-200 / API error as a failure (fail-closed).

    The fail-closed semantics are load-bearing: an unknown state must never
    pass. This asserts the HTTP status is actually captured (so an API failure
    cannot be read as an empty result) and that every failure arm annotates and
    exits non-zero.
    """
    step = _sonar_new_issues_gate_step()
    run = _run_script(step)
    violations: list[str] = []
    # Capturing the status is what separates "the API failed" from "no issues".
    if "-w '%{http_code}'" not in run:
        violations.append("  merge-validate.yml: no HTTP status capture — cannot distinguish API failure from empty result")
    if '!= "200"' not in run:
        violations.append("  merge-validate.yml: no non-200 check — API errors would not fail closed")
    if "::error::" not in run:
        violations.append("  merge-validate.yml: no ::error:: annotation on API failure — failure would be silent")
    if "failing closed" not in run:
        violations.append("  merge-validate.yml: 'failing closed' phrase missing — fail-closed intent not documented in the failure path")
    if "exit 1" not in run:
        violations.append("  merge-validate.yml: a fail-closed arm does not exit non-zero")
    assert not violations, "sonar-new-issues no longer fails closed on API error:\n" + "\n".join(violations)


def test_sonar_new_issues_gate_is_retired_from_the_pr_tier() -> None:
    """The two 2026-11-27 Sonar job ids stay retired - they must not come back.

    On 2026-11-27 the PR tier stopped running a SonarCloud analysis, so the
    ``sonarcloud-scan`` and ``sonar-new-issues-gate`` jobs were retired from
    ci.yml; the analysis and its quality gate moved to the merge train. On
    FAR-2949 (2026-11-30) the PR tier regained a Sonar analysis under the NEW
    job id ``sonarcloud`` (pinned by
    test_pr_tier_sonar_scan_runs_the_new_issues_gate_without_coverage), because
    the train validates a branch and cannot run a PR-scoped count gate. That is
    a new, deliberate job - not a resurrection of these ids, which would drag
    the pre-2026-11-27 shape back in. This test keeps the two old ids retired so
    a re-add is a visible, deliberate change, never a silent restore of a gate
    that could once again no-op.
    """
    ci_wf = _load_yaml(CI_YML)
    jobs = ci_wf.get("jobs") or {}
    stale = [name for name in ("sonarcloud-scan", "sonar-new-issues-gate") if name in jobs]
    assert not stale, f"ci.yml resurrected the retired Sonar job id(s) {stale}; the PR tier's live Sonar gate is the `sonarcloud` job (FAR-2949). If you deliberately mean to bring the old ids back, update this test and the new-behaviour pin together."


def _sonarcloud_pr_job() -> dict:
    """Return the PR-tier ``sonarcloud`` job dict from ci.yml (FAR-2949)."""
    jobs = _load_yaml(CI_YML).get("jobs") or {}
    job = jobs.get("sonarcloud")
    assert isinstance(job, dict), "ci.yml: PR-tier `sonarcloud` job missing"
    return job


def _sonarcloud_pr_run_scripts(job: dict) -> str:
    return "\n".join(str(step.get("run") or "") for step in (job.get("steps") or []) if isinstance(step, dict))


def test_pr_tier_sonar_scan_runs_the_new_issues_gate_without_coverage() -> None:
    """FAR-2949: the PR tier runs a Sonar scan AND the PR-scoped count gate.

    The train validates a composed branch and passes no PR number, so it cannot
    run a PR-scoped count gate - which left the blocking policy inert until
    merge, where it is neither attributable to a PR nor fixable on the PR. The
    PR job must therefore: (a) run on ``pull_request``, (b) NOT import coverage
    (a PR tier produces no full coverage report), (c) NOT wait on the quality
    gate (``new_coverage`` would fail a coverage-less scan), and (d) run the
    SAME blocking count gate as merge-validate.yml (BUG/VULNERABILITY plus
    BLOCKER/CRITICAL CODE_SMELL), scoped to the PR. A regression on any of these
    turns the PR signal back into a silent pass, or fails a PR for coverage it
    was never supposed to produce.
    """
    on_block = _on_block(_load_yaml(CI_YML))
    assert "pull_request" in on_block, "ci.yml no longer triggers on pull_request"
    job = _sonarcloud_pr_job()
    condition = str(job.get("if") or "")
    run = _sonarcloud_pr_run_scripts(job)
    violations: list[str] = []
    if PR_ONLY_CONDITION not in condition:
        violations.append(f"  sonarcloud: job is not PR-only (`if:` = {condition!r})")
    # Coverage import disabled at scan time: an empty -D beats the props file.
    if "-Dsonar.python.coverage.reportPaths=" not in run:
        violations.append("  sonarcloud: Python coverage import not disabled (`-Dsonar.python.coverage.reportPaths=`)")
    if "-Dsonar.javascript.lcov.reportPaths=" not in run:
        violations.append("  sonarcloud: JS coverage import not disabled (`-Dsonar.javascript.lcov.reportPaths=`)")
    if "backend/coverage.xml" in run:
        violations.append("  sonarcloud: scan still names backend/coverage.xml - a PR tier produces no report")
    # Quality-gate wait disabled at scan time.
    if "-Dsonar.qualitygate.wait=false" not in run:
        violations.append("  sonarcloud: quality-gate wait not disabled (`-Dsonar.qualitygate.wait=false`)")
    # The SAME blocking count gate as merge-validate.yml, scoped to the PR.
    if "types=BUG,VULNERABILITY" not in run:
        violations.append("  sonarcloud: does not query types=BUG,VULNERABILITY")
    if "types=CODE_SMELL" not in run:
        violations.append("  sonarcloud: does not query types=CODE_SMELL")
    if "severities=BLOCKER,CRITICAL" not in run:
        violations.append("  sonarcloud: does not filter CODE_SMELL to BLOCKER,CRITICAL")
    if "pullRequest=${PR_NUMBER}" not in run:
        violations.append("  sonarcloud: issues query is not scoped to the PR (pullRequest=${PR_NUMBER})")
    if "BLOCKING_TOTAL=$((TOTAL_BV + TOTAL_CS))" not in run:
        violations.append("  sonarcloud: failing count is not the sum of the two blocking queries")
    # Fail closed: non-200, unparsable body, and a failed CE task all exit non-zero.
    if "-w '%{http_code}'" not in run:
        violations.append("  sonarcloud: no HTTP status capture - cannot distinguish an API failure from an empty result")
    if '!= "200"' not in run:
        violations.append("  sonarcloud: no non-200 check - API errors would not fail closed")
    if "api/ce/task?id=" not in run:
        violations.append("  sonarcloud: does not wait for the SonarCloud CE task before querying issues")
    if "::error::" not in run:
        violations.append("  sonarcloud: no ::error:: annotation - failures would be silent")
    # The fork / withheld-secret skip must be an explicit notice, never a silent pass.
    if "::notice::" not in run:
        violations.append("  sonarcloud: no ::notice:: for the fork / withheld-secret skip")
    if "head.repo.full_name" not in str(job) and "HEAD_REPO" not in run:
        violations.append("  sonarcloud: no fork check to decide whether the gate can run")
    assert not violations, "ci.yml PR-tier Sonar job no longer enforces the PR-scoped count gate (FAR-2949):\n" + "\n".join(violations)


def test_sonar_new_issues_gate_counts_only_the_blocking_subset() -> None:
    """Only the two blocking queries can contribute to the failing count.

    The gate lives in merge-validate.yml, and FAR-2949 mirrored the same
    blocking policy into the PR tier's ``sonarcloud`` job (see
    test_pr_tier_sonar_scan_runs_the_new_issues_gate_without_coverage). It used
    to also run
    a third, non-blocking query (INFO/MINOR/MAJOR smells) purely to emit a
    notice. The surviving implementation carries no such query at all, which is
    the strongest form of the same guarantee: nothing outside BUG/VULNERABILITY
    and BLOCKER/CRITICAL CODE_SMELL can ever reach the count the gate fails on.
    This pins that shape - exactly two issues queries, and a total that is their
    sum - so re-adding a query that could fail the gate is a deliberate, visible
    change rather than a silent widening.
    """
    step = _sonar_new_issues_gate_step()
    run = _run_script(step)
    violations: list[str] = []
    queries = run.count("/api/issues/search")
    if queries != 2:
        violations.append(f"  merge-validate.yml: expected exactly 2 issues queries (BUG/VULNERABILITY + BLOCKER/CRITICAL smells), found {queries}")
    if "BLOCKING_TOTAL=$((TOTAL_BV + TOTAL_CS))" not in run:
        violations.append("  merge-validate.yml: the failing count is not the sum of the two blocking queries")
    assert not violations, "sonar-new-issues no longer counts only the blocking subset:\n" + "\n".join(violations)


def _train_sonar_job() -> dict:
    """Return the train ``sonar`` job dict from merge-validate.yml (FAR-2949)."""
    jobs = _load_yaml(VALIDATE_YML).get("jobs") or {}
    job = jobs.get("sonar")
    assert isinstance(job, dict), "merge-validate.yml: `sonar` job missing"
    return job


def test_train_sonar_waits_for_frontend_and_requires_its_coverage() -> None:
    """FAR-2949: the train `sonar` job must not race `frontend` for coverage.

    The frontend-coverage download in `sonar` is now FATAL when the artifact is
    missing. If `sonar` were sequenced only after `coverage` (which does not
    produce that artifact), the download could run while `frontend` was still
    uploading it and fail the train with a misleading "frontend job must produce
    coverage" message. Two pins, in one test:

    * ``sonar.needs`` includes ``frontend`` (and still ``coverage``): the
      backend coverage.xml and the frontend lcov are BOTH hard dependencies.
    * the download step FAILS (``::error::`` + non-zero exit) on a missing
      artifact instead of warning and continuing, so JavaScript new-code
      coverage can never silently vanish.

    ``coverage`` also downloads the frontend-coverage artifact for the
    changed-lines JS leg, so it is pinned to need ``frontend`` too - otherwise
    that leg silently falls back to ``--allow-missing-js-report``.
    """
    job = _train_sonar_job()
    needs = job.get("needs") or []
    violations: list[str] = []
    if "frontend" not in needs:
        violations.append("  sonar: needs does not include `frontend` - the frontend-coverage download can race the producing job")
    if "coverage" not in needs:
        violations.append("  sonar: needs no longer includes `coverage` - backend coverage.xml is still required")
    steps = job.get("steps") or []
    step = next(
        (s for s in steps if isinstance(s, dict) and s.get("name") == "Download frontend coverage report (from the frontend job)"),
        None,
    )
    if step is None:
        violations.append("  sonar: frontend-coverage download step not found")
    else:
        run = _run_script(step)
        if "::error::" not in run:
            violations.append("  sonar: frontend-coverage download does not emit ::error:: on a missing artifact")
        if "exit 1" not in run:
            violations.append("  sonar: frontend-coverage download does not exit non-zero on a missing artifact")
        if "::warning::" in run:
            violations.append("  sonar: frontend-coverage download still warns and continues instead of failing")
        if "must produce coverage" not in run:
            violations.append("  sonar: frontend-coverage failure does not name the frontend job as the cause")
    coverage_needs = ((_load_yaml(VALIDATE_YML).get("jobs") or {}).get("coverage") or {}).get("needs") or []
    if "frontend" not in coverage_needs:
        violations.append("  coverage: needs does not include `frontend` - its changed-lines JS leg can silently miss the lcov")
    assert not violations, "merge-validate.yml train sonar/coverage no longer order after frontend and require its coverage (FAR-2949):\n" + "\n".join(violations)


def test_train_sonar_uses_pull_request_mode_for_a_validation_pr() -> None:
    """Non-main validation refs with a PR number must use explicit PR analysis.

    SonarCloud FREE org farnalabs rejects non-main branch analysis but allows
    pull-request analysis. The merge-train scan therefore needs a PR mode for a
    draft validation PR passed via ``pr_number``: the scanner CLI must receive
    the explicit GitHub PR properties (key/branch/base, provider, repository,
    revision) and must not be pinned to ``sonar.branch.name`` in that mode. The
    main-ref pin and the quality gate must remain in place.
    """
    job = _train_sonar_job()
    steps = [step for step in (job.get("steps") or []) if isinstance(step, dict)]
    step = next((s for s in steps if s.get("name") == "SonarCloud scan"), None)
    assert step is not None, "merge-validate.yml: sonar SonarCloud scan step missing"
    env = step.get("env") or {}
    run = _run_script(step)
    violations: list[str] = []
    expected_env = {
        "PR_NUMBER": "${{ inputs.pr_number }}",
        "PR_BRANCH": "${{ inputs.ref }}",
        "BASE_BRANCH": "${{ inputs.base_ref }}",
    }
    for key, value in expected_env.items():
        if env.get(key) != value:
            violations.append(f"  sonar scan: env {key} is {env.get(key)!r}, expected {value!r}")
    main_pin = str(env.get("MERGE_TIER_SONAR_BRANCH") or "")
    if "inputs.ref == 'main'" not in main_pin:
        violations.append("  sonar scan: MERGE_TIER_SONAR_BRANCH no longer detects the main ref")
    if "refs/heads/main" not in main_pin:
        violations.append("  sonar scan: MERGE_TIER_SONAR_BRANCH no longer detects refs/heads/main")
    for prop in (
        "-Dsonar.pullrequest.key=${PR_NUMBER}",
        "-Dsonar.pullrequest.branch=${PR_BRANCH}",
        "-Dsonar.pullrequest.base=${BASE_BRANCH}",
        "-Dsonar.pullrequest.provider=github",
        "-Dsonar.pullrequest.github.repository=farnalabs/farna-control",
        "-Dsonar.scm.revision=${HEAD_SHA}",
    ):
        if prop not in run:
            violations.append(f"  sonar scan: missing PR-mode property {prop!r}")
    main_guard = 'if [ -n "${MERGE_TIER_SONAR_BRANCH:-}" ]'
    pr_guard = 'elif [ -n "${PR_NUMBER:-}" ]'
    if main_guard not in run:
        violations.append("  sonar scan: main-branch pin guard missing")
    if pr_guard not in run:
        violations.append("  sonar scan: PR-mode guard missing")
    if main_guard in run and pr_guard in run and run.index(main_guard) > run.index(pr_guard):
        violations.append("  sonar scan: PR mode is checked before the main-ref pin, so main with a PR number would not pin main")
    if "sonar.qualitygate.wait=false" in run:
        violations.append("  sonar scan: disables the SonarCloud quality gate wait")
    assert not violations, "merge-validate.yml sonar scan no longer supports pull-request mode for validation PRs:\n" + "\n".join(violations)


# --- FAR-2139: the deploy escalation email edge is one shared implementation --


DEPLOY_WATCHDOG_YML = WORKFLOWS / "deploy-watchdog.yml"
DEPLOY_STALENESS_YML = WORKFLOWS / "deploy-staleness-check.yml"

#: The step in each workflow whose conclusion IS the durable health state
#: vector the next tick reads back. Renaming it without updating the notify
#: step's ``VERDICT_STEP_NAME`` silently degrades the previous verdict to
#: UNKNOWN - fail loud here instead.
WATCHDOG_VERDICT_STEP = "Fail the run when the deploy watchdog is unhealthy"
STALENESS_VERDICT_STEP = "Fail the run when deploy health is unhealthy"

#: The single shared transition step both workflows call.
SHARED_NOTIFY_SCRIPT = "bash .github/scripts/deploy-health-notify.sh"


def _all_steps(path: Path) -> list[dict]:
    steps: list[dict] = []
    for job in (_load_yaml(path).get("jobs") or {}).values():
        if isinstance(job, dict):
            steps.extend(step for step in job.get("steps") or [] if isinstance(step, dict))
    return steps


def _step_named(path: Path, name: str) -> dict:
    for step in _all_steps(path):
        if step.get("name") == name:
            return step
    raise AssertionError(f"{path.name}: no step named {name!r}")


def test_deploy_escalations_share_one_email_implementation() -> None:
    """Both deploy escalation workflows email through ONE shared step.

    FAR-2116 added the transition email to the staleness check; FAR-2139 gives
    the watchdog the same edge. Two copies of a transition decision and a
    message format WILL drift (the whole ticket is about an escalation channel
    that looked present and reached nobody), so the SMTP send lives only in
    ``.github/scripts/deploy-health-notify.sh`` and both workflows call it.
    """
    violations: list[str] = []
    for path in (DEPLOY_WATCHDOG_YML, DEPLOY_STALENESS_YML):
        raw = path.read_text(encoding="utf-8")
        if SHARED_NOTIFY_SCRIPT not in raw:
            msg = f"  {path.name}: does not invoke the shared transition step ({SHARED_NOTIFY_SCRIPT})"
            violations.append(msg)
        if "smtplib" in raw:
            msg = f"  {path.name}: carries its own inline SMTP send - the shared step is the only one"
            violations.append(msg)
    assert not violations, "deploy escalation emails are not shared:\n" + "\n".join(violations)


def test_deploy_watchdog_email_fires_on_the_transition_not_per_tick() -> None:
    """The watchdog's email step must run on every outcome and name the verdict
    step whose conclusion encodes the previous verdict.

    ``if: always()`` matters: the recovery email is sent from the tick whose
    own evaluation is healthy, and a step gated on ``success()`` would be
    skipped by the very failure that opens the incident.
    """
    step = _step_named(DEPLOY_WATCHDOG_YML, "Email the operator on a deploy-health transition")
    condition = str(step.get("if") or "")
    env = step.get("env") or {}
    violations: list[str] = []
    if "always()" not in condition:
        violations.append(f"  notify step condition must contain always(), got {condition!r}")
    if str(env.get("VERDICT_STEP_NAME") or "") != WATCHDOG_VERDICT_STEP:
        msg = f"  notify step VERDICT_STEP_NAME is {env.get('VERDICT_STEP_NAME')!r}"
        violations.append(msg)
    if "steps.watchdog.outputs.healthy" not in str(env.get("CURRENT_HEALTHY") or ""):
        msg = "  notify step must read the watchdog's structured health verdict"
        violations.append(msg)
    # The step it names must actually exist, or the previous verdict is always UNKNOWN.
    assert any(s.get("name") == WATCHDOG_VERDICT_STEP for s in _all_steps(DEPLOY_WATCHDOG_YML)), f"deploy-watchdog.yml: state-vector step {WATCHDOG_VERDICT_STEP!r} is missing"
    assert not violations, "watchdog transition email is not wired:\n" + "\n".join(violations)


def test_deploy_watchdog_ticket_leg_is_gated_on_the_health_verdict() -> None:
    """The Linear ticket leg keys on the evaluated health, never on ``failure()``.

    ``failure()`` cannot distinguish "deploy.yml is broken" from "the checkout
    broke", and it can never fire for an UNKNOWN verdict. The ticket must gate
    on the structured ``healthy == 'false'`` output so both escalation states
    (exhausted self-heal, failed re-dispatch) raise a ticket and nothing else
    does.
    """
    step = _step_named(DEPLOY_WATCHDOG_YML, "Create Linear ticket on watchdog escalation")
    condition = str(step.get("if") or "")
    violations: list[str] = []
    if "failure()" in condition:
        violations.append(f"  ticket leg still gates on failure(): {condition!r}")
    if "steps.watchdog.outputs.healthy == 'false'" not in condition:
        violations.append(f"  ticket leg must gate on healthy == 'false', got {condition!r}")
    verdict = _step_named(DEPLOY_WATCHDOG_YML, WATCHDOG_VERDICT_STEP)
    if "steps.watchdog.outputs.healthy == 'false'" not in str(verdict.get("if") or ""):
        msg = "  state-vector step must FAIL only on healthy == 'false' (otherwise the run is never red)"
        violations.append(msg)
    assert not violations, "watchdog ticket leg is not gated on the health verdict:\n" + "\n".join(violations)


# --- FAR-2152: a throttled deploy must never read as a deploy ---------------
#
# A throttled `deploy.yml` run concludes SUCCESS while shipping nothing and
# skipping every pre-deploy gate. In `gh run list` it is indistinguishable from
# a real deploy (2026-10-25: four "successful" runs between 12:03Z and 12:44Z
# deployed nothing, so a four-hour regression stayed invisible). The workflow
# now publishes a machine-readable `deployed` signal from the throttle and
# gates every deploy-assuming job on it. These tests pin that wiring: the run
# conclusion is never the gate, the throttled path keeps its NO DEPLOY marker,
# and a future edit cannot re-open the production path for a throttled run.

DEPLOY_YML = WORKFLOWS / "deploy.yml"

#: The throttle's decision step - the ONLY place `deployed` may be emitted.
THROTTLE_CHECK_STEP = "Check last deploy attempt time"

#: The machine-readable "did this run deploy?" gate every downstream job uses.
DEPLOYED_GATE = "needs.deploy-throttle.outputs.deployed == 'true'"

#: The marker a throttled run's summary must lead with (FAR-954, kept).
NO_DEPLOY_MARKER = "NO DEPLOY — throttled"

#: The five atomic pre-deploy gates. Nothing may deploy while one is skipped.
PRE_DEPLOY_GATE_JOBS = (
    "backend-lint",
    "backend-unit",
    "frontend-checks",
    "integration-tests",
    "security-audit",
)

#: Every job that assumes a deploy happened must gate on DEPLOYED_GATE.
DEPLOY_ASSUMING_JOBS = (
    *PRE_DEPLOY_GATE_JOBS,
    "pre-deploy-gate",
    "deploy-staging",
    "staging-e2e",
    "deploy-production",
    "prod-smoke",
    "notify-deploy-failure",
)


def _deploy_jobs() -> dict:
    jobs = _load_yaml(DEPLOY_YML).get("jobs") or {}
    assert isinstance(jobs, dict), "deploy.yml: jobs is not a mapping"
    return jobs


def _throttle_script() -> str:
    return str(_step_named(DEPLOY_YML, THROTTLE_CHECK_STEP).get("run") or "")


def test_deploy_throttle_emits_deployed_in_lockstep_with_should_deploy() -> None:
    """Every branch of the throttle must publish `deployed` alongside `should_deploy`.

    The `deployed` output is the gate downstream jobs read; a branch that
    writes only `should_deploy` leaves `deployed` empty, and an empty gate is
    neither true nor false - the job silently stops running (or, worse, a
    future `!= 'false'`-shaped gate starts). Emit both on every path.
    """
    script = _throttle_script()
    violations: list[str] = []
    for value in ("true", "false"):
        should_writes = script.count(f'echo "should_deploy={value}"')
        deployed_writes = script.count(f'echo "deployed={value}"')
        if should_writes != deployed_writes:
            msg = f"  should_deploy={value} written {should_writes}x but deployed={value} {deployed_writes}x"
            violations.append(msg)
    if 'echo "should_deploy=' not in script:
        violations.append("  the throttle step no longer writes should_deploy at all")
    # The job output must expose the step's `deployed` value.
    outputs = (_deploy_jobs().get("deploy-throttle") or {}).get("outputs") or {}
    if str(outputs.get("deployed") or "") != "${{ steps.check.outputs.deployed }}":
        msg = f"  deploy-throttle.outputs.deployed is {outputs.get('deployed')!r}, expected the check step's output"
        violations.append(msg)
    assert not violations, "deploy.yml throttle does not emit deployed in lockstep:\n" + "\n".join(violations)


def test_deploy_throttle_declares_and_emits_last_deploy_on_every_branch() -> None:
    """Every throttle branch must publish the ``last_deploy`` observation.

    FAR-954 hoisted the anchor observation so the status summary can say WHEN the
    last real deploy was without re-deriving it. force_deploy is the documented
    exception (it reports last_deploy unknown) but still emits the key, so the
    summary never fabricates a value. Pin the job output and one emission per
    should_deploy branch, so a future edit cannot drop the pass-through or a
    single branch silently.
    """
    outputs = (_deploy_jobs().get("deploy-throttle") or {}).get("outputs") or {}
    violations: list[str] = []
    if str(outputs.get("last_deploy") or "") != "${{ steps.check.outputs.last_deploy }}":
        violations.append(f"  deploy-throttle.outputs.last_deploy is {outputs.get('last_deploy')!r}")
    script = _throttle_script()
    should_writes = script.count('echo "should_deploy=')
    last_writes = script.count('echo "last_deploy=${LAST}"')
    if should_writes == 0:
        violations.append("  the throttle step no longer writes should_deploy at all")
    if last_writes != should_writes:
        violations.append(f"  {should_writes} should_deploy write(s) but {last_writes} last_deploy write(s) - a branch dropped the observation")
    assert not violations, "deploy.yml throttle does not emit last_deploy on every branch:\n" + "\n".join(violations)


def test_deploy_throttle_targets_the_resolved_run_sha_not_github_sha() -> None:
    """A manual RC dispatch deploys ``release_sha``, so the SHA gate must use run_sha.

    ``github.sha`` is only the dispatch ref's HEAD (usually main). When a manual
    RC dispatch supplies ``release_sha``, the deploy target is that SHA, resolved
    once by the run_identity step as ``run_sha``. Comparing production against
    ``github.sha`` reports a spurious ``up_to_date`` (and skips the RC deploy)
    whenever the dispatch ref already matches production.
    """
    env = _step_named(DEPLOY_YML, THROTTLE_CHECK_STEP).get("env") or {}
    target = env.get("TARGET_SHA")
    assert target == "${{ steps.run_identity.outputs.run_sha }}", f"TARGET_SHA must be the resolved run SHA (release_sha when supplied), got {target!r}"


def test_deploy_throttle_ignores_a_non_sha_healthz_version_fallback() -> None:
    """The healthz fallback returns a semver version, never a commit SHA.

    ``ReadinessResponse.version`` is semver (e.g. ``0.3.335``), so accepting it as
    ``PROD_SHA`` makes it impossible to ever match ``TARGET_SHA``: an unreadable
    ``/api/v1/deployment`` would look like "production is behind" and silently
    redeploy instead of failing loud. Only a SHA-shaped value may be used.
    """
    script = _throttle_script()
    assert 'get("version")' in script, "the healthz fallback must read ReadinessResponse.version"
    assert 'PROD_HEALTH_VERSION="$(printf' in script, "the version must be captured before any SHA-shape check"
    assert "grep -Eq '^[0-9a-fA-F]{7,40}$'" in script, "the version fallback must be gated on a commit-SHA shape"
    assert 'PROD_SHA="$PROD_HEALTH_VERSION"' in script, "only the shape-checked version may populate PROD_SHA"


def test_deploy_throttle_sha_gate_skips_when_production_matches_the_target() -> None:
    """The SHA gate must skip a no-op tick with ``skip_reason=up_to_date``.

    The six-hourly schedule fires whether or not main moved; a production that
    already runs the target commit must cost seconds, not a full pipeline. Pin
    the comparison and the emitted outputs so a future edit cannot turn the
    primary "is there work?" decision back into a silent full run (or a false
    deploy).
    """
    script = _throttle_script()
    assert 'if [ "$PROD_SHA" = "$TARGET_SHA" ]; then' in script, "the SHA gate must compare production against the target commit"
    up_to_date = script.split('if [ "$PROD_SHA" = "$TARGET_SHA" ]; then', 1)[1].split("fi", 1)[0]
    for emitted in ('echo "should_deploy=false"', 'echo "deployed=false"', 'echo "skip_reason=up_to_date"'):
        assert emitted in up_to_date, f"the up_to_date branch must emit {emitted!r}"
    assert "exit 0" in up_to_date, "an up_to_date tick must exit 0 (a successful no-op)"


def test_deploy_throttle_sha_gate_fails_loud_when_a_sha_is_unreadable() -> None:
    """An unreadable production/target SHA must FAIL the gate, never skip silently.

    A deploy workflow that concludes success without deploying is the worst
    failure mode (FAR-528 lineage): a silent skip on an unreadable SHA would
    starve production while every run stays green. Pin the ::error:: and the
    non-zero exit.
    """
    script = _throttle_script()
    assert 'if [ -z "$PROD_SHA" ] || [ -z "$TARGET_SHA" ]; then' in script, "the gate must fail on EITHER SHA being empty"
    unreadable = script.split('if [ -z "$PROD_SHA" ] || [ -z "$TARGET_SHA" ]; then', 1)[1].split("fi", 1)[0]
    assert "::error::" in unreadable, "an unreadable SHA must emit ::error::"
    assert "exit 1" in unreadable, "an unreadable SHA must fail the step loudly (exit 1), never skip"


def test_deploy_throttle_interval_is_clamped_below_the_schedule_period() -> None:
    """The secondary interval rate-limit must be clamped below the schedule period.

    The repo variable ``DEPLOY_INTERVAL_HOURS`` can be set ABOVE the six-hourly
    schedule period (it was 8h when the schedule landed). An interval >= the
    period makes the throttle skip every other tick and pushes the real cadence
    to ~12h, beyond the staleness grace - silently restoring the starvation the
    schedule exists to prevent. The clamp must derive from the schedule period,
    not a hard-coded 5, so it cannot drift if the cron changes.
    """
    script = _throttle_script()
    assert "SCHEDULE_PERIOD_HOURS=6" in script, "the throttle must declare the schedule period it clamps against"
    assert 'if [ "$INTERVAL_HOURS" -gt $((SCHEDULE_PERIOD_HOURS - 1)) ]; then' in script, "the interval must be clamped below the schedule period"
    assert "INTERVAL_HOURS=$((SCHEDULE_PERIOD_HOURS - 1))" in script, "the clamp must set the effective interval below the period"


def test_deploy_throttle_status_distinguishes_up_to_date_from_throttled() -> None:
    """An up_to_date skip must not surface as 'THROTTLED - NO DEPLOY'.

    Production already matching the target is not a throttle, so the status job
    name and summary must name the up_to_date case separately while keeping the
    throttle marker for the genuine throttle reasons.
    """
    display_name = str((_deploy_jobs().get("deploy-throttle-status") or {}).get("name") or "")
    assert "skip_reason == 'up_to_date'" in display_name, "the status job name must branch on the up_to_date skip reason"
    assert "UP TO DATE" in display_name, "the status job name must label an up_to_date skip"
    assert "THROTTLED - NO DEPLOY" in display_name, "the genuine throttle reasons must keep the throttle marker"
    summary = str(_step_named(DEPLOY_YML, "Write throttle/deploy summary annotation").get("run") or "")
    assert 'if [ "$SKIP_REASON" = "up_to_date" ]; then' in summary, "the summary must branch on up_to_date"
    assert "UP TO DATE — NO DEPLOYMENT PERFORMED" in summary, "the summary annotation must not call an up_to_date skip throttled"


def test_production_deploy_is_unreachable_with_deployed_false() -> None:
    """`deploy-production` must be hard-gated on `deployed == 'true'`.

    This is the exact hole FAR-2152 found: the job's `always()` condition plus
    the documented `skip_staging_e2e` bypass made it reachable in a THROTTLED
    run (`workflow_dispatch -f skip_staging_e2e=true` skips staging-e2e, whose
    result then does not block the `always()` branch) - a throttle bypass that
    deployed production while the throttle said "deploy nothing".
    """
    job = _deploy_jobs().get("deploy-production") or {}
    condition = str(job.get("if") or "")
    needs = job.get("needs") or []
    violations: list[str] = []
    if DEPLOYED_GATE not in condition:
        violations.append(f"  deploy-production if does not require {DEPLOYED_GATE!r} (got {condition!r})")
    if "deploy-throttle" not in needs:
        violations.append(f"  deploy-production does not declare deploy-throttle in needs (got {needs!r})")
    # The bypass must be ANDed with the gate, never able to stand alone.
    if "skip_staging_e2e" in condition and DEPLOYED_GATE in condition and condition.index(DEPLOYED_GATE) > condition.index("skip_staging_e2e"):
        violations.append("  the skip_staging_e2e bypass is evaluated before the deployed gate")
    assert not violations, "a throttled run can reach the production deploy step:\n" + "\n".join(violations)


def test_every_deploy_assuming_job_is_gated_on_deployed() -> None:
    """Every deploy-assuming job reads the `deployed` signal, not the run result.

    A job gated on `always()` + a sibling result (or on nothing at all, relying
    on an implicit `success()`) is reachable whenever the sibling chain happens
    to line up - which is how a throttled run skipped every pre-deploy gate
    while still concluding success.
    """
    jobs = _deploy_jobs()
    violations: list[str] = []
    for job_id in DEPLOY_ASSUMING_JOBS:
        job = jobs.get(job_id)
        if not isinstance(job, dict):
            violations.append(f"  deploy.yml: job {job_id!r} is missing - update this guard deliberately")
            continue
        condition = str(job.get("if") or "")
        needs = job.get("needs") or []
        if DEPLOYED_GATE not in condition:
            violations.append(f"  {job_id}: if does not require {DEPLOYED_GATE!r} (got {condition!r})")
        if "deploy-throttle" not in needs:
            violations.append(f"  {job_id}: needs does not include deploy-throttle (got {needs!r})")
    assert not violations, "deploy-assuming jobs are not gated on deployed:\n" + "\n".join(violations)


def test_no_pre_deploy_gate_can_be_skipped_while_deploying() -> None:
    """A run with `deployed == 'true'` must not be able to skip a pre-deploy gate.

    The five atomic gates must carry NOTHING but the deployed gate in their
    `if:` - any extra condition is another way to skip a gate while still
    shipping. `staging-e2e` is the one documented exception (the
    `skip_staging_e2e` dispatch input), and it must be ANDed with the gate.
    """
    jobs = _deploy_jobs()
    allowed_extra = {"staging-e2e": "skip_staging_e2e"}
    violations: list[str] = []
    for job_id in PRE_DEPLOY_GATE_JOBS:
        condition = str((jobs.get(job_id) or {}).get("if") or "")
        if condition != DEPLOYED_GATE:
            violations.append(f"  {job_id}: if must be exactly {DEPLOYED_GATE!r}, got {condition!r}")
    for job_id, extra in allowed_extra.items():
        condition = str((jobs.get(job_id) or {}).get("if") or "")
        if extra not in condition:
            violations.append(f"  {job_id}: documented bypass {extra!r} disappeared from its condition")
        if DEPLOYED_GATE not in condition:
            violations.append(f"  {job_id}: documented bypass is not ANDed with {DEPLOYED_GATE!r}")
    assert not violations, "a pre-deploy gate can be skipped while deploying:\n" + "\n".join(violations)


def test_throttled_path_keeps_the_no_deploy_marker() -> None:
    """The throttled path must still say, in plain words, that nothing deployed.

    FAR-954 made the run legible; FAR-2152 must not lose that while adding the
    machine-readable gate. Both the job display name and the step summary have
    to carry the marker, so a reader scanning the Actions UI cannot mistake a
    green throttled run for a deploy.
    """
    throttle_status = _deploy_jobs().get("deploy-throttle-status") or {}
    display_name = str(throttle_status.get("name") or "")
    summary = str(_step_named(DEPLOY_YML, "Write throttle/deploy summary annotation").get("run") or "")
    script = _throttle_script()
    violations: list[str] = []
    if "THROTTLED - NO DEPLOY" not in display_name:
        violations.append(f"  deploy-throttle-status name lost 'THROTTLED - NO DEPLOY' (got {display_name!r})")
    if NO_DEPLOY_MARKER not in summary:
        violations.append(f"  the run summary no longer leads with {NO_DEPLOY_MARKER!r}")
    if f'write_verdict "{NO_DEPLOY_MARKER}' not in script:
        msg = f"  the throttle's own verdict summary no longer leads with {NO_DEPLOY_MARKER!r}"
        violations.append(msg)
    assert not violations, "the throttled path lost its NO DEPLOY marker:\n" + "\n".join(violations)


def test_throttle_anchor_is_the_deploy_job_conclusion_not_the_run_conclusion() -> None:
    """The throttle window anchors on a JOB conclusion, never a RUN conclusion.

    FAR-2152's suspected livelock: if the throttle counted *successful runs*, a
    throttled success would reset the window that throttled it and the pipeline
    would never deploy again. It does not - it requires the
    "Deploy to control.farna.dev" JOB to have concluded `success`, and a throttled
    run skips that job (`skipped`), so a throttled run can never be the anchor.
    Verified against the 2026-10-25 history: the throttle anchored on run
    40183128848 (created 10:02:33Z, deploy job success), skipped the 11:24-12:44Z
    re-dispatches, and passed at 13:02:14Z - anchor + 3h exactly.

    Pin the input and the arithmetic so a future edit cannot reintroduce the
    livelock by reading the run's own conclusion.
    """
    script = _throttle_script()
    violations: list[str] = []
    if 'select(.name == "Deploy to control.farna.dev") | .conclusion' not in script:
        violations.append("  the anchor no longer selects the Deploy to control.farna.dev JOB conclusion")
    if 'DEPLOY_JOB_CONCLUSION" = "success"' not in script:
        violations.append("  the anchor no longer requires the deploy job to have concluded success")
    if "--json databaseId,conclusion" in script:
        msg = "  the run list now fetches a run-level conclusion - a throttled success could reset its own window"
        violations.append(msg)
    # The arithmetic the anchor feeds: strictly-less-than throttles, and the
    # next-eligible time is derived from the SAME anchor.
    if "DIFF_H=$(( (NOW_TS - LAST_TS) / 3600 ))" not in script:
        violations.append("  the hours-since-deploy arithmetic changed shape")
    if 'if [ "$DIFF_H" -lt "$INTERVAL_HOURS" ]' not in script:
        violations.append("  the throttle no longer skips on a strict DIFF_H < INTERVAL_HOURS")
    if "NEXT_TS=$((LAST_TS + INTERVAL_HOURS * 3600))" not in script:
        violations.append("  next-deploy time is no longer derived from the same anchor")
    if "--jq '.created_at'" not in script:
        violations.append("  the anchor timestamp is no longer the run's created_at")
    assert not violations, "the throttle anchor is not a real-deploy signal:\n" + "\n".join(violations)


def test_production_deploy_waits_for_active_sandbox_runs_before_fly_swap() -> None:
    """The production worker is not replaced while sandbox work is active."""
    production_steps = (_deploy_jobs().get("deploy-production") or {}).get("steps") or []
    names = [step.get("name") for step in production_steps if isinstance(step, dict)]
    assert "Wait for active sandbox runs to finish (production)" in names
    wait_step = next(step for step in production_steps if isinstance(step, dict) and step.get("name") == "Wait for active sandbox runs to finish (production)")
    script = str(wait_step.get("run") or "")
    deploy_index = names.index("Deploy to farna-control")
    wait_index = names.index("Wait for active sandbox runs to finish (production)")
    assert wait_index < deploy_index
    assert "/api/v1/deployment" in script
    assert "active_sandbox_runs" in script
    assert "exit 1" in script


# --- FAR-2656: a from-zero deploy pre-creates the worker process group ------

#: (job id, from-zero pre-create step name, main deploy step name, Fly config).
FROM_ZERO_LEGS = (
    (
        "deploy-staging",
        "Pre-create worker process group from zero machines (staging)",
        "Deploy to staging-farna-control",
        "deploy/fly/fly.staging.toml",
    ),
    (
        "deploy-production",
        "Pre-create worker process group from zero machines (production)",
        "Deploy to farna-control",
        "fly.toml",
    ),
)


def _fly_config_app(relative_path: str) -> str:
    """The ``app = '...'`` a Fly config declares — the deploy target's truth."""
    path = REPO / relative_path
    assert path.exists(), f"Fly config missing: {path}"
    match = re.search(r"^app\s*=\s*['\"]([^'\"]+)['\"]", path.read_text(encoding="utf-8"), re.MULTILINE)
    assert match, f"{path.name}: no top-level app = '...' declaration"
    return match.group(1)


def test_from_zero_deploy_precreates_the_worker_process_group_first() -> None:
    """A deploy onto an app with no machines must create the worker FIRST.

    ``fly deploy`` gates on the app's ``[[http_service.checks]]`` probe of
    ``/healthz/ready``, and that probe requires a live worker. On a brand-new
    or fully scaled-to-zero app no machines exist, so the app machine comes up,
    readiness returns 503 indefinitely, and the deploy times out before it ever
    creates the worker - the release never lands (observed twice against a
    zero-machine deployment). The fix pre-creates the worker process group from
    the SAME pre-built image whenever the app reports zero app/worker machines.

    This test pins the wiring that makes it real rather than a comment: the
    step exists on both legs, it runs BEFORE the main deploy step, it is gated
    on an actual zero-machine count, it ships the same image/config variables
    as the main deploy, and it fails loudly rather than silently skipping when
    the machine list cannot be read.
    """
    violations: list[str] = []
    jobs = _deploy_jobs()
    for job_id, precreate_name, deploy_name, config_path in FROM_ZERO_LEGS:
        job = jobs.get(job_id)
        if not isinstance(job, dict):
            violations.append(f"  {job_id}: job is missing")
            continue
        job_env = {str(key): str(value) for key, value in (job.get("env") or {}).items()}
        steps = [step for step in job.get("steps") or [] if isinstance(step, dict)]
        names = [str(step.get("name") or "") for step in steps]
        if precreate_name not in names:
            violations.append(f"  {job_id}: no step named {precreate_name!r} - the from-zero pre-create is gone")
            continue
        if deploy_name not in names:
            violations.append(f"  {job_id}: no step named {deploy_name!r}")
            continue
        precreate_index = names.index(precreate_name)
        deploy_index = names.index(deploy_name)
        if precreate_index > deploy_index:
            violations.append(f"  {job_id}: {precreate_name!r} (index {precreate_index}) runs after {deploy_name!r} (index {deploy_index})")
        script = str(steps[precreate_index].get("run") or "")
        main_script = str(steps[deploy_index].get("run") or "")
        # Gated on a real zero-machine count, never on a toggle or a guess.
        if "flyctl machines list" not in script or "--json" not in script:
            violations.append(f"  {job_id}: the from-zero step no longer counts machines with 'flyctl machines list --json'")
        if "jq" not in script:
            violations.append(f"  {job_id}: the from-zero step no longer reduces the machine list with jq")
        if "-ne 0" not in script:
            violations.append(f"  {job_id}: the from-zero step is not gated on a zero-machine count")
        if "skipping from-zero pre-create" not in script:
            violations.append(f"  {job_id}: the machines-present path is no longer logged")
        # The fix itself: the worker process group is created from the same
        # pre-built image the main deploy ships.
        if "--process-groups worker" not in script:
            violations.append(f"  {job_id}: the from-zero step no longer pre-creates the worker process group")
        if "$IMAGE_REF" not in script:
            violations.append(f"  {job_id}: the from-zero step does not ship the main deploy's $IMAGE_REF")
        # A machine-list failure (missing app, Fly API error) must fail loudly.
        if "exit 1" not in script:
            violations.append(f"  {job_id}: the from-zero step cannot fail loudly on a machine-list failure")
        # One identity, two steps: the app name and config come from job-level
        # env, and that env matches the Fly config's own `app` declaration, so
        # an app rename cannot leave the pre-create pointing at the old app.
        expected_app = _fly_config_app(config_path)
        if job_env.get("DEPLOY_APP") != expected_app:
            violations.append(f"  {job_id}: DEPLOY_APP is {job_env.get('DEPLOY_APP')!r}, but {config_path} declares app = {expected_app!r}")
        if job_env.get("DEPLOY_FLY_CONFIG") != config_path:
            violations.append(f"  {job_id}: DEPLOY_FLY_CONFIG is {job_env.get('DEPLOY_FLY_CONFIG')!r}, expected {config_path!r}")
        for var in ("DEPLOY_APP", "DEPLOY_FLY_CONFIG"):
            if f"${var}" not in script:
                violations.append(f"  {job_id}: the from-zero step does not read ${var} from job-level env")
            if f"${var}" not in main_script:
                violations.append(f"  {job_id}: the main deploy step does not read ${var} from job-level env")
    assert not violations, "the from-zero worker pre-create is missing or mis-wired:\n" + "\n".join(violations)


def test_production_deploy_still_verifies_the_shipped_sha() -> None:
    """A deploying run must still prove production serves what it shipped.

    The `deployed=true` gate must not weaken the existing artefact check: the
    production job compares the live `/api/v1/deployment` git_sha against the
    commit it deployed and FAILS on a mismatch.
    """
    # The staging job has a same-named step; scope to the production job.
    production_steps = (_deploy_jobs().get("deploy-production") or {}).get("steps") or []
    step = next(s for s in production_steps if isinstance(s, dict) and s.get("name") == "Check deployed SHA")
    run = str(step.get("run") or "")
    violations: list[str] = []
    for needle in ("steps.git.outputs.git-sha", "SHA MISMATCH", '"deployed_sha=$deployedSha"'):
        if needle not in run:
            violations.append(f"  the deployed-SHA check lost {needle!r}")
    # FAR-2656: the SHA check must read the app this job deployed. Probing the
    # custom domain would read the old app during the cutover window and could
    # confirm the wrong release's SHA.
    if "https://farna-control.fly.dev/api/v1/deployment" not in run:
        violations.append("  the deployed-SHA check no longer reads https://farna-control.fly.dev/api/v1/deployment")
    if "exit 1" not in run:
        violations.append("  a SHA mismatch no longer fails the step")
    assert not violations, "the production SHA verification was weakened:\n" + "\n".join(violations)


#: (job id, the app host that job's deployed-SHA check probes).
DEPLOYED_SHA_LEGS = (
    ("deploy-staging", "staging-farna-control.fly.dev"),
    ("deploy-production", "farna-control.fly.dev"),
)


def test_deployed_sha_check_survives_a_cold_start() -> None:
    """Both deployed-SHA checks must wait out a cold start, not fire once.

    A from-zero deploy creates brand-new machines, so the first requests can
    arrive before the app answers. A single ``curl -m 10`` then fails the step
    with "No deployment info" even though the app becomes healthy minutes later
    (observed 2026-11-24). Each leg must poll ``/healthz/ready`` with a bounded
    budget, fetch ``/api/v1/deployment`` with a bounded retry, and fail loudly
    on exhaustion - while keeping the SHA comparison itself.
    """
    violations: list[str] = []
    jobs = _deploy_jobs()
    for job_id, host in DEPLOYED_SHA_LEGS:
        steps = (jobs.get(job_id) or {}).get("steps") or []
        step = next(
            (s for s in steps if isinstance(s, dict) and s.get("name") == "Check deployed SHA"),
            None,
        )
        if step is None:
            violations.append(f"  {job_id}: no 'Check deployed SHA' step")
            continue
        run = str(step.get("run") or "")
        # Probes the same app host as before.
        if host not in run:
            violations.append(f"  {job_id}: the step does not probe {host}")
        # Waits for readiness before reading the deployment info.
        if "healthz/ready" not in run:
            violations.append(f"  {job_id}: the step does not wait for /healthz/ready before checking the SHA")
        # A bounded retry: numeric attempt caps for BOTH the readiness wait and
        # the deployment-info fetch, a loop, and a sleep between attempts.
        attempt_caps = re.findall(r"\$\w*[Aa]ttempts\s*=\s*\d+", run)
        if len(attempt_caps) < 2:
            violations.append(f"  {job_id}: expected bounded attempt caps for the readiness and deployment-info waits (found {attempt_caps!r})")
        if not re.search(r"\b(?:for|while)\b", run):
            violations.append(f"  {job_id}: the deployed-SHA check has no retry loop")
        if not re.search(r"Start-Sleep\s+-Seconds\s+\d+", run):
            violations.append(f"  {job_id}: the retry loop never sleeps between attempts")
        # Exhaustion is loud, never a silent fall-through.
        if "::error::" not in run:
            violations.append(f"  {job_id}: exhausting the retry budget is not reported with a ::error:: annotation")
        # The SHA comparison itself is preserved.
        for needle in ("steps.git.outputs.git-sha", ".Substring(0, 7)", "SHA MISMATCH", "exit 1"):
            if needle not in run:
                violations.append(f"  {job_id}: the SHA comparison lost {needle!r}")
    assert not violations, "a deployed-SHA check can fail on a cold start:\n" + "\n".join(violations)


def test_production_post_deploy_gates_target_the_deployed_app_host() -> None:
    """The post-deploy gates must exercise the app this job deployed (FAR-2656).

    The production target moved to ``farna-control``, but the custom domain
    (``control.farna.dev``) still serves the old app until the domain move. The
    health gate and the ``@smoke`` run must therefore probe the app's own
    ``farna-control.fly.dev`` host - reading through the domain would report a
    false green for the old app while a broken new release ships. Pin the host
    in each gate so a revert to ``control.farna.dev`` fails this suite.
    """
    app_host = "https://farna-control.fly.dev"
    production_steps = (_deploy_jobs().get("deploy-production") or {}).get("steps") or []
    violations: list[str] = []

    verify = next(s for s in production_steps if isinstance(s, dict) and s.get("name") == "Post-deploy verify + auto-rollback (never leave prod down)")
    verify_run = str(verify.get("run") or "")
    if f'wait_healthy "{app_host}"' not in verify_run:
        violations.append(f"  the post-deploy health gate no longer probes {app_host}")
    if 'wait_healthy "https://control.farna.dev"' in verify_run:
        violations.append("  the post-deploy health gate reads the custom domain instead of the deployed app")

    smoke_steps = (_deploy_jobs().get("prod-smoke") or {}).get("steps") or []
    smoke = next(s for s in smoke_steps if isinstance(s, dict) and str(s.get("name") or "").startswith("Run @smoke Playwright tests"))
    smoke_env = smoke.get("env") or {}
    if smoke_env.get("E2E_BASE_URL") != app_host:
        violations.append(f"  the @smoke step E2E_BASE_URL is {smoke_env.get('E2E_BASE_URL')!r}, expected {app_host!r}")

    assert not violations, "post-deploy gates do not target the deployed app host:\n" + "\n".join(violations)


def test_production_drain_clears_only_after_all_post_deploy_gates() -> None:
    """A failed verification must leave admission frozen for manual recovery."""
    production_steps = (_deploy_jobs().get("deploy-production") or {}).get("steps") or []
    names = [step.get("name") for step in production_steps if isinstance(step, dict)]
    required = [
        "Post-deploy verify + auto-rollback (never leave prod down)",
        "Check deployed SHA",
        "Wait for worker liveness check (production)",
        "Clear production sandbox drain",
    ]
    missing = [name for name in required if name not in names]
    assert not missing, f"deploy.yml production drain validation steps missing: {missing}"
    indices = [names.index(name) for name in required]
    assert indices == sorted(indices), "production sandbox drain must clear after verify, SHA, and worker health"
    clear_step = next(step for step in production_steps if step.get("name") == "Clear production sandbox drain")
    assert "if" not in clear_step, "drain clear must use the default success gate, not always()/failure()"
    for name in required[:3]:
        step = next(step for step in production_steps if step.get("name") == name)
        assert "if" not in step or "rolled_back == 'false'" in str(step.get("if")), f"{name} must remain gated against a rollback"


def test_production_drain_never_stalls_with_a_deploy() -> None:
    """The production drain must be entered before the real pre-deploy
    migrations, so the migration machine and deploy swap run with admission
    frozen."""
    production_steps = (_deploy_jobs().get("deploy-production") or {}).get("steps") or []
    names = [step.get("name") for step in production_steps if isinstance(step, dict)]
    required = ["Enter production sandbox drain", "Pre-deploy migrations (one-off machine)"]
    missing = [name for name in required if name not in names]
    assert not missing, f"deploy.yml production drain/migration steps missing: {missing}"
    assert names.index(required[0]) < names.index(required[1]), "production sandbox drain must be entered before pre-deploy migrations"


def test_production_drain_bootstrap_does_not_deadlock_the_deploy() -> None:
    """The drain control must tolerate the build that first ships it.

    FAR-2382 made the production deploy depend on a secret and on a live
    ``POST /api/v1/deployment/drain`` route. Neither exists on the build that
    introduces the feature, so a hard failure there deadlocks every production
    deploy (observed at 07fe115a: the drain step refused to deploy because the
    token was unset, and the live build 404s the route). The control is a
    best-effort admission freeze layered on the active-run wait gate, so a
    missing credential or a 404 must degrade with a loud warning - while a
    genuine control failure still fails closed.
    """
    production_steps = (_deploy_jobs().get("deploy-production") or {}).get("steps") or []

    def _run(name: str) -> str:
        step = next(s for s in production_steps if isinstance(s, dict) and s.get("name") == name)
        return str(step.get("run") or "")

    violations: list[str] = []

    enter = _run("Enter production sandbox drain")
    if "FARNA_CONTROL_DEPLOY_DRAIN_TOKEN is not configured" not in enter:
        violations.append("  the enter step no longer names the missing-token bootstrap case")
    if "::warning::" not in enter:
        violations.append("  the enter step degrades silently (no ::warning::) when the freeze is unavailable")
    if '= "404"' not in enter:
        violations.append("  the enter step does not tolerate the live build lacking the drain route")
    if "exit 1" not in enter:
        violations.append("  the enter step no longer fails closed on a genuine control failure")

    wait = _run("Wait for active sandbox runs to finish (production)")
    if "ABSENT" not in wait:
        violations.append("  the wait step does not distinguish the bootstrap (field-absent) case")
    if "active_sandbox_runs" not in wait:
        violations.append("  the wait step no longer reads active_sandbox_runs")
    if "exit 1" not in wait:
        violations.append("  the wait step no longer fails closed when active runs never drain")

    clear = _run("Clear production sandbox drain")
    if '= "404"' not in clear:
        violations.append("  the clear step does not tolerate the live build lacking the drain route")
    if "FARNA_CONTROL_DEPLOY_DRAIN_TOKEN is not configured" not in clear:
        violations.append("  the clear step does not tolerate nothing being engaged without a token")
    if "exit 1" not in clear:
        violations.append("  the clear step no longer fails closed when a real freeze cannot be cleared")

    assert not violations, "production drain bootstrap can deadlock the deploy again:\n" + "\n".join(violations)


def test_production_active_run_wait_requires_an_active_admission_freeze() -> None:
    """The active-run wait only converges while the admission freeze is active.

    Waiting for ``active_sandbox_runs`` to reach zero is only meaningful when
    new sandbox runs are blocked: with admission still open the count can rise
    at any moment and a zero window may never appear. Observed on 33306b9: the
    drain freeze was skipped because ``FARNA_CONTROL_DEPLOY_DRAIN_TOKEN`` was
    unconfigured, yet the wait gate still ran for the full 60 minutes and
    failed the production deploy while continuous sandbox activity kept the
    count above zero. The gate must read the live ``deployment_drain`` flag and
    degrade to the legacy deploy path with a loud warning when it is not
    active, while still failing closed when a real freeze is active.
    """
    production_steps = (_deploy_jobs().get("deploy-production") or {}).get("steps") or []
    wait = next(str(step.get("run") or "") for step in production_steps if isinstance(step, dict) and step.get("name") == "Wait for active sandbox runs to finish (production)")
    violations: list[str] = []
    if "deployment_drain" not in wait:
        violations.append("  the wait step no longer reads the live deployment_drain flag")
    if "INACTIVE" not in wait:
        violations.append("  the wait step does not distinguish the not-frozen case")
    if "::warning::" not in wait:
        violations.append("  the wait step degrades without a loud ::warning::")
    if "exit 1" not in wait:
        violations.append("  the wait step no longer fails closed when an active freeze never drains")
    assert not violations, "the active-run wait can deadlock the production deploy again:\n" + "\n".join(violations)


def test_deploy_consumers_classify_a_throttled_noop_by_the_deploy_job() -> None:
    """Both escalation consumers read the deploy JOB, not the run's colour.

    A throttled run's RUN conclusion is success. The consumers that count a
    failure streak (the staleness check's evaluator and the deploy watchdog's
    inline walk) must enrich the run records with the "Deploy to control.farna.dev"
    job conclusion, or a throttled no-op between two real failures breaks the
    streak and suppresses the alert (FAR-2152).
    """
    health_script = (REPO / ".github" / "scripts" / "deploy_health.py").read_text(encoding="utf-8")
    violations: list[str] = []
    if "deploy_job_conclusion" not in health_script:
        violations.append("  deploy_health.py no longer reads deploy_job_conclusion")
    # The staleness check hands the enriched records to deploy_health.py, so
    # its load-bearing evidence is the enrichment call.
    if "deploy_run_attempts.py enrich" not in _code(DEPLOY_STALENESS_YML.read_text(encoding="utf-8")):
        violations.append("  deploy-staleness-check.yml: does not call the deploy-run enrichment")
    # The watchdog classifies the streak inline, so it must read the field.
    watchdog = _code(DEPLOY_WATCHDOG_YML.read_text(encoding="utf-8"))
    if "deploy_run_attempts.py enrich" not in watchdog:
        violations.append("  deploy-watchdog.yml: does not call the deploy-run enrichment")
    if "deploy_job_conclusion" not in watchdog:
        violations.append("  deploy-watchdog.yml: does not consume the deploy job conclusion")
    assert not violations, "deploy consumers can misread a throttled no-op as a deploy:\n" + "\n".join(violations)


# --- a workflow must not exceed GitHub's expression-length cap ----

#: GitHub hard-caps an expression template at 21,000 characters. A ``run:``
#: scalar that contains any ``${{ }}`` interpolation is parsed as such a
#: template, so a long script with interpolations is rejected at workflow-load
#: time: the push creates a run with ZERO jobs and only a "workflow file issue"
#: annotation, so no CI check ever executes.
GITHUB_MAX_EXPRESSION_LENGTH = 21_000


def test_interpolated_run_scripts_stay_under_the_expression_length_cap() -> None:
    """A ``${{ }}``-interpolated ``run:`` script must stay <= 21,000 chars.

    ``deploy-watchdog.yml`` crossed the cap when the FAR-2139 escalation logic
    grew its inline step past 22k characters. Because that scalar interpolated
    ``github.repository``, GitHub treated the whole script as an expression and
    refused to load the workflow - every push on ``main`` produced a red run
    with no jobs while the YAML itself (and actionlint) looked valid.

    The fix is to pass interpolated values via the step's ``env:`` block, which
    keeps the script a plain literal. This test fails if any workflow lets a
    ``${{ }}``-bearing ``run:`` scalar grow past the cap again.
    """
    violations: list[str] = []
    for path in sorted(WORKFLOWS.glob("*.yml")):
        workflow = _load_yaml(path)
        for job_id, job in (workflow.get("jobs") or {}).items():
            if not isinstance(job, dict):
                continue
            for index, step in enumerate(job.get("steps") or []):
                if not isinstance(step, dict):
                    continue
                run = step.get("run")
                if not isinstance(run, str) or "${{" not in run:
                    continue
                if len(run) > GITHUB_MAX_EXPRESSION_LENGTH:
                    label = step.get("name") or "step " + str(index)
                    violations.append("  " + path.name + ": job '" + str(job_id) + "' step '" + str(label) + "' run: is " + str(len(run)) + " chars with ${{ }} interpolation (max " + str(GITHUB_MAX_EXPRESSION_LENGTH) + "); move the interpolated value into the step's env:")
    assert not violations, "workflow run: scripts exceed GitHub's 21,000-char expression cap, so the workflow will fail to load and no CI job will run:\n" + "\n".join(violations)


# --- FAR-2308: every product job is in every notifier's `needs` --------------


#: Jobs that NOTIFY about a run's outcome rather than produce a product check.
#: They are deliberately excluded from each other's ``needs``: a notifier cannot
#: list itself, and ``notify-main-failure`` never runs on a PR.
NOTIFIER_JOBS = frozenset({"notify-pr-failure", "notify-main-failure"})

#: The ``if:`` fragment that makes a job PR-only.
PR_ONLY_CONDITION = "github.event_name == 'pull_request'"

#: Genuine per-notifier exceptions, with the reason the job can never fail on
#: that notifier's own events. EVERYTHING ELSE must appear in the list. An
#: exemption is only honoured while the exempted job's own ``if:`` still carries
#: ``PR_ONLY_CONDITION``; if that gate is dropped the exemption rots and the job
#: must be listed, so this allowlist cannot silently suppress a live job.
NOTIFIER_NEEDS_EXEMPTIONS: dict[str, dict[str, str]] = {
    "notify-pr-failure": {},
    "notify-main-failure": {
        # `sonarcloud` (FAR-2949) runs only on a pull_request (its own `if:`
        # carries PR_ONLY_CONDITION), so it never runs - and can never fail - on
        # a push or workflow_dispatch to main. `notify-pr-failure` DOES list it,
        # because a Sonar failure on a PR must reach the Branch Fixer.
        "sonarcloud": "PR-only Sonar gate: its `if:` requires pull_request, so it never runs on a main push/dispatch and cannot fail there",
    },
}


def test_every_product_job_is_in_every_notifier_needs_list() -> None:
    """Each notifier's ``needs:`` must name every product job (FAR-2308).

    A notifier's guard reads ``needs.*.result``, so a job omitted from ``needs``
    is invisible: its failure never reaches the Branch Fixer (``notify-*``). The
    set is DERIVED from ``jobs:`` rather than hand-maintained, so adding a job
    (e.g. ``uv-lock-check``) fails here until both lists are updated.
    """
    workflow = _load_yaml(CI_YML)
    jobs = workflow.get("jobs") or {}
    job_ids = set(jobs)
    assert job_ids, "ci.yml declares no jobs"
    assert job_ids >= NOTIFIER_JOBS, "ci.yml no longer declares the expected notifier jobs: " + ", ".join(sorted(NOTIFIER_JOBS - job_ids))
    product_jobs = job_ids - NOTIFIER_JOBS
    assert product_jobs, "ci.yml declares no product jobs"
    violations: list[str] = []
    for notifier, exemptions in NOTIFIER_NEEDS_EXEMPTIONS.items():
        needs = jobs[notifier].get("needs") or []
        if not isinstance(needs, list):
            violations.append(f"  {notifier}: needs: is not a list")
            continue
        needs_set = set(needs)
        missing = sorted((product_jobs - set(exemptions)) - needs_set)
        if missing:
            violations.append(f"  {notifier}: needs: omits product job(s): {', '.join(missing)}")
        unknown = sorted(needs_set - job_ids)
        if unknown:
            violations.append(f"  {notifier}: needs: names job(s) that do not exist: {', '.join(unknown)}")
        nested_notifiers = sorted(needs_set & NOTIFIER_JOBS)
        if nested_notifiers:
            violations.append(f"  {notifier}: needs: lists notifier job(s) {', '.join(nested_notifiers)} — a notifier's outcome must never gate another notifier")
        for exempted, reason in exemptions.items():
            condition = str((jobs.get(exempted) or {}).get("if") or "")
            if PR_ONLY_CONDITION not in condition:
                violations.append(f"  {notifier}: exemption {exempted!r} is no longer PR-only (`if:` = {condition!r}) — it must be listed in needs: ({reason})")
    assert not violations, "ci.yml notifier `needs:` lists do not cover every product job (FAR-2308):\n" + "\n".join(violations)


# --- Main-failure dispatches: SHA-free fingerprint + open-fix-PR skip --------
#
# When main goes red, every later merge produces another red CI/deploy run and
# each one dispatched the Branch Fixer. The main-failure fingerprint embedded
# the commit SHA, so every run looked new to both the webhook coalesce and the
# fixer's own fingerprint dedupe: one SonarCloud failure on 2026-11-17 raised
# four fix PRs (#3214-#3217), one per main SHA. Main-failure fingerprints are
# now keyed on workflow + failure identity (never the SHA), and each dispatch
# first asks scripts/main_failure_fix_pr_open.sh whether an open PR already
# carries the fingerprint. Per-PR dispatches keep (PR, SHA) keying and are out
# of scope here.

#: (workflow, job id, dispatch step name) of every MAIN-branch failure dispatch.
MAIN_FAILURE_DISPATCH_SITES = (
    (CI_YML, "notify-main-failure", "Trigger Farna Control Branch Fixer"),
    (DEPLOY_YML, "notify-deploy-failure", "Dispatch Branch Fixer webhook"),
    (DEPLOY_YML, "notify-staging-e2e-failure", "Dispatch Branch Fixer webhook"),
    (DEPLOY_YML, "notify-prod-smoke-failure", "Dispatch Branch Fixer webhook"),
    (DEPLOY_YML, "notify-deploy-staging-failure", "Dispatch Branch Fixer webhook (triage)"),
    (DEPLOY_YML, "notify-deploy-production-failure", "Dispatch Branch Fixer webhook (triage)"),
)

#: Any of these in a fingerprint assignment re-keys it on the commit.
SHA_TOKENS = ("${MAIN_SHA}", "${HEAD_SHA}", "github.sha", "${GITHUB_SHA}")

OPEN_FIX_PR_SKIP_MARKER = "bash scripts/main_failure_fix_pr_open.sh"


def _main_failure_dispatch(path: Path, job_id: str, step_name: str) -> tuple[dict, dict]:
    jobs = _load_yaml(path).get("jobs") or {}
    job = jobs.get(job_id)
    assert isinstance(job, dict), f"{path.name}: main-failure dispatch job {job_id!r} is missing"
    steps = [s for s in (job.get("steps") or []) if isinstance(s, dict) and s.get("name") == step_name]
    assert len(steps) == 1, f"{path.name} job {job_id!r}: expected one {step_name!r} step, found {len(steps)}"
    return job, steps[0]


def test_main_failure_fingerprints_do_not_embed_the_commit_sha() -> None:
    """Every main-failure fingerprint must be stable across main commits."""
    violations: list[str] = []
    for path, job_id, step_name in MAIN_FAILURE_DISPATCH_SITES:
        _job, step = _main_failure_dispatch(path, job_id, step_name)
        run = str(step.get("run") or "")
        assignments = [line.strip() for line in run.splitlines() if line.strip().startswith("FINGERPRINT=")]
        if len(assignments) != 1:
            violations.append(f"  {path.name}:{job_id}: expected exactly one FINGERPRINT= assignment, found {len(assignments)}")
            continue
        leaked = [token for token in SHA_TOKENS if token in assignments[0]]
        if leaked:
            violations.append(f"  {path.name}:{job_id}: fingerprint {assignments[0]!r} embeds the commit SHA ({', '.join(leaked)})")
        # The fixer still needs the SHA: it stays in the payload.
        if '--arg headSha "' not in run:
            violations.append(f"  {path.name}:{job_id}: payload no longer carries headSha — the fixer needs it")
    assert not violations, "Main-failure fingerprints must not be keyed on the SHA (2026-11-17: four fix PRs for one failure):\n" + "\n".join(violations)


def test_ci_main_failure_fingerprint_keys_on_the_failed_jobs() -> None:
    """ci.yml keys main failures on the failed `needs` jobs, failing closed to a constant."""
    _job, step = _main_failure_dispatch(CI_YML, "notify-main-failure", "Trigger Farna Control Branch Fixer")
    run = str(step.get("run") or "")
    env = step.get("env") or {}
    assert str(env.get("NEEDS_JSON") or "") == "${{ toJSON(needs) }}"
    assert 'FINGERPRINT="CI: Fast Validation|main|${FAILED_JOBS}"' in run
    assert 'FAILED_JOBS="unknown-jobs"' in run


def test_deploy_main_failure_fingerprints_key_on_stage_and_main() -> None:
    for path, job_id, step_name in MAIN_FAILURE_DISPATCH_SITES:
        if path != DEPLOY_YML:
            continue
        _job, step = _main_failure_dispatch(path, job_id, step_name)
        run = str(step.get("run") or "")
        assert 'FINGERPRINT="Deploy: Staging + Prod|${PRIMARY_STAGE}|main"' in run, f"deploy.yml:{job_id}: unexpected fingerprint shape"


def _skip_gates_the_dispatch(after_marker: str) -> bool:
    """True when the check reads `if <check>; then exit 0; fi` (a found PR ends the step)."""
    lines = [line.strip() for line in after_marker.splitlines()]
    return lines[:3] == ["; then", "exit 0", "fi"]


def test_main_failure_dispatch_skips_when_a_fix_pr_is_open() -> None:
    """Each main-failure dispatch checks for an open fix PR BEFORE it POSTs."""
    violations: list[str] = []
    for path, job_id, step_name in MAIN_FAILURE_DISPATCH_SITES:
        job, step = _main_failure_dispatch(path, job_id, step_name)
        run = str(step.get("run") or "")
        env = step.get("env") or {}
        skip_at = run.find(OPEN_FIX_PR_SKIP_MARKER)
        post_at = run.find("bash scripts/dispatch_with_retry.sh")
        if skip_at < 0:
            violations.append(f"  {path.name}:{job_id}: no open-fix-PR check ({OPEN_FIX_PR_SKIP_MARKER!r})")
        elif post_at < 0 or skip_at > post_at:
            violations.append(f"  {path.name}:{job_id}: the open-fix-PR check must run before the dispatch")
        elif not _skip_gates_the_dispatch(run[skip_at + len(OPEN_FIX_PR_SKIP_MARKER) : post_at]):
            violations.append(f"  {path.name}:{job_id}: the open-fix-PR check must gate the dispatch (`if ...; then exit 0; fi`)")
        if 'FIX_FINGERPRINT="${FINGERPRINT}"' not in run:
            violations.append(f"  {path.name}:{job_id}: the check is not given this dispatch's FINGERPRINT")
        if str(env.get("GH_TOKEN") or "") != "${{ github.token }}":
            violations.append(f"  {path.name}:{job_id}: step env must set GH_TOKEN for the open-PR lookup")
        if str(env.get("REPO") or "") != "${{ github.repository }}":
            violations.append(f"  {path.name}:{job_id}: step env must set REPO for the open-PR lookup")
        permissions = job.get("permissions") or {}
        if str(permissions.get("pull-requests", "")) != "write":
            violations.append(f"  {path.name}:{job_id}: job permissions must grant `pull-requests: write` (list + evidence comment)")
        if str(permissions.get("contents", "")) != "read":
            violations.append(f"  {path.name}:{job_id}: job permissions must keep `contents: read` for the script checkout")
    assert not violations, "Main-failure dispatches must skip when an open fix PR carries the fingerprint:\n" + "\n".join(violations)


def test_open_fix_pr_skip_script_exists() -> None:
    script = REPO / "scripts" / "main_failure_fix_pr_open.sh"
    assert script.is_file()


# --- Merge-tier coverage: checks the fast PR tier left with no gate ---------
#
# The 2026-11-27 fast-tier cut removed three checks from ci.yml's frontend job
# and nowhere else ran them, so they ran in NO gate at all until merge-validate
# reintroduced them. This pin is about the WORKFLOW running them, not which job
# holds them, so the checks may be moved between jobs freely.


def _statically_disabled(condition: object) -> bool:
    """True when an ``if:`` value is literally false (YAML bool or string)."""
    return condition is False or (isinstance(condition, str) and condition.strip().lower() == "false")


def _enabled_jobs_running(workflow: dict, command: str) -> list[tuple[str, dict]]:
    """Jobs with a non-disabled step whose ``run`` text contains ``command``.

    A job or step gated off with a literal ``if: false`` is not counted: the
    command would never execute, so it must not satisfy a "somewhere runs this"
    assertion. (A non-literal gate such as ``inputs.full`` is beyond static
    reach; this catches the common ``if: false`` re-orphaning.)
    """
    hits: list[tuple[str, dict]] = []
    for job_id, job in (workflow.get("jobs") or {}).items():
        if not isinstance(job, dict) or _statically_disabled(job.get("if")):
            continue
        for step in job.get("steps") or []:
            if not isinstance(step, dict) or _statically_disabled(step.get("if")):
                continue
            if command in str(step.get("run") or ""):
                hits.append((job_id, job))
                break
    return hits


#: label -> command substring. Each is a check whose ONLY gate is the merge tier:
#: the @visual canvas snapshots are excluded from the staging @regression run by
#: their tag, the mobile-nav specs were deliberately taken out of the staging E2E
#: job (FAR-1850), and the slice guard inspects @regression specs rather than
#: running them.
MERGE_TIER_ONLY_CHECKS = {
    "the mobile-nav specs": "playwright test mobile-nav-flash mobile-nav-usable",
    "the @visual canvas snapshots": 'playwright test --grep "@visual"',
    "the e2e-visual-slice classification guard": "scripts/e2e-visual-slice.mjs --check",
}


def test_merge_validate_runs_the_checks_that_have_no_other_gate() -> None:
    """If one of these leaves merge-validate.yml, it runs in no gate at all.

    That is exactly how the fast-PR-tier cut lost them: they lived only in
    ci.yml's frontend job, the job was slimmed, and nothing failed - the checks
    simply stopped running. A red test here is the only signal that would have
    fired.

    The owning job must EXIST and not be statically disabled (``if: false``):
    matching the command substring anywhere in the file would let a job gated off
    re-orphan the check while this test stayed green.
    """
    workflow = _load_yaml(VALIDATE_YML)
    violations = [f"  merge-validate.yml: no enabled job runs {label} ({command!r}) - that check would have no gate at all" for label, command in MERGE_TIER_ONLY_CHECKS.items() if not _enabled_jobs_running(workflow, command)]
    assert not violations, "merge-validate.yml dropped a check that runs nowhere else:\n" + "\n".join(violations)


def test_merge_validate_runs_the_e2e_route_coverage_gate() -> None:
    """The FAR-637 e2e route-coverage gate must run in an enabled job.

    It was orphaned by the 2026-11-27 fast-tier cut: removed from ci.yml's old
    frontend job and left in no workflow at all, so nothing exercised it while
    provenance comments claimed it still ran. This pin fails if the script
    leaves every workflow OR its owning job is statically disabled, so it
    cannot be silently re-orphaned again. The merge train owns it (the fast PR
    tier is deliberately slimmed to ESLint, vue-tsc and the two cheap ratchet
    guards), so it is pinned here.
    """
    workflow = _load_yaml(VALIDATE_YML)
    command = "check_e2e_route_coverage.py"
    hits = _enabled_jobs_running(workflow, command)
    assert hits, f"merge-validate.yml: no enabled job runs the FAR-637 e2e route-coverage gate ({command!r}); it would have no gate at all"


def test_frontend_lint_runs_the_frontend_ratchet_guards() -> None:
    """The two cheap ratchet guards run on every frontend-touching PR.

    The complexity budget and the design-system baseline are pure-JS file scans
    in ``frontend/src/__tests__`` that finish in seconds, so the fast PR tier can
    afford them. They must run in ``frontend-lint``: a frontend PR could
    otherwise grow a budgeted file or add a hand-rolled primitive and only fail
    when the merge train validated the whole batch, costing a full train cycle
    (merge-train run 46816628155). The step must stay gated on a frontend change
    - it must not run (and install dependencies) on backend-only PRs, and it
    must not be dropped for frontend ones - and it must run after the
    dependency install so the specs can resolve their imports.
    """
    jobs = _load_yaml(CI_YML).get("jobs") or {}
    job = jobs.get("frontend-lint")
    assert isinstance(job, dict), "ci.yml: `frontend-lint` job missing - the frontend ratchet guards have no PR-tier home"
    steps = [step for step in (job.get("steps") or []) if isinstance(step, dict)]
    guard_name = "Frontend architecture guards (complexity budget + design system)"
    guard_steps = [step for step in steps if step.get("name") == guard_name]
    violations: list[str] = []
    if len(guard_steps) != 1:
        violations.append(f"  frontend-lint: expected exactly one {guard_name!r} step, found {len(guard_steps)} - the ratchet guards moved; update this test deliberately")
    else:
        step = guard_steps[0]
        run = str(step.get("run") or "")
        for spec in (
            "src/__tests__/complexity-budget.spec.ts",
            "src/__tests__/design-system-guard.spec.ts",
        ):
            if spec not in run:
                violations.append(f"  frontend-lint: the ratchet guard step does not run {spec}")
        if "vitest run" not in run:
            violations.append("  frontend-lint: the ratchet guard step does not run them with `vitest run`")
        condition = str(step.get("if") or "")
        if "needs.changes.outputs.frontend == 'true'" not in condition:
            violations.append(f"  frontend-lint: the ratchet guard step is not gated on a frontend change (`if:` = {condition!r})")
        install_index = next((index for index, candidate in enumerate(steps) if "pnpm install" in str(candidate.get("run") or "")), None)
        guard_index = steps.index(step)
        if install_index is None:
            violations.append("  frontend-lint: no `pnpm install` step - the ratchet guards cannot resolve their imports")
        elif guard_index < install_index:
            violations.append("  frontend-lint: the ratchet guard step runs before the dependency install")
    assert not violations, "ci.yml no longer runs the frontend ratchet guards on every frontend PR:\n" + "\n".join(violations)


# --- The changed-lines coverage gate runs on frontend changes at PR tier -----
#
# Measured over 28 completed merge-train runs on 2026-12-14: 17 failed, and
# changed-lines coverage was the most common failing job (10 of the 17). Every
# one of those was JavaScript branch coverage (run 49204910858: 92.2% line /
# 72.3% branch; 49228722020: 96.8% branch; 49242089122: 99.1% line / 93.7%
# branch with 23 uncovered entries in useModelBackendForm.ts and
# modelbackendformfields.vue). None of those PRs ran a frontend unit test at PR
# tier, so the culprit surfaced only in a ~28 minute train and was then held for
# an hour. The gate now runs on the PR that caused it - ENFORCED, never
# advisory - and the train keeps its own run on the composed tree.

FRONTEND_COVERAGE_STEP = "Unit tests with coverage (source for the changed-lines gate)"
FRONTEND_COVERAGE_GATE_STEP = "Changed-lines coverage gate (frontend)"
FRONTEND_CHANGE_CONDITION = "needs.changes.outputs.frontend == 'true'"


def test_frontend_lint_enforces_the_changed_lines_coverage_gate() -> None:
    """`frontend-lint` must produce vitest coverage and enforce the gate on it.

    Both steps live in the existing ``frontend-lint`` job (no new job: this one
    already pays the checkout, pnpm and node cost, and the documented convention
    in ci.yml is that a gated job skips at STEP level so its check still reports
    success) and both must carry the same frontend-change step gate as its
    siblings, so a backend-only PR pays nothing extra.

    The gate is the repo's own ``scripts/run_coverage_gate.py`` reading
    ``frontend/coverage/lcov.info``, which is why it needs ``fetch-depth: 0``
    (three-dot diff to the base) and a ``main`` fallback for ``github.base_ref``
    (empty on ``workflow_dispatch``). ``--allow-missing-reports`` is correct
    here (no Python report is produced at PR tier), but it would also tolerate a
    missing JS report, so the step must additionally fail closed on the lcov
    file. Advisory is not acceptable: no ``continue-on-error``. The throwaway
    uv invocation must keep ``--no-project --no-sync --no-build`` and the exact
    ``diff-cover==10.5.1`` pin, matching merge-validate.yml's supply-chain
    boundary (SonarCloud S8541/S8544).
    """
    jobs = _load_yaml(CI_YML).get("jobs") or {}
    job = jobs.get("frontend-lint")
    assert isinstance(job, dict), "ci.yml: `frontend-lint` job missing - the PR-tier changed-lines coverage gate has no home"
    steps = [step for step in (job.get("steps") or []) if isinstance(step, dict)]
    violations: list[str] = []

    def _unique_step(name: str) -> dict | None:
        found = [step for step in steps if step.get("name") == name]
        if len(found) != 1:
            violations.append(f"  frontend-lint: expected exactly one {name!r} step, found {len(found)} - the coverage gate moved; update this test deliberately")
            return None
        return found[0]

    coverage_step = _unique_step(FRONTEND_COVERAGE_STEP)
    gate_step = _unique_step(FRONTEND_COVERAGE_GATE_STEP)

    if coverage_step is not None:
        coverage_run = str(coverage_step.get("run") or "")
        if "pnpm run test:unit:coverage" not in coverage_run:
            violations.append("  frontend-lint: the coverage step does not run `pnpm run test:unit:coverage` - the JS report the gate reads would never be produced")
        if FRONTEND_CHANGE_CONDITION not in str(coverage_step.get("if") or ""):
            violations.append(f"  frontend-lint: the coverage step is not gated on a frontend change (`if:` = {coverage_step.get('if')!r}) - a backend-only PR would run the whole vitest suite")
        if coverage_step.get("continue-on-error"):
            violations.append("  frontend-lint: the coverage step is advisory (continue-on-error) - its exit code carries the whole-project coverage thresholds")

    if gate_step is not None:
        gate_run = str(gate_step.get("run") or "")
        for needle in (
            "scripts/run_coverage_gate.py",
            "--js-report frontend/coverage/lcov.info",
            "--allow-missing-reports",
        ):
            if needle not in gate_run:
                violations.append(f"  frontend-lint: the coverage gate step does not run {needle!r}")
        for needle in (
            "--no-project",
            "--no-sync",
            "--no-build",
            "diff-cover==10.5.1",
        ):
            if needle not in gate_run:
                violations.append(f"  frontend-lint: the coverage gate step must keep the supply-chain-safe uv invocation ({needle!r} missing) - unlocked transitive deps without `--no-build` trip the SonarCloud S8541/S8544 security gates")
        if "test -f frontend/coverage/lcov.info" not in gate_run:
            violations.append("  frontend-lint: the coverage gate step does not fail closed when the JS report is missing - `--allow-missing-reports` would then pass with nothing checked")
        if "${BASE_REF:-main}" not in gate_run:
            violations.append("  frontend-lint: the coverage gate step has no `main` fallback for an empty github.base_ref (workflow_dispatch would compare against an empty ref)")
        if FRONTEND_CHANGE_CONDITION not in str(gate_step.get("if") or ""):
            violations.append(f"  frontend-lint: the coverage gate step is not gated on a frontend change (`if:` = {gate_step.get('if')!r})")
        if gate_step.get("continue-on-error"):
            violations.append("  frontend-lint: the coverage gate step is advisory (continue-on-error) - the PR tier must ENFORCE it")
        working_directory = str(gate_step.get("working-directory") or "")
        if working_directory not in (".", "./"):
            violations.append(f"  frontend-lint: the coverage gate step must run from the repo root (`working-directory: .`), got {working_directory!r} - the job default is `frontend`, where scripts/run_coverage_gate.py does not exist")

    if coverage_step is not None and gate_step is not None and steps.index(gate_step) < steps.index(coverage_step):
        violations.append("  frontend-lint: the coverage gate runs before the step that produces its JS report")

    checkouts = [step for step in steps if str(step.get("uses") or "").startswith("actions/checkout@")]
    if len(checkouts) != 1 or str((checkouts[0].get("with") or {}).get("fetch-depth")) != "0":
        violations.append("  frontend-lint: the job checkout must set `fetch-depth: 0`, or the three-dot diff to the base does not resolve and the gate fails closed")

    uv_steps = [step for step in steps if str(step.get("uses") or "").startswith("astral-sh/setup-uv@")]
    if len(uv_steps) != 1:
        violations.append(f"  frontend-lint: expected exactly one `astral-sh/setup-uv` step (the gate installs diff-cover through uv), found {len(uv_steps)}")
    else:
        if FRONTEND_CHANGE_CONDITION not in str(uv_steps[0].get("if") or ""):
            violations.append(f"  frontend-lint: the setup-uv step is not gated on a frontend change (`if:` = {uv_steps[0].get('if')!r})")
        file_wide_uv = {str(step.get("uses")) for candidate in jobs.values() if isinstance(candidate, dict) for step in (candidate.get("steps") or []) if isinstance(step, dict) and str(step.get("uses") or "").startswith("astral-sh/setup-uv@")}
        if len(file_wide_uv) != 1:
            violations.append(f"  ci.yml: setup-uv is pinned to more than one ref ({sorted(file_wide_uv)}) - the frontend-lint step must match the file-wide pin")

    timeout = job.get("timeout-minutes")
    if not isinstance(timeout, int) or timeout < 45:
        violations.append(f"  frontend-lint: `timeout-minutes` must be at least 45 so vitest --coverage fits after checkout, install and type-check (job 151931594645 was cancelled at 22m while the coverage run was still going), got {timeout!r}")

    assert not violations, "ci.yml no longer enforces the changed-lines coverage gate on frontend changes at PR tier:\n" + "\n".join(violations)


# --- The backend architecture suite runs on every backend PR ----------------
#
# 11 of the last 14 merge-train runs failed, and two classes dominated:
# `Validation: backend non-unit suites` (this suite) and the coverage gate. A
# violation discovered only at train time fails a 40-70 minute composed batch
# and lands nothing, even though the suite is fully deterministic (~10 min with
# `-n auto` = 2 workers on the 2-vCPU runner, matching the train). So it also
# runs per PR. The train keeps its own run on the composed tree as the final
# proof; this pin is about the PR gate existing at all.
#
# `-n auto` is required rather than any fixed count: it resolves to 2 workers on
# this 2-vCPU runner, exactly as the train's `backend-non-unit` job runs it. The
# earlier `-n 4` oversubscribed the runner and the job was cancelled after
# 2.5-5 minutes with no pytest output, so a numeric worker count is a failure,
# not just one specific wrong number. The 40-minute timeout gives the lower
# parallelism headroom over the train's 30.


def test_backend_architecture_suite_runs_on_every_backend_pr() -> None:
    """`backend-architecture` must run `tests/architecture/` on a backend PR.

    A pure architecture failure (e.g. a new file carrying the retired product
    name, caught by ``test_brand_consistency``) used to surface only when the
    train validated the composed batch, costing the whole cycle. The suite is
    deterministic, so a PR-tier result is as trustworthy as the train's for the
    source-scan checks. The job must stay gated on a BACKEND change (a
    frontend/docs-only PR has nothing for the scan to prove) and on the
    current-head gate (a superseded run must not start it).
    """
    jobs = _load_yaml(CI_YML).get("jobs") or {}
    job = jobs.get("backend-architecture")
    assert isinstance(job, dict), "ci.yml: `backend-architecture` job missing - the architecture suite is back to merge-train-only and every violation costs a full batch cycle"
    violations: list[str] = []

    if job.get("name") != "Test (Backend) architecture":
        violations.append(f"  name must be 'Test (Backend) architecture' (got {job.get('name')!r})")

    needs = job.get("needs") or []
    if "current-head-gate" not in needs:
        violations.append("  needs: must include `current-head-gate` - a superseded run must not start the suite")
    if "changes" not in needs:
        violations.append("  needs: must include `changes` - the backend path gate is read from it")

    condition = str(job.get("if") or "")
    if "needs.current-head-gate.outputs.current == 'true'" not in condition:
        violations.append(f"  `if:` must require the current-head gate (`if:` = {condition!r})")
    if "needs.changes.outputs.backend == 'true'" not in condition:
        violations.append(f"  `if:` must require a backend change (`if:` = {condition!r})")
    if "frontend" in condition:
        violations.append(f"  `if:` must not gate on the frontend output (`if:` = {condition!r})")

    if job.get("runs-on") != "ubicloud-standard-2":
        violations.append(f"  runs-on must be `ubicloud-standard-2` (got {job.get('runs-on')!r})")
    if job.get("timeout-minutes") != 40:
        violations.append(f"  timeout-minutes must be 40, not {job.get('timeout-minutes')!r} - the 2-vCPU runner runs the suite with `-n auto`, so it needs headroom over the train tier's 30")

    permissions = job.get("permissions") or {}
    if str(permissions.get("contents", "")) != "read":
        violations.append("  permissions must grant `contents: read`")

    steps = [step for step in (job.get("steps") or []) if isinstance(step, dict)]
    checkouts = [step for step in steps if str(step.get("uses") or "").startswith("actions/checkout@")]
    if len(checkouts) != 1:
        violations.append(f"  expected exactly one actions/checkout step, found {len(checkouts)}")
    elif (checkouts[0].get("with") or {}).get("persist-credentials") is not False:
        violations.append("  actions/checkout must set `persist-credentials: false`")

    setup_uv = [step for step in steps if str(step.get("uses") or "").startswith("astral-sh/setup-uv@")]
    if len(setup_uv) != 1:
        violations.append(f"  expected exactly one astral-sh/setup-uv step, found {len(setup_uv)}")
    elif str((setup_uv[0].get("with") or {}).get("python-version")) != "3.12":
        violations.append("  astral-sh/setup-uv must pin `python-version: 3.12`, like backend-affected-tests")

    sync_steps = [step for step in steps if "uv_sync_with_retry.sh" in str(step.get("run") or "")]
    if len(sync_steps) != 1:
        violations.append(f"  expected exactly one backend venv sync step (uv_sync_with_retry.sh), found {len(sync_steps)}")
    elif str(sync_steps[0].get("working-directory")) != "backend":
        violations.append("  the venv sync must run with `working-directory: backend`")
    elif "--frozen" not in str(sync_steps[0].get("run") or ""):
        violations.append("  the venv sync must pass `--frozen`, like backend-affected-tests")

    suite_steps = [step for step in steps if "pytest tests/architecture/" in str(step.get("run") or "")]
    if len(suite_steps) != 1:
        violations.append(f"  expected exactly one step invoking `pytest tests/architecture/`, found {len(suite_steps)}")
    else:
        step = suite_steps[0]
        run = str(step.get("run") or "")
        if str(step.get("working-directory")) != "backend":
            violations.append("  the suite must run with `working-directory: backend`")
        if "uv run --no-build --no-sync" not in run:
            violations.append("  the suite must run via `uv run --no-build --no-sync` against the synced venv")
        if "-n auto" not in run:
            violations.append("  the suite must run with `-n auto` - it resolves to 2 workers on the 2-vCPU runner, matching the merge tier")
        numeric_workers = re.search(r"-n\s+\d", run)
        if numeric_workers is not None:
            violations.append(f"  the suite must not pin a numeric worker count (`{numeric_workers.group(0)}`) - `-n 4` oversubscribed the 2-vCPU runner and the job was cancelled")
        if "--timeout=300" not in run:
            violations.append("  the suite must carry `--timeout=300`")

    assert not violations, "ci.yml no longer runs the backend architecture suite on every backend PR:\n" + "\n".join(violations)


# --- FAR-3187: the whole-tree brand scan must run on EVERY PR ---------------
#
# `test_brand_consistency.py` scans every tracked file (frontend specs and docs
# included) via `git ls-files`/`git grep`, but it lived only in the
# `backend-architecture` job, which is gated on a BACKEND change. A
# frontend-only PR therefore skipped it: a retired-name literal added in a
# frontend spec stayed green on the PR and failed the merge train twice,
# withholding two composed batches, until it was replaced. The scan is a pure,
# fast source scan, so the unconditional `backend-lint` job runs it on every PR -
# the same fast-tier home as the product-map and behaviour-bindings architecture
# scans - as a single-file invocation, never the whole architecture suite. This
# pin keeps it wired, keeps it narrow, and keeps it BLOCKING: a gate whose step
# can be made advisory (`continue-on-error: true`), whose command ends in a
# swallowed exit (`|| true` / `|| exit 0`), or that carries an `if:` that can be
# false does not stop the regression it exists for (FAR-3202).


def _brand_scan_violations(job: dict) -> list[str]:
    """Every way the brand scan can be made non-blocking or unreachable.

    The step is only a gate while three things hold: the job cannot be skipped,
    the step cannot be skipped, and a failing scan cannot be swallowed. The arms
    live in ``gate_step_violations`` so this pin shares one implementation with
    the behaviour-bindings, product-map and merge-train pins (FAR-3257); the
    FAR-3202 synthetic-fixture tests below are this pin's regression proof.
    """
    return gate_step_violations(
        job,
        gate_label="brand",
        token="tests/architecture/test_brand_consistency.py",
        job_label="the `backend-lint` job",
        step_condition_consequence="can skip the whole-tree scan on some PRs",
        required_fragments=[("uv run --no-build --no-sync", "does not run against the synced venv via `uv run --no-build --no-sync`")],
        required_run_tokens=[("tests/architecture/test_brand_consistency.py", "does not name `tests/architecture/test_brand_consistency.py` explicitly")],
        forbidden_run_tokens=[("tests/architecture/", "runs the whole `tests/architecture/` suite, not the single brand file")],
    )


#: A blocking brand-scan step - passes every arm of ``_brand_scan_violations``.
#: Each synthetic test overrides exactly one field so the arm it targets is the
#: only thing that can fire; a clean baseline is asserted separately.
_BRAND_STEP_RUN = "uv run --no-build --no-sync python -m pytest tests/architecture/test_brand_consistency.py -q --timeout=120"


def _synthetic_brand_job(step_overrides: dict | None = None) -> dict:
    """A minimal ``backend-lint``-shaped job carrying one brand-scan step.

    The base step is a valid blocking gate; ``step_overrides`` replaces/adds
    fields to simulate the specific non-blocking shapes this pin guards against.
    """
    step: dict = {"name": "Brand consistency (whole-tree)", "run": _BRAND_STEP_RUN}
    step.update(step_overrides or {})
    return {"steps": [step]}


def test_brand_guard_flags_continue_on_error() -> None:
    """A brand step whose failure cannot fail the job is not a gate."""
    violations = _brand_scan_violations(_synthetic_brand_job({"continue-on-error": True}))
    assert any("advisory" in violation and "continue-on-error" in violation for violation in violations), "guard did not flag an advisory (continue-on-error: true) brand step:\n" + "\n".join(violations)


def test_brand_guard_flags_swallowed_exit_via_true() -> None:
    """A `|| true` suffix discards the scan's non-zero exit."""
    violations = _brand_scan_violations(_synthetic_brand_job({"run": _BRAND_STEP_RUN + " || true"}))
    assert any("no-op fallback" in violation and "'|| true'" in violation for violation in violations), "guard did not flag a `|| true` no-op fallback:\n" + "\n".join(violations)


def test_brand_guard_flags_swallowed_exit_via_exit_zero() -> None:
    """A `|| exit 0` suffix turns a failing scan into a green step."""
    violations = _brand_scan_violations(_synthetic_brand_job({"run": _BRAND_STEP_RUN + " || exit 0"}))
    assert any("no-op fallback" in violation and "'|| exit 0'" in violation for violation in violations), "guard did not flag a `|| exit 0` no-op fallback:\n" + "\n".join(violations)


def test_brand_guard_flags_a_step_condition() -> None:
    """A step-level `if:` can skip the whole-tree scan on some PRs."""
    violations = _brand_scan_violations(_synthetic_brand_job({"if": "false"}))
    assert any("step carries an `if:`" in violation and "can skip the whole-tree scan" in violation for violation in violations), "guard did not flag a step-level `if:`:\n" + "\n".join(violations)


def test_brand_guard_accepts_a_clean_blocking_step() -> None:
    """The blocking form passes: unconditional, non-advisory, no swallowed exit."""
    violations = _brand_scan_violations(_synthetic_brand_job())
    assert not violations, "guard must pass on a clean blocking brand step:\n" + "\n".join(violations)


def test_brand_guard_flags_job_level_continue_on_error() -> None:
    """A job-level `continue-on-error: true` also makes a failing brand scan non-blocking."""
    job = _synthetic_brand_job()
    job["continue-on-error"] = True
    violations = _brand_scan_violations(job)
    assert any("job is advisory" in violation and "continue-on-error" in violation for violation in violations), "guard did not flag a job-level advisory brand job:\n" + "\n".join(violations)


def test_brand_guard_flags_string_continue_on_error() -> None:
    """A string/value `continue-on-error` can evaluate truthy and must not slip past `is True`."""
    violations = _brand_scan_violations(_synthetic_brand_job({"continue-on-error": "true"}))
    assert any("advisory" in violation and "continue-on-error" in violation for violation in violations), "guard did not flag a string continue-on-error value:\n" + "\n".join(violations)


def test_brand_guard_ignores_explicit_false_continue_on_error() -> None:
    """An explicit `continue-on-error: false` (job and step) stays a blocking gate."""
    job = _synthetic_brand_job({"continue-on-error": False})
    job["continue-on-error"] = False
    violations = _brand_scan_violations(job)
    assert not violations, "an explicit `continue-on-error: false` must not be flagged as advisory:\n" + "\n".join(violations)


def test_brand_guard_flags_swallowed_exit_via_bin_true() -> None:
    """A `|| /bin/true` suffix discards the scan's non-zero exit."""
    violations = _brand_scan_violations(_synthetic_brand_job({"run": _BRAND_STEP_RUN + " || /bin/true"}))
    assert any("no-op fallback" in violation for violation in violations), "guard did not flag a `|| /bin/true` no-op fallback:\n" + "\n".join(violations)


def test_brand_guard_flags_swallowed_exit_via_subshell_true() -> None:
    """A `|| (true)` suffix discards the scan's non-zero exit."""
    violations = _brand_scan_violations(_synthetic_brand_job({"run": _BRAND_STEP_RUN + " || (true)"}))
    assert any("no-op fallback" in violation for violation in violations), "guard did not flag a `|| (true)` no-op fallback:\n" + "\n".join(violations)


def test_brand_guard_flags_a_commented_out_gate_command() -> None:
    """Commenting out the gate is the most likely way it gets disabled (FAR-3257).

    A comment is not a shell statement, so it must not satisfy the gate. The
    reported violation must say the command is commented out/absent, not that
    the step is missing (the step is still there).
    """
    violations = _brand_scan_violations(_synthetic_brand_job({"run": "# " + _BRAND_STEP_RUN}))
    assert any("as a shell statement" in violation and "test_brand_consistency.py" in violation for violation in violations), "guard did not flag a commented-out brand gate:\n" + "\n".join(violations)


def test_brand_guard_flags_swallowed_exit_on_a_brace_group_terminator() -> None:
    """`{ gate; } || true` puts the no-op on the closing brace, not the gate."""
    violations = _brand_scan_violations(_synthetic_brand_job({"run": f"{{ {_BRAND_STEP_RUN}; }} || true\n"}))
    assert any("compound terminator" in violation and "'|| true'" in violation for violation in violations), "guard did not flag a `} || true` brace-group fallback:\n" + "\n".join(violations)


def test_brand_guard_flags_swallowed_exit_on_a_for_loop_terminator() -> None:
    """`for ...; do gate; done || true` puts the no-op on `done`."""
    violations = _brand_scan_violations(_synthetic_brand_job({"run": f"for f in a b; do {_BRAND_STEP_RUN}; done || true\n"}))
    assert any("compound terminator" in violation and "'|| true'" in violation for violation in violations), "guard did not flag a `done || true` for-loop fallback:\n" + "\n".join(violations)


def test_brand_guard_flags_swallowed_exit_on_a_block_terminator() -> None:
    """`if ...; then gate; fi || true` puts the no-op on `fi`."""
    violations = _brand_scan_violations(_synthetic_brand_job({"run": f"if true; then\n  {_BRAND_STEP_RUN}\nfi || true\n"}))
    assert any("compound terminator" in violation and "'|| true'" in violation for violation in violations), "guard did not flag a `fi || true` block fallback:\n" + "\n".join(violations)


def test_brand_guard_flags_a_swallowing_group_fallback() -> None:
    """`gate || { echo skipped; }` swallows the failure: the group exits 0."""
    violations = _brand_scan_violations(_synthetic_brand_job({"run": "bash tests/architecture/test_brand_consistency.py || { echo skipped; }\n"}))
    assert any("group fallback" in violation for violation in violations), "guard did not flag a swallowing `|| { echo; }` group fallback:\n" + "\n".join(violations)


def test_brand_guard_allows_a_group_fallback_that_reraises() -> None:
    """`gate || { echo failed; exit 1; }` propagates the failure and must not be flagged."""
    violations = _brand_scan_violations(_synthetic_brand_job({"run": "bash tests/architecture/test_brand_consistency.py || { echo failed; exit 1; }\n"}))
    assert not any("group fallback" in violation for violation in violations), "guard wrongly flagged a group fallback that re-raises:\n" + "\n".join(violations)


def test_brand_guard_ignores_an_auxiliary_best_effort_fallback_before_the_gate() -> None:
    """A `|| true` on an unrelated best-effort read BEFORE the gate must not be read as a swallowed gate."""
    violations = _brand_scan_violations(_synthetic_brand_job({"run": f"git log --oneline 2>/dev/null || true\n{_BRAND_STEP_RUN}\n"}))
    assert not violations, "an auxiliary best-effort fallback before the gate must not be flagged as a swallowed gate exit:\n" + "\n".join(violations)


def test_brand_consistency_runs_on_every_pr_from_the_fast_lint_job() -> None:
    """The whole-tree brand scan must run as a blocking gate on every PR.

    ``test_brand_consistency`` reads ``git ls-files``/``git grep`` over the
    WHOLE tracked tree, frontend files included, so gating it behind the
    backend-only ``backend-architecture`` job lets a frontend-only PR skip it
    (FAR-3187). It runs in the unconditional ``backend-lint`` job instead, as a
    single-file invocation rather than the ~13-minute ``tests/architecture/``
    suite, so every PR pays seconds for the gate while the merge train still
    proves the whole suite on the composed tree.

    It is only a gate while it is *blocking*: a `continue-on-error: true`, a
    `|| true` / `|| exit 0` suffix on the run command, or an `if:` that can be
    false all let the step stop nothing while this pin stayed green (FAR-3202).
    """
    jobs = _load_yaml(CI_YML).get("jobs") or {}
    job = jobs.get("backend-lint")
    assert isinstance(job, dict), "ci.yml: `backend-lint` job missing - the whole-tree brand scan has no fast-tier home"
    violations = _brand_scan_violations(job)
    assert not violations, "ci.yml no longer runs the whole-tree brand scan as a blocking gate on every PR:\n" + "\n".join(violations)


# --- The repo-wide ticket-id scanner must run on EVERY PR -------------------
#
# `scripts/run_check_ticket_id_comments.py` fails on a NEW bracketed Linear
# ticket id in a production comment or docstring, and its real-tree test walks
# BOTH `backend/src` and `frontend/src`. It lived only in the pre-commit hook
# (which a contributor need not have installed) and in the merge train's
# `backend-unit` job, so a bracketed id passed every PR check and failed a whole
# ~45-minute composed batch: PR #4299 (a frontend-only change adding one to
# `frontend/src/components/FeatureGate.vue`) and PR #4300 (a backend one, in
# `backend/src/farna/api/middleware/sensitive_mask.py`) both died in train runs
# 49216830878 and 49223255224. It must therefore run in the unconditional
# `backend-lint` job, not in `backend-architecture` (that job's `if:` requires a
# BACKEND change, and `backend` is false for a frontend-only PR - so #4299 would
# still have skipped it). Same reasoning as the FAR-3187 brand scan above.


def _ticket_id_scan_violations(job: dict) -> list[str]:
    """Every way the repo-wide ticket-id scanner can be made non-blocking or unreachable.

    Shares ``gate_step_violations`` with the brand, behaviour-bindings,
    product-map and merge-train pins (FAR-3257), so a fix to one rejection arm
    lands for all of them. The scanner must run the ONE file, never the whole
    ``tests/unit/scripts/`` directory - that is the merge train's job, and
    running it here would add minutes to every PR.
    """
    return gate_step_violations(
        job,
        gate_label="ticket-id scanner",
        token="tests/unit/scripts/test_run_check_ticket_id_comments.py",
        job_label="the `backend-lint` job",
        step_condition_consequence="can skip the repo-wide ticket-id scan on some PRs",
        required_fragments=[("uv run --no-build --no-sync", "does not run against the synced venv via `uv run --no-build --no-sync`")],
        required_run_tokens=[("tests/unit/scripts/test_run_check_ticket_id_comments.py", "does not name `tests/unit/scripts/test_run_check_ticket_id_comments.py` explicitly")],
        forbidden_run_tokens=[("tests/unit/scripts/", "runs the whole `tests/unit/scripts/` directory, not the single ticket-id scanner file")],
    )


#: A blocking ticket-id-scanner step - passes every arm of
#: ``_ticket_id_scan_violations``.
_TICKET_ID_STEP_RUN = "uv run --no-build --no-sync python -m pytest tests/unit/scripts/test_run_check_ticket_id_comments.py -q --timeout=300"


def _synthetic_ticket_id_job(step_overrides: dict | None = None) -> dict:
    """A minimal ``backend-lint``-shaped job carrying one ticket-id scanner step."""
    step: dict = {"name": "Ticket-id comment scanner (repo-wide)", "run": _TICKET_ID_STEP_RUN}
    step.update(step_overrides or {})
    return {"steps": [step]}


def test_ticket_id_scan_guard_flags_an_advisory_step() -> None:
    """A scanner step whose failure cannot fail the job is not a gate."""
    violations = _ticket_id_scan_violations(_synthetic_ticket_id_job({"continue-on-error": True}))
    assert any("advisory" in violation and "continue-on-error" in violation for violation in violations), "guard did not flag an advisory ticket-id scanner step:\n" + "\n".join(violations)


def test_ticket_id_scan_guard_flags_a_swallowed_exit() -> None:
    """A `|| true` suffix discards the scanner's non-zero exit."""
    violations = _ticket_id_scan_violations(_synthetic_ticket_id_job({"run": _TICKET_ID_STEP_RUN + " || true"}))
    assert any("no-op fallback" in violation for violation in violations), "guard did not flag a `|| true` no-op fallback on the ticket-id scanner:\n" + "\n".join(violations)


def test_ticket_id_scan_guard_flags_a_step_condition() -> None:
    """A step-level `if:` can skip the repo-wide scan on some PRs."""
    violations = _ticket_id_scan_violations(_synthetic_ticket_id_job({"if": "false"}))
    assert any("step carries an `if:`" in violation for violation in violations), "guard did not flag a step-level `if:` on the ticket-id scanner:\n" + "\n".join(violations)


def test_ticket_id_scan_guard_flags_a_commented_out_gate() -> None:
    """Commenting out the scanner is the most likely way it gets disabled."""
    violations = _ticket_id_scan_violations(_synthetic_ticket_id_job({"run": "# " + _TICKET_ID_STEP_RUN}))
    assert any("as a shell statement" in violation for violation in violations), "guard did not flag a commented-out ticket-id scanner:\n" + "\n".join(violations)


def test_ticket_id_scan_guard_flags_the_whole_scripts_directory() -> None:
    """Running the whole `tests/unit/scripts/` directory is the merge train's job, not the PR tier's."""
    violations = _ticket_id_scan_violations(_synthetic_ticket_id_job({"run": _TICKET_ID_STEP_RUN + " tests/unit/scripts/"}))
    assert any("tests/unit/scripts/" in violation for violation in violations), "guard did not flag a whole-directory scan:\n" + "\n".join(violations)


def test_ticket_id_scan_guard_accepts_a_clean_blocking_step() -> None:
    """The blocking form passes: unconditional, non-advisory, single file, no swallowed exit."""
    violations = _ticket_id_scan_violations(_synthetic_ticket_id_job())
    assert not violations, "guard must pass on a clean blocking ticket-id scanner step:\n" + "\n".join(violations)


def test_ticket_id_comment_scanner_runs_on_every_pr_from_the_fast_lint_job() -> None:
    """The repo-wide ticket-id scan must run as a blocking gate on every PR.

    ``test_repository_tree_has_no_new_bracketed_ticket_ids`` scans BOTH
    ``backend/src`` and ``frontend/src``, so the backend-only
    ``backend-architecture`` job would skip a frontend-only PR that adds a
    bracketed id (PR #4299) while a backend one (PR #4300) was covered. Both
    passed every PR check and failed train runs 49216830878 and 49223255224.
    The unconditional ``backend-lint`` job is the fast-tier home, running the ONE
    scanner file so every PR pays seconds while the merge train still runs the
    whole ``tests/unit/scripts/`` package on the composed tree.
    """
    jobs = _load_yaml(CI_YML).get("jobs") or {}
    job = jobs.get("backend-lint")
    assert isinstance(job, dict), "ci.yml: `backend-lint` job missing - the repo-wide ticket-id scan has no fast-tier home"
    violations = _ticket_id_scan_violations(job)
    assert not violations, "ci.yml no longer runs the repo-wide ticket-id scanner as a blocking gate on every PR:\n" + "\n".join(violations)


# --- FAR-2949: a coverage-only train failure holds ONLY the culprit PR ------
#
# The changed-lines coverage gate is one of the two dominant merge-train
# failure causes. Holding every admitted PR for one PR's missing test burns a
# cycle for the innocent ones. These pins keep the two halves wired: the
# coverage job must emit the uncovered locations as an artifact, and the merge
# job must use it to label only the culprits, leaving the innocent PRs unlabelled
# and free of the retry/halve penalty.

COVERAGE_ARTIFACT_NAME = "coverage-violations"
COVERAGE_ARTIFACT_FILE = "coverage-violations.json"
COVERAGE_CULPRIT_STEP_NAME = "Hold only PRs that broke changed-lines coverage"
COVERAGE_CULPRITS_HELPER = ".github/scripts/merge_train_coverage_culprits.py"


def _coverage_job() -> dict:
    """The merge-validate job that runs the changed-lines coverage gate."""
    workflow = _load_yaml(VALIDATE_YML)
    for job in (workflow.get("jobs") or {}).values():
        if isinstance(job, dict) and job.get("name") == "Validation: coverage + changed lines":
            return job
    raise AssertionError("merge-validate.yml: the 'Validation: coverage + changed lines' job is missing")


def _step_with_run_prefix(steps: list[dict], needle: str) -> list[dict]:
    return [step for step in steps if needle in str(step.get("run") or "")]


def _shell_loop_body(run: str, header: str) -> str:
    """The text of a ``for ... do`` loop body, up to its closing ``done``."""
    start = run.find(header)
    if start == -1:
        return ""
    end = run.find("\ndone", start)
    return run[start:] if end == -1 else run[start:end]


def test_coverage_gate_writes_and_uploads_the_violations_artifact() -> None:
    """The coverage job must emit uncovered locations the train can attribute.

    Without ``--violations-out`` (and an ``if: always()`` upload) a failing gate
    leaves the merge-train triage with no machine-readable input, so it can only
    hold the whole batch (FAR-2949).
    """
    job = _coverage_job()
    steps = [step for step in job.get("steps") or [] if isinstance(step, dict)]
    gate = _step_with_run_prefix(steps, "run_coverage_gate.py")
    violations: list[str] = []
    if len(gate) != 1:
        violations.append(f"  expected exactly one coverage-gate step, found {len(gate)}")
    else:
        gate_run = str(gate[0].get("run") or "")
        if "--violations-out" not in gate_run:
            violations.append("  the coverage gate does not pass --violations-out, so no artifact is produced")
        if COVERAGE_ARTIFACT_FILE not in gate_run:
            violations.append(f"  the coverage gate does not name the {COVERAGE_ARTIFACT_FILE} output")

    uploads = [step for step in steps if str(step.get("uses", "")).startswith("actions/upload-artifact@") and (step.get("with") or {}).get("name") == COVERAGE_ARTIFACT_NAME]
    if len(uploads) != 1:
        violations.append(f"  expected exactly one '{COVERAGE_ARTIFACT_NAME}' artifact upload, found {len(uploads)}")
    else:
        upload = uploads[0]
        if "always()" not in str(upload.get("if") or ""):
            violations.append("  the coverage-violations upload is not `if: always()` - a failing gate would not yield the artifact")
        if COVERAGE_ARTIFACT_FILE not in str((upload.get("with") or {}).get("path") or ""):
            violations.append(f"  the coverage-violations upload does not upload {COVERAGE_ARTIFACT_FILE}")

    assert not violations, "merge-validate.yml does not emit the coverage-violations artifact (FAR-2949):\n" + "\n".join(violations)


def test_coverage_only_failure_holds_only_the_culprit() -> None:
    """A coverage-only failure must hold the culprit PR, never the whole batch.

    The step reads the artifact, computes each admitted PR's added line ranges
    from its diff, and labels + comments only the PR whose added lines contain an
    uncovered location. Innocent PRs are told they are not implicated and are
    NOT labelled, and the retry/halve markers are never written on this path.
    """
    steps = _merge_job_steps()
    step = _merge_step_named(steps, COVERAGE_CULPRIT_STEP_NAME)
    run = step.get("run") or ""
    condition = step.get("if") or ""
    violations: list[str] = []

    if step.get("id") != "coverage_culprits":
        violations.append(f"  {COVERAGE_CULPRIT_STEP_NAME!r}: id is {step.get('id')!r}, expected 'coverage_culprits' (the generic triage gates on its output)")
    if "needs.validate.result" not in condition:
        violations.append(f"  {COVERAGE_CULPRIT_STEP_NAME!r}: `if:` does not require a failed validation ({condition!r})")
    if not any(str(s.get("name", "")).startswith("Download coverage violations") for s in steps):
        violations.append("  merge-queue.yml: no step downloads the coverage-violations artifact")
    if "coverage_violations_present" not in run:
        violations.append(f"  {COVERAGE_CULPRIT_STEP_NAME!r}: does not check for the downloaded artifact")
    if COVERAGE_CULPRITS_HELPER not in run:
        violations.append(f"  {COVERAGE_CULPRIT_STEP_NAME!r}: does not call {COVERAGE_CULPRITS_HELPER}")
    if "pulls/$NUM/files" not in run:
        violations.append(f"  {COVERAGE_CULPRIT_STEP_NAME!r}: does not read each admitted PR's diff for its added ranges")
    if "falling back" not in run.lower():
        violations.append(f"  {COVERAGE_CULPRIT_STEP_NAME!r}: no explicit fall-back message when no PR can be matched")
    if "handled=true" not in run:
        violations.append(f"  {COVERAGE_CULPRIT_STEP_NAME!r}: does not set handled=true when it holds the culprit")
    if "merge-train-retry:1" in run or "merge-train-retry:2" in run or "merge-train-halve" in run:
        violations.append(f"  {COVERAGE_CULPRIT_STEP_NAME!r}: writes a retry/halve marker - innocent PRs must not be penalised on this path")

    culprits_arm = _shell_loop_body(run, "for NUM in $CULPRITS; do")
    innocent_arm = _shell_loop_body(run, "for NUM in $INNOCENT; do")
    if "issues/$NUM/labels" not in culprits_arm:
        violations.append(f"  {COVERAGE_CULPRIT_STEP_NAME!r}: the culprit loop does not apply the hold label")
    if "merge-queue-failed" not in culprits_arm:
        violations.append(f"  {COVERAGE_CULPRIT_STEP_NAME!r}: the culprit loop does not use the merge-queue-failed label")
    if "gh pr comment" not in culprits_arm:
        violations.append(f"  {COVERAGE_CULPRIT_STEP_NAME!r}: the culprit loop does not comment the uncovered locations")
    if "gh pr comment" not in innocent_arm:
        violations.append(f"  {COVERAGE_CULPRIT_STEP_NAME!r}: the innocent loop does not tell the PR it is not implicated")
    if "issues/$NUM/labels" in innocent_arm:
        violations.append(f"  {COVERAGE_CULPRIT_STEP_NAME!r}: the innocent loop labels a non-culpable PR - only culprits may be held")

    assert not violations, "merge-queue.yml does not hold only the coverage culprit (FAR-2949):\n" + "\n".join(violations)


FAILED_HEAD_LABEL_STEPS = (
    TRIAGE_EXCLUDED_STEP_NAME,
    COVERAGE_CULPRIT_STEP_NAME,
)
FAILED_HEAD_FETCH = 'gh pr view "$NUM" --repo "$REPO" --json headRefOid'
FAILED_HEAD_MARKER_CALL = 'merge_train_admit.py record-failed-head --repo "$REPO" --pr "$NUM" --head-sha "$HEAD_SHA"'


def test_every_failed_label_application_records_the_failed_head_marker() -> None:
    """Every ``merge-queue-failed`` label site records the current head revision.

    The hold is keyed on the exact failed head, not the label event timestamp:
    a label applied without a durable ``merge-queue-failed-head`` marker is held
    fail-closed, so both application sites (last-resort exclusion and coverage
    culprit) must read the current head SHA and record the marker immediately
    after the label lands. The marker call stays inside the label-applied arm.
    """
    steps = _merge_job_steps()
    violations: list[str] = []
    for step_name in FAILED_HEAD_LABEL_STEPS:
        step = _merge_step_named(steps, step_name)
        run = _code(step.get("run") or "")
        env = step.get("env") or {}
        step_violations: list[str] = []
        if "REPO" not in env:
            step_violations.append(f"  {step_name!r}: step env has no REPO for the head/marker reads")
        if FAILED_HEAD_FETCH not in run:
            step_violations.append(f"  {step_name!r}: does not read the current head SHA (headRefOid) before labelling")
        if FAILED_HEAD_MARKER_CALL not in run:
            step_violations.append(f"  {step_name!r}: does not call the failed-head marker recorder with the current head SHA")
        if "merge-queue-failed-head" not in run:
            step_violations.append(f"  {step_name!r}: does not name the merge-queue-failed-head marker")
        label_call = "/issues/$NUM/labels"
        if label_call not in run:
            step_violations.append(f"  {step_name!r}: applies no merge-queue-failed label")
        elif not step_violations:
            head_index = run.index(FAILED_HEAD_FETCH)
            label_index = run.index(label_call)
            marker_index = run.index(FAILED_HEAD_MARKER_CALL)
            if head_index > label_index:
                step_violations.append(f"  {step_name!r}: reads the head after labelling (a racing push would record the wrong failed head)")
            if marker_index < label_index:
                step_violations.append(f"  {step_name!r}: records the failed-head marker before the label is applied")
        violations.extend(step_violations)
    assert not violations, "merge-queue.yml applies merge-queue-failed without recording the failed head:\n" + "\n".join(violations)


def test_generic_triage_is_skipped_when_the_coverage_culprit_path_handles_it() -> None:
    """The whole-batch repair must not also run for a handled coverage failure."""
    steps = _merge_job_steps()
    triage = _merge_step_named(steps, TRIAGE_FAILURE_STEP_NAME)
    condition = triage.get("if") or ""
    violations: list[str] = []
    if "steps.coverage_culprits.outputs.handled" not in condition:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: `if:` does not consult the coverage-culprit outcome, so the whole batch is still repaired/hold-commented")
    if "!= 'true'" not in condition:
        violations.append(f"  {TRIAGE_FAILURE_STEP_NAME!r}: `if:` does not skip when handled == 'true'")
    assert not violations, "merge-queue.yml runs the whole-batch triage on a handled coverage failure (FAR-2949):\n" + "\n".join(violations)


# --- FAR-3314: train changed-lines coverage advisory is safe and loud ---------
#
# Duncan asked for the train's changed-lines coverage gate to be ADVISORY so the
# queue can drain, while the DEFAULT stays enforced and the downgrade can never
# happen silently. These pins close the two review findings on the first attempt:
# (1) the advisory lives at the *job* level (a step `continue-on-error`), so the
# reusable validate workflow can actually conclude success and the train
# proceeds - suppressing it in the summary job left `needs.validate.result ==
# 'failure'` (the coverage job still failed) and every merge step gated on
# `success`; and (2) the summary always reports coverage from the job result, so
# a coverage-only failure names `coverage` and never empties `failed_jobs`
# (which merge-queue.yml turns into a `build` misattribution via
# `FAILING="${FAILED_JOBS:-build}"` and a degraded whole-batch hold).

COVERAGE_ADVISORY_VAR = "COVERAGE_TRAIN_ADVISORY"
COVERAGE_GATE_STEP_ID = "changed_lines_gate"


def _one_line(value: object) -> str:
    """Collapse whitespace so an expression matches regardless of spacing."""
    return " ".join(str(value).split())


def test_train_changed_lines_coverage_gate_is_advisory_only_behind_the_exact_variable() -> None:
    """The changed-lines gate blocks by DEFAULT and only softens on the exact var.

    ``continue-on-error`` must be the exact-string expression
    ``${{ vars.COVERAGE_TRAIN_ADVISORY == 'true' }}``, so an absent, empty,
    mistyped or ``false`` variable leaves the gate ENFORCED. A literal ``true``
    (or any unconditional truthy) is rejected: it would make coverage advisory
    for EVERY train and silently weaken the gate.
    """
    job = _coverage_job()
    steps = [step for step in job.get("steps") or [] if isinstance(step, dict)]
    gate = _step_with_run_prefix(steps, "run_coverage_gate.py")
    violations: list[str] = []
    if len(gate) != 1:
        violations.append(f"  expected exactly one changed-lines gate step, found {len(gate)}")
    else:
        step = gate[0]
        if step.get("id") != COVERAGE_GATE_STEP_ID:
            violations.append(f"  gate step id is {step.get('id')!r}, expected {COVERAGE_GATE_STEP_ID!r} (the advisory reporter references it)")
        coe = step.get("continue-on-error")
        expr = _one_line(coe)
        if coe is True or expr.lower() == "true":
            violations.append(f"  gate step `continue-on-error` is an unconditional truthy ({coe!r}) - coverage would be advisory for EVERY train, not only when the operator opts in")
        elif not (expr.startswith("${{") and COVERAGE_ADVISORY_VAR in expr and "== 'true'" in expr):
            violations.append(f"  gate step `continue-on-error` is {coe!r}, expected the exact-variable expression `${{{{ vars.{COVERAGE_ADVISORY_VAR} == 'true' }}}}` so the default (unset) stays enforced")
    assert not violations, "merge-validate.yml train changed-lines coverage advisory is not default-enforced on the exact variable (FAR-3314):\n" + "\n".join(violations)


def test_train_coverage_advisory_is_loud_and_cannot_silently_downgrade() -> None:
    """A downgraded coverage failure must emit a warning AND a run-summary block.

    ``continue-on-error`` makes the job green, so without an explicit report the
    train would proceed with the failure invisible. Pin a reporting step gated on
    the SAME exact variable and on the gate step's real ``outcome == 'failure'``
    that emits a ``::warning`` annotation and writes ``$GITHUB_STEP_SUMMARY``,
    and states honestly that coverage is not enforced while the variable is set.
    """
    job = _coverage_job()
    steps = [step for step in job.get("steps") or [] if isinstance(step, dict)]
    violations: list[str] = []
    reporters = [step for step in steps if COVERAGE_ADVISORY_VAR in _one_line(step.get("if")) and "outcome == 'failure'" in _one_line(step.get("if")) and f"steps.{COVERAGE_GATE_STEP_ID}" in _one_line(step.get("if"))]
    if len(reporters) != 1:
        violations.append(f"  expected exactly one advisory reporter gated on {COVERAGE_ADVISORY_VAR} == 'true' and steps.{COVERAGE_GATE_STEP_ID}.outcome == 'failure', found {len(reporters)}")
    else:
        run = str(reporters[0].get("run") or "")
        if "::warning" not in run:
            violations.append("  the advisory reporter does not emit a ::warning annotation - the downgrade would be silent")
        if "GITHUB_STEP_SUMMARY" not in run:
            violations.append("  the advisory reporter does not write $GITHUB_STEP_SUMMARY - the downgrade would not be in the run summary")
        if "not enforced" not in run.lower():
            violations.append("  the advisory reporter does not state honestly that coverage is not enforced while the variable is set")
    assert not violations, "merge-validate.yml does not loudly report the coverage advisory downgrade (FAR-3314):\n" + "\n".join(violations)


def test_summary_reports_coverage_from_the_job_result_and_never_empties_failed_jobs() -> None:
    """The summary records coverage from the job result, never suppresses it.

    Advisory lives at the coverage-job level now. If the summary instead skipped
    ``record coverage`` on a coverage-only failure it would emit an empty
    ``failed_jobs``; merge-queue.yml then falls back to
    ``FAILING="${FAILED_JOBS:-build}"`` (misattributing to `build`) and the
    FAR-2949 coverage-culprit step can no longer match, degrading to a
    whole-batch hold.
    """
    summary_job = (_load_yaml(VALIDATE_YML).get("jobs") or {}).get("summary")
    assert isinstance(summary_job, dict), "merge-validate.yml: `summary` job missing"
    steps = [step for step in summary_job.get("steps") or [] if isinstance(step, dict)]
    report_step = next((s for s in steps if s.get("id") == "report"), None)
    violations: list[str] = []
    if report_step is None:
        violations.append("  the summary `Report failed jobs` step (id: report) is missing")
    else:
        run = str(report_step.get("run") or "")
        if 'record coverage "$R_COVERAGE"' not in run:
            violations.append("  the summary does not unconditionally record coverage from the job result - a coverage-only failure would empty failed_jobs")
        if 'if [ "$R_COVERAGE"' in run:
            violations.append("  the summary still special-cases coverage with a shell `if` guard - it can suppress coverage and empty failed_jobs")
        env_blob = str(report_step.get("env") or "")
        if COVERAGE_ADVISORY_VAR in env_blob or COVERAGE_ADVISORY_VAR in run:
            violations.append("  the summary still consults the advisory variable - advisory belongs in the coverage job, not the summary")
    assert not violations, "merge-validate.yml summary can empty failed_jobs or hide a coverage failure (FAR-3314):\n" + "\n".join(violations)
