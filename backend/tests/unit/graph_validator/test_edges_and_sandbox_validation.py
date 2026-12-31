"""Unit tests for GraphValidator edge-level and sandbox agent config checks.

Covers ``_check_edges`` (GRAPH_* codes) and ``_check_sandbox_agent_config``
(SANDBOX_* codes), which run on every save-time validation.
"""

import uuid

import pytest

from farna import settings
from farna.core.graph_validator import (
    GraphValidator,
    ValidationResult,
    _check_sandbox_model_var,
)
from tests.unit.graph_validator._helpers import codes_of as _codes

# ---------------------------------------------------------------------------
# _check_edges — GRAPH_NO_EDGES
# ---------------------------------------------------------------------------


def test_edges_no_edges_warns():
    """A graph with nodes but no edges emits a GRAPH_NO_EDGES warning."""
    graph = {"nodes": [{"id": str(uuid.uuid4())}, {"id": str(uuid.uuid4())}], "edges": []}
    result = ValidationResult()
    GraphValidator._check_edges(graph, result)
    assert "GRAPH_NO_EDGES" in _codes(result)
    assert result.is_valid  # warnings only


def test_edges_single_node_warns_too():
    """A single-node graph with no edges also emits GRAPH_NO_EDGES."""
    graph = {"nodes": [{"id": str(uuid.uuid4())}], "edges": []}
    result = ValidationResult()
    GraphValidator._check_edges(graph, result)
    assert "GRAPH_NO_EDGES" in _codes(result)


def test_edges_no_warning_with_edges():
    """A graph with edges does not emit GRAPH_NO_EDGES."""
    a = str(uuid.uuid4())
    b = str(uuid.uuid4())
    graph = {"nodes": [{"id": a}, {"id": b}], "edges": [{"source": a, "target": b, "type": "normal"}]}
    result = ValidationResult()
    GraphValidator._check_edges(graph, result)
    assert "GRAPH_NO_EDGES" not in _codes(result)


# ---------------------------------------------------------------------------
# _check_edges — GRAPH_DUPLICATE_NODE_ID
# ---------------------------------------------------------------------------


def test_duplicate_node_id_reports_duplicate_id():
    """The GRAPH_DUPLICATE_NODE_ID issue carries the duplicated node id."""
    nid = str(uuid.uuid4())
    graph = {"nodes": [{"id": nid}, {"id": nid}], "edges": []}
    result = ValidationResult()
    GraphValidator._check_edges(graph, result)
    dup = next(i for i in result.issues if i.code == "GRAPH_DUPLICATE_NODE_ID")
    assert dup.node_id == nid
    assert nid in dup.message
    assert not result.is_valid


# ---------------------------------------------------------------------------
# _check_edges — GRAPH_NODE_ID_FORMAT
# ---------------------------------------------------------------------------


def test_non_uuid_node_id_warns():
    """Non-UUID-like node IDs produce a GRAPH_NODE_ID_FORMAT warning."""
    graph = {"nodes": [{"id": "node-1"}], "edges": []}
    result = ValidationResult()
    GraphValidator._check_edges(graph, result)
    assert "GRAPH_NODE_ID_FORMAT" in _codes(result)
    assert result.is_valid


def test_uuid_node_id_no_warning():
    """Proper UUID node IDs do not emit GRAPH_NODE_ID_FORMAT."""
    graph = {"nodes": [{"id": str(uuid.uuid4())}], "edges": []}
    result = ValidationResult()
    GraphValidator._check_edges(graph, result)
    assert "GRAPH_NODE_ID_FORMAT" not in _codes(result)


def test_node_without_id_skipped_in_format_check():
    """Nodes missing an id are skipped by the format check (no crash)."""
    graph = {"nodes": [{}], "edges": []}
    result = ValidationResult()
    GraphValidator._check_edges(graph, result)
    assert "GRAPH_NODE_ID_FORMAT" not in _codes(result)


# ---------------------------------------------------------------------------
# _check_sandbox_agent_config — errors and warnings
# ---------------------------------------------------------------------------


def _sandbox_node(**overrides) -> dict:
    node: dict = {
        "id": str(uuid.uuid4()),
        "node_type": "sandbox_agent",
        "agent_prompt": "Do the thing",
        "agent_commands": ["opencode run"],
        "template_id": "opencode",
        "timeout_seconds": 600,
        "context_files": {"/workspace/input.txt": None},
        "env_vars": {"FOO": "bar"},
        "output_schema_json": {"type": "object"},
    }
    node.update(overrides)
    return node


def _non_sandbox_node() -> dict:
    return {"id": str(uuid.uuid4()), "node_type": "agent", "agent_commands": [""]}


