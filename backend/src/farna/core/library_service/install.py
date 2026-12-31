"""Collection install service — adapter over materialize_import (FAR-762).

Resolves version-pinned collection manifests into runnable org entities by
driving the existing ``materialize_import`` engine.  Each pin resolves to a
``LibraryPrimitive`` row visible to the org, then the multi-entity definition
dict is built and handed to ``materialize_import`` which handles dependency
ordering, entity creation, and all-or-nothing rollback.

After materialization succeeds: stamps ``collection_install_id`` on every
created entity (schemas, agents, pipelines), populates
``collection_install_entity`` child rows, and creates the ``CollectionInstall``
record with ``status=installed``.

Two public entry points share that one materialisation body:

- :func:`install_collection` installs a published ``library_collection``
  primitive and raises when it is already installed.
- :func:`install_library_item` installs a single installable primitive
  (``library_collection``, ``pipeline_template`` or a legacy ``workflow``) and
  is idempotent on the installed version — the onboarding wizard's path to a
  real, materialised pipeline graph (FAR-2838).

Runnability is computed on read (pure function, not stored) — see
``runnability.py``.
"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from farna.auth.permissions import SECRET_USE_PERMISSION, PermissionDenied, resolve_required
from farna.core.connector_refs import connector_ref_type_id
from farna.core.library.risk_tiered_review import (
    INSTALL_CONFIG_KEY,
    TierBackendMapping,
    build_install_tier_backend_mapping,
    entry_declares_tier_backend_mapping,
)
from farna.core.library_service import get_primitive, get_primitive_by_slug
from farna.core.library_service._seed_data import _BUILTIN_BY_SLUG, BUILTIN_ORG_ID
from farna.core.licence_gate.baseline import BaselineError, capture_baseline
from farna.core.licence_gate.content import entry_declares_licence_gate_baseline
from farna.core.licence_gate.policy import LicencePolicy, default_policy
from farna.core.licence_gate.scanner import collect_dependencies
from farna.core.licence_gate.verdict import Finding, evaluate
from farna.core.secret_use import SecretUseActor
from farna.core.team_visibility import install_visible_to_viewer
from farna.core.wire_keys import CONFIG_JSON_KEY, OBSERVABILITY_ALERT, TRIGGER_TYPE_KEY, WEBHOOK
from farna.core.workflow_import_export import (
    BUNDLE_FORMAT_VERSION,
    _non_executable_bundle_agent_binding_message,
    materialize_import,
    resolve_connector_type,
)
from farna.db.models.agent import Agent
from farna.db.models.agent_version import AgentVersion
from farna.db.models.check import CHECK_TYPE_VALUES, Check
from farna.db.models.collection_install import CollectionInstall, CollectionInstallEntity
from farna.db.models.library_primitive import LibraryPrimitive
from farna.db.models.organisation import Organisation
from farna.db.models.schema import Schema, SchemaVersion
from farna.db.models.trigger import Trigger
from farna.db.rls import set_rls_org

__all__ = [
    "CollectionInstallBatchItem",
    "CollectionInstallResult",
    "InstallTierBackendMappingNotFoundError",
    "LibraryItemInstallResult",
    "TierBackendMappingNotApplicableError",
    "TriggerInstallOptions",
    "agent_entity_fingerprint",
    "check_pin_definition",
    "check_pin_name",
    "collect_trigger_declarations",
    "compute_entity_fingerprint",
    "create_check_from_pin",
    "install_collection",
    "install_collection_batch",
    "install_library_item",
    "set_install_tier_backend_mapping",
    "snapshot_entity_fingerprints",
    "template_declares_triggers",
]

logger = logging.getLogger(__name__)

# Deterministic order in which a slug-only manifest pin is tried against the
# library_service resolver's primitive-type namespaces (ADR 032 §4). Manifest
# pins reference primitives by slug alone, but slugs are unique only WITHIN a
# primitive type — the same slug may exist as a schema AND an agent. A pin is
# resolved by trying each namespace in this fixed order and taking the FIRST
# type whose namespace contains the slug; a version mismatch on a hit fails
# loudly rather than falling through to a later type.
#
# FAR-2971: ``check`` is last. An check is a non-entry definition and a slug
# collision with an installable entity would otherwise shadow the entity; the
# pinned check's content is materialised separately (it needs the installed
# pipeline id), so it never participates in bundle assembly.
_PIN_TYPE_ORDER: tuple[str, ...] = ("schema", "agent", "workflow", "pipeline_template", "check")

# Sources whose primitives are visible to EVERY organisation via the
# library_service resolver (ADR 032 §4): built-in primitives come from the
# in-code registry, which lives outside the installing org's RLS slice.
# Only built-ins qualify: nothing sourced from outside the org may be
# resolvable as a visible-everywhere primitive.
_VISIBLE_EVERYWHERE_SOURCES = frozenset({"farna_control"})

# Primitive types ``install_library_item`` knows how to materialise into a
# runnable pipeline. ``library_collection`` walks its manifest pins,
# ``pipeline_template`` carries its own embedded agents/graph, and the legacy
# ``workflow`` content is ``{nodes: [{id, agent}], edges: [], entry}`` — the
# shape the in-code built-ins (e.g. "Simplest Workflow") still use.
_INSTALLABLE_PRIMITIVE_TYPES: tuple[str, ...] = ("library_collection", "pipeline_template", "workflow")

# Live graph-node fields a library template may declare that template
# materialisation copies VERBATIM onto the installed pipeline node.
#
# Three live fields are synthesised/remapped rather than copied: ``id`` and
# ``output_schema_id`` are regenerated per install, and ``agent_id`` is bound
# from the template's ``agent_index`` (a template binds agents by position,
# never by an instance-scoped id). ``policy_gate`` IS carried into the bundle so
# the shared import engine strips it with its recorded warning (FAR-1666: checks
# and gates are not cloned). Adding a field to the live graph model means adding
# it here — the coverage guard test
# (tests/unit/core/library_service/test_install_coverage.py) fails otherwise.
TEMPLATE_GRAPH_NODE_FIELDS: frozenset[str] = frozenset(
    {
        "node_type",
        "position",
        "connector_binding",
        "input_schema_pin",
        "output_schema_pin",
        "output_schema_json",
        # A template may declare a node-level INPUT contract. The import engine
        # reads a node's ``input_schema_json`` from the installed
        # ``graph_nodes_json`` (the classifier's ``changed_paths`` requirement is
        # carried here, because an embedded agent's dict ``input_schema`` is not
        # persisted), so it must be copied verbatim like ``output_schema_json``.
        "input_schema_json",
        "capability_scope",
        "label",
        "role",
        "autonomy_recommendation",
        "idempotent",
        "composite_ref",
        "composite_parameter_values",
        "composite_input_mapping",
        "composite_output_mapping",
        "environment_profile_id",
        "agent_version_id",
        "parameter_set_id",
        "parameter_overrides",
        "template_id",
        "mode",
        "agent_commands",
        "commands_concatenation_string",
        "agent_prompt",
        "script_command",
        "model_class",
        "egress_policy",
        "egress_allowlist",
        "resource_limits",
        "read_only",
        "git_credentials",
        "wallclock_budget_seconds",
        "delivery_sentinel",
        "single_pr_per_run",
        "env_vars",
        "context_files",
        "timeout_seconds",
        "schema_profile",
        "description",
        "stall_timeout_seconds",
        "enable_heartbeat",
        "watch_log_path",
        "stdout_percentage_delta",
        "watch_globs",
        "router_config",
        "hitl_config",
        # FAR-2935: licence_gate run-input key config (a live node field).
        "manifest_input_key",
        "licence_inventory_input_key",
        # Kept in the bundle so materialize_import strips it with its existing
        # FAR-1666 warning/audit semantics; template install must not drop the
        # declaration silently before the shared importer sees it.
        "policy_gate",
        "fan_out",
        "collect",
        "aggregate",
        "join_partial_policy",
        "inputs",
        "outputs",
        "stdout_retention_mode",
        "stdout_max_bytes",
        "workspace_inputs",
        "await_completion",
        "wait_timeout",
    }
)

# Live graph-edge fields copied verbatim onto the installed pipeline edge.
TEMPLATE_GRAPH_EDGE_FIELDS: frozenset[str] = frozenset(
    {
        "edge_type",
        "condition_expression",
        "hitl_review_config",
        "retry",
        "on_failure_target",
        "source_port",
        "target_port",
    }
)

# Trigger types a library entry may ship. This is the SAME closed vocabulary the
# ``ck_triggers_type`` DB CHECK enforces; a declaration naming anything else is
# refused before any write so an install can never smuggle an unpersistable row.
_KNOWN_TRIGGER_TYPES: frozenset[str] = frozenset(
    {"manual", WEBHOOK, "cron", "polling", "agent_signal", "ongoing", "slack_app_mention", OBSERVABILITY_ALERT},
)

# Guidance for routes that build a pipeline DIRECTLY from a template, bypassing
# the library INSTALL path (which now materialises declared triggers). Those
# routes create no Trigger rows, so a declared trigger would be silently lost;
# they refuse instead, pointing the operator at the install path.
TRIGGERS_UNSUPPORTED_MESSAGE = "this path does not create triggers; install the template from the library (which materialises its triggers) instead"


def copy_template_node_fields(node: dict[str, Any]) -> dict[str, Any]:
    """Return the live graph-node fields a template node declares, verbatim.

    Identity and schema references are omitted (the caller sets them). A
    ``policy_gate`` block is carried so the shared import engine strips it with
    its own warning/audit (FAR-1666). A new live graph field must be added to
    :data:`TEMPLATE_GRAPH_NODE_FIELDS`, or the coverage guard test fails.
    """
    return {key: copy.deepcopy(value) for key, value in node.items() if key in TEMPLATE_GRAPH_NODE_FIELDS}


def copy_template_edge_fields(edge: dict[str, Any]) -> dict[str, Any]:
    """Return the live graph-edge fields a template edge declares, verbatim."""
    return {key: copy.deepcopy(value) for key, value in edge.items() if key in TEMPLATE_GRAPH_EDGE_FIELDS}


#: Router-rule / HITL-config keys whose value is a node id.
_ROUTER_REFERENCE_KEYS: tuple[str, ...] = ("target", "target_port")
_HITL_REFERENCE_KEYS: tuple[str, ...] = ("reject_target", "correction_target")


def _remap_reference_keys(config: dict[str, Any], keys: tuple[str, ...], node_id_map: dict[str, str]) -> None:
    """Remap the node-id references held under *keys* of *config*, in place.

    A value that is not a known template node id is left unchanged.
    """
    for key in keys:
        reference = config.get(key)
        if isinstance(reference, str) and reference in node_id_map:
            config[key] = node_id_map[reference]


def _remap_router_rule_references(router_config: dict[str, Any], node_id_map: dict[str, str]) -> None:
    """Remap every Router rule's ``target``/``target_port`` in place.

    A non-list ``rules`` block or a non-dict rule is left untouched rather than
    guessed at.
    """
    rules = router_config.get("rules")
    if not isinstance(rules, list):
        return
    for rule in rules:
        if isinstance(rule, dict):
            _remap_reference_keys(rule, _ROUTER_REFERENCE_KEYS, node_id_map)


def remap_template_node_references(node: dict[str, Any], node_id_map: dict[str, str]) -> None:
    """Remap node-id references inside a copied node's Router/HITL config.

    A template names *other* nodes inside its nested config: a Router rule's
    ``target``/``target_port`` and a HITL config's ``reject_target``/
    ``correction_target`` are node ids. Materialisation regenerates every node
    id, so a verbatim copy would leave those references dangling at the
    template's pre-remap ids — and the pipeline engine uses them directly as
    LangGraph node names (``make_router_node_fn`` / HITL kick-back), so a
    dangling id routes to a nonexistent node.

    ``node`` is mutated in place. Values that are not a known template node id
    are left unchanged, exactly as edge endpoints are. Non-dict/non-list config
    shapes are left untouched rather than guessed at.
    """
    router_config = node.get("router_config")
    if isinstance(router_config, dict):
        _remap_router_rule_references(router_config, node_id_map)
    hitl_config = node.get("hitl_config")
    if isinstance(hitl_config, dict):
        _remap_reference_keys(hitl_config, _HITL_REFERENCE_KEYS, node_id_map)


def template_declares_triggers(content: dict[str, Any]) -> bool:
    """True when a template/workflow declares any non-empty trigger configuration.

    A library entry MAY ship triggers (FAR-2931): the install path materialises
    them against the installed pipeline. This predicate is the detector used to
    find and collect those declarations (see :func:`collect_trigger_declarations`).
    Any truthy value counts — a malformed declaration is still detected here and
    then refused by the collector, never dropped quietly.

    Checked on the content itself AND on the containers a ``workflow`` nests a
    graph under: a workflow whose content is an export bundle carries its
    triggers under ``content["bundle"]`` (and an inner ``pipeline`` section), so
    a top-level-only check would miss those.
    """
    if not isinstance(content, dict):
        return False
    if content.get("triggers"):
        return True
    for key in _TRIGGER_CONTAINER_KEYS:
        nested = content.get(key)
        if isinstance(nested, dict) and template_declares_triggers(nested):
            return True
    return False


# The content keys a ``workflow`` nests its exported graph under (a v1 export
# bundle is ``{"bundle": {"pipeline": {...}, ...}}``). A trigger declaration
# inside either is the same declaration as a top-level one.
_TRIGGER_CONTAINER_KEYS: tuple[str, ...] = ("bundle", "pipeline")


def _trigger_declarations_in_value(value: Any, *, owner: str) -> list[dict[str, Any]]:
    """Return a trigger declaration list, refusing a malformed shape loudly.

    A present-but-non-list ``triggers`` value (for example a bare dict) is a
    malformed declaration: it must refuse the install rather than being silently
    ignored, so an entry cannot ship a trigger that never materialises.
    """
    if not value:
        return []
    if not isinstance(value, list) or not all(isinstance(decl, dict) for decl in value):
        raise CollectionInstallError(f"'{owner}' declares triggers in a malformed shape; 'triggers' must be a list of trigger declaration objects")
    return list(value)


def collect_trigger_declarations(content: dict[str, Any] | None, *, owner: str) -> list[dict[str, Any]]:
    """Collect the portable trigger declarations a primitive's content carries.

    A declaration may sit at the top level, or inside a workflow export bundle
    (``content["bundle"]["triggers"]`` / ``content["bundle"]["pipeline"]["triggers"]``).
    Declarations are returned in document order; a malformed container refuses
    the install (see :func:`_trigger_declarations_in_value`).
    """
    if not isinstance(content, dict):
        return []
    declarations: list[dict[str, Any]] = _trigger_declarations_in_value(content.get("triggers"), owner=owner)
    bundle = content.get("bundle")
    if isinstance(bundle, dict):
        declarations.extend(_trigger_declarations_in_value(bundle.get("triggers"), owner=owner))
        pipeline = bundle.get("pipeline")
        if isinstance(pipeline, dict):
            declarations.extend(_trigger_declarations_in_value(pipeline.get("triggers"), owner=owner))
    return declarations


def _validate_cron_expression(expression: str, *, name: str, timezone: str | None = None) -> None:
    """Refuse a cron trigger whose expression OR timezone is invalid.

    Reuse ``cron_helpers.validate_cron_expression`` — the SAME validator the
    REST/MCP write path uses — instead of re-implementing the check with
    ``croniter.is_valid`` alone. The bare ``croniter`` check drops the timezone
    validation, so an invalid ``cron_timezone`` used to pass this pre-write gate
    and then raise ``ZoneInfoNotFoundError`` during ``_materialise_bundle_triggers``
    (after ``materialize_import``), breaking the refuse-before-any-write
    guarantee. The shared validator refuses both up front.
    """
    from farna.core.cron_helpers import validate_cron_expression

    error = validate_cron_expression(expression, timezone or "UTC")
    if error is not None:
        raise CollectionInstallError(f"trigger '{name}' declares an invalid cron_expression or cron_timezone: {error}")


def _optional_str(value: Any) -> str | None:
    """Return *value* when it is a string, else ``None``."""
    return value if isinstance(value, str) else None


# The pipeline ``materialize_import`` creates for an install is org-visible with
# no team, and ``create_pipeline`` applies the pipeline model's default
# ``max_concurrent_runs`` (5). An ongoing trigger's target is validated against
# that cap exactly as the REST/MCP create path validates it against the live
# pipeline's cap.
_INSTALLED_PIPELINE_MAX_CONCURRENT_RUNS = 5


def _validate_trigger_schedule(*, trigger_type: str, cron_expression: Any, cron_timezone: Any, owner: str, name: str) -> None:
    """Refuse a cron trigger with no valid expression or timezone.

    The ongoing schedule rules (positive spend limit, target within 1..20 and
    under the pipeline cap) are NOT re-written here — they are validated by the
    shared :func:`farna.core.trigger_validation.validate_ongoing_config` in
    :func:`_normalise_trigger_declaration`, so the install path cannot drift
    from the REST/MCP write path. Split out of
    :func:`_normalise_trigger_declaration` to keep that function's cognitive
    complexity within the SonarQube limit.
    """
    if trigger_type == "cron":
        if not isinstance(cron_expression, str) or not cron_expression.strip():
            raise CollectionInstallError(f"cron trigger '{name}' of '{owner}' must declare a cron_expression")
        _validate_cron_expression(cron_expression, name=name, timezone=_optional_str(cron_timezone))


def _normalise_trigger_declaration(declaration: dict[str, Any], *, owner: str, seen_names: set[str]) -> dict[str, Any]:
    """Validate one portable declaration and return keyword args for ``Trigger``.

    Refuses — never silently drops — a declaration that cannot be materialised:
    a missing/duplicate name, an unknown trigger type, a non-boolean ``active``,
    an invalid cron expression, or an ongoing trigger without a positive daily
    spend limit. ``seen_names`` is mutated so a bundle cannot ship two triggers
    that would collide on the ``(pipeline, name)`` unique index.
    """
    name = str(declaration.get("name") or "").strip()
    if not name:
        raise CollectionInstallError(f"'{owner}' declares a trigger with no name")
    if name in seen_names:
        raise CollectionInstallError(f"'{owner}' declares more than one trigger named '{name}'")
    seen_names.add(name)

    trigger_type = str(declaration.get("trigger_type") or "").strip()
    if trigger_type not in _KNOWN_TRIGGER_TYPES:
        allowed = ", ".join(sorted(_KNOWN_TRIGGER_TYPES))
        raise CollectionInstallError(f"trigger '{name}' of '{owner}' has unknown trigger_type '{trigger_type}'; accepted types: {allowed}")

    active = declaration.get("active", True)
    if not isinstance(active, bool):
        raise CollectionInstallError(f"trigger '{name}' of '{owner}' declares a non-boolean 'active' value")

    max_concurrent_runs = declaration.get("max_concurrent_runs", 1)
    if isinstance(max_concurrent_runs, bool) or not isinstance(max_concurrent_runs, int) or max_concurrent_runs <= 0:
        raise CollectionInstallError(f"trigger '{name}' of '{owner}' declares a non-positive-integer 'max_concurrent_runs'")

    config_json = declaration.get("config_json") or {}
    if not isinstance(config_json, dict):
        raise CollectionInstallError(f"trigger '{name}' of '{owner}' declares a non-object 'config_json'")
    _reject_trigger_config_secrets(config_json, owner=owner, name=name)

    cron_expression = declaration.get("cron_expression")
    cron_timezone = declaration.get("cron_timezone")
    daily_spend_limit = declaration.get("daily_spend_limit")
    _validate_trigger_schedule(
        trigger_type=trigger_type,
        cron_expression=cron_expression,
        cron_timezone=cron_timezone,
        owner=owner,
        name=name,
    )

    fields: dict[str, Any] = {
        "name": name,
        "trigger_type": trigger_type,
        "active": active,
        "max_concurrent_runs": max_concurrent_runs,
        "config_json": config_json,
        "cron_expression": _optional_str(cron_expression),
        "cron_timezone": _optional_str(cron_timezone),
        "daily_spend_limit": daily_spend_limit,
    }
    # Reuse the ONE ongoing-config validator the REST/MCP write paths use, so a
    # spend limit that is absent, zero or negative, or an ongoing target outside
    # 1..20 (or above the pipeline cap), is refused here with the same rule that
    # would otherwise surface as an opaque DB CHECK ``IntegrityError``.
    _validate_trigger_ongoing_config(fields, owner=owner, name=name)
    return fields


def _reject_trigger_config_secrets(config_json: dict[str, Any], *, owner: str, name: str) -> None:
    """Refuse a declaration that ships a plaintext secret config field.

    The install path has no caller-supplied Fernet write step, so unlike the
    trigger create/update routes it must never persist ``hmac_secret`` /
    ``signing_secret`` verbatim (that would store the secret in the clear). A
    library entry cannot carry secrets: the operator sets them after install
    through the trigger update path, which encrypts them at rest (FAR-1732).
    """
    from farna.core.secret_patterns import TRIGGER_CONFIG_SECRET_KEYS

    present = sorted(set(config_json) & TRIGGER_CONFIG_SECRET_KEYS)
    if present:
        raise CollectionInstallError(f"trigger '{name}' of '{owner}' ships secret config field(s) {present} in plaintext; library entries cannot carry secrets — set them after install via the trigger update path, which encrypts them at rest")


def _validate_trigger_config_keys(config_json: dict[str, Any], *, owner: str, name: str) -> None:
    """Reuse the ONE write-time config-key gate instead of a hand-written duplicate."""
    from fastapi import HTTPException

    from farna.core.trigger_validation import validate_trigger_config_keys

    try:
        validate_trigger_config_keys(config_json)
    except HTTPException as exc:
        raise CollectionInstallError(f"trigger '{name}' of '{owner}' is invalid: {exc.detail}") from exc


def _validate_trigger_ongoing_config(fields: dict[str, Any], *, owner: str, name: str) -> None:
    """Reuse the shared ongoing validator instead of a hand-written duplicate.

    ``validate_ongoing_config`` is the single source of truth the REST/MCP write
    paths use: it rejects a spend limit that is absent / zero / negative,
    ``max_concurrent_runs`` outside 1..20 and a target above the pipeline cap.
    Its ``HTTPException(422)`` is translated to ``CollectionInstallError`` so the
    install surfaces the same refusal rather than hitting the DB CHECK as an
    opaque ``IntegrityError``.
    """
    from fastapi import HTTPException

    from farna.core.trigger_validation import validate_ongoing_config

    try:
        validate_ongoing_config(
            fields["trigger_type"],
            max_concurrent_runs=fields["max_concurrent_runs"],
            daily_spend_limit=fields["daily_spend_limit"],
            config_json=fields["config_json"],
            pipeline_max_concurrent_runs=_INSTALLED_PIPELINE_MAX_CONCURRENT_RUNS,
        )
    except HTTPException as exc:
        raise CollectionInstallError(f"trigger '{name}' of '{owner}' is invalid: {exc.detail}") from exc


def _validate_trigger_work_selector(config_json: dict[str, Any], *, owner: str, name: str) -> Any:
    """Refuse a malformed ``work_selector`` block before any write; return it when present."""
    from farna.core.trigger_engine.work_selector import WorkSelectorConfigError, parse_work_selector

    try:
        return parse_work_selector(config_json)
    except WorkSelectorConfigError as exc:
        raise CollectionInstallError(f"trigger '{name}' of '{owner}' has an invalid work_selector: {exc}") from exc


def _collect_trigger_connector_ids(config_json: dict[str, Any], selector: Any) -> list[Any]:
    """Return every connector id a trigger declaration names."""
    raw_ids: list[Any] = []
    top_level = (config_json or {}).get("connector_instance_id")
    if top_level:
        raw_ids.append(top_level)
    if selector is not None:
        raw_ids.append(selector.connector_instance_id)
    ticket_to_pr = (config_json or {}).get("ticket_to_pr")
    if isinstance(ticket_to_pr, dict):
        for field in ("tracker_connector_instance_id", "source_host_connector_instance_id"):
            nested = ticket_to_pr.get(field)
            if nested:
                raw_ids.append(nested)
    return raw_ids


def _build_connector_bindings(raw_ids: list[Any]) -> list[dict[str, Any]]:
    """Convert raw connector ids to bindings, skipping non-UUID values."""
    bindings: list[dict[str, Any]] = []
    for raw in raw_ids:
        try:
            connector_id = uuid.UUID(str(raw))
        except (TypeError, ValueError):
            # A non-UUID can never resolve to a connector row, so it can never
            # read one's credentials; the fire path's own parse fails loudly.
            continue
        bindings.append({"node_id": None, "connector_instance_id": str(connector_id)})
    return bindings


async def _validate_trigger_connector_scope(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    config_json: dict[str, Any],
    selector: Any,
    owner: str,
    name: str,
) -> None:
    """Apply the connector team-scope gate to every connector the trigger names.

    Reuses the core ``find_connector_team_mismatches`` read (the same one the
    REST/MCP gates wrap) so a team-private connector is refused at install just
    as it is at trigger create/update. Both the top-level
    ``connector_instance_id`` and the nested ``work_selector.connector_instance_id``
    are judged.
    """
    from farna.core.team_visibility import ConnectorBindingMissingError, connector_team_mismatch_detail, find_connector_team_mismatches

    bindings = _build_connector_bindings(_collect_trigger_connector_ids(config_json, selector))
    if not bindings:
        return
    try:
        mismatches = await find_connector_team_mismatches(
            session,
            org_id,
            pipeline_owner_team_id=None,
            connector_bindings=bindings,
        )
    except ConnectorBindingMissingError as exc:
        raise CollectionInstallError(f"trigger '{name}' of '{owner}' references a connector that cannot be team-validated: {exc}") from exc
    if mismatches:
        raise CollectionInstallError(f"trigger '{name}' of '{owner}': {connector_team_mismatch_detail(mismatches)}")


async def _validate_trigger_declarations_pre_write(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    declarations: list[dict[str, Any]],
    owner: str,
) -> None:
    """Refuse an invalid trigger declaration BEFORE the install writes anything.

    The earlier implementation validated only inside ``_materialise_bundle_triggers``
    (after ``_persist_collection_row`` and ``materialize_import``), so an entry
    with a bad trigger still wrote its collection row and pipeline before
    failing. Running the full gate set here restores the refuse-before-any-write
    property: structural/schedule normalisation, the config-key gate, the shared
    ongoing validator, work-selector parsing and the connector team-scope gate.
    """
    if not declarations:
        return
    seen_names: set[str] = set()
    for declaration in declarations:
        fields = _normalise_trigger_declaration(declaration, owner=owner, seen_names=seen_names)
        _validate_trigger_config_keys(fields[CONFIG_JSON_KEY], owner=owner, name=fields["name"])
        if fields[CONFIG_JSON_KEY].get("snapshot_id"):
            raise CollectionInstallError(f"trigger '{fields['name']}' of '{owner}' cannot pin a snapshot_id: the installed pipeline has no snapshot to pin")
        if fields[TRIGGER_TYPE_KEY] == OBSERVABILITY_ALERT:
            from farna.core.trigger_engine.observability_alert import ObservabilityAlertConfigError, resolve_alert_provider_from_config

            try:
                await resolve_alert_provider_from_config(session, config=fields[CONFIG_JSON_KEY], org_id=org_id)
            except ObservabilityAlertConfigError as exc:
                raise CollectionInstallError(f"trigger {fields['name']!r} of {owner!r} is invalid: {exc.reason}") from exc
        selector = _validate_trigger_work_selector(fields["config_json"], owner=owner, name=fields["name"])
        await _validate_trigger_connector_scope(
            session,
            org_id=org_id,
            config_json=fields["config_json"],
            selector=selector,
            owner=owner,
            name=fields["name"],
        )


def _initial_next_fire_at(fields: Mapping[str, Any]) -> datetime | None:
    """Compute the first due time for a materialised trigger (FAR-2931).

    The cron and polling due scans select only rows with
    ``next_fire_at IS NOT NULL`` (see ``cron_helpers._process_due_cron_scan`` /
    ``_process_due_polling_scan``), so a materialised trigger that leaves it
    NULL can never fire. This mirrors the REST/MCP create path exactly: a cron
    trigger uses its expression, polling starts one interval out, ongoing fires
    on the first tick, and every other type (webhook/manual/etc.) is not scanned
    by time and leaves it NULL.
    """
    trigger_type = fields["trigger_type"]
    if trigger_type == "cron":
        expression = fields.get("cron_expression")
        if not isinstance(expression, str) or not expression:
            return None
        from farna.core.cron_helpers import compute_next_fire

        return compute_next_fire(expression, timezone=fields.get("cron_timezone") or "UTC")
    if trigger_type == "polling":
        raw_interval = (fields.get("config_json") or {}).get("poll_interval_seconds")
        interval = raw_interval if isinstance(raw_interval, int) and not isinstance(raw_interval, bool) and raw_interval >= 1 else 60
        return datetime.now(UTC) + timedelta(seconds=interval)
    if trigger_type == "ongoing":
        # A fresh ongoing trigger must fire on the first scheduler tick.
        return datetime.now(UTC)
    return None


# Non-secret trigger fields a caller-supplied preset may override (FAR-2841).
# Deliberately excludes ``name`` / ``trigger_type`` (identity) and
# ``config_json`` (which can carry credentials) so a preset can tune schedule
# and activation but can never smuggle a credential-bearing configuration into
# a trigger the install auto-creates (a ticket out-of-scope item).
_TRIGGER_PRESET_FIELDS: frozenset[str] = frozenset({"active", "cron_expression", "cron_timezone", "max_concurrent_runs", "daily_spend_limit"})


def _apply_trigger_options(
    declarations: list[dict[str, Any]],
    *,
    create_triggers: bool,
    presets: Mapping[str, Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Apply the caller's trigger choices to a bundle's declared triggers.

    ``create_triggers=False`` suppresses every declared trigger (returns an
    empty list). Otherwise each declaration whose ``name`` appears in
    ``presets`` is shallow-merged with that preset, restricted to
    :data:`_TRIGGER_PRESET_FIELDS`; a declaration with no preset is returned
    untouched, so the caller cannot drift the shipped declaration. A preset for
    an unknown trigger name is ignored.
    """
    if not create_triggers:
        return []
    if not presets:
        return declarations
    merged_declarations: list[dict[str, Any]] = []
    for declaration in declarations:
        name = str(declaration.get("name") or "").strip()
        preset = presets.get(name)
        if not isinstance(preset, Mapping):
            merged_declarations.append(declaration)
            continue
        merged = dict(declaration)
        merged.update({field_name: value for field_name, value in preset.items() if field_name in _TRIGGER_PRESET_FIELDS})
        merged_declarations.append(merged)
    return merged_declarations


