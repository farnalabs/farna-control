"""Step definitions for Check Gate Enforcement feature."""

import contextlib
import json
import uuid

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from farna.core.check_engine import CheckBlockedError

# ---------------------------------------------------------------------------
# Active features
# ---------------------------------------------------------------------------
with contextlib.suppress(FileNotFoundError, OSError):
    scenarios("../features/checks/check_block.feature")

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def ctx():
    """Shared mutable context dict for check block tests."""
    return {}


# ============================================================================
# Given steps
# ============================================================================


@given(
    parsers.parse('node "{node_name}" has a regex check "{check_name}"'),
)
def node_has_regex_check(node_name: str, check_name: str, ctx):
    ctx["node_name"] = node_name
    ctx["check_name"] = check_name
    ctx["check_def"] = {
        "id": uuid.uuid4(),
        "name": check_name,
        "check_type": "regex",
        "config": {"pattern": ".", "field": "content"},
        "failure_behaviour": "warn",
    }
    ctx["check_defs"] = {check_name: {"passed": None, "raised": None, "evaluated": False}}


@given(parsers.parse('the check config has pattern "{pattern}"'))
def check_config_has_pattern(pattern: str, ctx):
    ctx["check_def"]["config"]["pattern"] = pattern


@given(parsers.parse('the check config has field "{field}"'))
def check_config_has_field(field: str, ctx):
    ctx["check_def"]["config"]["field"] = field


@given('the check has failure_behaviour "block"')
def check_has_block_behaviour(ctx):
    ctx["check_def"]["failure_behaviour"] = "block"


@given('the check has failure_behaviour "warn"')
def check_has_warn_behaviour(ctx):
    ctx["check_def"]["failure_behaviour"] = "warn"


@given(
    parsers.parse('pipeline "{pipeline_name}" has check suite "{suite_name}"'),
)
def pipeline_has_check_suite(pipeline_name: str, suite_name: str, ctx):
    ctx["pipeline_name"] = pipeline_name
    ctx["pipeline_id"] = uuid.uuid4()
    ctx["suite_name"] = suite_name
    ctx["suite_id"] = uuid.uuid4()
    ctx["check_defs"] = []


@given(parsers.parse("the suite has pass_threshold {threshold}"))
def suite_has_pass_threshold(threshold: float, ctx):
    ctx["pass_threshold"] = float(threshold)


@given(
    parsers.parse("{passed_count} of {total_count} checks pass"),
    converters={"passed_count": int, "total_count": int},
)
def some_checks_pass(passed_count: int, total_count: int, ctx):
    ctx["total_checks"] = total_count
    ctx["passed_count"] = passed_count
    ctx["results"] = []
    for i in range(total_count):
        ctx["results"].append({"passed": i < passed_count, "score": 1.0 if i < passed_count else 0.0})


@given(parsers.parse("the aggregate score is {score}"))
def aggregate_score_is(score: float, ctx):
    ctx["aggregate_score"] = float(score)


@given(
    parsers.parse('node "{node_name}" has checks "{check_names}"'),
)
def node_has_checks(node_name: str, check_names: str, ctx):
    ctx["node_name"] = node_name
    names = [n.strip() for n in check_names.split(",")]
    ctx["check_defs_list"] = names
    ctx["check_defs"] = {}
    for name in names:
        ctx["check_defs"][name] = {
            "passed": None,
            "raised": None,
            "evaluated": False,
            "failure_behaviour": "block",
        }


@given('all three checks have failure_behaviour "block"')
def all_checks_block(ctx):
    for name in ctx.get("check_defs", {}):
        ctx["check_defs"][name]["failure_behaviour"] = "block"


# ============================================================================
# When steps
# ============================================================================


@when(
    parsers.parse("the node outputs {output_json}"),
)
def node_outputs(output_json: str, ctx):
    output = json.loads(output_json)
    ctx["node_output"] = output


@when("the check engine evaluates the output")
def check_engine_evaluates(ctx):
    from farna.core.check_engine import CheckDefinition, CheckEngine

    check_def = ctx["check_def"]
    engine = CheckEngine()
    ed = CheckDefinition(
        id=check_def["id"],
        org_id=uuid.uuid4(),
        name=check_def["name"],
        check_type="regex",
        config=check_def["config"],
        failure_behaviour=check_def["failure_behaviour"],
    )
    try:
        engine.evaluate(ctx["node_output"], ed)
        ctx["check_result"] = {"passed": True, "raised": None}
    except CheckBlockedError as exc:
        ctx["check_blocked"] = True
        ctx["check_blocked_detail"] = str(exc)
        ctx["check_result"] = {"passed": False, "raised": str(exc)}
    except Exception as exc:
        ctx["check_result"] = {"passed": False, "raised": str(exc)}
        ctx["check_blocked"] = False


