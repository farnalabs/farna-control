"""Unit tests for the publish-review node (FAR-2932)."""

from farna.core.pipeline_engine import publish_review_node as prv
from farna.core.review_publish import ReviewDecision, ReviewPublishInput, derive_decision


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
    assert prv._human_gate_refusal(state) is not None


def test_human_gate_allows_with_recorded_approval():
    state = {
        "run_context": {"_pipeline_default_autonomy": "manual_approval"},
        "_hitl_decision": {"action": "approved"},
    }
    assert prv._human_gate_refusal(state) is None


def test_human_gate_allows_when_fully_autonomous():
    state = {"run_context": {"_pipeline_default_autonomy": "fully_autonomous"}}
    assert prv._human_gate_refusal(state) is None


# ---------------------------------------------------------------------------
# node run
# ---------------------------------------------------------------------------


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


async def test_run_connector_error_is_failed_artifact(monkeypatch):
    _patch_connector(monkeypatch, _FakeConnector(exc=RuntimeError("403 missing scope")))
    state = {"run_context": {"_pipeline_default_autonomy": "fully_autonomous"}}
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
    state = {"run_context": {"_pipeline_default_autonomy": "fully_autonomous"}}
    result = await prv._run_publish_review_node(
        state,
        node_id="pub",
        binding=node["connector_binding"],
        connector_type="github",
        allowed_connectors=None,
    )
    assert result["artifacts"][0]["status"] == "failed"
    assert "target" in result["artifacts"][0]["error"].lower()