async def _materialise_bundle_triggers(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    created_by: uuid.UUID,
    pipeline_id: uuid.UUID,
    declarations: list[dict[str, Any]],
    owner: str,
) -> list[dict[str, str]]:
    """Create the ``Trigger`` rows a bundle declares, bound to the installed pipeline.

    Returns the per-trigger tracking entries (``entity_type="trigger"``) so the
    caller records them against the install exactly like schemas/agents/pipelines
    — that record is what makes uninstall symmetric (it disables/deletes the
    triggers this install wrote). A trigger ships inactive when its declaration
    says ``active: false``.

    Each trigger is given its initial ``next_fire_at`` (cron expression, polling
    interval or ongoing now) so an installed ACTIVE trigger is actually due — the
    due scans skip a NULL ``next_fire_at``.
    """
    entities: list[dict[str, str]] = []
    seen_names: set[str] = set()
    for declaration in declarations:
        fields = _normalise_trigger_declaration(declaration, owner=owner, seen_names=seen_names)
        if fields[TRIGGER_TYPE_KEY] == OBSERVABILITY_ALERT:
            from farna.core.trigger_engine.observability_alert import ObservabilityAlertConfigError, resolve_alert_provider_from_config

            try:
                provider = await resolve_alert_provider_from_config(session, config=fields[CONFIG_JSON_KEY], org_id=org_id)
            except ObservabilityAlertConfigError as exc:
                raise CollectionInstallError(f"trigger {fields['name']!r} of {owner!r} is invalid: {exc.reason}") from exc
            fields[TRIGGER_TYPE_KEY] = WEBHOOK
            fields["alert_provider"] = provider
        trigger = Trigger(
            id=uuid.uuid4(),
            organisation_id=org_id,
            pipeline_id=pipeline_id,
            account_id=created_by,
            next_fire_at=_initial_next_fire_at(fields),
            **fields,
        )
        session.add(trigger)
        entities.append({"entity_type": "trigger", "entity_id": str(trigger.id)})
    if entities:
        await session.flush()
    return entities


def connector_binding_type_id(binding: dict[str, Any]) -> str | None:
    """The connector type a binding names, in portable or live form.

    A library template stores the PORTABLE shape (``connector_type_id``, an
    export-time type name such as ``github``); a live graph stores the
    ``ConnectorBinding`` shape (``type``). Both are accepted so a template
    written either way resolves, and the install always rewrites to the live
    shape.
    """
    for key in ("connector_type_id", "type"):
        value = binding.get(key)
        if isinstance(value, str) and value:
            return value
    return None


async def resolve_connector_types_for_nodes(
    session: AsyncSession,
    org_id: uuid.UUID,
    nodes: list[dict[str, Any]],
    *,
    item_name: str,
) -> dict[str, str]:
    """Resolve every connector type a node set binds to an ACTIVE local instance.

    A template's binding is written by its author in another organisation, so
    its ``instance_id`` is meaningless here and its portable
    ``connector_type_id`` is the only durable reference. Resolution reuses the
    shared import resolver (:func:`resolve_connector_type`), which picks an
    active instance of that type in ``org_id``, preferring an org-visibility
    instance because every materialised pipeline here is org-owned
    (``owner_team_id`` is None) and a newer team-private instance must not win
    the pick and then fail the connector team gate.

    Returns ``connector_type_id -> local instance id``. A type with no active
    local instance — or a binding naming no type at all — is a loud
    :class:`ConnectorBindingUnresolvedError` naming the node and the type: a
    graph persisted with an unresolvable binding cannot be re-saved (the live
    ``ConnectorBinding`` model rejects it) and the node would never resolve at
    run time, so it must never be persisted.
    """
    instance_ids_by_type: dict[str, str] = {}
    for node in nodes:
        binding = node.get("connector_binding")
        if not isinstance(binding, dict):
            continue
        node_name = node.get("label") or node.get("id") or "?"
        connector_type_id = connector_binding_type_id(binding)
        if connector_type_id is None:
            raise ConnectorBindingUnresolvedError(f"Node '{node_name}' of '{item_name}' declares a connector binding with no connector type; add a 'connector_type_id' (or 'type') naming the connector to bind")
        if connector_type_id in instance_ids_by_type:
            continue
        resolved = await resolve_connector_type(session, org_id, connector_type_id, prefer_org_visibility=True)
        instance_id = resolved.get("instance_id")
        if not instance_id:
            raise ConnectorBindingUnresolvedError(f"Node '{node_name}' of '{item_name}' binds connector type '{connector_type_id}', which has no active connector instance in this organisation; create one before installing")
        instance_ids_by_type[connector_type_id] = str(instance_id)
    return instance_ids_by_type


def apply_resolved_connector_bindings(
    nodes: list[dict[str, Any]],
    instance_ids_by_type: Mapping[str, str],
) -> None:
    """Rewrite each node's ``connector_binding`` to the live write shape.

    The live model (``ConnectorBinding`` in ``farna.api.routes.pipelines``)
    requires ``type`` and a LOCAL ``instance_id``; every other binding input
    (``operation``, ``dispatch_action``, ``resource``, ``filters``, ``data``) is
    preserved verbatim. The portable ``connector_type_id`` key is dropped so the
    persisted graph round-trips through the live model unchanged.

    A binding whose type is absent from ``instance_ids_by_type`` is left
    untouched: the caller resolves first
    (:func:`resolve_connector_types_for_nodes`), which refuses an unresolvable
    type, so this pure helper never has to raise.
    """
    for node in nodes:
        binding = node.get("connector_binding")
        if not isinstance(binding, dict):
            continue
        connector_type_id = connector_binding_type_id(binding)
        instance_id = instance_ids_by_type.get(connector_type_id) if connector_type_id else None
        if instance_id is None:
            continue
        rewritten = {key: value for key, value in binding.items() if key != "connector_type_id"}
        rewritten["type"] = connector_type_id
        rewritten["instance_id"] = instance_id
        node["connector_binding"] = rewritten


async def materialise_connector_bindings(
    session: AsyncSession,
    org_id: uuid.UUID,
    nodes: list[dict[str, Any]],
    *,
    item_name: str,
) -> None:
    """Resolve and rewrite every node's connector binding, in place (pre-write)."""
    instance_ids_by_type = await resolve_connector_types_for_nodes(session, org_id, nodes, item_name=item_name)
    apply_resolved_connector_bindings(nodes, instance_ids_by_type)


# Library-primitive ``content_json["fields"]`` → JSON Schema type conversion.
_FIELD_TYPE_MAP: dict[str, str] = {
    "string": "string",
    "text": "string",
    "integer": "integer",
    "number": "number",
    "float": "number",
    "boolean": "boolean",
    "array": "array",
    "object": "object",
}


# Sub-field spec map → JSON Schema object properties (recursive via
# ``_definition_from_field_spec``), excluding a sibling ``required`` key.
def _subfield_properties(spec: dict[Any, Any]) -> tuple[dict[str, Any], list[str]]:
    """Convert a named-sub-field map to ``(properties, required)``.

    ``required`` collects sub-specs that declare ``"required": true`` so the
    nested object schema carries the same required list as the seed.
    """
    properties: dict[str, Any] = {str(name): _definition_from_field_spec(sub) for name, sub in spec.items() if name != "required"}
    required = [str(name) for name, sub in spec.items() if name != "required" and isinstance(sub, dict) and sub.get("required", False)]
    return properties, required


def _items_definition(items: Any) -> dict[str, Any] | None:
    """Convert a field spec's ``items`` value into a JSON Schema items schema.

    - string shorthand (``"items": "string"``) → scalar item schema
    - dict (a named sub-field spec map) → object schema carrying the nested
      properties and any nested ``required`` entries
    - anything else (including absent) → ``None`` (unconstrained items)
    """
    if isinstance(items, str):
        return {"type": _FIELD_TYPE_MAP.get(items, "string")}
    if isinstance(items, dict):
        properties, required = _subfield_properties(items)
        obj: dict[str, Any] = {"type": "object", "properties": properties}
        if required:
            obj["required"] = required
        return obj
    return None