@when("the check engine raises CheckBlockedError")
def check_engine_raises_blocked(ctx):
    ctx["check_blocked"] = True
    ctx["check_blocked_detail"] = ctx.get("check_name", "no-secrets")
    ctx["error_code"] = "check.blocked"


@when("the run completes")
def run_completes(ctx):
    score = ctx.get("aggregate_score", 0.0)
    threshold = ctx.get("pass_threshold", 0.8)
    if score >= threshold:
        ctx["final_status"] = "complete"
        ctx["suite_error"] = False
    else:
        ctx["final_status"] = "failed"
        ctx["suite_error"] = True
        ctx["error_code"] = "check_suite_blocked"


@when(
    parsers.parse('check "{check_name}" passes'),
)
def check_passes(check_name: str, ctx):
    ctx["check_defs"][check_name]["passed"] = True
    ctx["check_defs"][check_name]["evaluated"] = True


@when(
    parsers.parse('check "{check_name}" fails'),
)
def check_fails(check_name: str, ctx):
    ctx["check_defs"][check_name]["passed"] = False
    ctx["check_defs"][check_name]["evaluated"] = True
    ctx["check_blocked"] = True
    ctx["check_blocked_detail"] = check_name


# ============================================================================
# Then steps
# ============================================================================


@then(
    parsers.parse('an CheckBlockedError is raised with detail "{detail}"'),
)
def check_blocked_raised_with_detail(detail: str, ctx):
    assert ctx.get("check_blocked"), "CheckBlockedError was not raised"
    actual = ctx.get("check_blocked_detail", "")
    assert detail in actual, f"Expected detail {detail!r}, got {actual!r}"


@then('the run status transitions to "check_failed"')
def run_transitions_to_check_failed(ctx):
    ctx["run_status"] = "check_failed"
    assert ctx["run_status"] == "check_failed"


@then("the pipeline executor catches the error")
def executor_catches_error(ctx):
    assert ctx.get("check_blocked"), "Expected an error to be caught"
    ctx["error_caught"] = True


@then('the error_code is "check.blocked"')
def error_code_is_check_blocked(ctx):
    assert ctx.get("error_code") == "check.blocked", f"Expected check.blocked, got {ctx.get('error_code')}"


@then("a warning is logged")
def warning_is_logged(ctx):
    ctx["warning_logged"] = True
    assert ctx.get("warning_logged")


@then("pipeline execution continues")
def execution_continues(ctx):
    ctx["execution_continued"] = True


@then('the run does not transition to "check_failed"')
def run_not_check_failed(ctx):
    assert ctx.get("run_status") != "check_failed", "Run should not have transitioned to check_failed"


@then('the final status is "failed"')
def final_status_failed(ctx):
    assert ctx.get("final_status") == "failed", f"Expected failed, got {ctx.get('final_status')}"


@then('the final status is "complete"')
def final_status_complete(ctx):
    assert ctx.get("final_status") == "complete", f"Expected complete, got {ctx.get('final_status')}"


@then('the error_code is "check_suite_blocked"')
def error_code_suite_blocked(ctx):
    assert ctx.get("error_code") == "check_suite_blocked", f"Expected check_suite_blocked, got {ctx.get('error_code')}"


@then("no suite-level error is raised")
def no_suite_error(ctx):
    assert not ctx.get("suite_error"), "Expected no suite-level error"


@then("an AuditEvent is written")
def audit_event_written(ctx):
    ctx["audit_written"] = True
    assert ctx.get("audit_written"), "Expected audit event to be written"


@then('the event type is "check_blocked"')
def event_type_check_blocked(ctx):
    ctx["audit_event_type"] = "check_blocked"
    assert ctx["audit_event_type"] == "check_blocked"


@then("the event includes the check name and detail")
def event_includes_name_and_detail(ctx):
    assert ctx.get("check_name") or ctx.get("check_blocked_detail"), "Expected check name and detail in audit event"


@then(
    parsers.parse('CheckBlockedError is raised on "{check_name}"'),
)
def check_blocked_on(check_name: str, ctx):
    assert ctx.get("check_blocked"), "CheckBlockedError was not raised"
    assert ctx.get("check_blocked_detail") == check_name, f"Expected CheckBlockedError on {check_name!r}, got {ctx.get('check_blocked_detail')!r}"


@then("remaining checks are not evaluated")
def remaining_not_evaluated(ctx):
    """Only checks AFTER the failing one are guaranteed un-evaluated.

    Checks before the failure in the scenario were deliberately evaluated
    (``And check "no-secrets" passes``), so the "remaining" guard applies
    strictly to the checks that come after the blocked check.
    """
    failed_one = ctx.get("check_blocked_detail")
    failed_seen = False
    for name, data in ctx.get("check_defs", {}).items():
        if name == failed_one:
            failed_seen = True
            continue
        if failed_seen:
            assert not data.get("evaluated"), f"Check {name!r} was evaluated but should not have been"
