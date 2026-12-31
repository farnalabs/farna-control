"""ADR 037 rev 2 — product-side ``model_class`` resolution for sandbox_agent nodes.

**EXPERIMENTAL** (FAR-1743 / FAR-892 slice A): the ``model_class`` node field,
the ``{{ model }}`` template variable, and the ``_resolved_model`` /
``_model_origin`` snapshot metadata are all experimental until slice B's
canary + migration sweep proves them out; every surface may change before it
is de-experimentalised.

A ``sandbox_agent`` node may declare an optional ``model_class`` — the name of
a registry **class** (a capability contract such as ``planner`` / ``builder`` /
``reviewer``), NOT a credential-bearing Model Backend entity (D1). This module
owns the product-side resolution seam (the registry file is devtools-owned; the
lookup is product-owned — the same split as ``connector_type``):

* :func:`resolve_graph_model_classes` runs **at snapshot mint** (the per-run
  seam that already bakes prompt/backend/guardrail pins) and bakes
  ``_resolved_model`` (the concrete model id) + ``_model_origin`` (which
  precedence rung supplied it) into each **consumable** node's metadata, so
  every later render replays the SNAPSHOT, never the live registry. It also
  bakes the SNAP-03 served-identity record: the requested class
  (``_model_requested_class``), its concrete served identity
  (``_model_served_identity``) and its served origin
  (``_model_served_origin`` — ``gateway_served_class`` when the gateway serves
  the class directly, or ``declared_fallback`` when the gateway does not serve
  it and the class declares a fallback), which the run binding snapshot builder
  records with provenance. A node is consumable when it declares
  ``model_class`` OR its ``agent_commands`` / ``agent_prompt`` reference
  ``{{ model }}`` (:func:`node_references_model_var`) — a node that can never
  legally consume the value gets NO bake, so the registry's *intent* is never
  recorded as the model that ran (no prediction presented as an observation).
* :func:`effective_model_template_value` is the **render-side** read: the
  top-level ``{{ model }}`` template variable, with the run's frozen
  ``_run_overrides.model`` folded in pre-dispatch (run override wins over the
  baked value). It never consults the registry and never mutates ``input``.
* :func:`model_var_registry_coverage` is the **validation-side** read: whether
  the registry rungs (pipeline map / ``pipelines_default``) cover a given
  pipeline/node, so the GraphValidator can ACCEPT ``{{ model }}`` on a
  registry-covered node that declares no ``model_class``.

**Fail closed (D3).** On resolution failure — unknown class, missing registry,
unreadable or corrupt JSON — :class:`ModelClassResolutionError` rejects the
operation before dispatch (no sandbox, zero cost). SNAP-03: a class the gateway
does not serve and that declares no fallback raises the named
:class:`ModelClassNotServedError` carrying ``model_endpoint.model_class_not_served``;
the ONLY soft path is a fallback the class itself declares in the registry
(``classes.<name>.fallback``), which records a distinct ``declared_fallback``
origin, and the resolver never invents an undeclared default or substitutes
another class's model.

Precedence (ADR 037 rev 2)::

    _run_overrides.model        (variant/run-time override — folded in at RENDER)
           ↓ absent
    model_class on node         → _model_origin: node_model_class
           ↓ absent
    registry pipeline/node map  → _model_origin: registry_pipeline_map
           ↓ absent
    registry pipeline default   → _model_origin: registry_pipeline_default

The registry rungs (3/4) engage only for a node that can CONSUME the value —
one that declares ``model_class`` or references ``{{ model }}``. Resolution
still runs (and still fails closed, D3) for every covered node, but the bake
is gated: a covered node that never references ``{{ model }}`` receives no
``_resolved_model`` / ``_model_origin``.

The org-level default rung from rev 1 is deliberately dropped (no speculative
configuration). Registry rungs only apply when a registry is *configured*
(``MODEL_CLASS_REGISTRY_PATH``); with no registry and no ``model_class``
anywhere, resolution is a no-op so every existing pipeline keeps working
unchanged.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from fastapi import HTTPException, status

from farna.model_class_resolution import (
    MODEL_CLASS_NOT_SERVED_ERROR_CODE,
    MODEL_REQUESTED_CLASS_METADATA_KEY,
    MODEL_SERVED_IDENTITY_METADATA_KEY,
    MODEL_SERVED_ORIGIN_METADATA_KEY,
    GatewayModelClassNotServedError,
    ModelClassGatewayDeclaration,
    ModelClassResolution,
    resolve_model_class,
)

# `_model_origin` rung vocabulary (ADR 037 rev 2). The run-override rung never
# lands on the snapshot (it is folded in at render from the run's own frozen
# `_run_overrides`); it is named here so the vocabulary has one home.
MODEL_ORIGIN_RUN_OVERRIDE = "run_override"
MODEL_ORIGIN_NODE_MODEL_CLASS = "node_model_class"
MODEL_ORIGIN_REGISTRY_PIPELINE_MAP = "registry_pipeline_map"
MODEL_ORIGIN_REGISTRY_PIPELINE_DEFAULT = "registry_pipeline_default"


class ModelClassResolutionError(HTTPException):
    """Fail-closed rejection when a ``model_class`` cannot be resolved (D3).

    A 422 so every run-creation surface answers with a clear, structured error
    naming the node and the failure reason instead of an opaque 500: REST
    routes surface it through the normal ``StarletteHTTPException`` handler,
    the MCP tool classifier renders 4xx as the branchable ``validation_failed``
    code, and a background (cron/trigger) caller fails the job loudly with the
    same message. Subclassing ``HTTPException`` is what lets ONE exception type
    serve all three seams without per-route mapping — a domain exception would
    need handlers in every run-creation route (the sizing this ticket avoids).

    Raised from snapshot mint, so the run row is never created — the refusal
    is pre-dispatch, zero sandbox cost, zero model cost.
    """

    error_code = "model_class.resolution_failed"

    def __init__(self, detail: str) -> None:
        super().__init__(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)


class ModelClassNotServedError(ModelClassResolutionError):
    """The ONE canonical named fail-closed refusal: gateway does not serve the class.

    Subclasses :class:`ModelClassResolutionError` so every existing handler and
    422 mapping keeps catching it unchanged; the distinct spelling carries the
    named ``model_endpoint.model_class_not_served`` error code for callers that
    branch on the refusal cause. No silent substitution occurs.

    The gateway-level leaf raised by ``resolve_model_class`` is
    ``GatewayModelClassNotServedError`` and is wrapped into this canonical
    class before leaving this module, so handlers import only this name.
    """

    error_code = MODEL_CLASS_NOT_SERVED_ERROR_CODE


# FAR-1743 / ADR 037 rev 2: the top-level `{{ model }}` template variable.
# Segment 1 finds Jinja expression/statement blocks; token 2 matches `model`
# as a STANDALONE identifier — `input.model` / `run_context...model` /
# `parameter.model` are preceded by `.` and `mymodel` / `model_x` are bound by
# the word-char lookarounds, so only the dedicated resolution channel matches.
# (Shared with the GraphValidator's save/run check — one matcher, one meaning.)
_MODEL_TEMPLATE_SEGMENT_RE = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.DOTALL)
_MODEL_TEMPLATE_TOKEN_RE = re.compile(r"(?<![\w.])model(?![\w])")


def node_references_model_var(node: dict[str, Any]) -> bool:
    """True when the node's ``agent_commands`` / ``agent_prompt`` reference ``{{ model }}``.

    This is the render-side consumption test: a node that references the
    top-level ``model`` variable (in an expression or a statement block) is a
    node that CAN consume a baked ``_resolved_model``. Qualified references
    (``input.model`` etc.) are different, pre-existing sources and do not
    match. Only llm-mode commands/prompt are ever rendered — script mode runs
    verbatim — but the mode gate belongs to the caller (the validator checks
    it; the mint bake gate treats a reference as consumption regardless).
    """
    texts: list[str] = []
    commands = node.get("agent_commands")
    if isinstance(commands, list):
        texts.extend(str(c) for c in commands)
    elif isinstance(commands, str):
        texts.append(commands)
    prompt = node.get("agent_prompt")
    if isinstance(prompt, str):
        texts.append(prompt)
    for text in texts:
        for segment in _MODEL_TEMPLATE_SEGMENT_RE.findall(text):
            if _MODEL_TEMPLATE_TOKEN_RE.search(segment):
                return True
    return False


def _read_registry(registry_path: str | None) -> dict[str, Any]:
    """Load and structurally validate the model-management registry JSON.

    Fail closed (D3) on every failure mode: path not configured, file missing
    or unreadable, malformed JSON, or a non-object / malformed top-level
    section. Only the sections this resolver reads are structurally validated
    (``classes`` and ``pipelines`` must be objects when present); a bad entry
    inside them is caught by the lookups below with a node-naming message.
    """
    if not registry_path:
        raise ModelClassResolutionError("model_class resolution requires a model-class registry, but no registry path is configured (set MODEL_CLASS_REGISTRY_PATH to a model-management.json file)")
    path = Path(registry_path)
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ModelClassResolutionError(f"model-class registry '{registry_path}' is unreadable ({type(exc).__name__}: {exc}) — run refused pre-dispatch (ADR 037 D3)") from exc
    if not isinstance(data, dict):
        raise ModelClassResolutionError(f"model-class registry '{registry_path}' is corrupt: top level is not a JSON object")
    for section in ("classes", "pipelines"):
        value = data.get(section)
        if value is not None and not isinstance(value, dict):
            raise ModelClassResolutionError(f"model-class registry '{registry_path}' is corrupt: '{section}' is not a JSON object")
    return data


def gateway_declaration_from_registry(
    registry: dict[str, Any],
    *,
    identifier: str = "model-class-registry",
) -> ModelClassGatewayDeclaration:
    """Build the gateway's served-class declaration from a model-class registry.

    A class entry with a non-empty ``model`` is a class the gateway serves
    directly (its concrete served identity). An entry with a non-empty
    ``fallback`` declares a fallback identity for that class. Malformed class
    entries are omitted here — resolution of such a class is refused closed by
    :func:`_resolve_model_class_for_node` with a node-naming error.
    """
    classes = registry.get("classes") or {}
    served_classes: dict[str, str] = {}
    declared_fallbacks: dict[str, str] = {}
    for raw_name, raw_entry in classes.items():
        if not isinstance(raw_name, str) or not raw_name.strip() or not isinstance(raw_entry, dict):
            continue
        class_name = raw_name.strip()
        model = raw_entry.get("model")
        if isinstance(model, str) and model.strip():
            served_classes[class_name] = model.strip()
        fallback = raw_entry.get("fallback")
        if isinstance(fallback, str) and fallback.strip():
            declared_fallbacks[class_name] = fallback.strip()
    return ModelClassGatewayDeclaration(
        identifier=identifier,
        served_classes=served_classes,
        declared_fallbacks=declared_fallbacks,
    )


def _resolve_model_class_for_node(
    gateway: ModelClassGatewayDeclaration,
    registry: dict[str, Any],
    class_name: str,
    node_id: Any,
    *,
    endpoint: str,
) -> ModelClassResolution:
    """Resolve one node's requested class against the gateway declaration.

    SNAP-03: a served class resolves to its concrete served identity; a class
    the gateway does not serve proceeds only through a declared fallback; an
    unserved class with no declared fallback raises the named fail-closed
    error, naming the node, requested class and gateway endpoint. The error
    subclasses :class:`ModelClassResolutionError` so existing 422 handling is
    unchanged.
    """
    try:
        return resolve_model_class(gateway, class_name, endpoint=endpoint)
    except GatewayModelClassNotServedError as exc:
        classes = registry.get("classes") or {}
        entry = classes.get(class_name)
        if not isinstance(entry, dict):
            known = ", ".join(sorted(str(k) for k in classes)) or "<none>"
            detail = f"sandbox_agent node '{node_id}' declares model_class '{class_name}' which model endpoint gateway '{endpoint}' does not serve (known classes: {known}) — run refused pre-dispatch with no substitution ({exc.error_code})"
        else:
            detail = f"sandbox_agent node '{node_id}': model endpoint gateway '{endpoint}' does not serve model class '{class_name}' and the class declares no 'fallback' — run refused pre-dispatch with no substitution ({exc.error_code})"
        raise ModelClassNotServedError(detail) from exc


def _model_for_class(registry: dict[str, Any], class_name: str, node_id: Any) -> str:
    """Resolve a registry class to its concrete served model id.

    Adapter over :func:`_resolve_model_class_for_node` for callers that only
    need the served identity (the agent-version publish seam). Served classes,
    declared fallbacks, and fail-closed unknown/incomplete entries share one
    resolution path.
    """
    gateway = gateway_declaration_from_registry(registry)
    resolution = _resolve_model_class_for_node(
        gateway,
        registry,
        class_name,
        node_id,
        endpoint=gateway.identifier,
    )
    return resolution.served_identity


def _clean_class_name(value: Any, error_detail: str) -> str:
    """Return a stripped, non-empty class name, or fail closed (D3).

    The one place the "a class name must be a non-empty string" rule is
    enforced, so every registry rung shares it: a bare string entry, a
    per-node override, a pipeline ``default`` and a declared node
    ``model_class`` all pass through here.
    """
    if isinstance(value, str) and value.strip():
        return value.strip()
    raise ModelClassResolutionError(error_detail)


def _pipeline_map_class(registry: dict[str, Any], pipeline_name: str, node_id: Any) -> str | None:
    """Rung 3 — the registry ``pipelines`` map entry for this pipeline/node.

    The entry is either a bare class string (applies to every node in the
    pipeline) or an object with an optional per-``nodes`` (node-id keyed)
    override and a ``default``. Returns ``None`` when the pipeline is not
    mapped; a mapped-but-malformed entry fails closed.
    """
    entry = (registry.get("pipelines") or {}).get(pipeline_name)
    if entry is None:
        return None
    if isinstance(entry, str):
        return _clean_class_name(
            entry,
            f"model-class registry pipelines entry for '{pipeline_name}' is an empty class name — run refused pre-dispatch (ADR 037 D3)",
        )
    if not isinstance(entry, dict):
        raise ModelClassResolutionError(f"model-class registry pipelines entry for '{pipeline_name}' is malformed ({type(entry).__name__}) — run refused pre-dispatch (ADR 037 D3)")
    nodes_map = entry.get("nodes")
    if nodes_map is not None:
        if not isinstance(nodes_map, dict):
            raise ModelClassResolutionError(f"model-class registry pipelines entry for '{pipeline_name}' has a malformed 'nodes' map — run refused pre-dispatch (ADR 037 D3)")
        hit = nodes_map.get(str(node_id))
        if hit is not None:
            return _clean_class_name(
                hit,
                f"model-class registry per-node class for pipeline '{pipeline_name}' node '{node_id}' is malformed — run refused pre-dispatch (ADR 037 D3)",
            )
    default = entry.get("default")
    if default is None:
        return None
    return _clean_class_name(
        default,
        f"model-class registry pipelines entry for '{pipeline_name}' has a malformed 'default' — run refused pre-dispatch (ADR 037 D3)",
    )


def model_var_registry_coverage(
    pipeline_name: str | None,
    node_id: Any,
    *,
    registry_path: str | None,
) -> bool | None:
    """Validation-side coverage read: do the registry rungs (3/4) cover this pipeline/node?

    Tri-state, because the surfaces that ask have different facts available:

    * ``True`` — the pipeline map resolves a class for this node, or a valid
      ``pipelines_default`` covers every pipeline (a mapped-but-malformed entry
      also counts: mint refuses such a run closed under D3, so the reference
      can never silently render blank).
    * ``False`` — the rungs definitely do not engage (no registry configured,
      the pipeline is on ``excluded_pipelines``, or neither map nor default
      supplies a class). This is the "stray ``{{ model }}``" case the
      GraphValidator rejects.
    * ``None`` — coverage cannot be determined here: the pipeline name is
      unknown (the ``pipelines`` map is name-keyed) or the configured registry
      is unreadable/corrupt (mint fails the run closed under D3 either way).

    This is a SAVE-time fact check against the LIVE registry (the run-time
    surface trusts only the snapshot's bake — mint is the only resolution
    seam). Callers decide what ``None`` means for their surface.
    """
    if not registry_path:
        return False
    try:
        registry = _read_registry(registry_path)
    except ModelClassResolutionError:
        # A configured-but-broken registry refuses every run pre-dispatch at
        # mint (D3) — coverage is unknowable here, never silently blank.
        return None
    if pipeline_name is None:
        default = registry.get("pipelines_default")
        if isinstance(default, str) and default.strip():
            # `pipelines_default` is name-independent — it covers every
            # non-excluded pipeline; without the name the exclusion list
            # cannot be consulted, which only narrows coverage further.
            return True
        return None
    excluded = {str(name) for name in (registry.get("excluded_pipelines") or [])}
    if pipeline_name in excluded:
        return False
    try:
        mapped = _pipeline_map_class(registry, pipeline_name, node_id)
    except ModelClassResolutionError:
        # Malformed entry for THIS pipeline: mint refuses the run closed (D3).
        return True
    if mapped is not None:
        return True
    default = registry.get("pipelines_default")
    # A valid default covers every pipeline; a malformed one does NOT fail
    # closed at mint (no entry means no refusal) — so it is not coverage.
    return bool(isinstance(default, str) and default.strip())


def _load_mint_registry(sandbox_nodes: list[dict[str, Any]], registry_path: str | None) -> dict[str, Any]:
    """Read the registry for mint, attributing a read failure to the opting-in node.

    D3: the refusal must name the NODE where one demanded the registry. When no
    node opted in (a configured-but-broken registry consulted only for the
    pipeline map/default rungs) the failure is attributed to the pipeline
    instead — there is no node to name.
    """
    try:
        return _read_registry(registry_path)
    except ModelClassResolutionError as exc:
        opt_in = next((n for n in sandbox_nodes if n.get("model_class")), None)
        if opt_in is None:
            raise
        raise ModelClassResolutionError(f"sandbox_agent node '{opt_in.get('id')}' declares model_class {opt_in.get('model_class')!r} but resolution failed: {exc.detail}") from exc


def _classify_node(
    registry: dict[str, Any],
    node: dict[str, Any],
    pipeline_name: str,
    pipeline_excluded: bool,
) -> tuple[str, str] | None:
    """Resolve the ``(class_name, origin)`` pair a node's precedence rung supplies.

    Returns ``None`` when no rung applies: the node declares no ``model_class``
    and is either in an excluded pipeline or covered by no map/default entry.
    A declared ``model_class`` always wins and is validated here; the registry
    rungs are gated by ``pipeline_excluded`` (an explicit per-node
    ``model_class`` still wins inside an excluded pipeline).
    """
    declared = node.get("model_class")
    if declared is not None:
        return (
            _clean_class_name(
                declared,
                f"sandbox_agent node '{node.get('id')}' declares a malformed model_class {declared!r} — run refused pre-dispatch (ADR 037 D3)",
            ),
            MODEL_ORIGIN_NODE_MODEL_CLASS,
        )
    if pipeline_excluded:
        # The registry's own "do not auto-classify" list gates only the
        # registry rungs — an explicit per-node model_class still wins.
        return None
    mapped = _pipeline_map_class(registry, pipeline_name, node.get("id"))
    if mapped is not None:
        return mapped, MODEL_ORIGIN_REGISTRY_PIPELINE_MAP
    default = registry.get("pipelines_default")
    if not isinstance(default, str) or not default.strip():
        return None
    return default.strip(), MODEL_ORIGIN_REGISTRY_PIPELINE_DEFAULT


def resolve_graph_model_classes(
    nodes: list[dict[str, Any]],
    *,
    pipeline_name: str,
    registry_path: str | None,
) -> None:
    """Resolve ``model_class`` for every sandbox_agent node and bake the result.

    Called at snapshot mint. Mutates each **consumable** participating node in
    place:

    * ``_resolved_model`` — the concrete model id to dispatch;
    * ``_model_origin`` — the precedence rung that supplied the class (one of
      ``node_model_class`` / ``registry_pipeline_map`` /
      ``registry_pipeline_default``);
    * ``_model_requested_class`` — the requested capability class;
    * ``_model_served_identity`` — the concrete identity resolved for that
      class at mint (equal to the dispatched model);
    * ``_model_served_origin`` — the served-resolution origin:
      ``gateway_served_class`` when the gateway serves the class directly, or
      ``declared_fallback`` when the gateway does not serve it and the class
      declares a fallback (SNAP-03).

    A node is consumable when it declares ``model_class`` or its
    ``agent_commands`` / ``agent_prompt`` reference ``{{ model }}``
    (:func:`node_references_model_var`). A covered node that can never
    legally consume the value gets NO bake — the registry's intent must
    never be recorded as the model that ran. Resolution itself is NOT
    gated: the selected class is still resolved (and still fails closed, D3)
    so a broken registry entry is refused exactly as before; only the write
    of the two metadata keys is gated.

    Resolution engages only when there is something to resolve: a node declares
    ``model_class`` (registry required — fail closed if absent/unreadable), or
    a registry path is configured (its pipeline map / default rungs apply to
    every sandbox node — a configured-but-broken registry fails closed, D3).
    With neither, this is a no-op so existing literal-only pipelines keep
    working unchanged.

    Raises:
        ModelClassNotServedError: the gateway does not serve the requested class
            and the class declares no fallback — named error carrying
            ``model_endpoint.model_class_not_served``.
        ModelClassResolutionError: missing/unreadable/corrupt registry or a
            malformed class declaration — always naming the node where one is
            attributable.
    """
    sandbox_nodes = [n for n in nodes if isinstance(n, dict) and n.get("node_type") == "sandbox_agent"]
    if not sandbox_nodes:
        return
    opted_in = any(n.get("model_class") for n in sandbox_nodes)
    if not opted_in and not registry_path:
        # No first-class reference anywhere and no configured registry: the
        # registry rungs are unavailable, not failed — nothing participates.
        return

    registry = _load_mint_registry(sandbox_nodes, registry_path)

    excluded = {str(name) for name in (registry.get("excluded_pipelines") or [])}
    pipeline_excluded = pipeline_name in excluded
    gateway_identifier = str(registry_path)
    gateway = gateway_declaration_from_registry(registry, identifier=gateway_identifier)

    for node in sandbox_nodes:
        classified = _classify_node(registry, node, pipeline_name, pipeline_excluded)
        if classified is None:
            continue
        class_name, origin = classified
        resolution = _resolve_model_class_for_node(
            gateway,
            registry,
            class_name,
            node.get("id"),
            endpoint=gateway_identifier,
        )
        if not node.get("model_class") and not node_references_model_var(node):
            # Bake gate (FAR-1743 fix): the node can never legally consume
            # `{{ model }}`, so recording `_resolved_model` / `_model_origin`
            # would present the registry's prediction as the model that ran.
            # Resolution was computed (and may have failed closed, D3) on
            # purpose — only the WRITE is gated.
            continue
        node["_resolved_model"] = resolution.served_identity
        node["_model_origin"] = origin
        node[MODEL_REQUESTED_CLASS_METADATA_KEY] = resolution.requested_class
        node[MODEL_SERVED_IDENTITY_METADATA_KEY] = resolution.served_identity
        node[MODEL_SERVED_ORIGIN_METADATA_KEY] = resolution.origin


def effective_model_template_value(node_def: dict[str, Any], run_context: dict[str, Any]) -> str | None:
    """The value for the top-level ``{{ model }}`` template variable at render.

    Precedence: the run's frozen ``_run_overrides.model`` (a literal model id
    set by the variant/A-B system, folded in pre-dispatch — run override wins)
    over the snapshot-baked ``_resolved_model``. Returns ``None`` when neither
    exists, in which case the render site decides (an opted-in node without a
    value fails closed; a node that never opted in simply has no variable).

    Reads the FULL ``run_context``, never the ``context_scope``-filtered view:
    the fold-in is a product mechanism, not a user template key. Never consults
    the registry — replay reads the SNAPSHOT's baked value, so a later registry
    edit cannot change what an already-minted run uses. Never mutates
    ``input``: ``{{ model }}`` is the dedicated resolution channel (caller
    input keeps its own meaning).
    """
    overrides = run_context.get("_run_overrides") if isinstance(run_context, dict) else None
    if isinstance(overrides, dict):
        raw = overrides.get("model")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    baked = node_def.get("_resolved_model") if isinstance(node_def, dict) else None
    if isinstance(baked, str) and baked.strip():
        return baked.strip()
    return None
