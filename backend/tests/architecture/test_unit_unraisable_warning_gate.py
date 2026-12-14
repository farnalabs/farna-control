"""Architecture guard: the audited suites' PytestUnraisableExceptionWarning gate.

A leaked never-awaited coroutine (a bare ``AsyncMock`` whose async children are
read synchronously) or an unclosed connection/socket only surfaces at garbage
collection as ``PytestUnraisableExceptionWarning``. At the ``default`` action
the resulting multi-line warnings summary can grow large enough to wedge
pytest's terminal writer (``BlockingIOError: [Errno 11] write could not
complete without blocking``) and fail a CI step with no test named - the
2026-10-21 merge-queue outage. The audited suites now escalate the class to an
ERROR from ``tests/conftest.py::pytest_runtest_setup``, and every workflow
command that NAMES a gated-suite path carries the matching ``-W`` flag for
defence in depth. The one command that runs gated tests without naming them -
the merge-train validation's integration shard, which expands a computed
``--ignore`` list - is pinned explicitly by the selection it runs
(``pytest tests/integration/ -m integration``); a command that names no gated
path cannot be identified statically and inherits the in-process hook only.

The hook is per-ITEM (``pytest_runtest_setup``), not ``pytest_configure``: the
warnings plugin re-applies the ini/cmdline ``filterwarnings`` around every
item, after configure time, so a configure-time filter is overridden by the
project-wide ``default::pytest.PytestUnraisableExceptionWarning`` entry. That
defect was observed - the class was merely printed, the run exited 0.

The hook lives in the ROOT conftest rather than a suite conftest because pytest
only loads a directory's conftest when that directory is on the collection
path: ``tests/unit/conftest.py`` is never imported by a ``pytest
tests/integration`` or ``pytest tests/bdd`` run, so a hook there cannot gate
those suites.

A gate that can be deleted silently is not a gate. These tests pin:

- the effective behaviour: for an item in a gated suite (``unit``,
  ``integration``, ``bdd``, ``architecture``, ``connectors``,
  ``conformance``, ``docker``) the hook lands an ``error`` filter ahead of the
  ini ``default`` and a warned ``PytestUnraisableExceptionWarning`` actually
  raises;
- the deliberate SCOPE: an item in an UNAUDITED suite (``determination``,
  ``load``) must not install the filter;
- the exact audited set in ``GATED_SUITE_ROOTS``;
- every workflow command that names a gated-suite path still carries the
  byte-identical escalation and no longer disables the warnings plugin (BDD
  workflow, main-integration workflow, deploy pre-deploy unit and integration
  steps, the merge-train validation's unit / architecture / connector-contract /
  BDD-module / Tier-1b-light / integration runs, CI's break-glass and
  product-map steps, the merge train's delegated unit run in merge-validate.yml,
  schemathesis and Tier 1b nightly runs, both conformance-suite commands
  in the k8s-conformance workflow, and the runner-ci docker harness suite);
- every module in ``tests/docker`` is run by some job of the runner-ci harness
  workflow, across its two tiers (a gated test that no CI job runs is a test
  the gate cannot protect); the gated tier is pinned explicitly - the
  ``two-worker-capacity`` job and its module must sit behind a job-level ``if:``
  naming the declared ``two_worker_capacity`` opt-in (default false) as an
  un-negated, genuinely independent disjunct of
  ``needs.harness.outputs.capacity_changed`` - not conjoined with a redundant
  ``force`` / ``changed`` clause that would nullify the opt-in;
- EVERY pytest invocation in ``.github/scripts/coverage-thresholds.sh`` still
  carries the byte-identical escalation. The unit suite is a single run over
  ``tests/unit/``; the guard locates the invocation(s) by the ``pytest``
  command itself and checks the flag per invocation, so a future split that
  drops the flag on one shard fails too - and that single run covers the whole
  suite from that root;
- the ``coverage`` job in ``.github/workflows/merge-validate.yml`` still invokes
  that script, so the coverage floors keep one definition.

Prove-it-fails: deleting the ``warnings.filterwarnings(...)`` line from
``tests/conftest.py`` makes the escalation tests fail; deleting a suite from
``GATED_SUITE_ROOTS`` makes its parametrised case fail; dropping the ``-W`` flag
from any pinned CI command makes its command test fail, and adding a new
gated-suite command without the flag fails the exhaustive workflow scan;
deleting the ``-W`` flag from any pytest invocation in the coverage script makes
``test_ci_unit_command_carries_the_escalation`` fail; adding a ``tests/docker``
module that no command in the runner-ci workflow names (or dropping one from
every command), deleting the capacity job's job-level ``if:``, dropping its
``two_worker_capacity`` opt-in or the ``capacity_changed`` disjunct from that
condition, conjoining the opt-in with a redundant ``inputs.force`` /
``needs.harness.outputs.changed`` clause (which nullifies it), flipping the
opt-in input's default to true, or negating the opt-in
all make ``test_runner_ci_command_runs_every_docker_test_module`` fail.
"""

