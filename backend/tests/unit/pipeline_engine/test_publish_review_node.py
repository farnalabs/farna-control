"""Unit tests for the publish-review node (FAR-2932)."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from farna.core.pipeline_engine import publish_review_node as prv
from farna.core.review_publish import ReviewDecision, ReviewPublishInput, derive_decision


@pytest.fixture(autouse=True)
def _autonomy_gating_flag_off(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = MagicMock()
    registry.resolve_flag = AsyncMock(return_value=False)
    monkeypatch.setattr("farna.core.feature_flags.get_registry", lambda: registry)


def _node_def(**data_overrides):
    data = {
        "review": {"question_set_version": "qs-1", "model": "gpt-x", "tier": "standard"},
        "target": {"repo": "o/r", "pull_number": 9},
    }
    data.update(data_overrides)
    return {
        "id": "pub",
        "node_type": "connector",
        "connector_binding": {
            "type": "github",
            "instance_id": "00000000-0000-0000-0000-000000000001",
            "operation": "write",
            "resource": "pr_review",
            "data": data,
        },
    }


class _FakeConnector:
    def __init__(self, result=None, exc=None):
        self.calls = []
        self._result = result
        self._exc = exc

    async def write(self, payload):
        self.calls.append(payload)
        if self._exc is not None:
            raise self._exc
        return self._result


def _patch_connector(monkeypatch, connector):
    import farna.core.pipeline_engine.node_runner as node_runner

    monkeypatch.setattr(node_runner, "_connector_resolve_or_error", lambda *a, **k: (connector, None))


# ---------------------------------------------------------------------------
# binding detection
# ---------------------------------------------------------------------------


def test_is_publish_review_binding_true():
    assert prv.is_publish_review_binding(_node_def())


def test_is_publish_review_binding_false_without_review_block():
    node = _node_def()
    node["connector_binding"]["data"].pop("review")
    assert not prv.is_publish_review_binding(node)


def test_is_publish_review_binding_false_for_query():
    node = _node_def()
    node["connector_binding"]["operation"] = "query"
    assert not prv.is_publish_review_binding(node)


# ---------------------------------------------------------------------------
# human-gate switch
# ---------------------------------------------------------------------------


def test_human_gate_refuses_without_approval():
    state = {"run_context": {"_pipeline_default_autonomy": "manual_approval"}}
    assert prv._human_gate_refusal(state, node_id="pub", binding=_node_def()["connector_binding"]) is not None


def test_human_gate_allows_approval_stamped_for_this_node():
    state = {
        "run_context": {"_pipeline_default_autonomy": "manual_approval"},
        "_hitl_decision": {"action": "approved", "review_id": "pub"},
    }
    assert prv._human_gate_refusal(state, node_id="pub", binding=_node_def()["connector_binding"]) is None


def test_human_gate_allows_configured_upstream_gate_stamp():
    node = _node_def()
    node["connector_binding"]["data"]["review"]["gate_ids"] = ["review-gate"]
    state = {
        "run_context": {"_pipeline_default_autonomy": "manual_approval"},
        "_hitl_decision": {"action": "approved", "review_id": "review-gate"},
    }
    assert prv._human_gate_refusal(state, node_id="pub", binding=node["connector_binding"]) is None


def test_human_gate_allows_singular_configured_gate_id():
    node = _node_def()
    node["connector_binding"]["data"]["gate_id"] = "single-gate"
    state = {
        "run_context": {"_pipeline_default_autonomy": "manual_approval"},
        "_hitl_decision": {"action": "approved", "review_id": "single-gate"},
    }
    assert prv._human_gate_refusal(state, node_id="pub", binding=node["connector_binding"]) is None


def test_human_gate_allows_deliver_manual_override():
    state = {
        "run_context": {"_pipeline_default_autonomy": "manual_approval"},
        "_hitl_decision": {"action": "deliver_manual", "review_id": "pub"},
    }
    assert prv._human_gate_refusal(state, node_id="pub", binding=_node_def()["connector_binding"]) is None


def test_human_gate_refuses_approval_stamped_for_another_gate():
    # FAR-541: _hitl_decision persists run-wide; an approval for an earlier,
    # unrelated gate must NOT authorise posting a formal review here.
    state = {
        "run_context": {"_pipeline_default_autonomy": "manual_approval"},
        "_hitl_decision": {"action": "approved", "review_id": "some-other-gate"},
    }
    assert prv._human_gate_refusal(state, node_id="pub", binding=_node_def()["connector_binding"]) is not None


def test_human_gate_foreign_stamp_refusal_names_unreadable_reason():
    state = {
        "run_context": {"_pipeline_default_autonomy": "fully_autonomous"},
        "_hitl_decision": {"action": "approved", "review_id": "some-other-gate"},
    }
    refusal = prv._human_gate_refusal(
        state,
        node_id="pub",
        binding=_node_def()["connector_binding"],
        unavailable_reason="earned_autonomy_unreadable",
    )
    assert refusal is not None
    assert refusal.endswith("different gate: earned_autonomy_unreadable")


def test_human_gate_refuses_approval_without_review_id_stamp():
    state = {
        "run_context": {"_pipeline_default_autonomy": "manual_approval"},
        "_hitl_decision": {"action": "approved"},
    }
    assert prv._human_gate_refusal(state, node_id="pub", binding=_node_def()["connector_binding"]) is not None


def test_human_gate_allows_when_fully_autonomous():
    state = {"run_context": {"_pipeline_default_autonomy": "fully_autonomous"}}
    assert prv._human_gate_refusal(state, node_id="pub", binding=_node_def()["connector_binding"]) is None


def test_resolve_inputs_accepts_shipped_pr_review_decision_shape():
    # The stock PR Review Agent emits uppercase verdicts and finding key
    # `comment`; the publish node must parse that real payload, not only an
    # idealized lowercase/`message` one.
    state = {
        "output": {
            "decision": "REQUEST_CHANGES",
            "summary": "Needs work",
            "findings": [{"severity": "critical", "file": "a.py", "line": 6, "comment": "boom"}],
        },
    }
    inputs = prv._resolve_inputs(_node_def()["connector_binding"], state)
    assert inputs.decision is ReviewDecision.REQUEST_CHANGES
    assert inputs.findings[0].message == "boom"
    assert derive_decision(inputs) is ReviewDecision.REQUEST_CHANGES


# ---------------------------------------------------------------------------
# node run
# ---------------------------------------------------------------------------


async def test_make_publish_review_fn_returns_working_node(monkeypatch):
    # Exercise the public factory that node_runner dispatch actually calls, so
    # the wrapped node path (not only _run_publish_review_node directly) is
    # covered end to end.
    fake = _FakeConnector(result={"id": 77})
    _patch_connector(monkeypatch, fake)
    fn = prv.make_publish_review_fn(_node_def())
    assert fn.__name__ == "publish_review_pub"
    state = {
        "run_context": {"_pipeline_default_autonomy": "fully_autonomous"},
        "output": {"decision": "APPROVE", "summary": "looks good"},
    }
    result = await fn(state)
    assert result["artifacts"][0]["status"] == "completed"
    assert result["publish_decision"]["posted_review_id"] == "77"


async def test_run_refuses_when_human_gated_without_approval():
    state = {"run_context": {"_pipeline_default_autonomy": "manual_approval"}}
    result = await prv._run_publish_review_node(
        state,
        node_id="pub",
        binding=_node_def()["connector_binding"],
        connector_type="github",
        allowed_connectors=None,
    )
    assert result["artifacts"][0]["status"] == "failed"
    assert "human-gated" in result["artifacts"][0]["error"]


async def test_run_posts_and_stores_reproducible_record(monkeypatch):
    fake = _FakeConnector(result={"id": 321, "state": "CHANGES_REQUESTED"})
    _patch_connector(monkeypatch, fake)
    state = {
        "run_context": {"_pipeline_default_autonomy": "fully_autonomous"},
        "output": {"findings": [{"severity": "critical", "message": "boom"}], "summary": "bad"},
    }
    result = await prv._run_publish_review_node(
        state,
        node_id="pub",
        binding=_node_def()["connector_binding"],
        connector_type="github",
        allowed_connectors=None,
    )
    artifact = result["artifacts"][0]
    assert artifact["status"] == "completed"
    record = result["publish_decision"]
    assert record["decision"] == ReviewDecision.REQUEST_CHANGES.value
    assert record["posted_review_id"] == "321"
    assert fake.calls[0].resource == "pr_review"
    assert fake.calls[0].data["event"] == "REQUEST_CHANGES"
    reproduced = derive_decision(ReviewPublishInput.model_validate(record["inputs"]))
    assert reproduced is ReviewDecision.REQUEST_CHANGES


async def test_run_suppressed_when_write_already_delivered(monkeypatch):
    # FAR-458: a replayed publish node must NOT double-post. The shared
    # read-before-write gate's suppression envelope is returned as-is and the
    # connector write never fires.
    import farna.core.pipeline_engine.node_runner as node_runner

    fake = _FakeConnector(result={"id": 1})
    _patch_connector(monkeypatch, fake)
    envelope = {"artifacts": [{"node_id": "pub", "status": "skipped", "output": {"suppressed": True}}]}

    async def _gate(*_args, **_kwargs):
        return envelope, False

    monkeypatch.setattr(node_runner, "_connector_write_gate_phase", _gate)
    state = {
        "run_context": {"_pipeline_default_autonomy": "fully_autonomous"},
        "output": {"decision": "APPROVE", "summary": "looks good"},
    }
    result = await prv._run_publish_review_node(
        state,
        node_id="pub",
        binding=_node_def()["connector_binding"],
        connector_type="github",
        allowed_connectors=None,
    )
    assert result == envelope
    assert not fake.calls


async def test_run_returns_success_phase_block(monkeypatch):
    # A post-write guard (secret-output hygiene / reported failure) returns a
    # block envelope; the node must surface it rather than store a record.
    import farna.core.pipeline_engine.node_runner as node_runner

    fake = _FakeConnector(result={"id": 5})
    _patch_connector(monkeypatch, fake)
    block = {"artifacts": [{"node_id": "pub", "status": "failed", "error": "secret"}]}

    async def _success(*_args, **_kwargs):
        return block

    monkeypatch.setattr(node_runner, "_connector_success_phase", _success)
    state = {
        "run_context": {"_pipeline_default_autonomy": "fully_autonomous"},
        "output": {"decision": "APPROVE", "summary": "ok"},
    }
    result = await prv._run_publish_review_node(
        state,
        node_id="pub",
        binding=_node_def()["connector_binding"],
        connector_type="github",
        allowed_connectors=None,
    )
    assert result == block


async def test_run_missing_review_id_is_failed_artifact(monkeypatch):
    # A forge that returns no id cannot be recorded as posted: a refusal.
    _patch_connector(monkeypatch, _FakeConnector(result={"state": "APPROVED"}))
    state = {
        "run_context": {"_pipeline_default_autonomy": "fully_autonomous"},
        "output": {"decision": "APPROVE", "summary": "ok"},
    }
    result = await prv._run_publish_review_node(
        state,
        node_id="pub",
        binding=_node_def()["connector_binding"],
        connector_type="github",
        allowed_connectors=None,
    )
    assert result["artifacts"][0]["status"] == "failed"
    assert "did not return a review id" in result["artifacts"][0]["error"]


async def test_run_connector_error_is_failed_artifact(monkeypatch):
    _patch_connector(monkeypatch, _FakeConnector(exc=RuntimeError("403 missing scope")))
    state = {
        "run_context": {"_pipeline_default_autonomy": "fully_autonomous"},
        "output": {"decision": "APPROVE", "summary": "ok"},
    }
    result = await prv._run_publish_review_node(
        state,
        node_id="pub",
        binding=_node_def()["connector_binding"],
        connector_type="github",
        allowed_connectors=None,
    )
    assert result["artifacts"][0]["status"] == "failed"
    assert "403 missing scope" in result["artifacts"][0]["error"]


async def test_run_missing_target_ref_refuses(monkeypatch):
    _patch_connector(monkeypatch, _FakeConnector(result={"id": 1}))
    node = _node_def()
    node["connector_binding"]["data"].pop("target")
    state = {
        "run_context": {"_pipeline_default_autonomy": "fully_autonomous"},
        "output": {"decision": "APPROVE", "summary": "ok"},
    }
    result = await prv._run_publish_review_node(
        state,
        node_id="pub",
        binding=node["connector_binding"],
        connector_type="github",
        allowed_connectors=None,
    )
    assert result["artifacts"][0]["status"] == "failed"
    assert "target" in result["artifacts"][0]["error"].lower()


async def test_run_refuses_without_upstream_review_output(monkeypatch):
    # A misrouted / unconnected review node supplies no decision or summary.
    # The publish node must REFUSE (a failed artifact), never post a formal
    # APPROVE for an unreviewed PR.
    fake = _FakeConnector(result={"id": 1})
    _patch_connector(monkeypatch, fake)
    state = {"run_context": {"_pipeline_default_autonomy": "fully_autonomous"}}
    result = await prv._run_publish_review_node(
        state,
        node_id="pub",
        binding=_node_def()["connector_binding"],
        connector_type="github",
        allowed_connectors=None,
    )
    assert result["artifacts"][0]["status"] == "failed"
    assert "review verdict" in result["artifacts"][0]["error"].lower()
    assert not fake.calls


# ---------------------------------------------------------------------------
# earned autonomy at the publish decision (FAR-3208)
# ---------------------------------------------------------------------------


def test_human_gate_honours_earned_demotion_when_gating_on():
    # ADR 062: a demotion (live < pinned-at-start) bites an in-flight run at its
    # next gate evaluation. Publish review is a gate-shaped decision point, so a
    # demotion must refuse to post even when the pipeline default is automatic.
    # Base resolution (flag OFF) would post here - that is the whole defect.
    state = {
        "run_context": {
            "_pipeline_default_autonomy": "notify_on_complete",
            "_pipeline_earned_at_start": "notify_on_complete",
        }
    }
    refusal = prv._human_gate_refusal(
        state,
        node_id="pub",
        binding=_node_def()["connector_binding"],
        earned_live="manual_approval",
        gating_enabled=True,
    )
    assert refusal is not None


def test_human_gate_demoted_publish_posts_once_a_human_approves():
    # A demotion turns a would-be automatic post into a human-gated one; a human
    # approval stamped for this node then authorises it. The demotion adds human
    # review, it does not forbid the decision outright.
    state = {
        "run_context": {
            "_pipeline_default_autonomy": "notify_on_complete",
            "_pipeline_earned_at_start": "notify_on_complete",
        },
        "_hitl_decision": {"action": "approved", "review_id": "pub"},
    }
    refusal = prv._human_gate_refusal(
        state,
        node_id="pub",
        binding=_node_def()["connector_binding"],
        earned_live="manual_approval",
        gating_enabled=True,
    )
    assert refusal is None


def test_human_gate_recommendation_cannot_raise_publish_above_earned_level():
    state = {
        "run_context": {
            "_pipeline_default_autonomy": "manual_approval",
            "_pipeline_max_autonomy": "fully_autonomous",
            "autonomy_recommendation": "fully_autonomous",
        }
    }
    refusal = prv._human_gate_refusal(
        state,
        node_id="pub",
        binding=_node_def()["connector_binding"],
        earned_live="manual_approval",
        gating_enabled=True,
    )
    assert refusal is not None


def test_human_gate_promotion_does_not_loosen_an_in_flight_run():
    # ADR 062 section 3: a promotion applies only to NEW runs. min(pinned-at-
    # start, live) keeps this run at the pinned manual level even though the
    # pipeline currently reads fully_autonomous.
    state = {
        "run_context": {
            "_pipeline_default_autonomy": "fully_autonomous",
            "_pipeline_earned_at_start": "manual_approval",
        }
    }
    refusal = prv._human_gate_refusal(
        state,
        node_id="pub",
        binding=_node_def()["connector_binding"],
        earned_live="fully_autonomous",
        gating_enabled=True,
    )
    assert refusal is not None


def test_human_gate_posts_when_gating_on_but_no_demotion():
    # Gating ON alone must not gate a pipeline whose earned level matches its
    # default: the flag is not a blanket human gate.
    state = {
        "run_context": {
            "_pipeline_default_autonomy": "notify_on_complete",
            "_pipeline_earned_at_start": "notify_on_complete",
        }
    }
    refusal = prv._human_gate_refusal(
        state,
        node_id="pub",
        binding=_node_def()["connector_binding"],
        earned_live="notify_on_complete",
        gating_enabled=True,
    )
    assert refusal is None


def test_human_gate_flag_off_ignores_the_earned_level():
    # Default deployment (autonomy_gating OFF): resolution is byte-identical to
    # base autonomy, so an earned value present in run_context changes nothing.
    state = {
        "run_context": {
            "_pipeline_default_autonomy": "notify_on_complete",
            "_pipeline_earned_at_start": "manual_approval",
        }
    }
    refusal = prv._human_gate_refusal(
        state,
        node_id="pub",
        binding=_node_def()["connector_binding"],
        earned_live="manual_approval",
        gating_enabled=False,
    )
    assert refusal is None


async def test_run_resolves_the_earned_level_and_refuses_on_a_demotion(monkeypatch):
    # The node must resolve the SAME live-earned/flag inputs the HITL gate uses
    # and forward them into the decision, so a demotion surfaces as a failed
    # artifact rather than an automatic post.
    import farna.core.pipeline_engine.node_runner as node_runner

    calls: list[tuple[object, object, object]] = []

    async def _resolve(*, org_id, session_factory, pipeline_id, **_kwargs):
        calls.append((org_id, session_factory, pipeline_id))
        return True, "manual_approval", None

    monkeypatch.setattr(node_runner, "_resolve_live_autonomy", _resolve)
    fake = _FakeConnector(result={"id": 1})
    _patch_connector(monkeypatch, fake)
    sentinel_factory = object()
    state = {
        "run_context": {"_pipeline_default_autonomy": "notify_on_complete"},
        "_org_id": "org-1",
        "_pipeline_id": "pipe-1",
        "output": {"decision": "APPROVE", "summary": "looks good"},
    }

    result = await prv._run_publish_review_node(
        state,
        node_id="pub",
        binding=_node_def()["connector_binding"],
        connector_type="github",
        allowed_connectors=None,
        session_factory=sentinel_factory,
    )

    assert result["artifacts"][0]["status"] == "failed"
    assert "human-gated" in result["artifacts"][0]["error"]
    assert not fake.calls
    assert calls == [("org-1", sentinel_factory, "pipe-1")]


async def test_run_posts_when_the_gating_flag_is_off(monkeypatch):
    import farna.core.pipeline_engine.node_runner as node_runner

    async def _resolve(**_kwargs):
        return False, None, None

    monkeypatch.setattr(node_runner, "_resolve_live_autonomy", _resolve)
    fake = _FakeConnector(result={"id": 42})
    _patch_connector(monkeypatch, fake)
    state = {
        "run_context": {"_pipeline_default_autonomy": "notify_on_complete"},
        "output": {"decision": "APPROVE", "summary": "looks good"},
    }

    result = await prv._run_publish_review_node(
        state,
        node_id="pub",
        binding=_node_def()["connector_binding"],
        connector_type="github",
        allowed_connectors=None,
    )

    assert result["artifacts"][0]["status"] == "completed"
    assert fake.calls


@pytest.mark.parametrize("failure", ["flag", "level"])
async def test_run_refuses_to_post_when_autonomy_state_is_unreadable(monkeypatch, failure):
    import farna.core.pipeline_engine.node_hitl as node_hitl
    from farna.core.run_context.autonomy import AutonomyStateUnavailableError

    async def _flag_on(**_kwargs):
        return True

    async def _fail(*_args, **_kwargs):
        raise AutonomyStateUnavailableError(f"{failure}_unreadable")

    monkeypatch.setattr(node_hitl, "is_autonomy_gating_enabled", _fail if failure == "flag" else _flag_on)
    monkeypatch.setattr(node_hitl, "read_live_earned_autonomy", _fail)
    fake = _FakeConnector(result={"id": 1})
    _patch_connector(monkeypatch, fake)
    state = {
        "run_context": {"_pipeline_default_autonomy": "fully_autonomous"},
        "output": {"decision": "APPROVE", "summary": "looks good"},
    }

    result = await prv._run_publish_review_node(
        state,
        node_id="pub",
        binding=_node_def()["connector_binding"],
        connector_type="github",
        allowed_connectors=None,
    )

    assert result["artifacts"][0]["status"] == "failed"
    assert f"{failure}_unreadable" in result["artifacts"][0]["error"]
    assert not fake.calls


async def test_run_fails_closed_without_identity_for_short_lived_connector(monkeypatch):
    from farna.connectors.credential_issuance import set_run_agent_identities

    fake = _FakeConnector(result={"id": 1})
    fake.credential_class = "short_lived"
    _patch_connector(monkeypatch, fake)
    state = {
        "run_context": {"_pipeline_default_autonomy": "fully_autonomous"},
        "output": {"decision": "APPROVE", "summary": "looks good"},
    }
    set_run_agent_identities(None)
    result = await prv._run_publish_review_node(
        state,
        node_id="pub",
        binding=_node_def()["connector_binding"],
        connector_type="github",
        allowed_connectors=None,
    )
    artifact = result["artifacts"][0]
    assert artifact["status"] == "failed"
    assert "credential.identity_missing" in artifact["error"]
    assert artifact["error_code"] == "credential.identity_missing"
    assert result["error_code"] == "credential.identity_missing"
    assert result["connector_failure"] is True
    assert not fake.calls