def test_sandbox_non_sandbox_node_skipped():
    """Non-sandbox nodes are not validated by the sandbox check."""
    graph = {"nodes": [_non_sandbox_node()], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert not result.issues


def test_sandbox_valid_config_no_issues():
    """A fully populated sandbox agent node emits no issues."""
    graph = {"nodes": [_sandbox_node()], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert not result.issues


def test_sandbox_read_only_non_bool_errors():
    """A smuggled non-bool read_only fails closed at save time (FAR-212 PR B)."""
    graph = {"nodes": [_sandbox_node(read_only="yes")], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_READ_ONLY_INVALID" in _codes(result)
    assert not result.is_valid


def test_sandbox_git_credentials_unrecognised_scope_errors():
    """An unrecognised git_credentials scope fails closed at save time (FAR-212 PR B)."""
    graph = {"nodes": [_sandbox_node(git_credentials="full")], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_GIT_CREDENTIALS_INVALID" in _codes(result)
    assert not result.is_valid


def test_sandbox_missing_command_errors():
    graph = {"nodes": [_sandbox_node(agent_commands=[""])], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_MISSING_COMMAND" in _codes(result)
    assert not result.is_valid


def test_sandbox_whitespace_command_errors():
    graph = {"nodes": [_sandbox_node(agent_commands=["   "])], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_MISSING_COMMAND" in _codes(result)
    assert not result.is_valid


def test_sandbox_script_mode_valid_no_agent_prompt():
    """FAR-296: script mode requires script_command and does NOT require agent_prompt."""
    node = {
        "id": str(uuid.uuid4()),
        "node_type": "sandbox_agent",
        "mode": "script",
        "script_command": "python3 main.py",
        "template_id": "opencode",
        "timeout_seconds": 600,
    }
    graph = {"nodes": [node], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_MISSING_COMMAND" not in _codes(result)
    assert result.is_valid


def test_sandbox_script_mode_missing_command_errors():
    """FAR-296: script mode without script_command is a hard error."""
    node = {
        "id": str(uuid.uuid4()),
        "node_type": "sandbox_agent",
        "mode": "script",
        "agent_prompt": "ignored",
        "template_id": "opencode",
    }
    graph = {"nodes": [node], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_MISSING_COMMAND" in _codes(result)
    assert not result.is_valid


def test_sandbox_both_commands_error():
    """FAR-296: agent_command and script_command together is invalid."""
    node = _sandbox_node()
    node["script_command"] = "python3 main.py"
    graph = {"nodes": [node], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_MISSING_COMMAND" in _codes(result)
    assert not result.is_valid


def test_sandbox_script_mode_with_bound_agent_commands_overlay_errors():
    """FAR-3053: a script-mode node bound to an Agent whose ``agent_commands``
    is non-NULL is rejected on SAVE — the overlay reproduces the run-snapshot
    materialisation, so both commands are present and the shared validator
    fires instead of the conflict only surfacing at run time."""
    agent_id = uuid.uuid4()
    node = _sandbox_node(agent_id=str(agent_id), mode="script", script_command="python3 main.py")
    node.pop("agent_commands")
    graph = {"nodes": [node], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(
        graph,
        result,
        bound_agent_commands={agent_id: ["opencode run"]},
    )
    assert "SANDBOX_MISSING_COMMAND" in _codes(result)
    assert not result.is_valid
    issue = next(i for i in result.issues if i.code == "SANDBOX_MISSING_COMMAND")
    assert "BOTH agent_commands and script_command" in issue.message


def test_sandbox_script_mode_without_bound_commands_is_valid():
    """FAR-3053 negative: a script-mode node that references no Agent (so no
    ``agent_commands`` can be overlaid) still saves clean."""
    node = _sandbox_node(mode="script", script_command="python3 main.py")
    node.pop("agent_commands")
    graph = {"nodes": [node], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result, bound_agent_commands={})
    assert "SANDBOX_MISSING_COMMAND" not in _codes(result)
    assert result.is_valid


def test_sandbox_llm_mode_agent_bound_without_own_commands_is_valid():
    """FAR-3053 negative: an llm-mode node that relies on the bound Agent's
    ``agent_commands`` (none declared on the node itself) still saves."""
    agent_id = uuid.uuid4()
    node = _sandbox_node(agent_id=str(agent_id))
    node.pop("agent_commands")
    graph = {"nodes": [node], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(
        graph,
        result,
        bound_agent_commands={agent_id: ["opencode run"]},
    )
    assert "SANDBOX_MISSING_COMMAND" not in _codes(result)
    assert result.is_valid


def test_sandbox_overlay_ignores_unknown_and_invalid_agent_ids():
    """FAR-3053: the overlay applies only to a bound Agent id it actually
    carries; an unknown or unparseable ``agent_id`` leaves the node untouched."""
    unknown_agent_id = uuid.uuid4()
    node_unknown = _sandbox_node(agent_id=str(uuid.uuid4()))
    node_invalid = _sandbox_node(agent_id="not-a-uuid")
    graph = {"nodes": [node_unknown, node_invalid], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(
        graph,
        result,
        bound_agent_commands={unknown_agent_id: ["opencode run"]},
    )
    assert "SANDBOX_MISSING_COMMAND" not in _codes(result)
    assert result.is_valid


async def test_load_bound_sandbox_agent_commands_carries_every_non_null_agent_commands():
    """FAR-3053 / FAR-3144: every sandbox node's bound Agent whose
    ``agent_commands`` is non-NULL is returned — an EMPTY list included, because
    the snapshot materialiser (``_apply_agent_fields``) overlays on
    ``is not None`` and would otherwise overwrite a node's own commands with
    ``[]`` while this loader dropped it (save/run divergence). Non-dict /
    non-sandbox nodes, a node with no/invalid ``agent_id``, and a NULL
    ``agent_commands`` map to nothing."""
    from unittest.mock import MagicMock

    from farna.core.graph_validator import _load_bound_sandbox_agent_commands
    from tests.unit.graph_validator._helpers import session_returning

    commanded, empty, none_commands = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rows = []
    for agent_id, commands in ((commanded, ["opencode run"]), (empty, []), (none_commands, None)):
        row = MagicMock()
        row.id = agent_id
        row.agent_commands = commands
        rows.append(row)
    graph = {
        "nodes": [
            "not-a-node-dict",
            {"id": "agent-node", "node_type": "agent", "agent_id": str(commanded)},
            {"id": "no-agent", "node_type": "sandbox_agent"},
            {"id": "bad-agent", "node_type": "sandbox_agent", "agent_id": "not-a-uuid"},
            {"id": "cmd", "node_type": "sandbox_agent", "agent_id": str(commanded)},
            {"id": "empty", "node_type": "sandbox_agent", "agent_id": str(empty)},
            {"id": "none", "node_type": "sandbox_agent", "agent_id": str(none_commands)},
        ],
        "edges": [],
    }

    loaded = await _load_bound_sandbox_agent_commands(graph, session_returning(rows))

    assert loaded == {commanded: ["opencode run"], empty: []}


async def test_load_bound_sandbox_agent_commands_skips_the_query_without_bound_sandbox():
    """FAR-3053: no sandbox node carries an ``agent_id`` → no Agent query."""
    from unittest.mock import AsyncMock

    from farna.core.graph_validator import _load_bound_sandbox_agent_commands

    session = AsyncMock()
    graph = {"nodes": [{"id": "a", "node_type": "agent", "agent_id": str(uuid.uuid4())}], "edges": []}

    loaded = await _load_bound_sandbox_agent_commands(graph, session)

    assert loaded == {}
    session.execute.assert_not_awaited()


def test_bound_agent_label_prefers_the_name_and_falls_back_to_the_id():
    """FAR-3203: an Agent is named by its non-empty name, else by its id —
    never an invented label."""
    from types import SimpleNamespace

    from farna.core.graph_validator import _bound_agent_label

    agent_id = uuid.uuid4()
    assert _bound_agent_label(SimpleNamespace(id=agent_id, name="Script Agent")) == "Script Agent"
    assert _bound_agent_label(SimpleNamespace(id=agent_id, name="   ")) == str(agent_id)
    assert _bound_agent_label(SimpleNamespace(id=agent_id, name=None)) == str(agent_id)
    assert _bound_agent_label(SimpleNamespace(id=agent_id)) == str(agent_id)
    assert _bound_agent_label(SimpleNamespace(id=agent_id, name=123)) == str(agent_id)


async def test_load_bound_sandbox_agent_commands_carries_agent_labels():
    """FAR-3203: the loader keeps the ``{id: commands}`` shape every caller
    reads, and additionally carries each Agent's label for the refusal."""
    from types import SimpleNamespace

    from farna.core.graph_validator import _load_bound_sandbox_agent_commands
    from tests.unit.graph_validator._helpers import session_returning

    commanded, cleared, none_commands = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    rows = [
        SimpleNamespace(id=commanded, agent_commands=["opencode run"], name="Agent A"),
        SimpleNamespace(id=cleared, agent_commands=[], name=""),
        SimpleNamespace(id=none_commands, agent_commands=None, name="No Commands"),
    ]
    graph = {
        "nodes": [
            {"id": "a", "node_type": "sandbox_agent", "agent_id": str(commanded)},
            {"id": "b", "node_type": "sandbox_agent", "agent_id": str(cleared)},
            {"id": "c", "node_type": "sandbox_agent", "agent_id": str(none_commands)},
        ],
        "edges": [],
    }

    loaded = await _load_bound_sandbox_agent_commands(graph, session_returning(rows))

    assert loaded == {commanded: ["opencode run"], cleared: []}
    assert loaded.labels == {commanded: "Agent A", cleared: str(cleared), none_commands: "No Commands"}


def test_overlay_tags_the_supplying_agent_only_when_it_supplied_the_commands():
    """FAR-3203: the overlaid node carries the Agent label ONLY when the node
    did not declare its own ``agent_commands``; a replaced declaration is not a
    supply, and a plain map or the REST opt-out carries no label at all."""
    from farna.core.graph_validator import (
        _OVERLAY_AGENT_LABEL_KEY,
        _BoundAgentCommands,
        _overlay_bound_agent_commands,
    )

    agent_id = uuid.uuid4()
    commands = _BoundAgentCommands({agent_id: ["opencode run"]}, {agent_id: "Agent A"})
    bare = {"id": "n", "node_type": "sandbox_agent", "agent_id": str(agent_id), "script_command": "bash run.sh"}

    node = _overlay_bound_agent_commands(bare, commands)
    assert node["agent_commands"] == ["opencode run"]
    assert node[_OVERLAY_AGENT_LABEL_KEY] == "Agent A"

    own = {**bare, "agent_commands": ["own cmd"]}
    replaced = _overlay_bound_agent_commands(own, commands)
    assert replaced["agent_commands"] == ["opencode run"]
    assert _OVERLAY_AGENT_LABEL_KEY not in replaced

    plain_map = {agent_id: ["opencode run"]}
    untagged = _overlay_bound_agent_commands(bare, plain_map)
    assert untagged["agent_commands"] == ["opencode run"]
    assert _OVERLAY_AGENT_LABEL_KEY not in untagged

    # A labelled map that lacks this Agent's label still falls back to the id,
    # never to None / the string "None".
    no_label_map = _BoundAgentCommands({agent_id: ["opencode run"]}, {uuid.uuid4(): "Another Agent"})
    fallback = _overlay_bound_agent_commands(bare, no_label_map)
    assert fallback[_OVERLAY_AGENT_LABEL_KEY] == str(agent_id)

    unbound = {"id": "n", "node_type": "sandbox_agent", "agent_id": str(uuid.uuid4())}
    assert _overlay_bound_agent_commands(unbound, commands) is unbound
    assert _overlay_bound_agent_commands(bare, {}) is bare


async def test_sandbox_command_overlay_names_the_agent_that_supplied_the_conflict():
    """FAR-3203: the install/import refusal names the bound Agent whose
    ``agent_commands`` the overlay injected — the author's node carried only
    ``script_command``, so the conflict is invisible in their input. Only the
    writers that opt in (``name_bound_agent=True``) name the Agent."""
    from types import SimpleNamespace

    from farna.core.graph_validator import validate_sandbox_command_overlay
    from tests.unit.graph_validator._helpers import session_returning

    agent_id = uuid.uuid4()
    row = SimpleNamespace(id=agent_id, agent_commands=["opencode run"], name="Script Agent")
    node = _sandbox_node(agent_id=str(agent_id), mode="script", script_command="bash run.sh")
    node.pop("agent_commands")

    result = await validate_sandbox_command_overlay({"nodes": [node], "edges": []}, session_returning([row]), name_bound_agent=True)

    message = next(i.message for i in result.issues if i.code == "SANDBOX_MISSING_COMMAND")
    assert "has BOTH agent_commands and script_command" in message
    assert "supplied by Agent 'Script Agent'" in message


async def test_sandbox_command_overlay_default_keeps_the_base_message_for_an_overlaid_conflict():
    """FAR-3203/FAR-3144: the default (``name_bound_agent=False``) keeps the
    base refusal byte-for-byte — the extended callers (REST save, MCP full-graph
    write, connector bind) pin that the MCP refusal is the SAME message REST's
    save validation produces. The conflict is still detected; only the naming
    clause is withheld."""
    from types import SimpleNamespace

    from farna.core.graph_validator import validate_sandbox_command_overlay
    from farna.core.pipeline_engine.sandbox_mode import _validate_sandbox_mode_config
    from tests.unit.graph_validator._helpers import session_returning

    agent_id = uuid.uuid4()
    row = SimpleNamespace(id=agent_id, agent_commands=["opencode run"], name="Script Agent")
    node = _sandbox_node(agent_id=str(agent_id), mode="script", script_command="bash run.sh")
    node.pop("agent_commands")

    result = await validate_sandbox_command_overlay({"nodes": [node], "edges": []}, session_returning([row]))

    message = next(i.message for i in result.issues if i.code == "SANDBOX_MISSING_COMMAND")
    with pytest.raises(ValueError, match="mutually exclusive") as exc_info:
        _validate_sandbox_mode_config({**node, "agent_commands": ["opencode run"]})
    assert message == str(exc_info.value)
    assert "supplied by Agent" not in message


async def test_sandbox_command_overlay_falls_back_to_the_agent_id_when_unnamed():
    """FAR-3203: an unnamed Agent is identified by its id, not a placeholder."""
    from types import SimpleNamespace

    from farna.core.graph_validator import validate_sandbox_command_overlay
    from tests.unit.graph_validator._helpers import session_returning

    agent_id = uuid.uuid4()
    row = SimpleNamespace(id=agent_id, agent_commands=["opencode run"], name="")
    node = _sandbox_node(agent_id=str(agent_id), mode="script", script_command="bash run.sh")
    node.pop("agent_commands")

    result = await validate_sandbox_command_overlay({"nodes": [node], "edges": []}, session_returning([row]), name_bound_agent=True)

    message = next(i.message for i in result.issues if i.code == "SANDBOX_MISSING_COMMAND")
    assert f"supplied by Agent '{agent_id}'" in message


async def test_sandbox_command_overlay_does_not_name_an_agent_for_a_node_own_conflict():
    """FAR-3203: when the node itself declares ``agent_commands``, the conflict
    is visible in the author's input, so no Agent is blamed as the supplier."""
    from types import SimpleNamespace

    from farna.core.graph_validator import validate_sandbox_command_overlay
    from tests.unit.graph_validator._helpers import session_returning

    agent_id = uuid.uuid4()
    row = SimpleNamespace(id=agent_id, agent_commands=["opencode run"], name="Script Agent")
    node = _sandbox_node(agent_id=str(agent_id), mode="script", script_command="bash run.sh")

    result = await validate_sandbox_command_overlay({"nodes": [node], "edges": []}, session_returning([row]), name_bound_agent=True)

    message = next(i.message for i in result.issues if i.code == "SANDBOX_MISSING_COMMAND")
    assert "has BOTH agent_commands and script_command" in message
    assert "supplied by Agent" not in message


async def test_sandbox_command_overlay_does_not_name_the_agent_on_an_unrelated_error():
    """FAR-3203: the Agent clause is reserved for the both-commands conflict —
    a script node missing ``script_command`` must not gain a misleading name."""
    from types import SimpleNamespace

    from farna.core.graph_validator import validate_sandbox_command_overlay
    from tests.unit.graph_validator._helpers import session_returning

    agent_id = uuid.uuid4()
    row = SimpleNamespace(id=agent_id, agent_commands=["opencode run"], name="Script Agent")
    node = _sandbox_node(agent_id=str(agent_id), mode="script")
    node.pop("agent_commands")

    result = await validate_sandbox_command_overlay({"nodes": [node], "edges": []}, session_returning([row]))

    message = next(i.message for i in result.issues if i.code == "SANDBOX_MISSING_COMMAND")
    assert "requires a non-empty 'script_command'" in message
    assert "supplied by Agent" not in message


def test_sandbox_rest_save_message_is_unchanged_for_an_overlaid_conflict():
    """FAR-3203: the REST save path (``_check_sandbox_agent_config``) keeps the
    original base message byte-for-byte — it opts out of the supplying-Agent
    label even though the real loader attaches one."""
    from farna.core.graph_validator import _BoundAgentCommands

    agent_id = uuid.uuid4()
    node = _sandbox_node(agent_id=str(agent_id), mode="script", script_command="bash run.sh")
    node.pop("agent_commands")
    result = ValidationResult()

    GraphValidator._check_sandbox_agent_config(
        {"nodes": [node], "edges": []},
        result,
        bound_agent_commands=_BoundAgentCommands({agent_id: ["opencode run"]}, {agent_id: "Script Agent"}),
    )

    message = next(i.message for i in result.issues if i.code == "SANDBOX_MISSING_COMMAND")
    assert message == (f"sandbox_agent node '{node['id']}' has BOTH agent_commands and script_command — the two modes are mutually exclusive")


def test_sandbox_llm_mode_own_commands_overlaid_with_empty_agent_list_errors():
    """FAR-3144: an llm-mode node declaring its own commands, bound to an Agent
    whose commands were cleared to ``[]``, is rejected on SAVE. The snapshot
    materialiser overwrites the node's commands with ``[]`` (the Agent owns the
    field and has none), so the run would fail ``SANDBOX_MISSING_COMMAND`` — the
    save-time overlay now reproduces that instead of dropping the empty list."""
    agent_id = uuid.uuid4()
    node = _sandbox_node(agent_id=str(agent_id))
    graph = {"nodes": [node], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result, bound_agent_commands={agent_id: []})
    assert "SANDBOX_MISSING_COMMAND" in _codes(result)
    assert not result.is_valid


async def test_sandbox_command_overlay_matches_the_snapshot_for_a_cleared_agent():
    """FAR-3144 prove-the-fix: the save-time overlay and the run-snapshot
    materialiser reach the SAME verdict for a node whose bound Agent's commands
    were cleared to ``[]`` — both see an llm node with no commands and both
    fail. Without the ``is not None`` loader predicate the save path passes
    while the snapshot path fails (the divergence this ticket removes)."""
    from unittest.mock import MagicMock

    from farna.core.graph_validator import validate_sandbox_command_overlay
    from farna.db.crud.pipeline_snapshot import _apply_agent_fields
    from tests.unit.graph_validator._helpers import session_returning

    agent_id = uuid.uuid4()
    node = _sandbox_node(agent_id=str(agent_id))
    graph = {"nodes": [node], "edges": []}

    agent_row = MagicMock()
    agent_row.id = agent_id
    agent_row.agent_commands = []
    agent_row.token_budget = None
    agent_row.prompt_template = None
    agent_row.model_backend_id = None
    agent_row.parameter_schema_id = None
    agent_row.schema_profile = None

    # SAVE path: the shared overlay loader carries the empty list and the shared
    # command check rejects the node.
    save_result = await validate_sandbox_command_overlay(graph, session_returning([agent_row]))
    assert "SANDBOX_MISSING_COMMAND" in _codes(save_result)
    assert not save_result.is_valid
    save_message = next(i.message for i in save_result.issues if i.code == "SANDBOX_MISSING_COMMAND")

    # RUN path: the snapshot materialiser overwrites the node's own commands
    # with ``[]`` and the run-time mode check fails with the same message.
    from farna.core.pipeline_engine.sandbox_mode import _validate_sandbox_mode_config

    materialised = dict(node)
    _apply_agent_fields(materialised, agent_row)
    assert materialised["agent_commands"] is not None
    assert not materialised["agent_commands"]
    with pytest.raises(ValueError, match="missing required 'agent_commands'") as exc_info:
        _validate_sandbox_mode_config(materialised)
    assert str(exc_info.value) == save_message


async def test_sandbox_command_overlay_treats_an_absent_nodes_key_as_empty():
    """FAR-3144: a graph JSON with no ``nodes`` key is an empty graph, not a crash.

    The overlay loop's default (``get("nodes", [])``) is what makes an absent
    key iterate as nothing. Defaulting to ``None`` would raise ``TypeError``
    from the ``for`` before a single node is examined, so a write that omits
    the (optional) key would 500 instead of saving.
    """
    from unittest.mock import AsyncMock

    from farna.core.graph_validator import validate_sandbox_command_overlay

    session = AsyncMock()

    result = await validate_sandbox_command_overlay({"edges": []}, session)

    assert result.is_valid
    assert not result.issues
    session.execute.assert_not_awaited()


async def test_sandbox_command_overlay_skips_a_non_dict_node_and_checks_later_nodes():
    """FAR-3144: a malformed (non-dict) node is skipped, never dereferenced.

    The skip predicate must test ``isinstance`` FIRST. Written with ``and`` it
    dereferences ``.get`` on the non-dict entry; written with ``break`` it
    abandons every node after the malformed one. Either way the valid sandbox
    node that follows loses its check.
    """
    from farna.core.graph_validator import validate_sandbox_command_overlay
    from tests.unit.graph_validator._helpers import session_returning

    broken = _sandbox_node(agent_commands=None)
    graph = {"nodes": ["not-a-node-dict", broken], "edges": []}

    result = await validate_sandbox_command_overlay(graph, session_returning([]))

    assert len(result.issues) == 1
    issue = result.issues[0]
    assert issue.code == "SANDBOX_MISSING_COMMAND"
    assert issue.severity == "error"
    assert issue.node_id == broken["id"]


async def test_sandbox_command_overlay_skips_a_non_sandbox_node_without_validating_it():
    """FAR-3144: a dict node that is not a ``sandbox_agent`` is passed over.

    The predicate must skip it on ``node_type`` alone. An ``and`` falls through
    and runs the sandbox command check against the unrelated node, emitting an
    issue the real save path never produces.
    """
    from farna.core.graph_validator import validate_sandbox_command_overlay
    from tests.unit.graph_validator._helpers import session_returning

    unrelated = {"id": "plain-agent", "node_type": "agent", "agent_commands": [""]}
    broken = _sandbox_node(agent_commands=None)
    graph = {"nodes": [unrelated, broken], "edges": []}

    result = await validate_sandbox_command_overlay(graph, session_returning([]))

    assert [issue.node_id for issue in result.issues] == [broken["id"]]
    assert result.issues[0].code == "SANDBOX_MISSING_COMMAND"


async def test_sandbox_command_overlay_reports_the_node_id_on_each_issue():
    """FAR-3144: each issue carries that node's own id, in node order.

    The MCP error surfaces ``node_id`` to the caller, so a check that reports
    ``None`` or ``"?"`` (a dropped argument, a wrong ``get`` key) points the
    operator at nothing.
    """
    from farna.core.graph_validator import validate_sandbox_command_overlay
    from tests.unit.graph_validator._helpers import session_returning

    no_commands = _sandbox_node(id="node-one", agent_commands=None)
    no_prompt = _sandbox_node(id="node-two", agent_prompt=None)
    graph = {"nodes": [no_commands, no_prompt], "edges": []}

    result = await validate_sandbox_command_overlay(graph, session_returning([]))

    assert [issue.code for issue in result.issues] == ["SANDBOX_MISSING_COMMAND", "SANDBOX_MISSING_COMMAND"]
    assert [issue.node_id for issue in result.issues] == ["node-one", "node-two"]


async def test_sandbox_command_overlay_treats_a_graph_without_nodes_as_empty():
    """FAR-3144: a graph dict with no ``nodes`` key has nothing to validate.

    The overlay defaults ``graph_json.get("nodes", [])`` to an empty list; a
    ``None`` default would raise ``TypeError`` iterating it."""
    from unittest.mock import AsyncMock

    from farna.core.graph_validator import validate_sandbox_command_overlay

    result = await validate_sandbox_command_overlay({}, AsyncMock())

    assert result.is_valid
    assert not result.issues


async def test_sandbox_command_overlay_skips_a_non_dict_node():
    """FAR-3144: a non-dict entry in ``nodes`` is skipped, never dereferenced.

    The guard is ``not isinstance(raw_node, dict) OR node_type != ...`` — an
    ``and`` would fall through and call ``.get`` on a string."""
    from unittest.mock import AsyncMock

    from farna.core.graph_validator import validate_sandbox_command_overlay

    result = await validate_sandbox_command_overlay({"nodes": ["not-a-node"], "edges": []}, AsyncMock())

    assert result.is_valid


async def test_sandbox_command_overlay_checks_every_sandbox_node_after_a_non_sandbox_one():
    """FAR-3144: a leading non-sandbox node must not stop the scan.

    The skip is a ``continue``; a ``break`` would skip every later sandbox
    node and miss a bad one after it."""
    from unittest.mock import AsyncMock

    from farna.core.graph_validator import validate_sandbox_command_overlay

    bad = _sandbox_node(agent_commands=[], agent_prompt="Do the thing")
    graph = {"nodes": [_non_sandbox_node(), bad], "edges": []}

    result = await validate_sandbox_command_overlay(graph, AsyncMock())

    assert "SANDBOX_MISSING_COMMAND" in _codes(result)
    assert not result.is_valid


async def test_sandbox_command_overlay_reports_the_offending_node_id():
    """FAR-3144: the ``SANDBOX_MISSING_COMMAND`` issue carries the node's own id.

    The check is called with ``_string_or_default(node.get("id"))`` so the
    issue can be traced to the offending node; passing ``None`` or a default
    would lose that."""
    from unittest.mock import AsyncMock

    from farna.core.graph_validator import validate_sandbox_command_overlay

    node = _sandbox_node(agent_commands=[])
    graph = {"nodes": [node], "edges": []}

    result = await validate_sandbox_command_overlay(graph, AsyncMock())

    issue = next(i for i in result.issues if i.code == "SANDBOX_MISSING_COMMAND")
    assert issue.node_id == node["id"]


# ---------------------------------------------------------------------------
# FAR-3180: the save-path overlay must ALSO run the shared Jinja check on the
# node the run snapshot materialises. The MCP raw node gate checks only the
# node's OWN commands, so an Agent-supplied broken template passed the raw gate
# and then failed run-start validation with SANDBOX_BAD_JINJA_TEMPLATE.
# ---------------------------------------------------------------------------


def _bound_agent(agent_id: uuid.UUID, commands: list[str]):
    """An Agent-row double carrying only the fields ``_apply_agent_fields`` reads."""
    from unittest.mock import MagicMock

    row = MagicMock()
    row.id = agent_id
    row.agent_commands = commands
    row.token_budget = None
    row.prompt_template = None
    row.model_backend_id = None
    row.parameter_schema_id = None
    row.schema_profile = None
    return row


async def test_sandbox_command_overlay_rejects_broken_jinja_in_the_bound_agent_commands():
    """FAR-3180 prove-the-fix: a bound Agent's broken ``agent_commands`` template
    is rejected on SAVE with ``SANDBOX_BAD_JINJA_TEMPLATE`` — the same verdict the
    run snapshot reaches. Without the overlay Jinja check the save passes and the
    pipeline's first run is refused at run-start validation."""
    from farna.core.graph_validator import validate_sandbox_command_overlay
    from tests.unit.graph_validator._helpers import session_returning

    agent_id = uuid.uuid4()
    # The node's OWN commands are valid, so the raw MCP gate is satisfied; only
    # the Agent-supplied override carries the broken template.
    node = _sandbox_node(agent_id=str(agent_id), agent_commands=["opencode run --auto"])

    result = await validate_sandbox_command_overlay(
        {"nodes": [node], "edges": []},
        session_returning([_bound_agent(agent_id, ["opencode --model {{ \\\\ }}"])]),
    )

    issue = next(i for i in result.issues if i.code == "SANDBOX_BAD_JINJA_TEMPLATE")
    assert issue.severity == "error"
    assert issue.node_id == node["id"]
    assert not result.is_valid


async def test_sandbox_command_overlay_accepts_a_valid_bound_agent_override_even_when_the_node_owns_a_broken_template():
    """FAR-3180: the Jinja check must run on the OVERLAID node, not the raw one.

    The snapshot replaces the node's own ``agent_commands`` with the Agent row's,
    so a broken template in the node body that the run never renders must not
    block the save. A check applied to the raw node would reject this graph — the
    inverse divergence, one source deeper."""
    from farna.core.graph_validator import validate_sandbox_command_overlay
    from tests.unit.graph_validator._helpers import session_returning

    agent_id = uuid.uuid4()
    node = _sandbox_node(agent_id=str(agent_id), agent_commands=["opencode --model {{ \\\\ }}"])

    result = await validate_sandbox_command_overlay(
        {"nodes": [node], "edges": []},
        session_returning([_bound_agent(agent_id, ["opencode run --auto"])]),
    )

    assert result.is_valid
    assert "SANDBOX_BAD_JINJA_TEMPLATE" not in _codes(result)


async def test_sandbox_command_overlay_jinja_message_matches_the_run_snapshot():
    """FAR-3180: save-time and run-time reach the SAME ``SANDBOX_BAD_JINJA_TEMPLATE``
    message for the materialised node, so the MCP caller gets the message REST's
    save validation produces rather than a second, differently-worded rule."""
    from farna.core.graph_validator import validate_sandbox_command_overlay
    from farna.db.crud.pipeline_snapshot import _apply_agent_fields
    from tests.unit.graph_validator._helpers import session_returning

    agent_id = uuid.uuid4()
    node = _sandbox_node(agent_id=str(agent_id))
    agent_row = _bound_agent(agent_id, ["opencode --model {{ \\\\ }}"])

    save_result = await validate_sandbox_command_overlay(
        {"nodes": [node], "edges": []},
        session_returning([agent_row]),
    )
    save_message = next(i.message for i in save_result.issues if i.code == "SANDBOX_BAD_JINJA_TEMPLATE")

    materialised = dict(node)
    _apply_agent_fields(materialised, agent_row)
    run_result = ValidationResult()
    GraphValidator._check_sandbox_agent_config({"nodes": [materialised], "edges": []}, run_result)
    run_message = next(i.message for i in run_result.issues if i.code == "SANDBOX_BAD_JINJA_TEMPLATE")

    assert save_message == run_message


async def test_sandbox_command_overlay_does_not_jinja_check_a_script_mode_node():
    """FAR-3180: script mode runs verbatim, so the overlay must not add a Jinja
    error on top of the mode conflict. The shared Jinja helper's mode guard is
    what makes this hold; a check applied without it would report both codes."""
    from farna.core.graph_validator import validate_sandbox_command_overlay
    from tests.unit.graph_validator._helpers import session_returning

    agent_id = uuid.uuid4()
    node = _sandbox_node(mode="script", script_command="python3 main.py", agent_id=str(agent_id))
    node.pop("agent_commands", None)

    result = await validate_sandbox_command_overlay(
        {"nodes": [node], "edges": []},
        session_returning([_bound_agent(agent_id, ["opencode --model {{ \\\\ }}"])]),
    )

    assert "SANDBOX_MISSING_COMMAND" in _codes(result)
    assert "SANDBOX_BAD_JINJA_TEMPLATE" not in _codes(result)


# ---------------------------------------------------------------------------
# FAR-3180 residual: the run path keeps checking the overlaid agent_commands
# beyond the mode/Jinja checks. Two of those reads are cheap and reachable
# through an Agent row (Agent create/update does not validate them), so the
# overlay must run them too or a save still passes and the first run fails.
# ---------------------------------------------------------------------------

_HEREDOC_ITEM_COMMANDS = ["cat <<'PY' > /tmp/x.py\nprint(1)\nPY", "python3 /tmp/x.py"]
_LITERAL_GIT_CLONE_COMMANDS = ["git clone https://github.com/org/repo.git repo"]
_VALID_WORKSPACE_INPUT = {"dest": "/home/user/repo", "url": "https://github.com/org/repo.git", "ref": {"kind": "branch"}}


async def test_sandbox_command_overlay_rejects_heredoc_terminator_in_the_bound_agent_commands():
    """FAR-3180 prove-the-fix (heredoc): a bound Agent whose ``agent_commands``
    has a multi-item entry ending in its own heredoc terminator is rejected on
    SAVE with ``SANDBOX_HEREDOC_TERMINATOR_IN_LIST_ITEM`` — the same verdict the
    run snapshot reaches. Without the overlay heredoc check the save passes and
    the first run fails once the list is joined with the concatenation operator.
    The node's OWN commands are valid, so the raw MCP gate is satisfied."""
    from farna.core.graph_validator import validate_sandbox_command_overlay
    from tests.unit.graph_validator._helpers import session_returning

    agent_id = uuid.uuid4()
    node = _sandbox_node(agent_id=str(agent_id), agent_commands=["opencode run --auto"])

    result = await validate_sandbox_command_overlay(
        {"nodes": [node], "edges": []},
        session_returning([_bound_agent(agent_id, _HEREDOC_ITEM_COMMANDS)]),
    )

    issue = next(i for i in result.issues if i.code == "SANDBOX_HEREDOC_TERMINATOR_IN_LIST_ITEM")
    assert issue.severity == "error"
    assert issue.node_id == node["id"]
    assert not result.is_valid


async def test_sandbox_command_overlay_heredoc_check_reads_the_overlaid_commands_not_the_rawnode():
    """FAR-3180 (heredoc): the snapshot replaces the node's own ``agent_commands``
    with the Agent row's, so a bad heredoc item in the node body the run never
    joins must not block the save — the check must run on the OVERLAID node."""
    from farna.core.graph_validator import validate_sandbox_command_overlay
    from tests.unit.graph_validator._helpers import session_returning

    agent_id = uuid.uuid4()
    node = _sandbox_node(agent_id=str(agent_id), agent_commands=_HEREDOC_ITEM_COMMANDS)

    result = await validate_sandbox_command_overlay(
        {"nodes": [node], "edges": []},
        session_returning([_bound_agent(agent_id, ["opencode run --auto"])]),
    )

    assert "SANDBOX_HEREDOC_TERMINATOR_IN_LIST_ITEM" not in _codes(result)
    assert result.is_valid


async def test_sandbox_command_overlay_rejects_literal_git_clone_in_the_bound_agent_commands():
    """FAR-3180 prove-the-fix (managed inputs): a bound Agent whose
    ``agent_commands`` carries a literal ``git clone`` is rejected on SAVE with
    ``SANDBOX_MANAGED_INPUTS_INVALID`` when the node declares managed workspace
    inputs — the same verdict the run snapshot reaches. Without the overlay
    managed-inputs check the raw gate only sees the node's own (valid) commands
    and the save passes; the first run then fails the shared helper."""
    from farna.core.graph_validator import validate_sandbox_command_overlay
    from farna.core.pipeline_engine.sandbox_mode import _validate_sandbox_managed_inputs_config
    from tests.unit.graph_validator._helpers import session_returning

    agent_id = uuid.uuid4()
    node = _sandbox_node(
        agent_id=str(agent_id),
        agent_commands=["opencode run --auto"],
        workspace_inputs=[_VALID_WORKSPACE_INPUT],
    )

    result = await validate_sandbox_command_overlay(
        {"nodes": [node], "edges": []},
        session_returning([_bound_agent(agent_id, _LITERAL_GIT_CLONE_COMMANDS)]),
    )

    issue = next(i for i in result.issues if i.code == "SANDBOX_MANAGED_INPUTS_INVALID")
    assert issue.severity == "error"
    assert issue.node_id == node["id"]
    assert not result.is_valid

    # Save-time and run-time reach the SAME shared-helper message.
    with pytest.raises(ValueError, match="literal 'git clone'") as exc_info:
        _validate_sandbox_managed_inputs_config(
            {**node, "agent_commands": _LITERAL_GIT_CLONE_COMMANDS},
        )
    assert str(exc_info.value) in issue.message


async def test_sandbox_command_overlay_managed_inputs_check_reads_the_overlaid_commands_not_the_raw_node():
    """FAR-3180 (managed inputs): a literal ``git clone`` in the node body that
    the Agent row overrides away must not block the save — the managed-inputs
    check must run on the OVERLAID node."""
    from farna.core.graph_validator import validate_sandbox_command_overlay
    from tests.unit.graph_validator._helpers import session_returning

    agent_id = uuid.uuid4()
    node = _sandbox_node(
        agent_id=str(agent_id),
        agent_commands=_LITERAL_GIT_CLONE_COMMANDS,
        workspace_inputs=[_VALID_WORKSPACE_INPUT],
    )

    result = await validate_sandbox_command_overlay(
        {"nodes": [node], "edges": []},
        session_returning([_bound_agent(agent_id, ["opencode run --auto"])]),
    )

    assert "SANDBOX_MANAGED_INPUTS_INVALID" not in _codes(result)
    assert result.is_valid


def test_sandbox_invalid_mode_error():
    """FAR-296: an unknown mode value is a hard error."""
    node = _sandbox_node(mode="docker")
    graph = {"nodes": [node], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_MISSING_COMMAND" in _codes(result)
    assert not result.is_valid


def test_sandbox_missing_template_warns():
    graph = {"nodes": [_sandbox_node(template_id=None)], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_MISSING_TEMPLATE" in _codes(result)
    assert "SANDBOX_UNKNOWN_TEMPLATE" not in _codes(result)


def test_sandbox_modulo_opencode_template_is_valid():
    """The managed cache-warmed 'modulo-opencode' template is a known-good value."""
    graph = {"nodes": [_sandbox_node(template_id="modulo-opencode")], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert not result.issues


def test_sandbox_unknown_template_warns():
    """A template_id outside the known-good set emits SANDBOX_UNKNOWN_TEMPLATE."""
    graph = {"nodes": [_sandbox_node(template_id="bogus-template")], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    codes = _codes(result)
    assert "SANDBOX_UNKNOWN_TEMPLATE" in codes
    assert "SANDBOX_MISSING_TEMPLATE" not in codes
    assert result.is_valid  # warnings only


def test_sandbox_default_opencode_template_is_valid():
    """The default 'opencode' template remains a known-good value."""
    graph = {"nodes": [_sandbox_node(template_id="opencode")], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert not result.issues


def test_sandbox_timeout_too_low_warns():
    graph = {"nodes": [_sandbox_node(timeout_seconds=10)], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_TIMEOUT_BOUNDS" in _codes(result)


def test_sandbox_timeout_too_high_warns():
    graph = {"nodes": [_sandbox_node(timeout_seconds=700000)], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_TIMEOUT_BOUNDS" in _codes(result)


def test_sandbox_timeout_over_e2b_cap_is_error():
    """FAR-511: a sandbox node whose timeout_seconds exceeds the E2B 1-hour cap
    (3300 headroom) is rejected at save time — do not clamp."""
    graph = {"nodes": [_sandbox_node(timeout_seconds=3600)], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_TIMEOUT_EXCEEDS_E2B_CAP" in _codes(result)
    assert not result.is_valid
    # The message names the node id and the offending value for a clear save-time error.
    msg = next(i.message for i in result.issues if i.code == "SANDBOX_TIMEOUT_EXCEEDS_E2B_CAP")
    assert "3600" in msg
    assert "3300" in msg


def test_sandbox_timeout_at_e2b_cap_is_valid():
    """FAR-511: timeout_seconds at the 3300 headroom ceiling saves fine."""
    graph = {"nodes": [_sandbox_node(timeout_seconds=3300)], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_TIMEOUT_EXCEEDS_E2B_CAP" not in _codes(result)
    assert result.is_valid


def test_sandbox_timeout_just_over_cap_is_error():
    """FAR-511: 3301 (one second over the 3300 headroom) is still rejected."""
    graph = {"nodes": [_sandbox_node(timeout_seconds=3301)], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_TIMEOUT_EXCEEDS_E2B_CAP" in _codes(result)
    assert not result.is_valid


def test_e2b_cap_boundary_equals_settings_max_node_timeout():
    """FAR-1424: the save-time cap is exactly ``settings.MAX_NODE_TIMEOUT_SECONDS``.

    The cap must not be a literal duplicated from settings — the boundary the
    validator enforces and the setting must agree, or a future change to either
    silently desynchronises them.
    """
    cap = settings.MAX_NODE_TIMEOUT_SECONDS

    at_cap = {"nodes": [_sandbox_node(timeout_seconds=cap)], "edges": []}
    at_result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(at_cap, at_result)
    assert "SANDBOX_TIMEOUT_EXCEEDS_E2B_CAP" not in _codes(at_result)

    over_cap = {"nodes": [_sandbox_node(timeout_seconds=cap + 1)], "edges": []}
    over_result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(over_cap, over_result)
    assert "SANDBOX_TIMEOUT_EXCEEDS_E2B_CAP" in _codes(over_result)


def test_e2b_cap_follows_settings_change(monkeypatch: pytest.MonkeyPatch):
    """FAR-1424: the validator reads the cap FROM settings, it has no own literal.

    Moving ``settings.MAX_NODE_TIMEOUT_SECONDS`` must move the accept/reject
    boundary with it. A validator holding its own copy of 3300 ignores the
    patched value and this test fails.
    """
    monkeypatch.setattr(settings, "MAX_NODE_TIMEOUT_SECONDS", 3000)
    assert settings.MAX_NODE_TIMEOUT_SECONDS == 3000

    over = {"nodes": [_sandbox_node(timeout_seconds=3001)], "edges": []}
    over_result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(over, over_result)
    assert "SANDBOX_TIMEOUT_EXCEEDS_E2B_CAP" in _codes(over_result)

    at = {"nodes": [_sandbox_node(timeout_seconds=3000)], "edges": []}
    at_result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(at, at_result)
    assert "SANDBOX_TIMEOUT_EXCEEDS_E2B_CAP" not in _codes(at_result)


def test_non_sandbox_node_timeout_over_cap_unaffected():
    """FAR-511: the E2B cap only applies to sandbox_agent nodes; an agent node
    with timeout_seconds=3600 must not be rejected by the sandbox check."""
    nid = str(uuid.uuid4())
    graph = {"nodes": [{"id": nid, "node_type": "agent", "agent_commands": [""], "timeout_seconds": 3600}], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_TIMEOUT_EXCEEDS_E2B_CAP" not in _codes(result)
    # The non-sandbox node is skipped by the sandbox checks entirely.
    assert all(i.node_id != nid or "SANDBOX" not in i.code for i in result.issues)


def test_sandbox_timeout_invalid_warns():
    graph = {"nodes": [_sandbox_node(timeout_seconds="abc")], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_TIMEOUT_INVALID" in _codes(result)


def test_sandbox_no_timeout_is_valid():
    """A sandbox node without timeout_seconds uses the default (no crash, no warning)."""
    graph = {"nodes": [_sandbox_node(timeout_seconds=None)], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_TIMEOUT_BOUNDS" not in _codes(result)
    assert "SANDBOX_TIMEOUT_INVALID" not in _codes(result)
    assert result.is_valid


def test_sandbox_string_timeout_in_range_is_valid():
    """A numeric string timeout within range parses and passes."""
    graph = {"nodes": [_sandbox_node(timeout_seconds="600")], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_TIMEOUT_BOUNDS" not in _codes(result)
    assert "SANDBOX_TIMEOUT_INVALID" not in _codes(result)


def test_sandbox_float_stall_timeout_is_valid():
    """A fractional stall_timeout_seconds (e.g. 2.5) validates as a positive
    number — it must NOT be truncated by int() (FAR-98 type consistency)."""
    graph = {"nodes": [_sandbox_node(stall_timeout_seconds=2.5)], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_STALL_TIMEOUT_INVALID" not in _codes(result)
    assert "SANDBOX_STALL_TIMEOUT_GT_TIMEOUT" not in _codes(result)
    assert result.is_valid


def test_sandbox_float_stall_timeout_exceeding_timeout_warns():
    """A float stall timeout larger than timeout_seconds still trips the bound check."""
    graph = {"nodes": [_sandbox_node(timeout_seconds=600, stall_timeout_seconds=600.5)], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_STALL_TIMEOUT_GT_TIMEOUT" in _codes(result)


def test_sandbox_stall_timeout_with_non_numeric_timeout_is_safe():
    """A non-numeric timeout_seconds alongside a valid stall timeout must not
    crash the cross-check — the unparseable timeout degrades to None and the
    stall-vs-timeout comparison is skipped."""
    graph = {"nodes": [_sandbox_node(timeout_seconds="abc", stall_timeout_seconds=2.5)], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    codes = _codes(result)
    assert "SANDBOX_TIMEOUT_INVALID" in codes
    assert "SANDBOX_STALL_TIMEOUT_GT_TIMEOUT" not in codes
    assert result.is_valid  # warnings only


def test_sandbox_stall_timeout_without_timeout_is_safe():
    """stall_timeout_seconds with no timeout_seconds skips the bound cross-check."""
    graph = {"nodes": [_sandbox_node(timeout_seconds=None, stall_timeout_seconds=3600.0)], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    codes = _codes(result)
    assert "SANDBOX_STALL_TIMEOUT_GT_TIMEOUT" not in codes
    assert "SANDBOX_STALL_TIMEOUT_INVALID" not in codes
    assert result.is_valid


def test_sandbox_non_positive_stall_timeout_warns():
    """Zero / negative stall_timeout_seconds is not a positive number."""
    for bad in (0, -5):
        graph = {"nodes": [_sandbox_node(stall_timeout_seconds=bad)], "edges": []}
        result = ValidationResult()
        GraphValidator._check_sandbox_agent_config(graph, result)
        assert "SANDBOX_STALL_TIMEOUT_INVALID" in _codes(result)


def test_sandbox_non_numeric_stall_timeout_warns():
    """A non-numeric stall_timeout_seconds is flagged as invalid."""
    graph = {"nodes": [_sandbox_node(stall_timeout_seconds="abc")], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_STALL_TIMEOUT_INVALID" in _codes(result)


def test_sandbox_non_dict_context_files_is_valid():
    """context_files that is not a dict (e.g. a list) is skipped safely."""
    graph = {"nodes": [_sandbox_node(context_files=[])], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_CONTEXT_PATH_RELATIVE" not in _codes(result)
    assert result.is_valid


def test_sandbox_non_dict_env_vars_is_valid():
    """env_vars that is not a dict (e.g. None) is skipped safely."""
    graph = {"nodes": [_sandbox_node(env_vars=None)], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_RESERVED_ENV_VAR" not in _codes(result)
    assert result.is_valid


def test_sandbox_relative_context_file_warns():
    graph = {
        "nodes": [_sandbox_node(context_files={"relative/input.txt": None})],
        "edges": [],
    }
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_CONTEXT_PATH_RELATIVE" in _codes(result)


def test_sandbox_reserved_env_var_warns():
    graph = {"nodes": [_sandbox_node(env_vars={"FARNA_CONTROL_SECRET": "x"})], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_RESERVED_ENV_VAR" in _codes(result)


def test_sandbox_reserved_env_var_openai_api_key_warns():
    graph = {"nodes": [_sandbox_node(env_vars={"OPENCODE_API_KEY": "sk-x"})], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_RESERVED_ENV_VAR" in _codes(result)


def test_sandbox_output_schema_incomplete_warns():
    graph = {"nodes": [_sandbox_node(output_schema_json={"properties": {}})], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_SCHEMA_INCOMPLETE" in _codes(result)


def test_sandbox_bad_jinja_errors():
    """FAR-226: an agent_command with invalid Jinja syntax is a hard save error."""
    graph = {"nodes": [_sandbox_node(agent_commands=["opencode --model {{ \\\\ }}"])], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_BAD_JINJA_TEMPLATE" in _codes(result)
    assert not result.is_valid


def test_sandbox_bad_jinja_carries_node_id():
    """FAR-226: the SANDBOX_BAD_JINJA_TEMPLATE issue carries the offending node id."""
    graph = {"nodes": [_sandbox_node(agent_commands=["opencode --model {{ \\\\ }}"])], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    issue = next(i for i in result.issues if i.code == "SANDBOX_BAD_JINJA_TEMPLATE")
    assert issue.node_id == graph["nodes"][0]["id"]
    assert "agent_commands" in issue.message


def test_sandbox_valid_jinja_no_issue():
    """FAR-226: a renderable agent_command (with or without {{ }} templates) passes."""
    for cmd in ("opencode run", "opencode run --model {{ input.model }} --auto"):
        graph = {"nodes": [_sandbox_node(agent_commands=[cmd])], "edges": []}
        result = ValidationResult()
        GraphValidator._check_sandbox_agent_config(graph, result)
        assert "SANDBOX_BAD_JINJA_TEMPLATE" not in _codes(result)


def test_sandbox_script_mode_jinja_not_checked():
    """FAR-226: script mode runs script_command verbatim — its Jinja-ish content is not checked."""
    node = {
        "id": str(uuid.uuid4()),
        "node_type": "sandbox_agent",
        "mode": "script",
        "script_command": "python3 {{ }}.py",
        "template_id": "opencode",
    }
    graph = {"nodes": [node], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_BAD_JINJA_TEMPLATE" not in _codes(result)
    assert result.is_valid


# ---------------------------------------------------------------------------
# FAR-1743 / ADR 037 rev 2 — `{{ model }}` requires model_class
# ---------------------------------------------------------------------------


def test_model_var_without_model_class_errors():
    """ADR 037: a stray `{{ model }}` on a node with no model_class is a hard
    save error — it would render empty and dispatch a blank --model."""
    graph = {"nodes": [_sandbox_node(agent_commands=["opencode run --model {{ model }} --auto"])], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_MODEL_VAR_REQUIRES_MODEL_CLASS" in _codes(result)
    assert not result.is_valid
    issue = next(i for i in result.issues if i.code == "SANDBOX_MODEL_VAR_REQUIRES_MODEL_CLASS")
    assert issue.node_id == graph["nodes"][0]["id"]
    node_id = graph["nodes"][0]["id"]
    assert issue.message == (
        f"Node '{node_id}': the `{{{{ model }}}}` template variable requires a resolution "
        "source on this node (FAR-1743 / ADR 037): the experimental `model_class` "
        "field, or registry pipeline-map / pipelines_default coverage for this "
        "pipeline. Without a resolved value the reference would render empty and "
        "dispatch the sandbox with a blank model. Set `model_class` on the node, "
        "map the pipeline in the model-class registry, or use an explicit source "
        "such as `{{ input.model }}`."
    )


def test_model_var_script_mode_skips_model_var_check():
    """Script mode runs verbatim, so a `{{ model }}` reference is never rendered."""
    node = {"id": "n1", "mode": "script", "script_command": "python3 x.py", "agent_prompt": "Use {{ model }}"}
    result = ValidationResult()
    _check_sandbox_model_var(node, "n1", result)
    assert not result.issues


def test_model_var_agent_version_pin_satisfies_resolution_source():
    """A pinned agent_version_id is a resolution source and needs no model_class."""
    node = {"id": "n1", "agent_version_id": str(uuid.uuid4()), "agent_prompt": "Use {{ model }}"}
    result = ValidationResult()
    _check_sandbox_model_var(node, "n1", result)
    assert not result.issues


def test_model_var_direct_call_defaults_to_strict(tmp_path, monkeypatch):
    """Calling the helper without unverified_registry_ok keeps the strict default."""
    from farna.settings import get_settings

    monkeypatch.setattr(get_settings(), "model_class_registry_path", _registry_with_pipelines_map(tmp_path))
    node = {"id": "n1", "agent_prompt": "Use {{ model }}"}
    result = ValidationResult()
    _check_sandbox_model_var(node, "n1", result)
    assert "SANDBOX_MODEL_VAR_REQUIRES_MODEL_CLASS" in _codes(result)


def test_model_var_node_specific_registry_map_matches_node_id(tmp_path, monkeypatch):
    """A per-node registry map covers only the mapped node id."""
    from farna.settings import get_settings

    registry_path = _write_model_class_registry(
        tmp_path,
        {
            "classes": {"builder": {"model": "opencode-go/mimo-v2.6-flash"}},
            "pipelines": {"Node Mapped Pipe": {"nodes": {"n1": "builder"}}},
        },
    )
    monkeypatch.setattr(get_settings(), "model_class_registry_path", registry_path)
    covered = ValidationResult()
    _check_sandbox_model_var({"id": "n1", "agent_prompt": "Use {{ model }}"}, "n1", covered, pipeline_name="Node Mapped Pipe")
    assert not covered.issues
    uncovered = ValidationResult()
    _check_sandbox_model_var({"id": "n2", "agent_prompt": "Use {{ model }}"}, "n2", uncovered, pipeline_name="Node Mapped Pipe")
    assert "SANDBOX_MODEL_VAR_REQUIRES_MODEL_CLASS" in _codes(uncovered)


def test_model_var_with_model_class_accepted():
    """The same command passes once the node declares model_class (the value is
    interpolated from the snapshot-baked `_resolved_model` at render)."""
    graph = {
        "nodes": [_sandbox_node(model_class="builder", agent_commands=["opencode run --model {{ model }} --auto"])],
        "edges": [],
    }
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_MODEL_VAR_REQUIRES_MODEL_CLASS" not in _codes(result)
    assert result.is_valid


def test_qualified_model_references_do_not_false_positive():
    """`input.model` / `parameter.model` / `run_context....model` are DIFFERENT
    sources that predate this feature — the token matcher must not flag them
    (the `.` binds the identifier), with or without model_class."""
    commands = [
        "opencode run --model {{ input.model }} --auto",
        "opencode run --model {{ run_context._run_overrides.model }} --auto",
        "opencode run --model {{ parameter.model }} --auto",
        "opencode run --model {{ input.model | default('x') }} --auto",
    ]
    graph = {"nodes": [_sandbox_node(agent_commands=commands)], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_MODEL_VAR_REQUIRES_MODEL_CLASS" not in _codes(result)
    assert result.is_valid


def test_model_var_in_agent_prompt_errors():
    """The prompt is a rendered surface too — the rule scans agent_prompt as
    well as agent_commands."""
    graph = {"nodes": [_sandbox_node(agent_prompt="Work with {{ model }}")], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_MODEL_VAR_REQUIRES_MODEL_CLASS" in _codes(result)


def test_model_var_in_statement_block_errors():
    """`{% if model %}` is a reference to the same variable as `{{ model }}` —
    statements are scanned as well as expressions."""
    graph = {"nodes": [_sandbox_node(agent_commands=["{% if model %}opencode run{% endif %}"])], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_MODEL_VAR_REQUIRES_MODEL_CLASS" in _codes(result)


# ---------------------------------------------------------------------------
# FAR-1743 fix — registry-covered `{{ model }}` is a legitimate resolution
# source (ADR 037 precedence rungs 3/4), and coverage is checked with the
# real registry facts wherever they are available.
# ---------------------------------------------------------------------------


def _write_model_class_registry(tmp_path, payload) -> str:
    import json
    from pathlib import Path

    path = Path(tmp_path) / "model-management.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return str(path)


def _registry_with_pipelines_map(tmp_path) -> str:
    return _write_model_class_registry(
        tmp_path,
        {
            "classes": {"builder": {"model": "opencode-go/mimo-v2.6-flash"}},
            "pipelines": {"Mapped Pipe": "builder"},
        },
    )


def _registry_with_default_only(tmp_path) -> str:
    return _write_model_class_registry(
        tmp_path,
        {
            "classes": {"builder": {"model": "opencode-go/mimo-v2.6-flash"}},
            "pipelines_default": "builder",
        },
    )


def test_model_var_accepted_on_registry_map_covered_node(tmp_path, monkeypatch):
    """(FAR-1743 fix, i) A pipeline-map-covered node (no model_class) may
    reference `{{ model }}`: the validator consults the live registry with
    the pipeline name and accepts — and the mint bakes the rung's value."""
    from farna.core.model_class_registry import (
        MODEL_ORIGIN_REGISTRY_PIPELINE_MAP,
        resolve_graph_model_classes,
    )
    from farna.settings import get_settings

    registry_path = _registry_with_pipelines_map(tmp_path)
    monkeypatch.setattr(get_settings(), "model_class_registry_path", registry_path)
    graph = {"nodes": [_sandbox_node(id="n1", agent_commands=["opencode run --model {{ model }} --auto"])], "edges": []}

    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result, pipeline_name="Mapped Pipe")

    assert "SANDBOX_MODEL_VAR_REQUIRES_MODEL_CLASS" not in _codes(result)
    assert result.is_valid
    # The same coverage the validator accepted is what the mint bakes.
    resolve_graph_model_classes(graph["nodes"], pipeline_name="Mapped Pipe", registry_path=registry_path)
    assert graph["nodes"][0]["_resolved_model"] == "opencode-go/mimo-v2.6-flash"
    assert graph["nodes"][0]["_model_origin"] == MODEL_ORIGIN_REGISTRY_PIPELINE_MAP


def test_model_var_accepted_on_pipelines_default_covered_node(tmp_path, monkeypatch):
    """`pipelines_default` is the name-independent rung — a node in ANY
    (non-excluded) pipeline is covered, so `{{ model }}` is accepted."""
    from farna.settings import get_settings

    registry_path = _registry_with_default_only(tmp_path)
    monkeypatch.setattr(get_settings(), "model_class_registry_path", registry_path)
    graph = {"nodes": [_sandbox_node(agent_commands=["opencode run --model {{ model }} --auto"])], "edges": []}

    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result, pipeline_name="Any Unlisted Pipe")

    assert "SANDBOX_MODEL_VAR_REQUIRES_MODEL_CLASS" not in _codes(result)
    assert result.is_valid


def test_model_var_still_rejected_when_registry_does_not_cover_pipeline(tmp_path, monkeypatch):
    """(FAR-1743 fix, iii) The earlier rejection still holds where there is no
    resolution source: registry configured, but this pipeline is neither
    mapped nor covered by a default — the stray reference is a hard error."""
    from farna.settings import get_settings

    registry_path = _registry_with_pipelines_map(tmp_path)
    monkeypatch.setattr(get_settings(), "model_class_registry_path", registry_path)
    graph = {"nodes": [_sandbox_node(agent_commands=["opencode run --model {{ model }} --auto"])], "edges": []}

    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result, pipeline_name="Unlisted Pipe")

    assert "SANDBOX_MODEL_VAR_REQUIRES_MODEL_CLASS" in _codes(result)
    assert not result.is_valid
    issue = next(i for i in result.issues if i.code == "SANDBOX_MODEL_VAR_REQUIRES_MODEL_CLASS")
    assert issue.node_id == graph["nodes"][0]["id"]


def test_model_var_run_validation_trusts_snapshot_bake_not_live_registry(tmp_path, monkeypatch):
    """Run-time surface (validate_for_run's defaults): the SNAPSHOT's bake is
    the only legitimate source — a node with no model_class and no baked
    `_resolved_model` is rejected even when the LIVE registry would cover it
    (mint is the only resolution seam; replay determinism)."""
    from farna.settings import get_settings

    registry_path = _registry_with_default_only(tmp_path)
    monkeypatch.setattr(get_settings(), "model_class_registry_path", registry_path)
    graph = {"nodes": [_sandbox_node(agent_commands=["opencode run --model {{ model }} --auto"])], "edges": []}

    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)  # run-time defaults: strict

    assert "SANDBOX_MODEL_VAR_REQUIRES_MODEL_CLASS" in _codes(result)
    assert not result.is_valid


def test_model_var_run_validation_accepts_the_mint_bake(monkeypatch):
    """The covered run-snapshot shape: mint baked `_resolved_model` onto the
    node, and run-time validation accepts it without consulting the live
    registry at all (the registry path is even unset)."""
    from farna.settings import get_settings

    monkeypatch.setattr(get_settings(), "model_class_registry_path", None)
    node = _sandbox_node(agent_commands=["opencode run --model {{ model }} --auto"])
    node["_resolved_model"] = "opencode-go/mimo-v2.6-flash"
    node["_model_origin"] = "registry_pipeline_map"
    graph = {"nodes": [node], "edges": []}

    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)

    assert "SANDBOX_MODEL_VAR_REQUIRES_MODEL_CLASS" not in _codes(result)
    assert result.is_valid


def test_model_var_save_time_accepts_unverifiable_coverage_when_registry_configured(tmp_path, monkeypatch):
    """Save-time surface (unverified_registry_ok): the pipeline name is not
    available on every save path, so when a registry IS configured but its
    per-pipeline coverage cannot be verified, the save is accepted — mint
    (fail-closed, D3) and run-start validation enforce the real facts. With
    NO registry configured the reference is still rejected outright."""
    from farna.settings import get_settings

    registry_path = _registry_with_pipelines_map(tmp_path)
    monkeypatch.setattr(get_settings(), "model_class_registry_path", registry_path)
    graph = {"nodes": [_sandbox_node(agent_commands=["opencode run --model {{ model }} --auto"])], "edges": []}

    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result, unverified_registry_ok=True)

    assert "SANDBOX_MODEL_VAR_REQUIRES_MODEL_CLASS" not in _codes(result)
    assert result.is_valid

    monkeypatch.setattr(get_settings(), "model_class_registry_path", None)
    strict = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, strict, unverified_registry_ok=True)
    assert "SANDBOX_MODEL_VAR_REQUIRES_MODEL_CLASS" in _codes(strict)


def test_model_var_bake_presence_alone_is_accepted_without_registry(monkeypatch):
    """A snapshot node carrying the mint bake is accepted even with no registry
    configured — the bake IS the resolution proof."""
    from farna.settings import get_settings

    monkeypatch.setattr(get_settings(), "model_class_registry_path", None)
    node = _sandbox_node(agent_commands=["opencode run --model {{ model }} --auto"])
    node["_resolved_model"] = "opencode-go/baked"
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config({"nodes": [node], "edges": []}, result)
    assert "SANDBOX_MODEL_VAR_REQUIRES_MODEL_CLASS" not in _codes(result)


def test_sandbox_jinja_gate_renders_through_shared_runtime_environment(monkeypatch) -> None:
    """FAR-226: the save-time Jinja gate parses through the shared helper.

    Guards the "no invented environment" rule on the validator side:
    ``validate_sandbox_agent_command_jinja`` must resolve through
    :func:`sandbox_jinja_environment` — the identical helper
    ``node_runner._sandbox_agent_impl`` renders its prompt + agent_command
    through (the run-time side is separately pinned by
    ``test_node_runner_binds_shared_sandbox_jinja_environment``).
    """
    from farna.core.pipeline_engine import sandbox_mode as _sandbox_mode
    from farna.core.pipeline_engine.sandbox_mode import (
        SandboxedEnvironment,
        validate_sandbox_agent_command_jinja,
    )

    parsed: list[SandboxedEnvironment] = []

    def _fake_env() -> SandboxedEnvironment:
        env = SandboxedEnvironment()
        parsed.append(env)
        return env

    monkeypatch.setattr(_sandbox_mode, "sandbox_jinja_environment", _fake_env)
    node = {"id": "n1", "mode": "llm", "agent_commands": ["opencode run --model {{ input.m }}"]}
    assert validate_sandbox_agent_command_jinja(node) is None
    assert len(parsed) == 1


def test_sandbox_jinja_gate_undefined_var_is_no_false_positive() -> None:
    """FAR-226: a template referencing an undefined variable passes the gate.

    The runtime renders undefined variables leniently (empty string); the gate
    must not flag them — only genuinely broken template syntax.
    """
    graph = {"nodes": [_sandbox_node(agent_commands=["opencode --model {{ input.model }} --auto"])], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_BAD_JINJA_TEMPLATE" not in _codes(result)
    assert result.is_valid


def test_sandbox_multiple_issues_collected():
    """A badly configured sandbox node surfaces all issues at once."""
    graph = {
        "nodes": [
            _sandbox_node(
                agent_commands=[""],
                template_id=None,
                timeout_seconds=5,
                context_files={"rel.txt": None},
                env_vars={"FARNA_CONTROL_X": "y"},
            )
        ],
        "edges": [],
    }
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    codes = _codes(result)
    assert {
        "SANDBOX_MISSING_COMMAND",
        "SANDBOX_MISSING_TEMPLATE",
        "SANDBOX_TIMEOUT_BOUNDS",
        "SANDBOX_CONTEXT_PATH_RELATIVE",
        "SANDBOX_RESERVED_ENV_VAR",
    }.issubset(codes)
    assert not result.is_valid  # missing agent_command is a hard error


# ---------------------------------------------------------------------------
# FAR-664: heredoc terminator in agent_commands list items
# ---------------------------------------------------------------------------


def test_sandbox_heredoc_terminated_list_item_errors():
    """FAR-664: an agent_commands item whose final line is a bare heredoc
    terminator is rejected — the " && " join would corrupt the terminator."""
    node = _sandbox_node(
        agent_commands=["python3 - <<'PY'\nprint('hi')\nPY", "opencode run"],
    )
    graph = {"nodes": [node], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_HEREDOC_TERMINATOR_IN_LIST_ITEM" in _codes(result)
    assert not result.is_valid
    issue = next(i for i in result.issues if i.code == "SANDBOX_HEREDOC_TERMINATOR_IN_LIST_ITEM")
    assert issue.node_id == node["id"]
    assert "item 0" in issue.message
    assert "PY" in issue.message


def test_sandbox_heredoc_terminated_list_item_with_trailing_newline_errors():
    """FAR-664: terminator + trailing newline (line-leading '&&' after join)
    is also rejected — the final non-empty line is still the terminator."""
    node = _sandbox_node(
        agent_commands=["python3 - <<PY\ndata\nPY\n", "opencode run"],
    )
    graph = {"nodes": [node], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_HEREDOC_TERMINATOR_IN_LIST_ITEM" in _codes(result)
    assert not result.is_valid


def test_sandbox_heredoc_clean_list_is_valid():
    """FAR-664: a multi-item list without terminator-final lines saves clean."""
    node = _sandbox_node(
        agent_commands=["python3 - <<'PY'\nprint('hi')\nPY\nnext_step", "opencode run"],
    )
    graph = {"nodes": [node], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_HEREDOC_TERMINATOR_IN_LIST_ITEM" not in _codes(result)
    assert result.is_valid


def test_sandbox_heredoc_in_single_item_list_is_not_flagged():
    """FAR-664: a single-item agent_commands list containing a heredoc is safe
    (no join happens for a single command) and must not be rejected."""
    node = _sandbox_node(agent_commands=["python3 - <<'PY'\nprint('hi')\nPY"])
    graph = {"nodes": [node], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_HEREDOC_TERMINATOR_IN_LIST_ITEM" not in _codes(result)


def test_sandbox_heredoc_indented_terminator_detected():
    """FAR-664: <<- allows indented terminators — a stripped final line that
    matches the delimiter is still rejected."""
    node = _sandbox_node(
        agent_commands=["", "python3 - <<-PY\n\tprint('hi')\n\tPY"],
    )
    graph = {"nodes": [node], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_HEREDOC_TERMINATOR_IN_LIST_ITEM" in _codes(result)


def test_sandbox_heredoc_scalar_command_is_not_flagged():
    """A list item WITHOUT a heredoc terminator is not flagged — the scalar
    concept is gone, but the invariant holds: only bare-terminator-final lines
    are rejected."""
    node = _sandbox_node(agent_commands=["echo hello world"])
    graph = {"nodes": [node], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_HEREDOC_TERMINATOR_IN_LIST_ITEM" not in _codes(result)
    assert result.is_valid


# ---------------------------------------------------------------------------
# validate() end-to-end: sandbox errors block saves
# ---------------------------------------------------------------------------


async def test_validate_blocks_missing_sandbox_command():
    from unittest.mock import AsyncMock

    validator = GraphValidator()
    session = AsyncMock()
    snap = AsyncMock()
    snap.graph_json = {"nodes": [_sandbox_node(agent_commands=[""])], "edges": []}
    snap.schema_pins_json = []
    snap.connector_bindings_json = []
    snap.model_backend_pins_json = []
    snap.environment_profile_id = None

    result = await validator.validate(snap, session)
    assert "SANDBOX_MISSING_COMMAND" in _codes(result)


# ---------------------------------------------------------------------------
# FAR-306: opt-in stall-detector fields
# ---------------------------------------------------------------------------


def test_sandbox_stall_detector_defaults_are_valid():
    """A node without any stall-detector config emits no detector warnings."""
    graph = {"nodes": [_sandbox_node()], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    codes = _codes(result)
    assert "SANDBOX_STDOUT_DELTA_INVALID" not in codes
    assert "SANDBOX_WATCH_GLOBS_INVALID" not in codes
    assert "SANDBOX_WATCH_LOG_PATH_INVALID" not in codes
    assert "SANDBOX_ENABLE_HEARTBEAT_INVALID" not in codes


def test_sandbox_stdout_delta_out_of_bounds_warns():
    """stdout_percentage_delta outside (0, 1] is flagged."""
    for bad in (0, -0.1, 1.5):
        graph = {"nodes": [_sandbox_node(stdout_percentage_delta=bad)], "edges": []}
        result = ValidationResult()
        GraphValidator._check_sandbox_agent_config(graph, result)
        assert "SANDBOX_STDOUT_DELTA_INVALID" in _codes(result)


def test_sandbox_stdout_delta_non_numeric_warns():
    """A non-numeric stdout_percentage_delta is flagged."""
    graph = {"nodes": [_sandbox_node(stdout_percentage_delta="abc")], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_STDOUT_DELTA_INVALID" in _codes(result)


def test_sandbox_stdout_delta_valid_boundary_is_clean():
    """stdout_percentage_delta at the valid boundaries (0 exclusive, 1 inclusive)
    passes — 0.0 is invalid (would treat every identical chunk as activity),
    1.0 is valid."""
    for good in (0.5, 1.0):
        graph = {"nodes": [_sandbox_node(stdout_percentage_delta=good)], "edges": []}
        result = ValidationResult()
        GraphValidator._check_sandbox_agent_config(graph, result)
        assert "SANDBOX_STDOUT_DELTA_INVALID" not in _codes(result)


def test_sandbox_watch_globs_non_list_warns():
    """watch_globs must be an array."""
    graph = {"nodes": [_sandbox_node(watch_globs="*.log")], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_WATCH_GLOBS_INVALID" in _codes(result)


def test_sandbox_watch_globs_non_string_entry_warns():
    """watch_globs entries must be strings."""
    graph = {"nodes": [_sandbox_node(watch_globs=["*.log", 42])], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_WATCH_GLOBS_INVALID" in _codes(result)


def test_sandbox_watch_globs_valid_list_is_clean():
    """A list of string globs passes."""
    graph = {"nodes": [_sandbox_node(watch_globs=["*.log", "/home/user/out/*"])], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_WATCH_GLOBS_INVALID" not in _codes(result)


def test_sandbox_watch_log_path_non_string_warns():
    """watch_log_path must be a string."""
    graph = {"nodes": [_sandbox_node(watch_log_path=42)], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_WATCH_LOG_PATH_INVALID" in _codes(result)


def test_sandbox_watch_log_path_relative_warns():
    """A relative watch_log_path is flagged."""
    graph = {"nodes": [_sandbox_node(watch_log_path="agent.log")], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_WATCH_LOG_PATH_RELATIVE" in _codes(result)


def test_sandbox_watch_log_path_absolute_is_clean():
    """An absolute watch_log_path passes."""
    graph = {"nodes": [_sandbox_node(watch_log_path="/home/user/agent.log")], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_WATCH_LOG_PATH_INVALID" not in _codes(result)
    assert "SANDBOX_WATCH_LOG_PATH_RELATIVE" not in _codes(result)


def test_sandbox_enable_heartbeat_non_bool_warns():
    """enable_heartbeat must be a boolean."""
    graph = {"nodes": [_sandbox_node(enable_heartbeat="yes")], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_ENABLE_HEARTBEAT_INVALID" in _codes(result)


def test_sandbox_enable_heartbeat_false_is_clean():
    """enable_heartbeat=False is a valid explicit opt-out."""
    graph = {"nodes": [_sandbox_node(enable_heartbeat=False)], "edges": []}
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config(graph, result)
    assert "SANDBOX_ENABLE_HEARTBEAT_INVALID" not in _codes(result)
    assert result.is_valid


# ---------------------------------------------------------------------------
# _check_node_idempotent — FAR-295 idempotent flag
# ---------------------------------------------------------------------------


def test_idempotent_absent_or_bool_is_clean():
    """The idempotent flag is optional (defaults to true) and a real bool passes."""
    for node in (
        {"id": str(uuid.uuid4())},
        {"id": str(uuid.uuid4()), "idempotent": True},
        {"id": str(uuid.uuid4()), "idempotent": False},
    ):
        graph = {"nodes": [node], "edges": []}
        result = ValidationResult()
        GraphValidator._check_node_idempotent(graph, result)
        assert "NODE_IDEMPOTENT_INVALID" not in _codes(result)
        assert result.is_valid


def test_idempotent_non_bool_errors_on_any_node_type():
    """A non-boolean idempotent value is a hard error on ANY executor type — a
    string like "false" would otherwise be silently treated as idempotent and
    an auto-retry could re-run a side-effecting action."""
    for node_type in ("agent", "sandbox_agent", "connector", "manual"):
        node = {"id": str(uuid.uuid4()), "node_type": node_type, "idempotent": "false"}
        graph = {"nodes": [node], "edges": []}
        result = ValidationResult()
        GraphValidator._check_node_idempotent(graph, result)
        assert "NODE_IDEMPOTENT_INVALID" in _codes(result)
        assert not result.is_valid


def test_idempotent_non_bool_error_carries_node_id():
    """The NODE_IDEMPOTENT_INVALID issue carries the offending node id."""
    node = {"id": "node-x", "idempotent": 1}
    graph = {"nodes": [node], "edges": []}
    result = ValidationResult()
    GraphValidator._check_node_idempotent(graph, result)
    issue = next(i for i in result.issues if i.code == "NODE_IDEMPOTENT_INVALID")
    assert issue.node_id == "node-x"
    assert "idempotent" in issue.message


# ---------------------------------------------------------------------------
# _check_sandbox_agent_config — git-sourced content refs (FAR-220)
# ---------------------------------------------------------------------------

_GIT_SHA = "a" * 40
_GIT_REPO = "https://github.com/example/repo.git"


def _git_content_codes(result: ValidationResult) -> set[str]:
    return {i.code for i in result.issues if i.code.startswith("GIT_CONTENT_")}


def test_sandbox_pinned_git_content_ref_is_valid():
    """A SHA-pinned git+ ref on agent_prompt passes the save gate."""
    node = _sandbox_node(agent_prompt=f"git+{_GIT_REPO}@{_GIT_SHA}#prompts/x.md")
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config({"nodes": [node], "edges": []}, result)
    assert not _git_content_codes(result)


def test_sandbox_unpinned_git_content_ref_errors():
    """A movable ref cannot be stored — the run snapshot would carry no pin."""
    node = _sandbox_node(agent_prompt=f"git+{_GIT_REPO}@main#prompts/x.md")
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config({"nodes": [node], "edges": []}, result)
    assert "GIT_CONTENT_REF_UNPINNED" in _codes(result)
    assert not result.is_valid


def test_sandbox_headless_git_content_ref_errors():
    """A ref with no @<ref> at all means HEAD — unpinned, rejected at save."""
    node = _sandbox_node(agent_prompt=f"git+{_GIT_REPO}#prompts/x.md")
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config({"nodes": [node], "edges": []}, result)
    assert "GIT_CONTENT_REF_UNPINNED" in _codes(result)


def test_sandbox_malformed_git_content_ref_errors():
    """git+ prefix without a well-formed ref is a hard error (no partial accept)."""
    node = _sandbox_node(agent_prompt=f"git+{_GIT_REPO}@main")
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config({"nodes": [node], "edges": []}, result)
    assert "GIT_CONTENT_REF_INVALID" in _codes(result)
    assert not result.is_valid


def test_sandbox_git_ref_in_agent_commands_item():
    """Each agent_commands item is scanned: pinned ok, movable rejected."""
    pinned = _sandbox_node(agent_commands=[f"git+{_GIT_REPO}@{_GIT_SHA}#drivers/run.py"])
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config({"nodes": [pinned], "edges": []}, result)
    assert not _git_content_codes(result)

    movable = _sandbox_node(agent_commands=[f"git+{_GIT_REPO}@main#drivers/run.py"])
    result2 = ValidationResult()
    GraphValidator._check_sandbox_agent_config({"nodes": [movable], "edges": []}, result2)
    assert "GIT_CONTENT_REF_UNPINNED" in _codes(result2)


def test_sandbox_script_mode_git_ref():
    """script_command follows the same parse + pin gate (drivers from git)."""
    pinned = _sandbox_node(
        mode="script",
        script_command=f"git+{_GIT_REPO}@{_GIT_SHA}#drivers/run.py",
        agent_prompt=None,
        agent_commands=None,
    )
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config({"nodes": [pinned], "edges": []}, result)
    assert not _git_content_codes(result)

    movable = _sandbox_node(
        mode="script",
        script_command=f"git+{_GIT_REPO}@main#drivers/run.py",
        agent_prompt=None,
        agent_commands=None,
    )
    result2 = ValidationResult()
    GraphValidator._check_sandbox_agent_config({"nodes": [movable], "edges": []}, result2)
    assert "GIT_CONTENT_REF_UNPINNED" in _codes(result2)


def test_sandbox_inline_content_mentioning_git_plus_is_untouched():
    """Inline content that merely mentions the ref form is not treated as a ref."""
    node = _sandbox_node(agent_prompt="Use git+<repo>#<path> for git-sourced prompts")
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config({"nodes": [node], "edges": []}, result)
    assert not _git_content_codes(result)


def test_sandbox_mixed_list_git_content_ref_rejected():
    """A git content ref must be the WHOLE agent_commands field (M1).

    The renderer substitutes whole joined fields, so a ref sitting among
    several commands would dispatch the raw ref literal to the shell (or, when
    ref-first, swallow the join operator into the ref path) — rejected at save
    in either list position.
    """
    ref = f"git+{_GIT_REPO}@{_GIT_SHA}#drivers/run.py"

    ref_second = _sandbox_node(agent_commands=["cd /workspace", ref])
    result = ValidationResult()
    GraphValidator._check_sandbox_agent_config({"nodes": [ref_second], "edges": []}, result)
    assert "GIT_CONTENT_REF_NOT_WHOLE_FIELD" in _git_content_codes(result)
    assert not result.is_valid

    ref_first = _sandbox_node(agent_commands=[ref, "cd /workspace"])
    result2 = ValidationResult()
    GraphValidator._check_sandbox_agent_config({"nodes": [ref_first], "edges": []}, result2)
    assert "GIT_CONTENT_REF_NOT_WHOLE_FIELD" in _git_content_codes(result2)
    assert not result2.is_valid