from __future__ import annotations

import re
import warnings
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

import tests.conftest as _root_conftest

BACKEND = Path(__file__).resolve().parent.parent.parent
REPO = BACKEND.parent
TESTS = BACKEND / "tests"
CI_WORKFLOW = REPO / ".github" / "workflows" / "ci.yml"
#: The merge-train validation workflow. Since 2026-11-27 the whole-repo suites
#: (unsharded unit, architecture, connectors, the self-contained BDD modules,
#: integration shards, Tier 1b light) run there once per train instead of on
#: every PR, so the per-command pins below follow the commands to it. ci.yml
#: keeps only the commands whose jobs remain in the fast tier.
VALIDATE_WORKFLOW = REPO / ".github" / "workflows" / "merge-validate.yml"
BDD_WORKFLOW = REPO / ".github" / "workflows" / "bdd.yml"
MAIN_INTEGRATION_WORKFLOW = REPO / ".github" / "workflows" / "main-integration.yml"
DEPLOY_WORKFLOW = REPO / ".github" / "workflows" / "deploy.yml"
MERGE_QUEUE_WORKFLOW = REPO / ".github" / "workflows" / "merge-queue.yml"
K8S_CONFORMANCE_WORKFLOW = REPO / ".github" / "workflows" / "k8s-conformance.yml"
SCHEMATHESIS_WORKFLOW = REPO / ".github" / "workflows" / "schemathesis-nightly.yml"
TIER1B_NIGHTLY_WORKFLOW = REPO / ".github" / "workflows" / "tier1b-nightly.yml"
RUNNER_CI_WORKFLOW = REPO / ".github" / "workflows" / "runner-ci-harness.yml"
WORKFLOWS_DIR = REPO / ".github" / "workflows"
COVERAGE_SCRIPT = REPO / ".github" / "scripts" / "coverage-thresholds.sh"

_CATEGORY = pytest.PytestUnraisableExceptionWarning
_ESCALATION = "error::pytest.PytestUnraisableExceptionWarning"

#: One representative item per gated suite (the path need not exist - the hook
#: only resolves the path string).
_GATED_SAMPLES = {
    "unit": ("api", "test_audit.py"),
    "integration": ("test_run_crud.py",),
    "bdd": ("steps", "test_auth.py"),
    "architecture": ("test_workflow_structure.py",),
    "connectors": ("test_connector_contract.py",),
    "conformance": ("runtime_provider", "test_k8s_conformance.py"),
    "docker": ("test_runner_bundled.py",),
}

#: One representative item per UNAUDITED suite. ``load`` and ``determination``
#: hold no test modules at all (only support files and fixture data) but are
#: named so a future test module cannot enter either tree ungated.
_UNGATED_SAMPLES = {
    "determination": ("test_determination.py",),
    "load": ("test_load_profile.py",),
}

# A pytest COMMAND (not ``pytest-cov``, ``pytest.PytestUnraisableExceptionWarning``
# or a prose mention): the word followed by whitespace.
_PYTEST_COMMAND = re.compile(r"(?<![\w./-])pytest\s")

# The ``tests/unit/`` root as a WHOLE path token: a later component (``api/``)
# or a longer prefix must not satisfy it, because either would silently shrink
# the suite the coverage report claims to describe.
_UNIT_ROOT = re.compile(r"(?<![\w./-])tests/unit/(?=\s|$)")