def _definition_from_field_spec(spec: Any) -> dict[str, Any]:
    """Convert a single library-primitive field spec to a JSON Schema property."""
    if isinstance(spec, str):
        return {"type": _FIELD_TYPE_MAP.get(spec, "string")}
    if not isinstance(spec, dict):
        return {"type": "string"}
    if "type" in spec:
        mapped = _FIELD_TYPE_MAP.get(str(spec["type"]), "string")
        prop: dict[str, Any] = {"type": mapped}
        if mapped == "array":
            items = _items_definition(spec.get("items"))
            if items is not None:
                prop["items"] = items
        if "enum" in spec:
            prop["enum"] = spec["enum"]
        return prop
    # Named sub-field map (e.g. findings: {severity: {...}}) → object with properties.
    properties, required = _subfield_properties(spec)
    obj: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        obj["required"] = required
    return obj


def _definition_from_fields(fields: list[dict[str, Any]]) -> dict[str, Any]:
    """Convert a library-primitive ``fields`` list into a JSON Schema definition.

    Builtin schema primitives carry a simplified
    ``content_json={"fields": [...]}`` shape; ``materialize_import`` requires a
    ``definition_json`` JSON Schema (it refuses to materialise a schema
    without one), so collection install translates eagerly.
    """
    required: list[str] = []
    properties: dict[str, Any] = {}
    for field in fields:
        name = str(field.get("name", ""))
        if not name:
            continue
        properties[name] = _definition_from_field_spec(field)
        if field.get("required", False):
            required.append(name)
    definition: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        definition["required"] = required
    return definition


def _schema_definition_from_content(content: dict[str, Any]) -> dict[str, Any] | None:
    """Extract the installable JSON Schema definition from a schema pin."""
    definition = content.get("definition_json")
    if isinstance(definition, dict) and definition:
        return definition
    fields = content.get("fields")
    if isinstance(fields, list) and fields:
        return _definition_from_fields(fields)
    return None


def _schema_bundle_entry(pin: LibraryPrimitive) -> dict[str, Any]:
    """Build one bundle ``schemas`` entry from a ``schema`` primitive.

    ONE schema-entry shape for every synthesized install: a standalone schema
    pin, and a schema a legacy ``workflow`` agent references by slug, both
    materialise through this entry so their installed definitions cannot drift.
    """
    content = pin.content_json or {}
    return {
        "id": str(pin.id),
        "name": pin.name,
        "description": pin.description,
        "abstract_name": content.get("abstract_name"),
        "latest_version": content.get("latest_version", "1.0"),
        "definition_json": _schema_definition_from_content(content),
    }


class CollectionInstallError(Exception):
    """Base error for collection install failures."""


class InstallTierBackendMappingNotFoundError(LookupError):
    """The install a tier → backend mapping patch targets does not exist.

    Deliberately its own type rather than a subclass of ``CollectionInstallError``
    (the install-REFUSAL family, which maps to 400): a patch aimed at an absent,
    retired, or foreign install is a 404, not a refused install. It is also
    deliberately distinct from the uninstall/grant modules' same-named
    ``InstallNotFoundError`` classes, whose handlers live in those flows.
    """


class TierBackendMappingNotApplicableError(ValueError):
    """The install's entry does not declare a tier → backend mapping step.

    A patch would persist a mapping requirement the entry never declared, which
    then makes an otherwise-ready install report NOT READY for a reason the
    operator cannot see. Refused as caller error (400) naming the reason.
    """


class CollectionNotPublishedError(CollectionInstallError):
    """Raised when the collection primitive is not in ``published`` status."""


class PinResolutionError(CollectionInstallError):
    """Raised when a manifest pin cannot be resolved to a visible primitive."""


class ConnectorBindingUnresolvedError(CollectionInstallError):
    """A template node pins a connector type with no active instance locally.

    A subclass of :class:`CollectionInstallError` so every existing install-path
    refusal handler already maps it (the REST routes add an explicit 422 arm for
    it where they write a graph directly).
    """


# ---------------------------------------------------------------------------
# FAR-2971: pinned check definitions
# ---------------------------------------------------------------------------

# ``Check.name`` is TEXT in the DB, but a name is a human label rendered in the
# checks list. The installed check id is kept in full (that is what makes the name
# UNIQUE across re-installs and across two pins that share a display name); the
# human prefix is what gets truncated. This mirrors the evidence index, which
# labels artefacts with the identifier (``check-result:<uuid>``) rather than a
# free-form title.
_CHECK_NAME_MAX_LENGTH = 255


def check_pin_definition(pin: LibraryPrimitive) -> dict[str, Any]:
    """Validate and normalise an ``check`` pin's definition.

    Raises :class:`CollectionInstallError` (refuse-before-write) for a malformed
    definition rather than letting the DB CHECK produce an opaque IntegrityError.
    """
    content = pin.content_json or {}
    check_type = content.get("check_type") or content.get("type")
    if not isinstance(check_type, str) or check_type not in CHECK_TYPE_VALUES:
        allowed = ", ".join(CHECK_TYPE_VALUES)
        raise CollectionInstallError(f"Check pin '{pin.name}' (slug '{pin.slug}') has unsupported check_type {check_type!r}; allowed: {allowed}")
    config = content.get("config_json", content.get("config", {}))
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise CollectionInstallError(f"Check pin '{pin.name}' (slug '{pin.slug}') has non-object config_json")
    threshold = content.get("pass_threshold")
    if threshold is not None:
        if isinstance(threshold, bool) or not isinstance(threshold, (int, float)):
            raise CollectionInstallError(f"Check pin '{pin.name}' (slug '{pin.slug}') pass_threshold must be a number between 0 and 1")
        if not 0 <= float(threshold) <= 1:
            raise CollectionInstallError(f"Check pin '{pin.name}' (slug '{pin.slug}') pass_threshold must be between 0 and 1")
        threshold = float(threshold)
    return {"check_type": check_type, "config_json": config, "pass_threshold": threshold}


def check_pin_name(pin_name: str, installed_check_id: uuid.UUID) -> str:
    """Name an installed check by its INSTALLED id (unique), truncating the title.

    Two pins may share a display name (evaluations are named within a pipeline,
    not globally), so the id is the uniqueness guarantee. The id is never
    truncated; only the human prefix is, to fit the 255-character label bound.
    """
    suffix = f" [{installed_check_id}]"
    prefix_budget = max(_CHECK_NAME_MAX_LENGTH - len(suffix), 0)
    return f"{pin_name[:prefix_budget]}{suffix}"


def create_check_from_pin(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    pipeline_id: uuid.UUID,
    pin: LibraryPrimitive,
) -> Check:
    """Materialise one pinned check as a real ``checks`` row on the pipeline.

    The row is scoped to the INSTALLED pipeline (``pipeline_id``), so it runs
    against the entry that pinned it. No ``PolicyGate`` is created: a gate needs
    a node binding in the installed graph, which this pin does not carry.
    """
    definition = check_pin_definition(pin)
    check_id = uuid.uuid4()
    row = Check(
        id=check_id,
        organisation_id=org_id,
        pipeline_id=pipeline_id,
        node_id=None,
        name=check_pin_name(pin.name, check_id),
        account_id=account_id,
        check_type=definition["check_type"],
        config_json=definition["config_json"],
        pass_threshold=definition["pass_threshold"],
    )
    session.add(row)
    return row


def _materialise_check_pins(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    account_id: uuid.UUID,
    pipeline_id: uuid.UUID | None,
    resolved_pins: list[LibraryPrimitive],
) -> tuple[list[dict[str, str]], dict[str, str]]:
    """Create the install's pinned checks and return their entity records/map.

    An check pin cannot materialise without the installed pipeline it is scoped
    to, so an check pin in a bundle that produced no pipeline is refused loudly
    rather than silently dropped.
    """
    check_pins = [pin for pin in resolved_pins if pin.primitive_type == "check"]
    if not check_pins:
        return [], {}
    if pipeline_id is None:
        raise CollectionInstallError("Collection pins an check but the install produced no pipeline to bind it to")
    entities: list[dict[str, str]] = []
    ids: dict[str, str] = {}
    for pin in check_pins:
        row = create_check_from_pin(
            session,
            org_id=org_id,
            account_id=account_id,
            pipeline_id=pipeline_id,
            pin=pin,
        )
        entities.append({"entity_type": "check", "entity_id": str(row.id)})
        ids[pin.slug] = str(row.id)
    return entities, ids


@dataclass(frozen=True)
class TriggerInstallOptions:
    """Caller trigger choices applied to a bundle's declared triggers (FAR-2931).

    ``create_triggers=False`` suppresses every declared trigger;
    ``trigger_presets`` overrides non-secret scheduling fields per declared
    trigger name. Both default to the existing behaviour.
    """

    create_triggers: bool = True
    trigger_presets: Mapping[str, Mapping[str, Any]] | None = None


@dataclass(frozen=True)
class LibraryItemInstallResult:
    """Outcome of :func:`install_library_item`.

    ``primitive_type`` is the resolved primitive type that was installed
    (``library_collection``, ``pipeline_template`` or ``workflow``); the route
    uses it to apply type-specific feature gating to the install it just drove
    (FAR-2838 MAJOR B).
    """

    install: CollectionInstall
    already_installed: bool
    primitive_type: str


@dataclass(frozen=True)
class CollectionInstallResult:
    """Outcome of :func:`install_collection`.

    ``already_installed`` is an explicit non-persisted result field: a repeat of
    the same version returns the existing provenance row in ``install`` with
    this flag True and the same install id. The ORM instance carries no
    transient marker, so nothing can leak the idempotency decision into a
    database write.
    """

    install: CollectionInstall
    already_installed: bool


@dataclass(frozen=True)
class CollectionInstallBatchItem:
    """One independent result from :func:`install_collection_batch`."""

    collection_id: uuid.UUID
    outcome: str
    install: CollectionInstall | None = None
    reason: str | None = None
    pending_prerequisites: list[dict[str, Any]] | None = None


async def _resolve_visible_primitive(
    session: AsyncSession,
    org_id: uuid.UUID,
    primitive_id: uuid.UUID,
) -> LibraryPrimitive | None:
    """Return the primitive visible to ``org_id``, or None.

    Resolves ANY primitive type (the collections-only name this helper used to
    carry is historical): the org-scoped DB row wins (unchanged behaviour for
    genuinely local primitives). Otherwise fall back to the library_service
    resolver, which sees the in-code built-in registry — primitives every org
    may install (ADR 032 §4). A resolver fallback is only accepted when the row
    itself is org-owned or comes from a visible-everywhere source; cross-org
    local rows stay invisible.
    """
    primitive = await session.get(LibraryPrimitive, primitive_id)
    if primitive is not None and primitive.organisation_id == org_id:
        return primitive
    resolved = await get_primitive(session, org_id, primitive_id, explicit_org_filter=org_id)
    if resolved is None:
        return None
    if resolved.organisation_id == org_id or resolved.source in _VISIBLE_EVERYWHERE_SOURCES:
        return resolved
    return None


# Backwards-compatible name: the collection install path and its tests call the
# resolver under its original (collection-specific) name.
_resolve_collection = _resolve_visible_primitive


async def _resolve_pin(
    session: AsyncSession,
    org_id: uuid.UUID,
    slug: str,
    version: str,
) -> LibraryPrimitive:
    """Resolve a single manifest pin to its backing primitive.

    Routes through the library_service resolver (ADR 032 §4): the org-scoped
    DB first, then the visible-everywhere built-in registry. Raises
    ``PinResolutionError`` when the pin references an unknown, invisible, or
    version-mismatched primitive.
    """
    for primitive_type in _PIN_TYPE_ORDER:
        prim = await get_primitive_by_slug(session, org_id, primitive_type, slug, explicit_org_filter=org_id, version=version)
        if prim is None:
            continue
        if prim.deleted_at is not None:
            continue
        if prim.version != version:
            raise PinResolutionError(f"Pin '{slug}@{version}' does not match the visible primitive version '{prim.version}'")
        return prim
    raise PinResolutionError(f"Pin '{slug}@{version}' does not resolve to a visible primitive in this organisation")


async def _resolve_manifest_pins(
    session: AsyncSession,
    org_id: uuid.UUID,
    collection: LibraryPrimitive,
) -> list[LibraryPrimitive]:
    """Resolve a collection's manifest pins to their visible primitives.

    Local org collections carry the pins on the ``manifest_pins`` column;
    built-in collections carry them in ``content_json``. The legacy
    ``content_json["pins"]`` key (written by an earlier version of the API
    routes) is accepted as a last resort so already-persisted rows keep
    resolving; the ``manifest_pins`` COLUMN stays the first source.

    Raises ``PinResolutionError`` for a malformed pin and
    ``CollectionInstallError`` when the collection pins nothing at all — a
    collection that installed an empty pipeline is never a silent outcome.
    """
    manifest_pins = collection.manifest_pins or (collection.content_json or {}).get("manifest_pins") or (collection.content_json or {}).get("pins") or []
    resolved_pins: list[LibraryPrimitive] = []
    for pin in manifest_pins:
        slug = pin.get("slug", "")
        version = pin.get("version", "")
        if not slug or not version:
            raise PinResolutionError(f"Pin missing slug or version: {pin}")
        resolved_pins.append(await _resolve_pin(session, org_id, slug, version))

    if not resolved_pins:
        raise CollectionInstallError("Collection has no manifest pins to install")
    return resolved_pins


def _transient_primitives(prims: list[LibraryPrimitive]) -> list[LibraryPrimitive]:
    """Return the registry objects with NO backing DB row yet (transient).

    Builtin primitives are module-level ``LibraryPrimitive``
    instances outside any session; ``sa_inspect(...).transient`` identifies
    exactly those (DB-loaded rows are persistent/detached with a row on disk).
    """
    return [p for p in prims if sa_inspect(p).transient]


def _clone_builtin(prim: LibraryPrimitive) -> LibraryPrimitive:
    """Build a session-owned copy of a registry primitive.

    The registry instances are module-global singletons; adding them to an
    application session would leave every later consumer holding an expired
    detached instance. Cloning (shallow copy of the JSON payload — install
    treats pin content as read-only) keeps registry state pristine.
    """
    return LibraryPrimitive(
        id=prim.id,
        organisation_id=prim.organisation_id,
        source=prim.source,
        primitive_type=prim.primitive_type,
        name=prim.name,
        slug=prim.slug,
        description=prim.description,
        author=prim.author,
        version=prim.version,
        tags=prim.tags,
        content_json=prim.content_json,
        source_url=prim.source_url,
        forked_from=prim.forked_from,
        checksum=prim.checksum,
        ed25519_signature=prim.ed25519_signature,
        verified=prim.verified,
        download_count=prim.download_count,
        average_rating=prim.average_rating,
        review_count=prim.review_count,
        owner_team_id=prim.owner_team_id,
        visibility=prim.visibility,
        tier=prim.tier,
        account_id=prim.account_id,
        auto_update=prim.auto_update,
        contribution_status=prim.contribution_status,
        status=prim.status,
        manifest_pins=prim.manifest_pins,
    )


def _collection_content_differs(row: LibraryPrimitive, prim: LibraryPrimitive) -> bool:
    """Compare the content-bearing columns of a persisted row against the registry."""
    return row.content_json != prim.content_json or row.manifest_pins != prim.manifest_pins or row.checksum != prim.checksum


def _resync_collection_row(row: LibraryPrimitive, prim: LibraryPrimitive) -> None:
    """Copy the registry's content onto a persisted collection row (registry wins)."""
    row.name = prim.name
    row.description = prim.description
    row.content_json = prim.content_json
    row.manifest_pins = prim.manifest_pins
    row.checksum = prim.checksum


