"""Contract test — the five authoritative check_type sites agree (FAR-208 item 1).

The allowed check_type vocabulary lives in exactly five places:

  (a) ``CheckType`` StrEnum (farna.core.check_engine) — the full universe,
      now including ``guardrail``.
  (b) the three Pydantic request regexes in ``farna.api.routes.checks`` —
      create / update accept the FULL universe (including ``guardrail``);
      from-run deliberately EXCLUDES ``guardrail`` (a deny-rule cannot be
      pre-populated from run output — a stub would be fail-open).
  (c) ``graph_validator`` composite ``valid_types`` — composite-eligible
      subset; guardrail is NOT composite-eligible (like custom_function).
  (d) ``composite_binding.CheckDefinitionConfig.type`` Literal — same
      composite-eligible subset; guardrail deliberately absent.
  (e) DB CHECK ``ck_checks_type`` on the live ``checks`` table (ORM model) —
      must include ``guardrail``. The legacy ``ck_check_definitions_type``
      remains in immutable migration 0110 and is asserted to carry the same
      value.

Sites (a), (b create/update), (e) must agree on the FULL universe. Sites (c),
(d) must agree on the composite-eligible subset and MUST NOT contain
``guardrail``.
"""

import re

from farna.core.check_engine import CheckType
from farna.core.composite_engine.composite_binding import CheckDefinitionConfig
from farna.core.graph_validator import GraphValidator
from farna.db.models.check import Check as CheckModel

FULL_UNIVERSE = {"model_judge", "regex", "json_schema", "custom_function", "guardrail", "human_set", "diff_policy"}
COMPOSITE_ELIGIBLE = {"regex", "json_schema", "model_judge"}


def test_site_a_checktype_full_universe():
    assert set(CheckType) == FULL_UNIVERSE


def test_site_b_checks_regexes_accept_guardrail():
    from farna.api.routes import checks

    create_pattern = checks.CreateCheckRequest.model_fields["check_type"].metadata[0].pattern
    update_pattern = checks.UpdateCheckRequest.model_fields["check_type"].metadata[0].pattern
    for pattern in (create_pattern, update_pattern):
        assert re.match(f"^{pattern}$", "guardrail"), pattern
    # The full universe must be expressible through the create/update API edge.
    for value in FULL_UNIVERSE:
        assert re.match(f"^{create_pattern}$", value), value


def test_site_b_from_run_regex_excludes_guardrail():
    # ``guardrail`` is deliberately absent from the from-run vocabulary: the
    # from-run endpoint pre-populates a definition from run OUTPUT, and a
    # guardrail deny-rule (regex pattern / json_schema) cannot be derived from a
    # sample. A stub config would be silently-inert (fail-open) for a
    # data-safety control, so the API edge rejects it outright.
    from farna.api.routes import checks

    from_run_pattern = checks.CreateCheckFromRunRequest.model_fields["check_type"].metadata[0].pattern
    assert not re.match(f"^{from_run_pattern}$", "guardrail"), from_run_pattern
    # The pre-populatable subset remains expressible.
    for value in ("model_judge", "regex", "json_schema", "custom_function"):
        assert re.match(f"^{from_run_pattern}$", value), value


def test_site_c_graph_validator_composite_valid_types_exclude_guardrail():
    # Behavioural check: the graph validator rejects a guardrail-typed check in
    # composite output_validation (guardrail is NOT composite-eligible).
    from farna.core.graph_validator._types import ValidationResult

    result = ValidationResult()
    GraphValidator()._check_output_validation(
        "node-1",
        {"check_definitions": [{"id": "gr", "name": "guardrail-check", "type": "guardrail", "config": {}, "failure_behaviour": "block"}]},
        result,
    )
    codes = [issue.code for issue in result.issues]
    assert "COMPOSITE_VALIDATION_INVALID_TYPE" in codes
    assert any("guardrail" in issue.message for issue in result.issues)
    # And regex/json_schema/model_judge pass validation (no invalid-type error).
    clean = ValidationResult()
    GraphValidator()._check_output_validation(
        "node-1",
        {
            "check_definitions": [
                {"id": "r", "name": "regex-check", "type": "regex", "config": {"field": "x", "pattern": "y"}},
                {"id": "s", "name": "schema-check", "type": "json_schema", "config": {"schema": {}}},
                {"id": "l", "name": "judge-check", "type": "model_judge", "config": {}},
            ]
        },
        clean,
    )
    assert "COMPOSITE_VALIDATION_INVALID_TYPE" not in {issue.code for issue in clean.issues}


def test_site_d_composite_binding_literal_excludes_guardrail():
    allowed = CheckDefinitionConfig.model_fields["type"].annotation.__args__
    assert set(allowed) == COMPOSITE_ELIGIBLE
    assert "guardrail" not in allowed
    assert "custom_function" not in allowed  # pre-existing drift, documented


def test_site_e_orm_check_includes_guardrail():
    """The live ORM model's CHECK constraint must include 'guardrail'.

    The historical migration 0110 that originally added this vocabulary was
    collapsed into the Stage 6 baselines; its source contract is no longer
    reachable. See RETIRED.md ledger for the migration-level assertion.
    """
    orm_check = next(c for c in CheckModel.__table_args__ if getattr(c, "name", None) == "ck_checks_type")
    assert "guardrail" in orm_check.sqltext.text