def _item_at(path: Path) -> SimpleNamespace:
    """Minimal ``pytest.Item`` stand-in exposing only ``path``.

    ``pytest_runtest_setup`` reads nothing else, which is itself part of the
    contract - a hook that needed a live Item could not be exercised here.
    """
    return SimpleNamespace(path=path)


def _apply_hook(item: SimpleNamespace) -> None:
    _root_conftest.pytest_runtest_setup(item)  # type: ignore[arg-type]


def _has_error_filter() -> bool:
    return any(action == "error" and category is not None and issubclass(_CATEGORY, category) for action, _message, category, _module, _lineno in warnings.filters)


def _baseline_without_the_escalation() -> list[Any]:
    """The ini filter state with any hook-installed escalation removed.

    This guard lives in ``tests/architecture``, itself a gated tree, so the
    root conftest's ``pytest_runtest_setup`` has ALREADY installed the
    escalation for this very item before the test body runs. Capturing
    ``warnings.filters`` as-is would make the behavioural assertions vacuous
    (the filter is present no matter which path is passed). Strip any matching
    ``error`` filter to model the un-gated starting state.
    """
    return [entry for entry in warnings.filters if not (entry[0] == "error" and entry[2] is not None and issubclass(_CATEGORY, entry[2]))]


@pytest.mark.parametrize("suite", sorted(_GATED_SAMPLES))
def test_gated_suite_item_escalates_unraisable_warning(suite: str) -> None:
    """An item in each audited suite turns the warning class into an error."""
    with warnings.catch_warnings():
        warnings.filters[:] = _baseline_without_the_escalation()
        _apply_hook(_item_at(TESTS.joinpath(suite, *_GATED_SAMPLES[suite])))
        assert _has_error_filter()
        with pytest.raises(_CATEGORY):
            warnings.warn(_CATEGORY("probe: leaked coroutine"), stacklevel=1)


def test_escalation_wins_over_the_ini_default_entry() -> None:
    """The error filter is installed ahead of the project-wide ``default`` entry.

    pytest re-applies the ini list around each item, so the hook's filter must
    sit at the front for the class to actually fail. Model the ini state that
    ``catch_warnings_for_item`` installs, then apply the hook.
    """
    with warnings.catch_warnings():
        warnings.simplefilter("default", _CATEGORY)
        _apply_hook(_item_at(TESTS / "unit" / "conftest.py"))
        assert warnings.filters[0][0] == "error"
        assert warnings.filters[0][2] is _CATEGORY
        with pytest.raises(_CATEGORY):
            warnings.warn(_CATEGORY("probe: leaked coroutine"), stacklevel=1)


def test_root_level_gated_file_is_escalated() -> None:
    """A file directly under a gated root (not a package) is in scope too."""
    with warnings.catch_warnings():
        warnings.filters[:] = _baseline_without_the_escalation()
        _apply_hook(_item_at(TESTS / "unit" / "test_dispatch.py"))
        assert _has_error_filter()
        warnings.filters[:] = _baseline_without_the_escalation()
        _apply_hook(_item_at(TESTS / "integration" / "test_run_crud.py"))
        assert _has_error_filter()


@pytest.mark.parametrize("suite", sorted(_UNGATED_SAMPLES))
def test_unaudited_suite_item_does_not_install_the_filter(suite: str) -> None:
    """Every unaudited suite is deliberately out of scope - the hook declines."""
    with warnings.catch_warnings():
        warnings.filters[:] = _baseline_without_the_escalation()
        baseline = warnings.filters[:]
        _apply_hook(_item_at(TESTS.joinpath(suite, *_UNGATED_SAMPLES[suite])))
        assert warnings.filters == baseline


def test_gated_suite_roots_are_the_verified_set() -> None:
    """The audited set is exactly unit + integration + BDD + architecture + connectors + conformance + docker.

    Widening the gate is a claim that a suite was audited under the escalation
    and ran green; that must be a deliberate edit here, never a side effect.
    ``conformance`` (a live single-node kind cluster, 13/13 under the escalation
    on 2026-10-23) and ``docker`` (green after the FAR-2095 stop-vs-remove fix
    plus the leaked exec/socket-proxy resources) are both gated; ``load`` and
    ``determination`` (no test modules) stay excluded.
    """
    assert tuple(_root_conftest.GATED_SUITE_ROOTS) == (
        "unit",
        "integration",
        "bdd",
        "architecture",
        "connectors",
        "conformance",
        "docker",
    )