async def _persist_collection_row(
    session: AsyncSession,
    org_id: uuid.UUID,
    collection: LibraryPrimitive,
) -> uuid.UUID:
    """Ensure the collection primitive has a ``library_primitives`` row for the install FK.

    ``collection_install.collection_id`` carries an FK to ``library_primitives``,
    so installing a collection that only exists in the in-code registry must
    persist its row first. ONLY the collection row is persisted — pin content is
    read in-memory by ``_build_bundle_from_pins`` and is never written to disk,
    so the DB can never drift from the registry for pins (ADR 032 §4: the
    in-code registry is the single source of truth for built-in primitives).

    The upsert is idempotent on the unique tuple ``(organisation_id, source,
    slug, version)`` (``uq_library_primitive_version``, WHERE deleted_at IS
    NULL) — NOT on ``id``: a row created by a previous install, the marketplace
    sync, or migration seeding may carry a different id for the same tuple, and
    an id-keyed INSERT would collide with that constraint. When the existing
    row's content differs from the registry (checksum/content compare) it is
    re-synced — the registry always wins. A soft-deleted row holding the
    registry id satisfies the FK on its own, so no insert is attempted (an
    id-keyed INSERT there would violate the PK).

    Everything happens under the sentinel org's RLS context (the installing
    org's RLS session may neither read nor write sentinel rows), then the RLS
    context is restored to the installing org. The sentinel ``Organisation``
    row itself is created by migration 0353_baseline_seed_data — this function
    only reads it and raises a clear, actionable error when it is absent.

    Returns the id of the backing DB row; the caller MUST use it as
    ``collection_install.collection_id`` so the FK targets the row that
    actually exists on disk.
    """
    if not _transient_primitives([collection]):
        # Org-owned DB row — already persisted, nothing to do.
        return collection.id

    await set_rls_org(session, BUILTIN_ORG_ID)
    try:
        org_row = await session.get(Organisation, BUILTIN_ORG_ID)
        if org_row is None:
            raise CollectionInstallError("The Farna Control sentinel organisation is missing from the database. It is created by migration 0353_baseline_seed_data — run `alembic upgrade head` and retry the install.")
        existing = (
            await session.execute(
                select(LibraryPrimitive).where(
                    LibraryPrimitive.organisation_id == BUILTIN_ORG_ID,
                    LibraryPrimitive.source == collection.source,
                    LibraryPrimitive.slug == collection.slug,
                    LibraryPrimitive.version == collection.version,
                    LibraryPrimitive.deleted_at.is_(None),
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            if _collection_content_differs(existing, collection):
                _resync_collection_row(existing, collection)
                await session.flush()
            return existing.id
        # Tuple miss: a soft-deleted row may still hold the registry id (the
        # partial-unique index ignores it). It satisfies the FK, so reuse it
        # instead of colliding with the PK.
        by_id = await session.get(LibraryPrimitive, collection.id)
        if by_id is not None:
            if by_id.deleted_at is None and _collection_content_differs(by_id, collection):
                _resync_collection_row(by_id, collection)
                await session.flush()
            return by_id.id
        session.add(_clone_builtin(collection))
        await session.flush()
        return collection.id
    finally:
        await set_rls_org(session, org_id)


def _append_workflow_pin_entities(
    content: dict[str, Any],
    *,
    agents: list[dict[str, Any]],
    graph_nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    schemas: list[dict[str, Any]],
    redacted_credentials: list[dict[str, Any]],
) -> None:
    workflow_content = content.get("bundle") or content
    pipeline_info = workflow_content.get("pipeline", {})
    graph_nodes.extend(pipeline_info.get("graph_nodes_json", []))
    edges.extend(workflow_content.get("edges", []))
    agents.extend(workflow_content.get("agents", []))
    schemas.extend(workflow_content.get("schemas", []))
    # FAR-1181: the embedded workflow bundle may carry the export's
    # credential-redaction record (a v1 export STRIPS node credentials
    # and records what it removed). The record is the only thing that
    # lets ``materialize_import`` warn the operator which keys to
    # re-provision — dropping it here would install the stripped nodes
    # silently. Merge every embedded pin's record so a multi-workflow
    # collection warns about all of them.
    embedded_redactions = workflow_content.get("redacted_credentials")
    if isinstance(embedded_redactions, list):
        redacted_credentials.extend(entry for entry in embedded_redactions if isinstance(entry, dict))


@dataclass(frozen=True)
class _TemplateAgentResolution:
    """How one template node's library-agent reference is satisfied at install.

    Either an existing org agent version is reused (``existing_agent_id`` and
    ``existing_version_id`` set, ``chain_pins`` empty) or the agent's published
    parent chain is materialised from these agent primitives (``chain_pins``
    ordered ancestor-before-child, existing ids unset).
    """

    slug: str
    version_no: int
    chain_pins: tuple[LibraryPrimitive, ...] = ()
    existing_agent_id: uuid.UUID | None = None
    existing_version_id: uuid.UUID | None = None


def _template_node_agent_ref(node: Mapping[str, Any], *, pin_name: str) -> tuple[str, int] | None:
    """Return ``(slug, version_no)`` for a node's library-agent reference, if any."""
    raw_slug = node.get("agent_slug")
    if not isinstance(raw_slug, str) or not raw_slug.strip():
        return None
    slug = raw_slug.strip()
    raw_version = node.get("agent_version", 1)
    if isinstance(raw_version, bool) or not isinstance(raw_version, int) or raw_version < 1:
        raise CollectionInstallError(f"Pipeline template '{pin_name}' node '{node.get('id', '?')}' declares an invalid agent_version {raw_version!r}; expected a positive integer")
    return slug, raw_version


def _template_agent_refs_in_pin(pin: LibraryPrimitive) -> list[tuple[str, int]]:
    """Return every ``(slug, version_no)`` a pipeline-template pin references."""
    if pin.primitive_type != "pipeline_template":
        return []
    content = pin.content_json or {}
    raw_nodes = content.get("graph_nodes") if isinstance(content, Mapping) else None
    if not isinstance(raw_nodes, list):
        return []
    refs: list[tuple[str, int]] = []
    for node in raw_nodes:
        if not isinstance(node, dict):
            continue
        ref = _template_node_agent_ref(node, pin_name=pin.name)
        if ref is not None:
            refs.append(ref)
    return refs


async def _find_reusable_org_agent(
    session: AsyncSession,
    org_id: uuid.UUID,
    slug: str,
    version_no: int,
) -> tuple[uuid.UUID, uuid.UUID] | None:
    """Return ``(agent_id, version_id)`` of a published executable org agent, if any."""
    agent = (await session.execute(select(Agent).where(Agent.organisation_id == org_id, Agent.slug == slug))).scalars().first()
    if agent is None or getattr(agent, "is_executable", True) is False:
        return None
    version = (
        (
            await session.execute(
                select(AgentVersion).where(
                    AgentVersion.organisation_id == org_id,
                    AgentVersion.agent_id == agent.id,
                    AgentVersion.version_no == version_no,
                    AgentVersion.status == "published",
                )
            )
        )
        .scalars()
        .first()
    )
    if version is None or getattr(version, "kind", None) != "harness":
        return None
    return agent.id, version.id


async def _resolve_agent_chain_primitives(
    session: AsyncSession,
    org_id: uuid.UUID,
    slug: str,
    version_no: int,
    seen: frozenset[tuple[str, int]] = frozenset(),
) -> list[LibraryPrimitive]:
    """Resolve one library agent and its published parents, ancestor first."""
    ref = (slug, version_no)
    if ref in seen:
        raise CollectionInstallError(f"Agent reference '{slug}' v{version_no} forms a parent cycle")
    primitive = await get_primitive_by_slug(session, org_id, "agent", slug, explicit_org_filter=org_id)
    if primitive is None or primitive.deleted_at is not None:
        raise CollectionInstallError(f"Agent reference '{slug}' v{version_no} does not resolve to a visible library agent")
    content = primitive.content_json or {}
    declared_version = content.get("agent_version", 1) if isinstance(content, Mapping) else 1
    if declared_version != version_no:
        raise CollectionInstallError(f"Agent reference '{slug}' v{version_no} does not match the visible library agent version {declared_version}")
    chain: list[LibraryPrimitive] = []
    raw_extends = content.get("extends") if isinstance(content, Mapping) else None
    if isinstance(raw_extends, Mapping):
        parent_slug = str(raw_extends.get("agent") or "").strip()
        raw_parent_version = raw_extends.get("version", 1)
        if not parent_slug:
            raise CollectionInstallError(f"Agent '{slug}' declares extends without a parent agent slug")
        if isinstance(raw_parent_version, bool) or not isinstance(raw_parent_version, int) or raw_parent_version < 1:
            raise CollectionInstallError(f"Agent '{slug}' declares extends with an invalid version {raw_parent_version!r}")
        chain.extend(await _resolve_agent_chain_primitives(session, org_id, parent_slug, raw_parent_version, seen | {ref}))
    chain.append(primitive)
    return chain


async def _expand_template_agent_reference_pins(
    session: AsyncSession,
    org_id: uuid.UUID,
    resolved_pins: list[LibraryPrimitive],
) -> tuple[list[LibraryPrimitive], dict[tuple[str, int], _TemplateAgentResolution]]:
    """Resolve template-agent references to reusable versions or agent chains."""
    resolutions: dict[tuple[str, int], _TemplateAgentResolution] = {}
    refs_per_pin: list[list[tuple[str, int]]] = []
    for pin in resolved_pins:
        refs = _template_agent_refs_in_pin(pin)
        refs_per_pin.append(refs)
        for slug, version_no in refs:
            if (slug, version_no) in resolutions:
                continue
            reusable = await _find_reusable_org_agent(session, org_id, slug, version_no)
            if reusable is not None:
                agent_id, version_id = reusable
                resolutions[(slug, version_no)] = _TemplateAgentResolution(
                    slug=slug,
                    version_no=version_no,
                    existing_agent_id=agent_id,
                    existing_version_id=version_id,
                )
                continue
            chain = await _resolve_agent_chain_primitives(session, org_id, slug, version_no)
            resolutions[(slug, version_no)] = _TemplateAgentResolution(slug=slug, version_no=version_no, chain_pins=tuple(chain))

    chain_pins: list[LibraryPrimitive] = []
    chain_keys: set[tuple[str, str, str]] = set()
    for refs in refs_per_pin:
        for ref in refs:
            resolution = resolutions[ref]
            if resolution.existing_agent_id is not None:
                continue
            for chain_pin in resolution.chain_pins:
                key = (chain_pin.primitive_type, chain_pin.slug, chain_pin.version)
                if key in chain_keys:
                    continue
                chain_pins.append(chain_pin)
                chain_keys.add(key)
    leading = _order_agent_pins_by_extends(chain_pins)
    expanded = list(leading)
    for pin in resolved_pins:
        key = (pin.primitive_type, pin.slug, pin.version)
        if key in chain_keys:
            continue
        expanded.append(pin)
    return expanded, resolutions


def _builtin_agent_chain_primitives(
    slug: str,
    version_no: int,
    seen: frozenset[tuple[str, int]] = frozenset(),
) -> list[LibraryPrimitive]:
    """Resolve a built-in agent and its parents from the in-code registry."""
    ref = (slug, version_no)
    if ref in seen:
        raise CollectionInstallError(f"Agent reference '{slug}' v{version_no} forms a parent cycle")
    primitive = _BUILTIN_BY_SLUG.get(("agent", slug))
    if primitive is None:
        raise CollectionInstallError(f"Pipeline template references agent '{slug}' v{version_no}, which is not available to this install")
    content = primitive.content_json or {}
    declared_version = content.get("agent_version", 1) if isinstance(content, Mapping) else 1
    if declared_version != version_no:
        raise CollectionInstallError(f"Agent reference '{slug}' v{version_no} does not match the built-in library agent version {declared_version}")
    chain: list[LibraryPrimitive] = []
    raw_extends = content.get("extends") if isinstance(content, Mapping) else None
    if isinstance(raw_extends, Mapping):
        parent_slug = str(raw_extends.get("agent") or "").strip()
        raw_parent_version = raw_extends.get("version", 1)
        if not parent_slug:
            raise CollectionInstallError(f"Agent '{slug}' declares extends without a parent agent slug")
        if isinstance(raw_parent_version, bool) or not isinstance(raw_parent_version, int) or raw_parent_version < 1:
            raise CollectionInstallError(f"Agent '{slug}' declares extends with an invalid version {raw_parent_version!r}")
        chain.extend(_builtin_agent_chain_primitives(parent_slug, raw_parent_version, seen | {ref}))
    chain.append(primitive)
    return chain


def _agent_pin_identity(pin: LibraryPrimitive) -> tuple[str, object]:
    """Return a pin's ``(declared slug, agent_version)`` identity."""
    content = pin.content_json or {}
    return str(content.get("slug") or pin.slug), content.get("agent_version", 1)


def _agent_parent_identity(pin: LibraryPrimitive) -> tuple[str, object] | None:
    """Return the ``(slug, version)`` identity a pin's ``extends`` names, if any."""
    content = pin.content_json or {}
    raw_extends = content.get("extends") if isinstance(content, Mapping) else None
    if not isinstance(raw_extends, Mapping):
        return None
    parent_slug = str(raw_extends.get("agent") or "").strip()
    if not parent_slug:
        return None
    return parent_slug, raw_extends.get("version", 1)


def _order_agent_pins_by_extends(pins: list[LibraryPrimitive]) -> list[LibraryPrimitive]:
    """Order agent pins so each parent precedes its children."""
    identities = {_agent_pin_identity(pin) for pin in pins}
    ordered: list[LibraryPrimitive] = []
    placed: set[tuple[str, object]] = set()
    remaining = list(pins)
    while remaining:
        for index, pin in enumerate(remaining):
            parent = _agent_parent_identity(pin)
            if parent is None or parent not in identities or parent in placed:
                ordered.append(pin)
                placed.add(_agent_pin_identity(pin))
                del remaining[index]
                break
        else:
            ordered.extend(remaining)
            break
    return ordered


def _template_fallback_chain(
    ref: tuple[str, int],
    template_agent_resolutions: Mapping[tuple[str, int], _TemplateAgentResolution] | None,
) -> tuple[LibraryPrimitive, ...]:
    resolution = template_agent_resolutions.get(ref) if template_agent_resolutions else None
    if resolution is not None and resolution.existing_agent_id is not None:
        return ()
    if resolution is not None and resolution.chain_pins:
        return resolution.chain_pins
    return tuple(_builtin_agent_chain_primitives(*ref))


def _template_fallback_agent_pins(
    resolved_pins: list[LibraryPrimitive],
    template_agent_resolutions: Mapping[tuple[str, int], _TemplateAgentResolution] | None,
) -> list[LibraryPrimitive]:
    """Resolve built-in agent chains for direct bundle builds with no org session."""
    agent_keys = {_agent_pin_identity(pin) for pin in resolved_pins if pin.primitive_type == "agent"}
    fallback: list[LibraryPrimitive] = []
    seen_refs: set[tuple[str, int]] = set()
    for pin in resolved_pins:
        for ref in _template_agent_refs_in_pin(pin):
            if ref in seen_refs:
                continue
            seen_refs.add(ref)
            pinned = next((candidate for candidate in resolved_pins if candidate.primitive_type == "agent" and _agent_pin_identity(candidate) == ref), None)
            if pinned is not None and _agent_parent_identity(pinned) is None:
                continue
            for chain_pin in _template_fallback_chain(ref, template_agent_resolutions):
                key = _agent_pin_identity(chain_pin)
                if key in agent_keys:
                    continue
                fallback.append(chain_pin)
                agent_keys.add(key)
    return fallback


def _ordered_pins_with_fallback(
    resolved_pins: list[LibraryPrimitive],
    fallback_agent_pins: list[LibraryPrimitive],
) -> list[LibraryPrimitive]:
    """Order pins so every template's referenced agent pins precede it."""
    if not any(pin.primitive_type == "pipeline_template" for pin in resolved_pins):
        return [*resolved_pins, *fallback_agent_pins]
    agent_pins_by_identity = {_agent_pin_identity(pin): pin for pin in resolved_pins if pin.primitive_type == "agent"}
    parent_by_identity = {_agent_pin_identity(pin): _agent_parent_identity(pin) for pin in [*resolved_pins, *fallback_agent_pins] if pin.primitive_type == "agent"}
    needed_refs: set[tuple[str, object]] = set(_referenced_template_agent_keys(resolved_pins))
    pending = list(needed_refs)
    while pending:
        parent = parent_by_identity.get(pending.pop())
        if parent is not None and parent not in needed_refs:
            needed_refs.add(parent)
            pending.append(parent)
    hoisted = [pin for identity, pin in agent_pins_by_identity.items() if identity in needed_refs]
    hoisted_ids = {id(pin) for pin in hoisted}
    leading_agents = _order_agent_pins_by_extends([*hoisted, *fallback_agent_pins])
    rest = [pin for pin in resolved_pins if id(pin) not in hoisted_ids]
    template_index = next(index for index, pin in enumerate(rest) if pin.primitive_type == "pipeline_template")
    return [*rest[:template_index], *leading_agents, *rest[template_index:]]


def _referenced_template_agent_keys(resolved_pins: list[LibraryPrimitive]) -> set[tuple[str, int]]:
    """Collect the agent ``(slug, agent_version)`` keys template nodes reference."""
    return {ref for pin in resolved_pins for ref in _template_agent_refs_in_pin(pin)}


def _apply_pipeline_template_pin(
    pin: LibraryPrimitive,
    content: dict[str, Any],
    *,
    pipeline_config: dict[str, Any],
    agents: list[dict[str, Any]],
    graph_nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    schema_ids_by_slug: dict[str, str],
    connector_requirements: list[dict[str, Any]],
    template_agent_resolutions: Mapping[tuple[str, int], _TemplateAgentResolution] | None = None,
) -> None:
    pipeline_config.update(
        _append_pipeline_template_pin(
            pin,
            content,
            agents,
            graph_nodes,
            edges,
            schema_ids_by_slug,
            template_agent_resolutions=template_agent_resolutions,
        )
    )
    raw_requirements = content.get("connector_requirements")
    if isinstance(raw_requirements, list):
        connector_requirements.extend(item for item in raw_requirements if isinstance(item, dict))


def _build_bundle_from_pins(
    resolved_pins: list[LibraryPrimitive],
    *,
    template_agent_resolutions: Mapping[tuple[str, int], _TemplateAgentResolution] | None = None,
) -> dict[str, Any]:
    """Build a ``materialize_import``-compatible bundle from resolved primitives.

    Each pin contributes its content to the appropriate bundle section:
    - ``schema`` pins → ``schemas`` list
    - ``agent`` pins → ``agents`` list (+ one agent graph node, unless a
      template node references that agent by slug/version, in which case the
      template node binds it)
    - ``workflow`` pins → agents/schemas/nodes from the embedded bundle
    - ``pipeline_template`` pins → embedded template agents/nodes/edges
      (template agents are materialised as real agents and the template's
      ``agent_index``- or ``agent_slug``-referenced graph is emitted as real
      pipeline nodes)
    - ``check`` pins → nothing in the bundle; they are materialised SEPARATELY
      after the import, because an check binds to the installed pipeline id
      (FAR-2971). They are still accepted here so a collection that pins an
      check is not refused as an unsupported pin.

    Unrecognised pin types are NOT silently dropped — they raise loudly so a
    shipped collection can never install a silently-empty pipeline (ADR 032
    §4 "fail loudly").
    """
    schemas: list[dict[str, Any]] = []
    agents: list[dict[str, Any]] = []
    graph_nodes: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = []
    redacted_credentials: list[dict[str, Any]] = []
    triggers: list[dict[str, Any]] = []
    pipeline_config: dict[str, Any] = {}
    connector_requirements: list[dict[str, Any]] = []

    schema_ids_by_slug = {p.slug: str(p.id) for p in resolved_pins if p.primitive_type == "schema"}
    referenced_agent_keys = _referenced_template_agent_keys(resolved_pins)
    fallback_agent_pins = _template_fallback_agent_pins(resolved_pins, template_agent_resolutions)
    ordered_pins = _ordered_pins_with_fallback(resolved_pins, fallback_agent_pins)

    for pin in ordered_pins:
        ptype = pin.primitive_type
        content = pin.content_json or {}
        triggers.extend(collect_trigger_declarations(content, owner=pin.name))
        if ptype == "schema":
            schemas.append(_schema_bundle_entry(pin))
        elif ptype == "workflow":
            _append_workflow_pin_entities(
                content,
                agents=agents,
                graph_nodes=graph_nodes,
                edges=edges,
                schemas=schemas,
                redacted_credentials=redacted_credentials,
            )
        elif ptype == "pipeline_template":
            _apply_pipeline_template_pin(
                pin,
                content,
                pipeline_config=pipeline_config,
                agents=agents,
                graph_nodes=graph_nodes,
                edges=edges,
                schema_ids_by_slug=schema_ids_by_slug,
                connector_requirements=connector_requirements,
                template_agent_resolutions=template_agent_resolutions,
            )
        elif ptype == "agent":
            include_node = _agent_pin_identity(pin) not in referenced_agent_keys
            _append_agent_pin(pin, agents, graph_nodes, schema_ids_by_slug, include_node=include_node)
        elif ptype == "check":
            # FAR-2971: validated and materialised against the installed
            # pipeline by ``_materialise_install``; it contributes no bundle
            # entity. Validating here keeps a malformed check pin a
            # refuse-before-any-write error (preflight sees the same failure).
            check_pin_definition(pin)
        else:
            raise CollectionInstallError(f"Collection pin '{pin.name}' (slug '{pin.slug}') has unsupported primitive type '{ptype}' for installation")

    return _assemble_bundle(
        graph_nodes=graph_nodes,
        agents=agents,
        schemas=schemas,
        edges=edges,
        redacted_credentials=redacted_credentials,
        triggers=triggers,
        config_json=pipeline_config,
        connector_requirements=connector_requirements,
    )


def _reject_non_executable_agent_bindings(
    graph_nodes: list[dict[str, Any]],
    agents: list[dict[str, Any]],
) -> None:
    message = _non_executable_bundle_agent_binding_message(graph_nodes, agents)
    if message is not None:
        raise CollectionInstallError(message)


def _assemble_bundle(
    *,
    graph_nodes: list[dict[str, Any]],
    agents: list[dict[str, Any]],
    schemas: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    redacted_credentials: list[dict[str, Any]],
    triggers: list[dict[str, Any]] | None = None,
    config_json: dict[str, Any] | None = None,
    connector_requirements: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Assemble the top-level bundle ``materialize_import`` consumes.

    ONE bundle skeleton for every synthesized install (collection pins and the
    legacy workflow shape): the pipeline defaults here are what an installed
    pipeline inherits, so a second builder emitting its own skeleton would let
    the two install paths drift apart.

    ``triggers`` are carried on the bundle for :func:`_materialise_install`,
    which pops them BEFORE calling ``materialize_import`` (the import engine
    materialises pipelines/agents/schemas, never triggers) and creates the
    ``Trigger`` rows against the freshly created pipeline.
    """
    _reject_non_executable_agent_bindings(graph_nodes, agents)
    return {
        "format_version": BUNDLE_FORMAT_VERSION,
        "pipeline": {
            "name": "Collection Install",
            "description": "Entities installed from a library collection",
            "graph_nodes_json": graph_nodes,
            "run_context_defaults": {},
            "node_timeout_seconds": 300,
            # FAR-1257: no per-pipeline override on a synthesized collection
            # install — the installed pipeline inherits the org/instance default.
            "hitl_review_window_seconds": None,
            "retry_policy": {},
            "config_json": dict(config_json or {}),
        },
        "agents": agents,
        "schemas": schemas,
        "edges": edges,
        # Same top-level key the v1 importer reads off an export bundle — the
        # collection-install path runs through the identical warning mechanism.
        "redacted_credentials": redacted_credentials,
        "triggers": list(triggers or []),
        "connector_requirements": list(connector_requirements or []),
    }


def _reject_empty_pipeline_graph(bundle: dict[str, Any], item_name: str) -> None:
    """Refuse a bundle that would install a pipeline with no graph nodes.

    A schema-only collection, a ``pipeline_template`` whose content carries no
    graph, or any other bundle that assembles no nodes must fail loudly: an
    "installed" pipeline with an empty graph is unusable and the operator never
    asked for it (FAR-2838 MAJOR A). Naming the item makes the 422 actionable.
    """
    graph_nodes = (bundle.get("pipeline") or {}).get("graph_nodes_json") or []
    if not graph_nodes:
        raise CollectionInstallError(f"'{item_name}' would install an empty pipeline; choose a bundle that contains a workflow")


async def _build_bundle_from_legacy_workflow(
    session: AsyncSession,
    org_id: uuid.UUID,
    workflow: LibraryPrimitive,
) -> dict[str, Any]:
    """Build the bundle for a legacy in-code ``workflow`` primitive.

    The legacy shape (``"Simplest Workflow"`` and friends) stores its graph
    directly on the primitive: ``{nodes: [{id, agent}], edges: [{source,
    target}], entry}`` — there is no ``pipeline`` section, so the pin walker
    yields an EMPTY graph. Each node's ``agent`` slug is resolved through the
    library resolver (org row first, then the visible-everywhere built-ins) and
    becomes a real bundle agent entry, exactly the shape a standalone ``agent``
    pin contributes, with the node bound to it. Edges are remapped onto the
    freshly generated node ids (HITL gate config preserved).

    A workflow whose content already carries a ``bundle`` or ``pipeline`` key
    is an export bundle in disguise and delegates to the pin walker.

    Each resolved agent's ``input_schema`` / ``output_schema`` slug references
    are resolved to real schema primitives and materialised alongside the
    agents, so a legacy workflow (for example PRD-to-Requirements) installs its
    schemas instead of silently dropping the references.

    Raises ``CollectionInstallError`` naming the offending slug when an agent or
    a schema it references cannot be resolved — a workflow is never installed
    with nodes or schema references silently missing.
    """
    content = workflow.content_json or {}
    if content.get("bundle") or content.get("pipeline"):
        return _build_bundle_from_pins([workflow])

    raw_nodes = [node for node in (content.get("nodes") or []) if isinstance(node, dict)]
    if not raw_nodes:
        raise CollectionInstallError(f"Workflow '{workflow.name}' has no nodes to install")

    agents_by_slug = await _resolve_legacy_workflow_agents(session, org_id, workflow, raw_nodes)
    schemas, schema_ids_by_slug = await _resolve_legacy_workflow_schemas(session, org_id, workflow, agents_by_slug)

    agents: list[dict[str, Any]] = []
    graph_nodes: list[dict[str, Any]] = []
    node_id_map: dict[str, str] = {}
    agent_entries_by_export_id: dict[str, dict[str, Any]] = {}

    for node in raw_nodes:
        raw_node_id = str(node.get("id") or "")
        agent_primitive = agents_by_slug[str(node.get("agent"))]

        export_agent_id = str(agent_primitive.id)
        if export_agent_id not in agent_entries_by_export_id:
            agent_entries_by_export_id[export_agent_id] = _agent_bundle_entry(agent_primitive, schema_ids_by_slug)
            agents.append(agent_entries_by_export_id[export_agent_id])

        node_id = str(uuid.uuid4())
        node_id_map[raw_node_id or export_agent_id] = node_id
        graph_nodes.append(
            {
                "id": node_id,
                "node_type": "agent",
                "agent_id": export_agent_id,
                "position": node.get("position") or {"x": 0, "y": 0},
                "label": agent_primitive.name,
            }
        )

    edges = [_template_edge_entry(edge, node_id_map) for edge in (content.get("edges") or []) if isinstance(edge, dict)]

    return _assemble_bundle(
        graph_nodes=graph_nodes,
        agents=agents,
        schemas=schemas,
        edges=edges,
        redacted_credentials=[],
        triggers=collect_trigger_declarations(content, owner=workflow.name),
    )


async def _resolve_legacy_workflow_agents(
    session: AsyncSession,
    org_id: uuid.UUID,
    workflow: LibraryPrimitive,
    raw_nodes: list[dict[str, Any]],
) -> dict[str, LibraryPrimitive]:
    """Resolve each node's ``agent`` slug to a visible agent primitive, once."""
    agents_by_slug: dict[str, LibraryPrimitive] = {}
    for node in raw_nodes:
        raw_node_id = str(node.get("id") or "")
        agent_slug = node.get("agent")
        if not isinstance(agent_slug, str) or not agent_slug:
            raise CollectionInstallError(f"Workflow '{workflow.name}' node '{raw_node_id or '?'}' has no agent reference; only agent nodes can be installed")
        if agent_slug in agents_by_slug:
            continue
        agent_primitive = await get_primitive_by_slug(session, org_id, "agent", agent_slug, explicit_org_filter=org_id)
        if agent_primitive is None or agent_primitive.deleted_at is not None:
            raise CollectionInstallError(f"Workflow '{workflow.name}' references agent '{agent_slug}', which is not available in this organisation")
        agents_by_slug[agent_slug] = agent_primitive
    return agents_by_slug


async def _resolve_legacy_workflow_schemas(
    session: AsyncSession,
    org_id: uuid.UUID,
    workflow: LibraryPrimitive,
    agents_by_slug: dict[str, LibraryPrimitive],
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Resolve the schema slugs the workflow's agents reference, once each.

    Returns the bundle ``schemas`` entries and the slug → export-id map the
    agent entries use to rewire ``input_schema`` / ``output_schema``.
    """
    schemas: list[dict[str, Any]] = []
    schema_ids_by_slug: dict[str, str] = {}
    for agent_primitive in agents_by_slug.values():
        agent_content = agent_primitive.content_json or {}
        for slug_key in ("input_schema", "output_schema"):
            slug_ref = agent_content.get(slug_key)
            if not isinstance(slug_ref, str) or not slug_ref or slug_ref in schema_ids_by_slug:
                continue
            schema_primitive = await get_primitive_by_slug(session, org_id, "schema", slug_ref, explicit_org_filter=org_id)
            if schema_primitive is None or schema_primitive.deleted_at is not None:
                raise CollectionInstallError(f"Workflow '{workflow.name}' agent '{agent_primitive.slug}' references schema '{slug_ref}', which is not available in this organisation")
            schema_ids_by_slug[slug_ref] = str(schema_primitive.id)
            schemas.append(_schema_bundle_entry(schema_primitive))
    return schemas, schema_ids_by_slug


def _agent_bundle_entry(
    pin: LibraryPrimitive | SimpleNamespace,
    schema_ids_by_slug: dict[str, str],
) -> dict[str, Any]:
    """Build one bundle ``agents`` entry from an ``agent`` primitive.

    Slug-shaped schema references (``input_schema`` / ``output_schema``) are
    resolved against the given slug → installed-schema-id map so the installed
    agent points at the freshly materialised schema entities. Shared by the
    collection/pin walker and the legacy-workflow builder so both emit the
    identical field shape.
    """
    content = pin.content_json or {}
    entry: dict[str, Any] = {
        "id": str(pin.id),
        "name": pin.name,
        "description": pin.description,
        "slug": content.get("slug"),
        "input_schema_id": content.get("input_schema_id", ""),
        "input_schema_version": content.get("input_schema_version"),
        "output_schema_id": content.get("output_schema_id", ""),
        "output_schema_version": content.get("output_schema_version"),
        "prompt_template": content.get("prompt_template", ""),
        "connector_type_refs": content.get("connector_type_refs", []),
        "checks": content.get("checks"),
        "retry_policy": content.get("retry_policy"),
        "token_budget": content.get("token_budget"),
        "kind": content.get("kind", "inline_llm"),
        "is_executable": content.get("is_executable", True),
        "parent_version_id": content.get("parent_version_id"),
        "extends": copy.deepcopy(content.get("extends")),
        "agent_version_id": content.get("agent_version_id"),
        "agent_version": content.get("agent_version"),
        "agent_version_source": content.get(
            "agent_version_source",
            "library" if content.get("agent_version") is not None else None,
        ),
        "agent_version_status": content.get("agent_version_status"),
        "harness": content.get("harness"),
        "model_class": content.get("model_class"),
        "agent_commands": copy.deepcopy(content.get("agent_commands")),
        "schema_profile": content.get("schema_profile"),
        "required_environment_capabilities": copy.deepcopy(content.get("required_environment_capabilities")),
        "permissions_json": copy.deepcopy(content.get("permissions_json")),
        "snippet_refs": copy.deepcopy(list(content.get("snippet_refs") or [])),
        "snippets": copy.deepcopy(list(content.get("snippets") or [])),
        "files": copy.deepcopy(list(content.get("files") or [])),
        "mcp_servers": copy.deepcopy(list(content.get("mcp_servers") or [])),
        "secret_refs": copy.deepcopy(list(content.get("secret_refs") or [])),
    }
    _apply_agent_schema_refs(entry, content, schema_ids_by_slug)
    _validate_agent_bundle_entry(pin, content, entry)
    return entry


def _apply_agent_schema_refs(
    entry: dict[str, Any],
    content: Mapping[str, Any],
    schema_ids_by_slug: dict[str, str],
) -> None:
    for slug_key, id_key in (("input_schema", "input_schema_id"), ("output_schema", "output_schema_id")):
        slug_ref = content.get(slug_key)
        if isinstance(slug_ref, str) and slug_ref in schema_ids_by_slug:
            entry[id_key] = schema_ids_by_slug[slug_ref]


def _agent_primitive_label(
    pin: LibraryPrimitive | SimpleNamespace,
    content: Mapping[str, Any],
    entry: Mapping[str, Any],
) -> str:
    for candidate in (
        getattr(pin, "slug", None),
        content.get("slug"),
        getattr(pin, "name", None),
        entry.get("name"),
    ):
        if candidate:
            return str(candidate)
    return "<unknown>"


def _is_valid_agent_version(raw_version: Any) -> bool:
    if isinstance(raw_version, bool) or not isinstance(raw_version, int):
        return False
    return raw_version >= 1


def _validate_agent_bundle_entry(
    pin: LibraryPrimitive | SimpleNamespace,
    content: Mapping[str, Any],
    entry: dict[str, Any],
) -> None:
    # A versioned library agent needs an explicit positive version number when
    # it declares snippet/file/secret composition; legacy entries simply omit it.
    raw_version = entry["agent_version"]
    if raw_version is not None and not _is_valid_agent_version(raw_version):
        label = _agent_primitive_label(pin, content, entry)
        raise CollectionInstallError(f"Agent library primitive '{label}' declares an invalid agent_version")
    if not isinstance(entry["is_executable"], bool):
        label = _agent_primitive_label(pin, content, entry)
        raise CollectionInstallError(f"Agent library primitive '{label}' declares an invalid is_executable")


def _append_agent_pin(
    pin: LibraryPrimitive,
    agents: list[dict[str, Any]],
    graph_nodes: list[dict[str, Any]],
    schema_ids_by_slug: dict[str, str],
    *,
    include_node: bool = True,
) -> None:
    """Contribute a standalone ``agent`` pin's definition and graph node.

    ``include_node=False`` keeps the agent entry as a dependency of a template
    node that references it by slug/version, without emitting a second,
    unrelated standalone graph node for the same agent.
    """
    entry = _agent_bundle_entry(pin, schema_ids_by_slug)
    agents.append(entry)
    if entry["is_executable"] is False or not include_node:
        return

    node_id = str(uuid.uuid4())
    graph_nodes.append(
        {
            "id": node_id,
            "node_type": "agent",
            "agent_id": str(pin.id),
            "position": {"x": 0, "y": 0},
            "label": pin.name,
        }
    )


def _append_pipeline_template_pin(
    pin: LibraryPrimitive,
    content: dict[str, Any],
    agents: list[dict[str, Any]],
    graph_nodes: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    schema_ids_by_slug: dict[str, str],
    *,
    template_agent_resolutions: Mapping[tuple[str, int], _TemplateAgentResolution] | None = None,
) -> dict[str, Any]:
    """Contribute a ``pipeline_template`` pin to the bundle.

    The template's embedded agents become bundle agent entries (with fresh
    export ids), the template's graph nodes reference them via
    ``agent_index`` → the export id (which ``materialize_import`` rewires),
    or reference a library agent by ``agent_slug``/``agent_version`` → the
    matching bundle agent entry (or an existing org agent version when
    ``template_agent_resolutions`` names one), and the template's edges are
    emitted as real pipeline edges with their live graph fields (HITL gate
    config, condition expression, ports preserved).

    Any triggers the template declares are collected separately at the pin
    level (:func:`collect_trigger_declarations`) and materialised after import.
    """
    template_agents = content.get("agents", [])
    template_nodes = content.get("graph_nodes", [])
    template_edges = content.get("edges", [])

    export_agent_ids = _append_template_agents(template_agents, agents, schema_ids_by_slug)
    node_id_map = _append_template_nodes(
        template_nodes,
        graph_nodes,
        export_agent_ids,
        schema_ids_by_slug,
        agents=agents,
        template_agent_resolutions=template_agent_resolutions,
        pin=pin,
    )
    _append_template_edges(template_edges, edges, node_id_map)
    return _template_pipeline_config(pin, content)


def _template_pipeline_config(pin: LibraryPrimitive, content: dict[str, Any]) -> dict[str, Any]:
    raw_config = content.get("config_json")
    if raw_config is None:
        return {}
    if not isinstance(raw_config, dict):
        raise CollectionInstallError(f"Pipeline template '{pin.name}' declares a non-object 'config_json'")
    return dict(raw_config)


def _append_template_agents(
    template_agents: list[dict[str, Any]],
    agents: list[dict[str, Any]],
    schema_ids_by_slug: dict[str, str],
) -> list[str]:
    """Append the template's embedded agents; return their fresh export ids."""
    export_agent_ids = [str(uuid.uuid4()) for _ in template_agents]
    for tmpl_agent, export_id in zip(template_agents, export_agent_ids, strict=True):
        agents.append(_template_agent_entry(tmpl_agent, export_id, schema_ids_by_slug))
    return export_agent_ids


def _template_agent_entry(
    tmpl_agent: dict[str, Any],
    export_id: str,
    schema_ids_by_slug: dict[str, str],
) -> dict[str, Any]:
    """Build one bundle agent entry using the canonical agent projection shape."""
    entry = _agent_bundle_entry(
        SimpleNamespace(
            content_json=tmpl_agent,
            source="library",
            id=export_id,
            name=tmpl_agent.get("name", ""),
            description=tmpl_agent.get("description"),
            input_schema_id=None,
            input_schema_version=None,
            output_schema_id=None,
            output_schema_version=None,
            prompt_template=tmpl_agent.get("prompt_template", ""),
            model_backend_id=None,
            connector_type_refs=tmpl_agent.get("connector_type_refs", []),
            checks=tmpl_agent.get("checks"),
            retry_policy=tmpl_agent.get("retry_policy"),
            token_budget=tmpl_agent.get("token_budget"),
        ),
        schema_ids_by_slug,
    )
    for key in (
        "kind",
        "is_executable",
        "parent_version_id",
        "extends",
        "agent_version_id",
        "agent_version",
        "agent_version_source",
        "agent_version_status",
        "harness",
        "model_class",
        "agent_commands",
        "schema_profile",
        "required_environment_capabilities",
        "permissions_json",
        "snippet_refs",
        "snippets",
        "files",
        "mcp_servers",
        "secret_refs",
        "slug",
    ):
        if key in tmpl_agent:
            entry[key] = copy.deepcopy(tmpl_agent[key])
    for slug_key, id_key in (("input_schema", "input_schema_id"), ("output_schema", "output_schema_id")):
        slug_ref = tmpl_agent.get(slug_key)
        if isinstance(slug_ref, str) and slug_ref in schema_ids_by_slug:
            entry[id_key] = schema_ids_by_slug[slug_ref]
    return entry


def _append_template_nodes(
    template_nodes: list[dict[str, Any]],
    graph_nodes: list[dict[str, Any]],
    export_agent_ids: list[str],
    schema_ids_by_slug: dict[str, str],
    *,
    agents: list[dict[str, Any]] | None = None,
    template_agent_resolutions: Mapping[tuple[str, int], _TemplateAgentResolution] | None = None,
    pin: LibraryPrimitive | None = None,
) -> dict[str, str]:
    """Append the template's graph nodes; return the old->new node id map."""
    node_id_map = {node.get("id", ""): str(uuid.uuid4()) for node in template_nodes}
    graph_nodes.extend(
        _template_node_entry(
            node,
            node_id_map,
            export_agent_ids,
            schema_ids_by_slug,
            agents=agents,
            template_agent_resolutions=template_agent_resolutions,
            pin=pin,
        )
        for node in template_nodes
    )
    return node_id_map


def _bind_template_agent_reference(
    node: Mapping[str, Any],
    new_node: dict[str, Any],
    agents: list[dict[str, Any]] | None,
    resolutions: Mapping[tuple[str, int], _TemplateAgentResolution] | None,
    pin: LibraryPrimitive | None,
) -> bool:
    """Bind a node's ``agent_slug`` reference; return True when one was present."""
    ref = _template_node_agent_ref(node, pin_name=pin.name if pin is not None else "Pipeline template")
    if ref is None:
        return False
    resolution = resolutions.get(ref) if resolutions else None
    if resolution is not None and resolution.existing_agent_id is not None and resolution.existing_version_id is not None:
        new_node["agent_id"] = str(resolution.existing_agent_id)
        new_node["agent_version_id"] = str(resolution.existing_version_id)
        return True
    for entry in agents or []:
        if entry.get("slug") == ref[0] and entry.get("agent_version") == ref[1]:
            new_node["agent_id"] = str(entry["id"])
            return True
    raise CollectionInstallError(f"Pipeline template node '{node.get('id', '?')}' references agent '{ref[0]}' v{ref[1]}, which is not available to this install")


def _template_node_entry(
    node: dict[str, Any],
    node_id_map: dict[str, str],
    export_agent_ids: list[str],
    schema_ids_by_slug: dict[str, str],
    *,
    agents: list[dict[str, Any]] | None = None,
    template_agent_resolutions: Mapping[tuple[str, int], _TemplateAgentResolution] | None = None,
    pin: LibraryPrimitive | None = None,
) -> dict[str, Any]:
    """Build one bundle graph node from a template graph node.

    Every live graph-node field the template declares is carried verbatim
    (connector bindings, router/HITL config, sandbox fields, ...); identity and
    schema references are synthesised/remapped, and ``policy_gate`` is left to
    the import engine's deliberate strip.
    """
    new_node = copy_template_node_fields(node)
    new_node["id"] = node_id_map.get(node.get("id", ""), node.get("id", "")) or str(uuid.uuid4())
    # Router/HITL configs point at other nodes by id; those ids are regenerated
    # above, so remap the references onto the freshly materialised node ids.
    remap_template_node_references(new_node, node_id_map)
    new_node.setdefault("node_type", "agent")
    new_node.setdefault("position", {"x": 0, "y": 0})
    new_node.setdefault("label", "")
    if not _bind_template_agent_reference(node, new_node, agents, template_agent_resolutions, pin):
        agent_index = node.get("agent_index")
        if isinstance(agent_index, int) and not isinstance(agent_index, bool) and 0 <= agent_index < len(export_agent_ids):
            new_node["agent_id"] = export_agent_ids[agent_index]
    # The template names its output schema by slug; only a slug the install
    # actually materialised a schema for can be persisted. A raw slug is not a
    # UUID and a foreign/org-absent id would make the graph unsavable, so an
    # unmapped reference is omitted (exactly as it was before the live-field
    # sweep) rather than copied through.
    output_schema_id = node.get("output_schema_id")
    if output_schema_id and output_schema_id in schema_ids_by_slug:
        new_node["output_schema_id"] = schema_ids_by_slug[output_schema_id]
    return new_node


def _append_template_edges(
    template_edges: list[dict[str, Any]],
    edges: list[dict[str, Any]],
    node_id_map: dict[str, str],
) -> None:
    """Append the template's edges as real pipeline edges."""
    edges.extend(_template_edge_entry(edge, node_id_map) for edge in template_edges)


def _template_edge_entry(edge: dict[str, Any], node_id_map: dict[str, str]) -> dict[str, Any]:
    """Build one bundle pipeline edge from a template edge.

    Carries every live graph-edge field the template declares (conditional
    expression, HITL gate config, retry block, ports, compensation target) and
    remaps the endpoints onto the freshly materialised node ids.
    """
    source = edge.get("source_node_id", edge.get("source", ""))
    target = edge.get("target_node_id", edge.get("target", ""))
    new_edge = copy_template_edge_fields(edge)
    new_edge["id"] = str(uuid.uuid4())
    new_edge["source_node_id"] = node_id_map.get(source, source)
    new_edge["target_node_id"] = node_id_map.get(target, target)
    new_edge.setdefault("edge_type", "normal")
    # FAR-2927: the compensation target is a NODE reference, so it must be
    # remapped onto the materialised node ids like the endpoints are. An
    # unmapped value is a reference to a node outside the template, left as-is.
    failure_target = new_edge.get("on_failure_target")
    if isinstance(failure_target, str) and failure_target in node_id_map:
        new_edge["on_failure_target"] = node_id_map[failure_target]
    return new_edge


async def _stamp_install_id(
    session: AsyncSession,
    org_id: uuid.UUID,
    install_id: uuid.UUID,
    result: dict[str, Any],
) -> list[dict[str, str]]:
    """Stamp ``collection_install_id`` on every entity created by
    ``materialize_import`` and return the entity tracking list.
    """
    entities: list[dict[str, str]] = []

    # Defer the autoflush triggered by the ``session.get`` lookups below until
    # the ``CollectionInstall`` provenance row has been added to the session
    # (install_collection step 10). Flushing the stamped ``collection_install_id``
    # values before that row exists would violate ``fk_agents_collection_install_id``
    # (added in migration 0223), since the FK target is not yet present.
    #
    # The S9408 flag on the ``with`` is a type-inference false positive:
    # ``AsyncSession.no_autoflush`` is a property that proxies the sync
    # ``Session.no_autoflush`` (SQLAlchemy's ``@contextmanager`` generator),
    # so the flagged expression DOES implement the context-manager protocol.
    with session.no_autoflush:  # NOSONAR S9408 - proxies Session.no_autoflush (sync context manager)
        # Stamp schemas
        schema_id_map = result.get("schemas", {})
        for local_id_str in schema_id_map.values():
            local_id = uuid.UUID(local_id_str)
            schema = await session.get(Schema, local_id)
            if schema is not None and schema.organisation_id == org_id:
                schema.collection_install_id = install_id
                entities.append({"entity_type": "schema", "entity_id": local_id_str})

        # Stamp agents
        agent_id_map = result.get("agents", {})
        for local_id_str in agent_id_map.values():
            local_id = uuid.UUID(local_id_str)
            agent = await session.get(Agent, local_id)
            if agent is not None and agent.organisation_id == org_id:
                agent.collection_install_id = install_id
                entities.append({"entity_type": "agent", "entity_id": local_id_str})

        # Stamp pipeline (created by materialize_import)
        pipeline_id_str = result.get("pipeline_id")
        if pipeline_id_str:
            from farna.db.models.pipeline import Pipeline

            pipeline = await session.get(Pipeline, uuid.UUID(pipeline_id_str))
            if pipeline is not None and pipeline.organisation_id == org_id:
                pipeline.collection_install_id = install_id
                entities.append({"entity_type": "pipeline", "entity_id": pipeline_id_str})

    return entities


def _record_entities(
    session: AsyncSession,
    install_id: uuid.UUID,
    entities: list[dict[str, str]],
) -> None:
    """Create ``CollectionInstallEntity`` child rows for each stamped entity."""
    for ent in entities:
        session.add(
            CollectionInstallEntity(
                install_id=install_id,
                entity_type=ent["entity_type"],
                entity_id=uuid.UUID(ent["entity_id"]),
            )
        )


# ---------------------------------------------------------------------------
# Install-time provenance snapshot (FAR-759) — consumed by upgrade.py
# ---------------------------------------------------------------------------


def _canonical_hash(payload: dict[str, Any]) -> str:
    """Stable sha256 over a canonical JSON rendering of a content payload."""
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def schema_entity_fingerprint(
    description: str | None,
    abstract_name: str | None,
    definition: dict[str, Any] | None,
) -> str:
    """Content fingerprint of an installed schema entity."""
    return _canonical_hash(
        {
            "description": description,
            "abstract_name": abstract_name,
            "definition": definition,
        }
    )


def _agent_entity_fingerprint_payload(agent: Agent, *, include_is_executable: bool) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": agent.name,
        "description": agent.description,
        "prompt_template": agent.prompt_template,
        "connector_type_refs": agent.connector_type_refs,
        "checks": agent.checks,
        "retry_policy": agent.retry_policy,
        "token_budget": agent.token_budget,
        "input_schema_id": str(agent.input_schema_id) if agent.input_schema_id else None,
        "output_schema_id": str(agent.output_schema_id) if agent.output_schema_id else None,
        "input_schema_version": agent.input_schema_version,
        "output_schema_version": agent.output_schema_version,
    }
    if include_is_executable:
        payload["is_executable"] = bool(getattr(agent, "is_executable", True))
    return payload


def agent_entity_fingerprint(agent: Agent) -> str:
    """Content fingerprint of an installed agent entity."""
    return _canonical_hash(_agent_entity_fingerprint_payload(agent, include_is_executable=True))


def legacy_agent_entity_fingerprint(agent: Agent) -> str:
    return _canonical_hash(_agent_entity_fingerprint_payload(agent, include_is_executable=False))


def check_entity_fingerprint(check_row: Check) -> str:
    """Content fingerprint of an installed check definition.

    FAR-2971: upgrade must not clobber an operator edit to an check's type,
    configuration, threshold or name. Those fields are exactly what this hash
    covers; the installed pipeline binding is tracked separately.
    """
    return _canonical_hash(
        {
            "name": check_row.name,
            "check_type": check_row.check_type,
            "config_json": check_row.config_json,
            # Normalise the Numeric round-trip: a fresh row carries a float
            # (0.5) while a DB-loaded row carries Decimal('0.500000'). Hashing
            # the raw value would make every persisted check look operator-edited.
            "pass_threshold": None if check_row.pass_threshold is None else f"{float(check_row.pass_threshold):.12g}",
            "node_id": str(check_row.node_id) if check_row.node_id else None,
        }
    )


async def compute_entity_fingerprint(
    session: AsyncSession,
    org_id: uuid.UUID,
    entity_type: str,
    entity_id: uuid.UUID,
) -> str | None:
    """Compute the current content fingerprint of an installed schema/agent/check.

    Returns None when the entity cannot be fingerprinted (unknown type, row
    missing, schema with no version row) — callers treat None as "no
    content-based modification signal".
    """
    if entity_type == "schema":
        schema = await session.get(Schema, entity_id)
        if schema is None or schema.organisation_id != org_id:
            return None
        stmt = (
            select(SchemaVersion)
            .where(
                SchemaVersion.schema_id == entity_id,
                SchemaVersion.organisation_id == org_id,
            )
            .order_by(SchemaVersion.version_number.desc())
            .limit(1)
        )
        version_row = await session.scalar(stmt)
        definition = version_row.definition_json if version_row is not None else None
        return schema_entity_fingerprint(schema.description, schema.abstract_name, definition)
    if entity_type == "agent":
        agent = await session.get(Agent, entity_id)
        if agent is None or agent.organisation_id != org_id:
            return None
        return agent_entity_fingerprint(agent)
    if entity_type == "check":
        check_row = await session.get(Check, entity_id)
        if check_row is None or check_row.organisation_id != org_id:
            return None
        return check_entity_fingerprint(check_row)
    return None


async def snapshot_entity_fingerprints(
    session: AsyncSession,
    org_id: uuid.UUID,
    entities: list[dict[str, str]],
) -> dict[str, str]:
    """Fingerprint every stamped schema/agent/check entity at install time.

    Pipelines are deliberately excluded: the upgrade flow never rewrites a
    pipeline graph, so there is no write for a fingerprint to protect. Checks
    are included (FAR-2971): upgrade may rewrite an check definition, so an
    operator edit must be detectable and preserved.
    """
    fingerprints: dict[str, str] = {}
    for ent in entities:
        if ent.get("entity_type") not in ("schema", "agent", "check"):
            continue
        fp = await compute_entity_fingerprint(session, org_id, ent["entity_type"], uuid.UUID(ent["entity_id"]))
        if fp is not None:
            fingerprints[ent["entity_id"]] = fp
    return fingerprints


def _map_embedded_pin_entities(
    pin: LibraryPrimitive,
    agent_pool: list[str],
    schema_pool: list[str],
    agent_cursor: int,
    schema_cursor: int,
    add: Callable[[str, str, str], None],
) -> tuple[int, int]:
    """Map one workflow / pipeline_template pin's embedded entities.

    Consumes the id-map pools in bundle order for the embedded agents (and,
    for a workflow, its embedded schemas), matching how
    ``_build_bundle_from_pins`` emitted them per pin. Returns the advanced
    pool cursors.
    """
    content = pin.content_json or {}
    if pin.primitive_type == "workflow":
        content = content.get("bundle") or content
        schemas = content.get("schemas") or []
    else:
        schemas = []
    agents = content.get("agents") or []
    for local_id in agent_pool[agent_cursor : agent_cursor + len(agents)]:
        add(pin.slug, "agent", str(local_id))
    agent_cursor += len(agents)
    for local_id in schema_pool[schema_cursor : schema_cursor + len(schemas)]:
        add(pin.slug, "schema", str(local_id))
    schema_cursor += len(schemas)
    return agent_cursor, schema_cursor


def _map_standalone_pin(
    pin: LibraryPrimitive,
    schemas_map: dict[str, str],
    agents_map: dict[str, str],
    add: Callable[[str, str, str], None],
) -> None:
    """Add a standalone schema/agent pin's local entity id when present."""
    if pin.primitive_type == "schema":
        local = schemas_map.get(str(pin.id))
        etype = "schema"
    else:
        local = agents_map.get(str(pin.id))
        etype = "agent"
    if local:
        add(pin.slug, etype, str(local))


def _pin_embed_pools(
    resolved_pins: list[LibraryPrimitive],
    agents_map: dict[str, str],
    schemas_map: dict[str, str],
) -> tuple[list[str], list[str]]:
    """Embedded id-map pools: map values excluding standalone pin exports."""
    standalone_agent_exports = {str(p.id) for p in resolved_pins if p.primitive_type == "agent"}
    standalone_schema_exports = {str(p.id) for p in resolved_pins if p.primitive_type == "schema"}
    agent_pool = [v for k, v in agents_map.items() if k not in standalone_agent_exports]
    schema_pool = [v for k, v in schemas_map.items() if k not in standalone_schema_exports]
    return agent_pool, schema_pool


def _map_pin_entity_ids(
    resolved_pins: list[LibraryPrimitive],
    result: dict[str, Any],
) -> dict[str, dict[str, list[str]]]:
    """Map each manifest pin slug to the local entities its content produced.

    Standalone schema/agent pins resolve through the export id (the pin's
    primitive id) in ``materialize_import``'s id maps. Workflow / template
    pins contribute embedded agents (and workflow-embedded schemas) that were
    materialised under fresh export ids — those are consumed from the id-map
    pools in bundle order, matching how ``_build_bundle_from_pins`` emitted
    them per pin.
    """
    agents_map: dict[str, str] = result.get("agents", {}) or {}
    schemas_map: dict[str, str] = result.get("schemas", {}) or {}
    check_map: dict[str, str] = result.get("checks", {}) or {}
    agent_pool, schema_pool = _pin_embed_pools(resolved_pins, agents_map, schemas_map)

    out: dict[str, dict[str, list[str]]] = {}

    def _add(slug: str, etype: str, local_id: str) -> None:
        out.setdefault(slug, {}).setdefault(etype, []).append(local_id)

    agent_cursor = 0
    schema_cursor = 0
    for pin in resolved_pins:
        if pin.primitive_type in ("schema", "agent"):
            _map_standalone_pin(pin, schemas_map, agents_map, _add)
        elif pin.primitive_type in ("workflow", "pipeline_template"):
            agent_cursor, schema_cursor = _map_embedded_pin_entities(pin, agent_pool, schema_pool, agent_cursor, schema_cursor, _add)
        elif pin.primitive_type == "check" and pin.slug in check_map:
            # FAR-2971: the pinned check the install created, keyed by its pin.
            _add(pin.slug, "check", check_map[pin.slug])
    return out


def _add_connector_entry(
    seen: dict[str, dict[str, Any]],
    ctid: str,
    group: Any,
    *,
    group_key: str = "alternative_group",
) -> None:
    if not ctid or ctid in seen:
        return
    entry: dict[str, Any] = {"connector_type_id": ctid, "status": "pending"}
    if isinstance(group, str) and group.strip():
        entry[group_key] = group.strip()
    seen[ctid] = entry


def _requirement_group(declaration: dict[str, Any]) -> tuple[str, Any]:
    if declaration.get("requirement_group"):
        return "requirement_group", declaration.get("requirement_group")
    return "alternative_group", declaration.get("alternative_group")


def _collect_requirement_connectors(seen: dict[str, dict[str, Any]], bundle: dict[str, Any]) -> None:
    for requirement in bundle.get("connector_requirements", []) or []:
        if not isinstance(requirement, dict) or requirement.get("optional") is True:
            continue
        group_key, group = _requirement_group(requirement)
        _add_connector_entry(seen, str(requirement.get("connector_type_id") or ""), group, group_key=group_key)


def _collect_agent_connectors(seen: dict[str, dict[str, Any]], bundle: dict[str, Any]) -> None:
    for agent in bundle.get("agents", []) or []:
        if not isinstance(agent, dict):
            continue
        for ref in agent.get("connector_type_refs", []) or []:
            if isinstance(ref, dict) and ref.get("optional") is True:
                continue
            group_key, group = _requirement_group(ref) if isinstance(ref, dict) else ("alternative_group", None)
            _add_connector_entry(seen, connector_ref_type_id(ref), group, group_key=group_key)


def _build_connector_checklist(
    bundle: dict[str, Any],
) -> list[dict[str, Any]]:
    """Build the connector requirement checklist from the assembled bundle.

    Requirements come from the bundle's explicit ``connector_requirements``
    (for model-backed onboarding templates whose placeholder node carries no
    agent) plus every materialised agent's ``connector_type_refs``. Each unique
    connector_type_id gets an entry with ``status='pending'``; the runnability
    check on read verifies all entries are ``'configured+bound'`` (or one entry
    per alternative group is met).
    """
    seen: dict[str, dict[str, Any]] = {}
    _collect_requirement_connectors(seen, bundle)
    _collect_agent_connectors(seen, bundle)
    return list(seen.values())


@dataclass(frozen=True)
class _FrozenLicenceGateBaseline:
    """A validated, pre-write baseline acceptance for the licence gate entry."""

    findings: tuple[Finding, ...]
    policy: LicencePolicy
    reason: str
    accepted_at: datetime
    expires_at: datetime | None


def _licence_gate_manifests(supplied: Mapping[str, Any]) -> dict[str, str]:
    """Validate the manifest snapshot being accepted."""
    manifests = supplied.get("manifests")
    if not isinstance(manifests, Mapping) or not manifests:
        raise CollectionInstallError("licence gate baseline requires a non-empty 'manifests' mapping")
    for path, text in manifests.items():
        if not isinstance(path, str) or not isinstance(text, str):
            raise CollectionInstallError("licence gate baseline 'manifests' must map path strings to file text strings")
    return dict(manifests.items())


def _licence_gate_inventory(supplied: Mapping[str, Any]) -> dict[str, str] | None:
    """Validate the optional explicit package -> licence metadata."""
    inventory = supplied.get("licence_inventory")
    if inventory is None:
        return None
    if not isinstance(inventory, Mapping):
        raise CollectionInstallError("licence gate baseline 'licence_inventory' must map package names to licence strings")
    for inventory_key, inventory_value in inventory.items():
        if not isinstance(inventory_key, str) or not isinstance(inventory_value, str):
            raise CollectionInstallError("licence gate baseline 'licence_inventory' must map package names to licence strings")
    return dict(inventory.items())


def _licence_gate_reason(supplied: Mapping[str, Any]) -> str:
    """Validate the operator's reason for accepting the baseline."""
    reason = supplied.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise CollectionInstallError("licence gate baseline requires a non-empty 'reason'")
    return reason.strip()


def _licence_gate_expires_at(supplied: Mapping[str, Any]) -> datetime | None:
    """Validate the optional baseline expiry."""
    expires_at = supplied.get("expires_at")
    if expires_at is not None and not isinstance(expires_at, datetime):
        raise CollectionInstallError("licence gate baseline 'expires_at' must be a datetime")
    return expires_at


def _scan_licence_gate_baseline(
    manifests: Mapping[str, str],
    inventory: Mapping[str, str] | None,
    policy: LicencePolicy,
    accepted_at: datetime,
) -> tuple[Finding, ...]:
    """Run the deterministic scan the operator is accepting."""
    try:
        dependencies = collect_dependencies(manifests, licence_inventory=inventory)
        provisional = evaluate(dependencies, policy, (), now=accepted_at)
    except ValueError as exc:
        raise CollectionInstallError(f"licence gate baseline could not scan the supplied manifests: {exc}") from exc
    return provisional.findings


def _freeze_licence_gate_baseline(
    primitive: LibraryPrimitive,
    supplied: Mapping[str, Any] | None,
) -> _FrozenLicenceGateBaseline | None:
    """Validate and freeze an install-time licence-gate baseline, or ``None``.

    The operator's decision is only ever a recorded one: a config without
    ``accepted: true`` writes no baseline, so the gate fails closed on the
    pre-existing violations. A malformed manifest set is refused BEFORE any
    write — the scan must run for the baseline to mean anything. The owner is
    NOT read here: it is the install's ``created_by``, resolved (and required to
    be a real human account) by :func:`capture_baseline`.
    """
    if supplied is None:
        return None
    if not entry_declares_licence_gate_baseline(primitive.content_json):
        raise CollectionInstallError("licence gate baseline supplied for an entry that does not declare it")
    if not isinstance(supplied, Mapping):
        raise CollectionInstallError("licence gate baseline config must be an object")
    if supplied.get("accepted") is not True:
        # No explicit acceptance: no baseline. This is the fail-closed path, not
        # an error - the operator declined to accept the existing violations.
        return None
    manifests = _licence_gate_manifests(supplied)
    inventory = _licence_gate_inventory(supplied)
    policy = default_policy()
    accepted_at = datetime.now(UTC)
    findings = _scan_licence_gate_baseline(manifests, inventory, policy, accepted_at)
    return _FrozenLicenceGateBaseline(
        findings=findings,
        policy=policy,
        reason=_licence_gate_reason(supplied),
        accepted_at=accepted_at,
        expires_at=_licence_gate_expires_at(supplied),
    )


def _freeze_install_tier_backend_mapping(
    primitive: LibraryPrimitive,
    supplied: Mapping[str, str] | None,
) -> TierBackendMapping | None:
    """Validate and freeze the install-time tier → backend mapping, or ``None``.

    Returns ``None`` when the entry does not declare the mapping step and the
    caller supplied nothing — an ordinary entry carries no mapping config at all.
    An entry that DOES declare the step always gets a frozen (possibly empty)
    mapping, so the install record marks the requirement and the readiness check
    reports every unbound tier instead of the step silently disappearing. A
    caller-supplied mapping on any entry is recorded too: the operator asked for
    it explicitly.

    Called BEFORE any write by both install entry points, so an unknown tier or
    a blank backend id refuses the whole install rather than leaving a persisted
    collection row (or a materialised pipeline) behind.
    """
    declared = entry_declares_tier_backend_mapping(primitive.content_json)
    if supplied is None and not declared:
        return None
    return build_install_tier_backend_mapping(supplied)


async def _find_live_install_for_slug(
    session: AsyncSession,
    org_id: uuid.UUID,
    primitive: LibraryPrimitive,
) -> CollectionInstall | None:
    """Return the LIVE install of ANY version of this primitive's slug.

    ``CollectionInstall.collection_id`` references the per-version
    ``library_primitives`` row, so keying the lookup on this version's row id
    cannot see an install of a DIFFERENT version of the same library item — a
    distinct row with its own id — which let a second version install as a new
    pipeline instead of answering the documented 422. The install lineage is
    the ``(organisation, source, slug)`` tuple. No manual ``deleted_at IS NULL``
    predicate is needed: ``CollectionInstall`` inherits ``SoftDeleteMixin``, so
    the global ``do_orm_execute`` filter hides soft-deleted (uninstalled) rows;
    the partial unique index on (organisation_id, collection_id) WHERE
    deleted_at IS NULL lets a reinstall coexist with the retired row.

    The two sides of that lineage live under DIFFERENT RLS contexts for a
    built-in item: the install row belongs to the installing org, while the
    lineage's ``library_primitives`` rows are persisted under the sentinel org
    (``_persist_collection_row``). A single join under the org context would
    hide the sentinel rows on the NOBYPASSRLS production role and silently
    return ``None`` for every built-in item — turning a repeat install into a
    409 and a different version into a second pipeline. So the lineage ids are
    read under the primitive's OWNING org context, then the install rows are
    matched against them under the installing org's context.
    """
    lineage_org = primitive.organisation_id
    switched = lineage_org == BUILTIN_ORG_ID
    if switched:
        await set_rls_org(session, BUILTIN_ORG_ID)
    try:
        lineage_ids = list(
            (
                await session.execute(
                    select(LibraryPrimitive.id).where(
                        LibraryPrimitive.organisation_id == lineage_org,
                        LibraryPrimitive.source == primitive.source,
                        LibraryPrimitive.slug == primitive.slug,
                    )
                )
            )
            .scalars()
            .all()
        )
    finally:
        if switched:
            await set_rls_org(session, org_id)
    if not lineage_ids:
        return None
    existing_stmt = select(CollectionInstall).where(
        CollectionInstall.organisation_id == org_id,
        CollectionInstall.collection_id.in_(lineage_ids),
    )
    return (await session.execute(existing_stmt)).scalars().first()


def _bundle_declares_secret_refs(bundle: dict[str, Any]) -> bool:
    """True when any bundle agent entry declares secret_refs (including remove)."""
    agents = bundle.get("agents") if isinstance(bundle, dict) else None
    if not isinstance(agents, list):
        return False
    return any(isinstance(agent, dict) and agent.get("secret_refs") for agent in agents)


def _enforce_bundle_secret_use(bundle: dict[str, Any], secret_use_allowed: bool) -> None:
    if secret_use_allowed or not _bundle_declares_secret_refs(bundle):
        return
    raise PermissionDenied(
        permission=SECRET_USE_PERMISSION,
        required_role=resolve_required(SECRET_USE_PERMISSION),
        actual_role=None,
        reason="not_granted",
    )


async def _materialise_install(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    created_by: uuid.UUID,
    primitive: LibraryPrimitive,
    collection_row_id: uuid.UUID,
    resolved_pins: list[LibraryPrimitive],
    bundle: dict[str, Any],
    pipeline_name_override: str,
    tier_backend_mapping: TierBackendMapping | None = None,
    owner_team_id: uuid.UUID | None = None,
    licence_gate_baseline: _FrozenLicenceGateBaseline | None = None,
    secret_use_allowed: bool = False,
    secret_use_actor: SecretUseActor | None = None,
) -> CollectionInstall:
    """Create the install provenance row and materialise the bundle.

    The ONE materialisation body shared by :func:`install_collection` and
    :func:`install_library_item`. Callers have already resolved the primitive,
    its pins and its bundle, have refused an install that must not happen
    (already-installed-version, unpublished collection) and have frozen the
    install-time ``tier_backend_mapping`` (FAR-2958); this helper does the write:
    the ``CollectionInstall`` row, the ``materialize_import`` call, entity
    stamping, the entity child rows, the FAR-759 fingerprint snapshot, the
    connector checklist and the install-scoped tier mapping.

    FAR-2971: ``check`` pins are materialised HERE too (after the import gives us
    the pipeline id) as real ``checks`` rows bound to that pipeline.
    """
    _enforce_bundle_secret_use(bundle, secret_use_allowed)
    # Triggers are materialised HERE (after ``materialize_import`` gives us the
    # pipeline id), not by the import engine — pop them so the engine's bundle
    # contract is unchanged.
    trigger_declarations = bundle.pop("triggers", []) if isinstance(bundle, dict) else []

    install_id = uuid.uuid4()

    # Create the provenance row up front and flush it so the
    # ``collection_install_id`` FK (migration 0223) is satisfied when
    # ``_stamp_install_id`` autoflushes the agent/pipeline UPDATEs below. The
    # transaction rolls back the whole install on any later failure.
    install = CollectionInstall(
        install_id=install_id,
        collection_id=collection_row_id,
        collection_version=primitive.version,
        organisation_id=org_id,
        status="installed",
        registry_sourced=primitive.source == "registry",
        created_by=created_by,
        owner_team_id=owner_team_id,
    )
    session.add(install)
    await session.flush()

    # Call materialize_import (all-or-nothing transaction)
    warnings: list[str] = []
    try:
        result = await materialize_import(
            session,
            org_id=org_id,
            created_by=created_by,
            bundle=bundle,
            pipeline_name_override=pipeline_name_override,
            warnings=warnings,
            # FAR-2883: the install's owner team is stamped onto the
            # materialised pipeline/agents/schemas too. Without this the
            # provenance row is team-owned while the entities it creates stay
            # org-scoped — a content leak past the very boundary the install
            # record declares.
            owner_team_id=owner_team_id,
            secret_use_allowed=secret_use_allowed,
            secret_use_actor=secret_use_actor,
        )
    except Exception:
        logger.exception(
            "install: materialize_import failed for primitive %s",
            primitive.id,
        )
        raise

    # Stamp collection_install_id on created entities
    entities = await _stamp_install_id(session, org_id, install_id, result)

    # FAR-2931: create the triggers the entry declared, bound to the installed
    # pipeline, and record them against this install (the record makes uninstall
    # symmetric — it disables/deletes exactly these triggers).
    trigger_ids: list[str] = []
    pipeline_id_str = result.get("pipeline_id")
    if trigger_declarations and pipeline_id_str:
        trigger_entities = await _materialise_bundle_triggers(
            session,
            org_id=org_id,
            created_by=created_by,
            pipeline_id=uuid.UUID(str(pipeline_id_str)),
            declarations=trigger_declarations,
            owner=primitive.name,
        )
        entities = [*entities, *trigger_entities]
        trigger_ids = [ent["entity_id"] for ent in trigger_entities]

    # FAR-2971: an check pin is materialised here, after the pipeline exists, as
    # a real ``checks`` row bound to that pipeline. Its id is recorded on the
    # pin→entity map so a later upgrade can find (and refuse to silently
    # recreate) the check the install created.
    check_entities, check_ids = _materialise_check_pins(
        session,
        org_id=org_id,
        account_id=created_by,
        pipeline_id=uuid.UUID(str(pipeline_id_str)) if pipeline_id_str else None,
        resolved_pins=resolved_pins,
    )
    entities = [*entities, *check_entities]
    if check_ids:
        result["checks"] = check_ids

    # Record entities in collection_install_entity
    _record_entities(session, install_id, entities)

    # FAR-759: install-time provenance snapshot consumed by the upgrade
    # flow — the resolved pin list (with types), the pin → local entity id
    # map, and per-entity content fingerprints so a later upgrade can tell
    # operator-modified entities from unmodified ones.
    fingerprints = await snapshot_entity_fingerprints(session, org_id, entities)
    pin_entity_ids = _map_pin_entity_ids(resolved_pins, result)

    # Build connector checklist
    connector_checklist = _build_connector_checklist(bundle)

    # ADR 032 D2: registry-sourced primitives restrict agent tool/connector
    # access until an operator explicitly grants access.
    install.registry_sourced = primitive.source == "registry"

    # Populate the provenance record (row already created + flushed above).
    install.resolved_manifest = {
        "schemas": result.get("schemas", {}),
        "agents": result.get("agents", {}),
        "checks": result.get("checks", {}),
        "pipeline_id": result.get("pipeline_id"),
        "trigger_ids": trigger_ids,
        "warnings": warnings,
        # FAR-759 upgrade snapshot.
        "pins": [{"slug": p.slug, "version": p.version, "primitive_type": p.primitive_type} for p in resolved_pins],
        "pin_entity_ids": pin_entity_ids,
        "entity_fingerprints": fingerprints,
    }
    # FAR-2958: the install-scoped tier → backend mapping. Written ONCE here,
    # from the mapping frozen before any write — never re-derived from the
    # entry — so editing the entry afterwards cannot change an install's
    # mapping. Serialised through the mapping object's own install-config
    # contract (``tier_backend_mapping`` + ``model_roles``).
    if tier_backend_mapping is not None:
        install.resolved_manifest.update(tier_backend_mapping.to_install_config())
    install.connector_checklist = connector_checklist
    # FAR-1754: the entity list is NOT duplicated onto the parent row. The
    # ``collection_install_entity`` child rows written by ``_record_entities``
    # are the single source of truth for what this install wrote; the API
    # response derives its ``installed_entities`` list from them.

    await session.flush()

    # FAR-2935: capture the accepted baseline BEFORE returning the install. The
    # owner is the operator who installed the entry (``created_by``), resolved
    # to a real human account by ``capture_baseline``; a baseline that cannot
    # name one raises and rolls the whole install back. When the operator did
    # not explicitly accept, ``licence_gate_baseline`` is None and nothing is
    # written - the gate then fails closed on the pre-existing violations.
    if licence_gate_baseline is not None:
        try:
            await capture_baseline(
                session,
                org_id=org_id,
                install_id=install_id,
                findings=licence_gate_baseline.findings,
                policy=licence_gate_baseline.policy,
                accepted=True,
                reason=licence_gate_baseline.reason,
                now=licence_gate_baseline.accepted_at,
                expires_at=licence_gate_baseline.expires_at,
            )
        except BaselineError as exc:
            raise CollectionInstallError(f"licence gate baseline was not recorded: {exc}") from exc

    # ``install`` is the ORM instance already added to the session identity map;
    # the field mutations above were applied in place, so return it directly.
    return install


async def install_collection(
    session: AsyncSession,
    org_id: uuid.UUID,
    created_by: uuid.UUID,
    collection_id: uuid.UUID,
    *,
    tier_backend_mapping: Mapping[str, str] | None = None,
    owner_team_id: uuid.UUID | None = None,
    viewer_team_id: uuid.UUID | None = None,
    licence_gate_baseline: Mapping[str, Any] | None = None,
    secret_use_allowed: bool = False,
    secret_use_actor: SecretUseActor | None = None,
) -> CollectionInstallResult:
    """Install a published collection into the organisation.

    Resolves manifest pins to visible primitives, materialises entities via
    ``materialize_import``, stamps ``collection_install_id`` on all created
    entities, and creates the ``CollectionInstall`` provenance record.

    Idempotent on (organisation, bundle, version): a repeat of the SAME version
    returns ``CollectionInstallResult(install=<existing>, already_installed=True)``
    with the SAME install id and creates nothing. A different installed version
    raises ``CollectionInstallError`` pointing at the upgrade flow.

    ``viewer_team_id`` is the caller's team boundary (FAR-2883). A collection
    (or an existing install) owned by a team the caller cannot see is answered
    as not-found, so a fresh install of another team's collection cannot
    materialise org-scoped content and a repeat cannot leak the install id,
    manifest or entities.

    ``tier_backend_mapping`` binds one of the organisation's model backends to
    each review tier of an entry that ships the risk-tiered review content (entry
    2). It is frozen and validated BEFORE any write, then stored on the install
    record, so it survives later edits to the entry. A partial mapping is
    accepted and surfaced by the readiness check naming each unbound tier; an
    unknown tier or a blank backend id raises ``TierBackendMappingError``.

    ``licence_gate_baseline`` is the licence gate entry's install-time baseline
    acceptance (FAR-2935): the operator's explicit decision plus the manifest
    set it accepts. It is scanned and frozen BEFORE any write; a declined or
    absent acceptance writes no baseline, so the gate fails closed on the
    pre-existing violations. The owner is the install's ``created_by``, resolved
    to a real human account when the baseline is written.

    Raises ``CollectionNotPublishedError`` if the collection is not published,
    ``CollectionInstallError`` for a different installed version,
    ``PinResolutionError`` if a pin cannot be resolved, and propagates any
    ``materialize_import`` errors (which rollback all-or-nothing).
    """
    # 1. Load the collection primitive — org-scoped DB first, then the
    # library_service resolver so shipped built-in collections (in-code
    # registry, no DB row in the installing org's RLS slice) are installable
    # per ADR 032 §4.
    collection = await _resolve_visible_primitive(session, org_id, collection_id)
    if collection is None:
        raise CollectionInstallError(f"Collection {collection_id} not found")
    # FAR-2883: the team boundary applies to the collection itself, not just to
    # an existing install. A caller outside the collection's owner team must not
    # materialise it (which would stamp its entities with another team's owner
    # team) and must not be told the collection exists.
    if not install_visible_to_viewer(collection.owner_team_id, viewer_team_id):
        raise CollectionInstallError(f"Collection {collection_id} not found")
    if collection.primitive_type != "library_collection":
        raise CollectionInstallError(f"Primitive {collection_id} is not a collection")
    if collection.status != "published":
        raise CollectionNotPublishedError(f"Collection '{collection.name}' must be published before installing (current status: {collection.status})")

    # 2. Resolve manifest pins
    resolved_pins = await _resolve_manifest_pins(session, org_id, collection)
    expanded_pins, template_agent_resolutions = await _expand_template_agent_reference_pins(session, org_id, resolved_pins)

    # 3. Build the materialize_import bundle. A collection may declare triggers
    # on its own content in addition to those on its pins; both are installed.
    bundle = _build_bundle_from_pins(expanded_pins, template_agent_resolutions=template_agent_resolutions)
    bundle["triggers"] = [*collect_trigger_declarations(collection.content_json or {}, owner=collection.name), *bundle["triggers"]]
    _enforce_bundle_secret_use(bundle, secret_use_allowed)

    # 3b. Freeze the install-time tier → backend mapping BEFORE any write: an
    # unknown tier or blank backend id must refuse the install, not leave a
    # persisted collection row behind (FAR-2958).
    tier_mapping = _freeze_install_tier_backend_mapping(collection, tier_backend_mapping)

    # 3c. Freeze the operator's licence-gate baseline BEFORE any write (FAR-2935).
    # An explicit acceptance is scanned and validated here; a declined or absent
    # acceptance yields None and writes no baseline, so the gate fails closed.
    frozen_baseline = _freeze_licence_gate_baseline(collection, licence_gate_baseline)

    # 4. Validate every declared trigger BEFORE any write. Building the bundle
    # first lets the SAME declaration list the materialiser will use be checked;
    # nothing has been persisted at this point, so an invalid declaration still
    # refuses without leaving a collection row or pipeline behind.
    await _validate_trigger_declarations_pre_write(
        session,
        org_id=org_id,
        declarations=bundle["triggers"],
        owner=collection.name,
    )

    # 5. Persist ONLY the collection row when it comes from the in-code
    # registry (built-in items). ``collection_install.collection_id``
    # references ``library_primitives``, so that one row must exist on disk;
    # pin rows are NEVER persisted — pin content is consumed in-memory by
    # ``_build_bundle_from_pins`` and the registry stays the single source of
    # truth. The returned id is the backing DB row's id and is used for the
    # install FK below (it may differ from the registry id when a same-tuple
    # row already existed under a different id).
    collection_row_id = await _persist_collection_row(session, org_id, collection)

    # 6. Idempotency on (org, slug, version): a live install of this item's
    # slug means a version is already installed, so return the existing
    # provenance row in an explicit result object. A repeat is not an error and
    # creates nothing; a different version directs to the upgrade.
    #
    # FAR-2883: keyed on the item's SLUG lineage, not this version's row id, so
    # a live install of a DIFFERENT version is detected (a distinct
    # library_primitives row) and the upgrade flow is offered instead of a
    # second pipeline being materialised. The branch below is therefore
    # reachable. The boundary is re-applied to the found install: an
    # out-of-team caller's repeat must not receive another team's install id,
    # manifest or entities, and answers exactly like a missing collection.
    existing = await _find_live_install_for_slug(session, org_id, collection)
    if existing is not None:
        if not install_visible_to_viewer(existing.owner_team_id, viewer_team_id):
            raise CollectionInstallError(f"Collection {collection_id} not found")
        if existing.collection_version == collection.version:
            return CollectionInstallResult(install=existing, already_installed=True)
        raise CollectionInstallError(f"Collection '{collection.name}' version {existing.collection_version or 'unknown'} is already installed in this organisation; use the collection upgrade flow to install version {collection.version}")

    # 7. Resolve every declared connector binding to a real, ACTIVE instance in
    # THIS organisation before the write. A template's binding names a type, not
    # a local instance, so persisting it verbatim would leave a graph the live
    # write model rejects and a node that never resolves; an unresolvable type
    # refuses the whole install, before any write.
    await materialise_connector_bindings(session, org_id, bundle["pipeline"]["graph_nodes_json"], item_name=collection.name)

    # 8. Materialise. The owner team is stamped from an explicit assignment or,
    # when omitted, from the SOURCE collection's owner team. Stamping here (not
    # deriving on read) keeps a historical install unambiguous after the
    # collection is re-scoped.
    install = await _materialise_install(
        session,
        org_id=org_id,
        created_by=created_by,
        primitive=collection,
        collection_row_id=collection_row_id,
        resolved_pins=expanded_pins,
        bundle=bundle,
        pipeline_name_override=f"Collection: {collection.name}",
        tier_backend_mapping=tier_mapping,
        owner_team_id=owner_team_id if owner_team_id is not None else collection.owner_team_id,
        licence_gate_baseline=frozen_baseline,
        secret_use_allowed=secret_use_allowed,
        secret_use_actor=secret_use_actor,
    )
    return CollectionInstallResult(install=install, already_installed=False)


async def _resolve_install_primitive(session: AsyncSession, org_id: uuid.UUID, primitive_id: uuid.UUID) -> tuple[LibraryPrimitive, list[LibraryPrimitive]]:
    """Resolve and validate the primitive, returning the pins used to build it."""
    primitive = await _resolve_visible_primitive(session, org_id, primitive_id)
    if primitive is None:
        raise CollectionInstallError(f"Library primitive {primitive_id} not found")
    if primitive.primitive_type not in _INSTALLABLE_PRIMITIVE_TYPES:
        accepted = ", ".join(_INSTALLABLE_PRIMITIVE_TYPES)
        raise CollectionInstallError(f"Library primitive '{primitive.name}' has type '{primitive.primitive_type}', which cannot be installed as a pipeline. Accepted types: {accepted}")
    if primitive.primitive_type == "library_collection" and primitive.status != "published":
        raise CollectionNotPublishedError(f"Collection '{primitive.name}' must be published before installing (current status: {primitive.status})")
    pins = await _resolve_manifest_pins(session, org_id, primitive) if primitive.primitive_type == "library_collection" else [primitive]
    return primitive, pins


async def _prepare_install_bundle(
    session: AsyncSession,
    org_id: uuid.UUID,
    primitive: LibraryPrimitive,
    resolved_pins: list[LibraryPrimitive],
) -> tuple[dict[str, Any], list[LibraryPrimitive]]:
    """Build the install bundle and return the expanded pins it installed."""
    if primitive.primitive_type == "library_collection":
        expanded_pins, resolutions = await _expand_template_agent_reference_pins(session, org_id, resolved_pins)
        bundle = _build_bundle_from_pins(expanded_pins, template_agent_resolutions=resolutions)
        # The collection's own content may declare triggers in addition to its pins.
        bundle["triggers"] = [
            *collect_trigger_declarations(primitive.content_json or {}, owner=primitive.name),
            *bundle["triggers"],
        ]
        return bundle, expanded_pins
    if primitive.primitive_type == "pipeline_template":
        expanded_pins, resolutions = await _expand_template_agent_reference_pins(session, org_id, [primitive])
        return _build_bundle_from_pins(expanded_pins, template_agent_resolutions=resolutions), expanded_pins
    return await _build_bundle_from_legacy_workflow(session, org_id, primitive), resolved_pins


async def _build_install_bundle(
    session: AsyncSession,
    org_id: uuid.UUID,
    primitive: LibraryPrimitive,
    resolved_pins: list[LibraryPrimitive],
) -> dict[str, Any]:
    """Build the install bundle for an installable primitive."""
    bundle, _expanded_pins = await _prepare_install_bundle(session, org_id, primitive, resolved_pins)
    return bundle


async def _check_existing_install(
    session: AsyncSession,
    org_id: uuid.UUID,
    primitive: LibraryPrimitive,
    *,
    viewer_team_id: uuid.UUID | None = None,
) -> LibraryItemInstallResult | None:
    """Return the idempotent result or raise for a different installed version.

    ``viewer_team_id`` (FAR-2883) applies the shared team boundary to the found
    install: a repeat call from a caller outside the install's owner team must
    not receive its id, manifest or entities, and answers as not-found — exactly
    like the batch primitive and the install-scoped REST routes.
    """
    existing = await _find_live_install_for_slug(session, org_id, primitive)
    if existing is None:
        return None
    if not install_visible_to_viewer(existing.owner_team_id, viewer_team_id):
        raise CollectionInstallError(f"Library primitive {primitive.id} not found")
    if existing.collection_version == primitive.version:
        # The outcome is the explicit result field, never an ORM instance marker.
        return LibraryItemInstallResult(install=existing, already_installed=True, primitive_type=primitive.primitive_type)
    raise CollectionInstallError(f"'{primitive.name}' version {existing.collection_version or 'unknown'} is already installed; use the collection upgrade flow to install version {primitive.version}")


async def install_library_item(
    session: AsyncSession,
    org_id: uuid.UUID,
    created_by: uuid.UUID,
    primitive_id: uuid.UUID,
    *,
    trigger_options: TriggerInstallOptions | None = None,
    pipeline_name: str | None = None,
    pipeline_description: str | None = None,
    tier_backend_mapping: Mapping[str, str] | None = None,
    owner_team_id: uuid.UUID | None = None,
    viewer_team_id: uuid.UUID | None = None,
    licence_gate_baseline: Mapping[str, Any] | None = None,
    secret_use_allowed: bool = False,
    secret_use_actor: SecretUseActor | None = None,
) -> LibraryItemInstallResult:
    """Install one library primitive as a real, materialised pipeline (FAR-2838).

    The onboarding wizard's entry point: instead of creating an empty pipeline
    row, it materialises the selected item's bundle graph through the SAME
    ``materialize_import`` engine the collection install uses — one installer,
    never a second one.

    Accepted primitive types are ``library_collection`` (all of its manifest
    pins), ``pipeline_template`` (its embedded agents/graph) and the legacy
    ``workflow`` shape (``{nodes: [{id, agent}], edges, entry}``). Anything else
    raises ``CollectionInstallError`` naming the accepted types.

    A bundle that assembles NO graph nodes is refused with
    ``CollectionInstallError`` naming the item — an installed pipeline with an
    empty graph is never a silent outcome (MAJOR A).

    Idempotent per (organisation, primitive, version): a live install of the
    SAME version returns ``LibraryItemInstallResult(..., already_installed=True)``
    and creates nothing; a live install of a DIFFERENT version raises
    ``CollectionInstallError`` pointing at the collection upgrade flow. A fresh
    install returns ``LibraryItemInstallResult(..., already_installed=False)``.

    The pipeline is named ``pipeline_name`` or the primitive's name, and its
    description is ``pipeline_description`` when supplied, otherwise the
    primitive's own description. The result carries the resolved
    ``primitive_type`` so the caller can apply type-specific feature gating.

    ``tier_backend_mapping`` is the same install-time tier → backend binding
    :func:`install_collection` records (FAR-2958): frozen and validated before
    any write, then stored on the install record so entry edits never rewrite
    it. An entry that declares the mapping step and is installed without one is
    kept, and its readiness report names each unbound tier.

    ``licence_gate_baseline`` is the same install-time acceptance
    :func:`install_collection` records (FAR-2935).

    ``viewer_team_id`` is the caller's team boundary (FAR-2883): a primitive
    owned by another team is answered as not-found on both the fresh and the
    idempotent path, so neither materialises nor reveals content outside the
    caller's team.

    ``trigger_options`` lets a caller control the triggers the entry DECLARES
    (FAR-2931), without a second installer: ``create_triggers=False`` suppresses
    them entirely, and ``trigger_presets`` overrides non-secret scheduling
    fields per declared trigger name (see :func:`_apply_trigger_options`). Both
    default to the existing behaviour, so every prior caller is unchanged;
    credential-bearing trigger configuration can never be supplied through a
    preset.
    """
    options = trigger_options or TriggerInstallOptions()
    # Resolve the primitive with the shared resolver: org-scoped DB row first,
    # then the visible-everywhere built-in registry (ADR 032 §4). A collection
    # is judged on its resolved pins (a nested ``pipeline_template``/``workflow``
    # pin is where its triggers/agents/schemas live), so they are resolved here
    # and reused below rather than twice.
    primitive, resolved_pins = await _resolve_install_primitive(session, org_id, primitive_id)

    # FAR-2883: the fresh-install path applies the same team boundary the
    # idempotent path and the batch primitive apply. A caller outside the
    # primitive's owner team must not materialise it (the created entities would
    # be stamped with another team's owner team) and answers as not-found.
    if not install_visible_to_viewer(primitive.owner_team_id, viewer_team_id):
        raise CollectionInstallError(f"Library primitive {primitive_id} not found")

    # Key the idempotency/different-version check on the item's slug lineage,
    # not just this version's row id: a distinct version of the same primitive
    # lives in a different library_primitives row, so an id-only lookup would
    # miss it and install a second pipeline instead of the documented 422.
    # Checked BEFORE the bundle is built: a repeat install must return without
    # resolving the item's content (which may no longer resolve), and creates
    # nothing. The lineage lookup reads the slug's rows directly, so it does
    # not depend on ``_persist_collection_row`` having run first.
    already_installed = await _check_existing_install(session, org_id, primitive, viewer_team_id=viewer_team_id)
    if already_installed is not None:
        return already_installed

    bundle, resolved_pins = await _prepare_install_bundle(session, org_id, primitive, resolved_pins)
    _enforce_bundle_secret_use(bundle, secret_use_allowed)
    # FAR-2841: apply the caller's trigger choices BEFORE validation, so a
    # suppressed trigger is neither validated nor materialised and a preset is
    # part of the declaration the validator checks.
    bundle["triggers"] = _apply_trigger_options(
        bundle.get("triggers", []),
        create_triggers=options.create_triggers,
        presets=options.trigger_presets,
    )

    # Validate every declared trigger BEFORE any write: an invalid declaration
    # must refuse before ``_persist_collection_row`` writes the backing row or
    # ``materialize_import`` writes the pipeline/agents/schemas.
    await _validate_trigger_declarations_pre_write(
        session,
        org_id=org_id,
        declarations=bundle.get("triggers", []),
        owner=primitive.name,
    )

    # Freeze the install-time tier → backend mapping BEFORE any write, next to
    # the trigger validation: an unknown tier or blank backend id must refuse
    # the install, not leave a persisted row or pipeline behind (FAR-2958).
    tier_mapping = _freeze_install_tier_backend_mapping(primitive, tier_backend_mapping)

    # FAR-2935: freeze the licence-gate baseline before any write (see
    # install_collection). Only an explicit acceptance produces a baseline.
    frozen_baseline = _freeze_licence_gate_baseline(primitive, licence_gate_baseline)

    # Persist the backing row (idempotent on the unique tuple) so the install
    # FK always targets a row that exists on disk.
    collection_row_id = await _persist_collection_row(session, org_id, primitive)

    # A bundle with no graph nodes would install an unusable, empty pipeline —
    # refuse it before any write (MAJOR A).
    _reject_empty_pipeline_graph(bundle, primitive.name)

    # Resolve every declared connector binding to a real, ACTIVE instance in
    # THIS organisation before the write: a template's binding names a type
    # (not a local instance), and persisting it verbatim leaves a graph the live
    # write model rejects and a node that can never resolve. An unresolvable
    # type refuses the whole install, before any write.
    await materialise_connector_bindings(session, org_id, bundle["pipeline"]["graph_nodes_json"], item_name=primitive.name)

    # The pipeline the operator asked for: their name, and their description
    # when supplied, falling back to the primitive's own description (the
    # symmetric default to the name).
    bundle["pipeline"]["description"] = pipeline_description if pipeline_description is not None else primitive.description

    install = await _materialise_install(
        session,
        org_id=org_id,
        created_by=created_by,
        primitive=primitive,
        collection_row_id=collection_row_id,
        resolved_pins=resolved_pins,
        bundle=bundle,
        pipeline_name_override=pipeline_name or primitive.name,
        tier_backend_mapping=tier_mapping,
        owner_team_id=owner_team_id if owner_team_id is not None else primitive.owner_team_id,
        licence_gate_baseline=frozen_baseline,
        secret_use_allowed=secret_use_allowed,
        secret_use_actor=secret_use_actor,
    )
    return LibraryItemInstallResult(install=install, already_installed=False, primitive_type=primitive.primitive_type)


def _pending_prerequisites(install: CollectionInstall) -> list[dict[str, Any]]:
    """Pending connector work recorded on an install, for a per-item outcome."""
    return [dict(entry) for entry in (install.connector_checklist or []) if isinstance(entry, dict) and entry.get("status") == "pending"]


class _InstallHiddenFromViewerError(Exception):
    """Internal control-flow: a per-item install is outside the viewer's team.

    Raised INSIDE the per-bundle savepoint so a fresh install that lands under
    another team is rolled back rather than merely withheld, while an
    already-installed row (no writes to undo) is simply reported as failed. It
    is caught in the batch loop and never escapes.
    """


async def install_collection_batch(
    session: AsyncSession,
    org_id: uuid.UUID,
    created_by: uuid.UUID,
    collection_ids: list[uuid.UUID],
    *,
    owner_team_id: uuid.UUID | None = None,
    viewer_team_id: uuid.UUID | None = None,
    secret_use_allowed: bool = False,
    secret_use_actor: SecretUseActor | None = None,
) -> list[CollectionInstallBatchItem]:
    """Install N library bundles and report an independent outcome per bundle.

    This is the server-side primitive the multi-install UI and a future MCP
    tool share (FAR-2883). Each bundle is materialised through the ONE existing
    installer (:func:`install_library_item`, itself the shared
    ``materialize_import`` body), and each runs inside its own SAVEPOINT, so:

    * entity materialisation stays atomic PER bundle — a failure rolls that
      bundle back and leaves the rest of the batch installed;
    * an already-installed bundle is reported as ``already_installed`` with its
      existing install id instead of aborting the selection;
    * a bundle that cannot be installed is reported as ``failed`` with its
      reason, never an exception that discards the other results.

    ``owner_team_id`` is the explicit team assignment for the whole batch; when
    omitted each bundle falls back to its own collection's owner team.
    ``viewer_team_id`` is the caller's team boundary, applied to EVERY per-item
    outcome — a repeat AND a fresh install. A repeat owned by another team is
    reported as ``failed`` rather than leaking its install id, and a fresh
    install stamped with another team is rolled back inside its savepoint
    rather than returned to the caller.

    Outcomes are returned in request order. ``pending_prerequisites`` names the
    connector work still outstanding for a successful install.
    """
    results: list[CollectionInstallBatchItem] = []
    for collection_id in collection_ids:
        try:
            async with session.begin_nested():
                result = await install_library_item(
                    session,
                    org_id,
                    created_by,
                    collection_id,
                    owner_team_id=owner_team_id,
                    secret_use_allowed=secret_use_allowed,
                    secret_use_actor=secret_use_actor,
                )
                install = result.install
                # FAR-2883: the boundary covers a FRESH install too, not only a
                # repeat. A fresh install is stamped with the collection's owner
                # team, so returning it to an outside caller leaks its
                # id/manifest/entities. Raising here rolls a fresh install back;
                # an already-installed row has no writes to undo.
                if not install_visible_to_viewer(install.owner_team_id, viewer_team_id):
                    raise _InstallHiddenFromViewerError
        except ProgrammingError:
            # A missing table / un-migrated schema is an environment fault, not
            # a per-bundle outcome: surface it instead of reporting N identical
            # "failed" items and letting the caller believe the bundles were bad.
            raise
        except _InstallHiddenFromViewerError:
            results.append(
                CollectionInstallBatchItem(
                    collection_id=collection_id,
                    outcome="failed",
                    reason=f"Collection {collection_id} is installed under a team you cannot see",
                )
            )
            continue
        except PermissionDenied:
            # Permission refusals are NOT per-item failures: the caller lacks
            # secret.use for the whole request. Roll back the current item and
            # abort the batch so the route maps it to 403.
            raise
        except Exception as exc:
            # This is the ONE place a batch swallows an error: each bundle is
            # independently atomic, and the alternative (abort the whole
            # selection) is the defect this primitive exists to remove. The
            # failure is returned with its reason and logged for the operator.
            logger.exception("install_collection_batch: bundle %s failed", collection_id)
            results.append(CollectionInstallBatchItem(collection_id=collection_id, outcome="failed", reason=str(exc)))
            continue
        results.append(
            CollectionInstallBatchItem(
                collection_id=collection_id,
                outcome="already_installed" if result.already_installed else "installed",
                install=install,
                pending_prerequisites=_pending_prerequisites(install),
            )
        )
    return results


async def set_install_tier_backend_mapping(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    install_id: uuid.UUID,
    collection_id: uuid.UUID,
    tier_backend_mapping: Mapping[str, Any],
) -> CollectionInstall:
    """Replace an EXISTING install's tier → backend mapping (FAR-2973).

    The remedy for an install created before every tier was bound: an operator
    can complete the mapping on the live install record instead of uninstalling
    and reinstalling (the install may already own materialised entities, a
    pipeline and a trigger contract).

    Contract:

    * The mapping REPLACES the stored one — the request is the operator's
      complete desired binding, so a tier omitted here becomes unbound and the
      readiness check names it. :func:`build_install_tier_backend_mapping` still
      refuses an unknown tier or a blank backend id (``TierBackendMappingError``).
    * Nothing is re-derived from the entry: the value is written onto the
      install's ``resolved_manifest`` under :data:`INSTALL_CONFIG_KEY`, exactly
      where :func:`unmapped_review_tiers` reads it, so the readiness verdict
      flips (or stays not-ready) on the next read.
    * Only an install whose entry DECLARES the mapping step (or that already
      carries one) can be patched. Refusing the rest keeps an ordinary entry
      from acquiring a mapping requirement it never shipped.
    """
    install = await session.get(CollectionInstall, install_id)
    # A soft-deleted (uninstalled) install is retired history: ``session.get``
    # can resolve it from the session identity map, bypassing the global
    # ``deleted_at IS NULL`` filter, so the guard is explicit (same rule as the
    # install-detail route).
    if install is None or install.deleted_at is not None or install.collection_id != collection_id or install.organisation_id != org_id:
        raise InstallTierBackendMappingNotFoundError(f"Install {install_id} not found for collection {collection_id}")

    existing_config = dict(install.resolved_manifest or {})
    primitive = await session.get(LibraryPrimitive, install.collection_id)
    if not entry_declares_tier_backend_mapping(primitive.content_json if primitive is not None else None) and INSTALL_CONFIG_KEY not in existing_config:
        raise TierBackendMappingNotApplicableError(f"Collection {collection_id} does not declare a review-tier backend mapping; there is none to complete on install {install_id}")

    frozen = build_install_tier_backend_mapping(tier_backend_mapping)
    # Reassign rather than mutate: ``resolved_manifest`` is a plain JSONB column
    # (no MutableDict wrapper), so an in-place update is not change-tracked and
    # would be silently dropped on commit.
    install.resolved_manifest = {**existing_config, **frozen.to_install_config()}
    await session.flush()
    return install