def test_escalation_constant_matches_the_pytest_filter_spelling() -> None:
    """The shared constant is the exact ``-W`` string the CI commands carry."""
    assert _root_conftest.UNRAISABLE_ESCALATION == _ESCALATION


def _workflow_run_commands(path: Path) -> Iterator[str]:
    """Every ``run:`` command in a workflow file, across all jobs/steps."""
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
    for job in workflow.get("jobs", {}).values():
        for step in job.get("steps", []):
            if isinstance(step, dict) and isinstance(step.get("run"), str):
                yield step["run"]


@pytest.mark.parametrize(
    ("workflow", "needle"),
    [
        (BDD_WORKFLOW, "pytest tests/bdd/"),
        (MAIN_INTEGRATION_WORKFLOW, "pytest tests/integration/ -m integration"),
        (DEPLOY_WORKFLOW, "pytest tests/integration/ -m integration"),
        (DEPLOY_WORKFLOW, "pytest tests/unit/"),
        (CI_WORKFLOW, "pytest tests/integration/test_break_glass_gate.py"),
        (CI_WORKFLOW, "pytest tests/architecture/test_product_map_consistency.py"),
        (VALIDATE_WORKFLOW, "pytest tests/unit/"),
        (VALIDATE_WORKFLOW, "pytest tests/architecture/ -q"),
        (VALIDATE_WORKFLOW, "pytest tests/connectors/"),
        (VALIDATE_WORKFLOW, "pytest tests/bdd/steps/test_email_settings.py"),
        (VALIDATE_WORKFLOW, "pytest tests/bdd/steps/test_auth.py"),
        (VALIDATE_WORKFLOW, "tests/integration/test_tier1b_connectors_light.py"),
        # The integration shard expands a computed --ignore list, so pin it by
        # the selection it runs rather than a file name.
        (VALIDATE_WORKFLOW, "pytest tests/integration/ -m integration"),
        (SCHEMATHESIS_WORKFLOW, "pytest tests/integration/test_schemathesis.py"),
        (TIER1B_NIGHTLY_WORKFLOW, "tests/integration/test_tier1b_connectors_heavy.py"),
        (RUNNER_CI_WORKFLOW, "pytest tests/docker/test_bundled_runner_harness.py"),
        # Both the kind and the managed leg run the conformance suite - the
        # parametrised check asserts EVERY matching command carries the flag.
        (K8S_CONFORMANCE_WORKFLOW, "pytest tests/conformance/"),
    ],
    ids=[
        "bdd",
        "main-integration",
        "deploy-integration",
        "deploy-unit",
        "ci-break-glass",
        "ci-product-map-consistency",
        "validate-unit",
        "validate-architecture",
        "validate-connectors",
        "validate-bdd-email-settings",
        "validate-bdd-step-rot",
        "validate-tier1b-light",
        "validate-integration",
        "schemathesis-nightly",
        "tier1b-nightly",
        "runner-ci-docker",
        "k8s-conformance",
    ],
)
def test_ci_command_for_a_gated_suite_carries_the_escalation(workflow: Path, needle: str) -> None:
    """Every pinned CI command that runs a gated suite carries the escalation."""
    commands = [command for command in _workflow_run_commands(workflow) if needle in command]
    assert commands, f"no `{needle}` command found in {workflow.name}"
    for command in commands:
        assert _ESCALATION in command, f"{workflow.name} command lost the escalation: {command}"
        assert "-p no:warnings" not in command, f"{workflow.name} command disables the warnings plugin: {command}"
        assert "--disable-warnings" in command, f"{workflow.name} command lacks --disable-warnings: {command}"


def test_merge_train_delegates_unit_validation_to_the_gated_workflow() -> None:
    """The merge train's unit run lives in merge-validate.yml, delegated by validate.

    The legacy merge-queue ``queue`` job ran ``pytest tests/unit/`` directly; that
    job was deleted and the train's ``validate`` job now calls the reusable
    ``merge-validate.yml``, which owns the gated unit command (pinned by the
    ``validate-unit`` case above). This fails if the train stops delegating to
    that workflow - a computed or inline unit run would then escape the gate.
    """
    workflow = yaml.safe_load(MERGE_QUEUE_WORKFLOW.read_text(encoding="utf-8"))
    validate = workflow["jobs"]["validate"]
    assert validate.get("uses") == "./.github/workflows/merge-validate.yml"


#: An ``inputs.<name>`` reference in a job-level ``if:`` of a reusable workflow.
_INPUT_REFERENCE = re.compile(r"inputs\.(\w+)")

#: The docker tier that runs ONLY behind a caller opt-in. Pinned by job name and
#: module so a job that loses its job-level ``if:`` (which would silently
#: reclassify it as ungated) or a rename fails the invariant.
_GATED_JOB_NAME = "two-worker-capacity"
_GATED_MODULE = "test_two_runners_capacity_e2e.py"
#: The declared ``workflow_call`` input the gated tier opts in on, pinned BY NAME
#: so an unrelated boolean (``inputs.force``) can never stand in for it.
_GATED_OPT_IN_INPUT = "two_worker_capacity"
_GATED_OPT_IN_REF = f"inputs.{_GATED_OPT_IN_INPUT}"
#: The harness output that lets the gated proof run WITHOUT the caller opt-in (a
#: change to the proof's own inputs). The condition must keep this as a disjunct
#: of the opt-in, so the proof still runs on a proof-input change and the gate is
#: satisfiable without the unrelated ``force`` flag.
_GATED_CHANGED_OUTPUT = "needs.harness.outputs.capacity_changed"
#: A ``!`` applied to the pinned opt-in input, i.e. an inverted gate.
_NEGATED_OPT_IN = re.compile(r"!\s*" + re.escape(_GATED_OPT_IN_REF) + r"\b")
#: A ``!`` applied to the changed-output path.
_NEGATED_CHANGED_OUTPUT = re.compile(r"!\s*" + re.escape(_GATED_CHANGED_OUTPUT) + r"\b")
#: The opt-in OR changed-output disjunction (either order, with an optional
#: ``== 'true'`` comparison on the output) - what makes the gated proof run on a
#: proof-input change without the caller opt-in.
_OPT_IN_OR_CHANGED = re.compile(
    rf"{re.escape(_GATED_OPT_IN_REF)}\s*\|\|\s*{re.escape(_GATED_CHANGED_OUTPUT)}(?:\s*==\s*['\"]true['\"])?"
    rf"|{re.escape(_GATED_CHANGED_OUTPUT)}(?:\s*==\s*['\"]true['\"])?\s*\|\|\s*{re.escape(_GATED_OPT_IN_REF)}"
)


def _declared_call_inputs(workflow: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """The ``workflow_call`` input declarations of this reusable workflow.

    Keyed by input name, mapped to its declaration mapping. A gated docker job
    must gate on these, so the opt-in is a declared, discoverable trigger rather
    than an unnamed condition that could silently never be true. PyYAML parses
    YAML 1.1, where a bare ``on:`` key resolves to the boolean ``True``, so both
    spellings are read.
    """
    triggers = workflow.get("on") or workflow.get(True) or {}
    call_trigger = triggers.get("workflow_call") or {}
    inputs = call_trigger.get("inputs") or {}
    return {name: declaration or {} for name, declaration in inputs.items()}


def _docker_pytest_jobs(workflow: dict[str, Any]) -> list[tuple[str, dict[str, Any], set[str]]]:
    """Every workflow job that runs a ``pytest tests/docker/`` command.

    Returns ``(job_name, job, modules)`` per job, where *modules* is the union of
    the ``tests/docker/*.py`` names its commands pass as arguments. A job whose
    only docker-path mentions are prose or path-filter lists (the Detect step)
    runs no docker pytest, so it contributes nothing.
    """
    docker_jobs: list[tuple[str, dict[str, Any], set[str]]] = []
    for name, job in workflow.get("jobs", {}).items():
        modules: set[str] = set()
        for step in job.get("steps", []):
            if not isinstance(step, dict) or not isinstance(step.get("run"), str):
                continue
            command = step["run"]
            if "pytest tests/docker/" in command:
                modules |= set(re.findall(r"tests/docker/(\w+\.py)", command))
        if modules:
            docker_jobs.append((name, job, modules))
    return docker_jobs


def test_runner_ci_command_runs_every_docker_test_module() -> None:
    """Every ``tests/docker`` module is run by some job of the harness workflow.

    The workflow runs docker modules in two tiers, and the invariant covers
    their UNION:

    - the harness job names a fixed list of modules and carries no job-level
      ``if:`` - its steps are suppressed only by the shared ``steps.changed``
      path filter that gates the whole harness;
    - the two-worker capacity job runs the one proof that needs minutes of real
      work against a plain host engine, behind a job-level ``if:`` that names
      the caller's opt-in.

    Asserting the union against the tree keeps the gate's teeth: a docker module
    that no job wires in fails here (the gap this closes: two of the four
    modules were gated yet never executed in CI), and a module dropped from
    every command fails too.

    The gated tier is then pinned EXPLICITLY rather than inferred. The
    ``two-worker-capacity`` job and the ``test_two_runners_capacity_e2e.py``
    module it runs must BE the opt-in tier, so deleting the job-level ``if:``
    (which would silently reclassify the job as ungated) or renaming either
    fails. Its condition must name the pinned opt-in input
    ``two_worker_capacity`` - a declared boolean defaulting to false - rather
    than merely "some boolean defaulting to false", so the unrelated
    ``inputs.force`` (also a boolean defaulting to false) cannot stand in for it
    and flipping the default fails. It must not NEGATE that opt-in, and it must
    keep ``needs.harness.outputs.capacity_changed`` as a disjunct of the opt-in,
    so the proof still runs on a proof-input change without the caller opt-in
    and the gate is satisfiable without the unrelated ``force`` flag. The opt-in
    must be a GENUINELY INDEPENDENT trigger: the condition must not conjoin it
    with a redundant ``inputs.force`` / ``needs.harness.outputs.changed`` clause,
    which would silently nullify the opt-in (opt-in true, force false, no
    runner-surface change -> skip) - force already arrives via
    ``capacity_changed`` and ``capacity_changed`` already implies ``changed``.
    """
    workflow = yaml.safe_load(RUNNER_CI_WORKFLOW.read_text(encoding="utf-8"))
    declared_inputs = _declared_call_inputs(workflow)

    ungated: set[str] = set()
    gated: dict[str, tuple[dict[str, Any], set[str]]] = {}
    for job_name, job, modules in _docker_pytest_jobs(workflow):
        condition = job.get("if")
        if condition is None:
            ungated |= modules
            continue
        assert isinstance(condition, str), f"job {job_name!r} carries a non-string `if:`: {condition!r}"
        referenced = sorted(set(_INPUT_REFERENCE.findall(condition)))
        assert referenced, f"job {job_name!r} runs docker module(s) {sorted(modules)} behind an `if:` that names no workflow_call input, so the opt-in is not recorded: {condition}"
        undeclared = [name for name in referenced if name not in declared_inputs]
        assert not undeclared, f"job {job_name!r} gates docker module(s) {sorted(modules)} on undeclared workflow_call input(s) {undeclared}: {condition}"
        gated[job_name] = (job, modules)

    gated_modules: set[str] = set()
    for _job, _modules in gated.values():
        gated_modules |= _modules

    assert ungated, "no job runs a tests/docker module without a job-level condition"
    assert not ungated & gated_modules, f"module(s) run by both an ungated job and a gated job: {sorted(ungated & gated_modules)}"
    on_disk = {path.name for path in (TESTS / "docker").glob("test_*.py")}
    wired = ungated | gated_modules
    assert wired == on_disk, f"the runner-ci docker commands do not run every tests/docker module: missing={sorted(on_disk - wired)} extra={sorted(wired - on_disk)}"

    # The gated tier is pinned by job name and module: a job that loses its
    # job-level ``if:`` is caught here instead of being silently reclassified as
    # ungated above.
    assert _GATED_JOB_NAME in gated, f"job {_GATED_JOB_NAME!r} no longer runs a tests/docker module behind a job-level `if:`; it must stay the opt-in tier, not be reclassified as ungated"
    gated_job, gated_job_modules = gated[_GATED_JOB_NAME]
    assert _GATED_MODULE in gated_job_modules, f"job {_GATED_JOB_NAME!r} no longer runs {_GATED_MODULE} (it runs {sorted(gated_job_modules)})"
    condition = gated_job["if"]
    assert isinstance(condition, str)  # validated in the loop above; narrowed for type checkers

    # The opt-in input is pinned BY NAME, not inferred as "some boolean
    # defaulting to false": ``inputs.force`` defaults to false too, so an
    # inferred check would let it stand in for the real opt-in.
    assert _GATED_OPT_IN_REF in condition, f"job {_GATED_JOB_NAME!r} must gate on the pinned opt-in {_GATED_OPT_IN_REF!r}; its condition is: {condition}"
    assert not _NEGATED_OPT_IN.search(condition), f"job {_GATED_JOB_NAME!r} NEGATES the opt-in {_GATED_OPT_IN_REF!r}, so the gate is inverted: {condition}"
    declaration = declared_inputs.get(_GATED_OPT_IN_INPUT, {})
    assert declaration.get("type") == "boolean", f"the {_GATED_OPT_IN_INPUT!r} workflow_call input must stay a boolean, got {declaration.get('type')!r}"
    assert declaration.get("default") is False, f"the {_GATED_OPT_IN_INPUT!r} workflow_call input must default to false (opt-in), got {declaration.get('default')!r}"

    # The proof must still run on a proof-input change without the caller opt-in,
    # and be satisfiable without the unrelated ``force`` flag: the changed-output
    # path must be an un-negated disjunct of the opt-in, not dropped.
    assert _GATED_CHANGED_OUTPUT in condition, f"job {_GATED_JOB_NAME!r} must keep {_GATED_CHANGED_OUTPUT!r} so the proof runs on a proof-input change without the opt-in; its condition is: {condition}"
    assert not _NEGATED_CHANGED_OUTPUT.search(condition), f"job {_GATED_JOB_NAME!r} negates {_GATED_CHANGED_OUTPUT!r}: {condition}"
    assert _OPT_IN_OR_CHANGED.search(condition), f"job {_GATED_JOB_NAME!r} must OR the changed-output path with the opt-in ({_GATED_OPT_IN_REF!r} || {_GATED_CHANGED_OUTPUT!r}) so it runs without the unrelated ``force`` flag; its condition is: {condition}"

    # The opt-in must be a GENUINELY INDEPENDENT trigger, not conjoined with a
    # redundant clause that can nullify it. A trailing
    # ``&& (inputs.force || needs.harness.outputs.changed == 'true')`` would AND
    # the opt-in away: ``two_worker_capacity: true`` with force=false and no
    # runner-surface change would then silently skip the proof, contradicting
    # the input description and the job comment. Both operands are provably
    # redundant - ``force`` already sets ``capacity_changed`` (mark_forced_changed)
    # and ``capacity_changed`` already implies ``changed`` - so their presence
    # can only subtract from the opt-in. This pin is what turns the stated
    # "opt-in is a real trigger" invariant into an enforced one (the FAR-3278
    # review finding: the textual OR was pinned but the extra conjunct was not
    # rejected, so the opt-in was a no-op).
    assert "inputs.force" not in condition, f"job {_GATED_JOB_NAME!r} conjoins the opt-in with `inputs.force`, which can nullify it (force's effect already arrives via capacity_changed): {condition}"
    assert "needs.harness.outputs.changed" not in condition, f"job {_GATED_JOB_NAME!r} conjoins the opt-in with the broad `needs.harness.outputs.changed`, which can nullify it (capacity_changed already implies changed): {condition}"


def _without_shell_comments(command: str) -> str:
    """Drop ``#`` comment lines so a path mentioned in prose is not a command.

    The integration-changed Detect step's comments name
    ``backend/tests/integration/`` while the step runs no pytest; scanning the
    raw text would treat it as a gated-suite command.
    """
    return "\n".join(line for line in command.splitlines() if not line.lstrip().startswith("#"))


def test_every_workflow_command_naming_a_gated_suite_carries_the_escalation() -> None:
    """No workflow may run a gated-suite path without the escalation.

    This is the exhaustive backstop behind the docstring's universal claim: the
    parametrised pins are per-command and can be forgotten when a new command is
    added, whereas this scan fails as soon as one is.
    """
    gated_commands = [
        (workflow.name, command) for workflow in sorted(WORKFLOWS_DIR.glob("*.yml")) for command in _workflow_run_commands(workflow) if "pytest" in _without_shell_comments(command) and any(f"tests/{suite}" in _without_shell_comments(command) for suite in _root_conftest.GATED_SUITE_ROOTS)
    ]
    assert len(gated_commands) >= 10, f"expected the gated-suite command set, found {len(gated_commands)}"
    for workflow_name, command in gated_commands:
        assert _ESCALATION in command, f"{workflow_name} command lost the escalation: {command}"
        assert "-p no:warnings" not in command, f"{workflow_name} command disables the warnings plugin: {command}"


def _pytest_invocations(script: str) -> list[str]:
    """Every pytest command in ``script``, as one joined logical line each.

    Continuation lines are joined first: the escalation flag sits on the
    backslash-continued line after the command, so a physical-line scan would
    see the invocation and its flag as separate lines. Comment lines are
    excluded - the script's explanatory comments mention ``pytest``.

    The invocation is located by the ``pytest`` command itself, never by a
    literal ``tests/unit/`` path, so the guard keeps working if the unit suite
    is ever split into shards or re-rooted again.
    """
    invocations = []
    for line in script.replace("\\\n", " ").splitlines():
        if line.lstrip().startswith("#"):
            continue
        if _PYTEST_COMMAND.search(line):
            invocations.append(line.strip())
    return invocations


def test_ci_unit_command_carries_the_escalation() -> None:
    """Every CI unit pytest invocation carries the same escalation as the hook.

    Since FAR-2112 the unit suite is a single run over ``tests/unit/`` (the
    FAR-2081 shard split was reverted once ``backend-test`` moved to a 16 GB
    runner). What must still hold: the invocation targets the ``tests/unit``
    root - a different root would silently shrink the suite - and EVERY such
    invocation carries the byte-identical escalation.
    """
    script = COVERAGE_SCRIPT.read_text(encoding="utf-8")
    invocations = _pytest_invocations(script)
    assert invocations, "no pytest invocation found in .github/scripts/coverage-thresholds.sh"
    assert any(_UNIT_ROOT.search(line) for line in invocations), "the coverage script's unit pytest invocation no longer targets the tests/unit root"
    # The invocation is a backslash-continued command, so _pytest_invocations
    # joins the continuation lines before looking for the flag. Check every
    # invocation, so a future split that drops the flag from one shard fails
    # here even though a whole-script search would still pass.
    offenders = [line for line in invocations if _ESCALATION not in line]
    assert all(_ESCALATION in line for line in invocations), f"every pytest invocation must carry {_ESCALATION!r}; missing on:\n" + "\n".join(offenders)


def test_ci_unit_run_covers_the_whole_suite() -> None:
    """The single unit run covers the whole suite from the ``tests/unit`` root.

    A narrower root - or a dropped file set - would silently shrink the suite
    and its coverage while the report still claims to describe the whole suite.
    Pinning exactly one invocation rooted at ``tests/unit`` fails both on a
    half-reverted script (shard machinery left behind, so two runs) and on one
    that quietly narrows the root.
    """
    invocations = _pytest_invocations(COVERAGE_SCRIPT.read_text(encoding="utf-8"))
    assert len(invocations) == 1, f"expected exactly one unit pytest invocation, found {len(invocations)}:\n" + "\n".join(invocations)
    assert _UNIT_ROOT.search(invocations[0]), f"the unit pytest invocation no longer covers the whole tests/unit suite: {invocations[0]}"


def test_merge_validate_coverage_job_runs_the_pinned_threshold_script() -> None:
    """The coverage floors still come from the pinned script, not an inline copy.

    ``.github/scripts/coverage-thresholds.sh`` is the single definition of the
    per-module and whole-suite floors. Before 2026-11-27 the PR-tier
    ``backend-test`` job delegated its unit run to it; that job is gone (the
    whole-repo suites run once per merge train), so the pin follows the script
    to the job that now enforces the floors: an inline re-implementation of the
    thresholds would silently diverge from every local and pre-push run.
    """
    workflow = yaml.safe_load(VALIDATE_WORKFLOW.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert "coverage" in jobs
    runs = [step.get("run", "") for step in jobs["coverage"]["steps"] if isinstance(step, dict)]
    assert any("coverage-thresholds.sh" in run for run in runs)
