"""FAR-3516 - backfill existing Agents into published inline ``agent_versions`` v1.

Every existing ``agents`` row becomes a published ``agent_versions`` row at
``version_no = 1`` with ``kind = 'inline_llm'`` and ``source = 'migration'``,
copying every frozen field an inline snapshot overlays (``prompt_template``,
``model_backend_id``, ``agent_commands``, ``token_budget``,
``parameter_schema_id``, the input/output schema pins, ``schema_profile`` and
``required_environment_capabilities``) into the immutable version row. The
agent id is preserved so existing ``agent_id`` node references stay valid, the
legacy columns remain live, and ``agents.current_version_id`` points at the new
v1 row. Missing ``slug`` values are assigned collision-safely per organisation
before the agent row is updated; an existing slug is never rewritten.

``prompt_version_history`` is legacy read-only data and is neither copied into
versions nor used to fabricate earlier version rows; every backfilled agent
starts its version history at v1.

The canonical resolved model and runner-bundle projection are computed by a
self-contained frozen copy of the canonicalisation in
``farna.db.crud.agent_version`` (migrations never import application modules;
a test pins the two implementations to identical output). They are stored with
their SHA-256 digests so the published-artifacts CHECK constraint is satisfied
without a live resolver.

The backfill is idempotent: rows with ``current_version_id`` set are skipped,
an existing published v1 is only linked, slugs are only written where NULL, and
re-running the statement pass changes nothing. Every write is parameterised
DML on the migration's own transaction (no ``ALTER TYPE``, no table rewrite,
no side connection). The migration role is BYPASSRLS so the pass sees every
organisation.

Downgrade leaves the backfilled versions and slugs in place: the rows are
additive, published versions are immutable, and the legacy columns remain the
source of truth for the previous release. Re-upgrading is a no-op.

Revision ID: 0401_farna_agent_backfill
Revises: 0400_workspace_rules
Create Date: 2026-12-21
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from collections.abc import Sequence
from typing import Any, NamedTuple

import sqlalchemy as sa
from alembic import op

revision: str = "0401_farna_agent_backfill"
down_revision: str | None = "0400_workspace_rules"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_INLINE_KIND = "inline_llm"
_RESOLVED_MODEL_SCHEMA_VERSION = 1
_RUNNER_BUNDLE_SCHEMA_VERSION = 1
_FROZEN_BACKFILL_SCHEMA = "farna-agent-resolved-v1"
_SLUG_MAX_LENGTH = 255
_DEFAULT_AGENT_SLUG = "agent"
_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")

_SELECT_AGENTS_SQL = sa.text(
    "SELECT id, organisation_id, account_id, name, slug, kind, current_version_id, "
    "prompt_template, model_backend_id, agent_commands, token_budget, parameter_schema_id, "
    "input_schema_id, input_schema_version, output_schema_id, output_schema_version, "
    "schema_profile, required_environment_capabilities, created_at "
    "FROM public.agents ORDER BY organisation_id, created_at, id"
)
_SELECT_V1_SQL = sa.text("SELECT organisation_id, agent_id, id, status FROM public.agent_versions WHERE version_no = 1")
_INSERT_VERSION_SQL = sa.text(
    "INSERT INTO public.agent_versions ("
    "id, organisation_id, agent_id, version_no, status, kind, parent_version_id, harness, model_class, "
    "model_backend_id, prompt_template, agent_commands, token_budget, parameter_schema_id, "
    "input_schema_id, input_schema_version, output_schema_id, output_schema_version, schema_profile, "
    "required_environment_capabilities, permissions_json, resolved_json, resolved_digest, bundle_text, "
    "bundle_digest, source, created_by, published_by, published_at"
    ") VALUES ("
    ":id, :organisation_id, :agent_id, 1, 'published', :kind, NULL, NULL, NULL, "
    ":model_backend_id, :prompt_template, CAST(:agent_commands AS jsonb), :token_budget, :parameter_schema_id, "
    ":input_schema_id, :input_schema_version, :output_schema_id, :output_schema_version, :schema_profile, "
    "CAST(:required_environment_capabilities AS jsonb), CAST('{}' AS jsonb), CAST(:resolved_json AS jsonb), "
    ":resolved_digest, :bundle_text, :bundle_digest, :source, :created_by, :published_by, CURRENT_TIMESTAMP"
    ")"
)
_UPDATE_SLUG_SQL = sa.text("UPDATE public.agents SET slug = :slug WHERE id = :id AND organisation_id = :organisation_id AND slug IS NULL")
_UPDATE_CURRENT_VERSION_SQL = sa.text("UPDATE public.agents SET current_version_id = :version_id WHERE id = :id AND organisation_id = :organisation_id AND current_version_id IS NULL")


def _slugify_agent_name(name: str) -> str:
    slug = _SLUG_NON_ALNUM_RE.sub("-", name.lower()).strip("-")
    slug = slug[:_SLUG_MAX_LENGTH].strip("-")
    return slug or _DEFAULT_AGENT_SLUG


def _collision_safe_slug(base: str, taken: set[str]) -> str:
    candidate_base = base or _DEFAULT_AGENT_SLUG
    if candidate_base not in taken:
        return candidate_base
    suffix_number = 2
    while True:
        suffix = f"-{suffix_number}"
        prefix = candidate_base[: _SLUG_MAX_LENGTH - len(suffix)].rstrip("-")
        candidate = f"{prefix}{suffix}"
        if candidate not in taken:
            return candidate
        suffix_number += 1


def _canonical_json_text(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _uuid_str(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _json_value(value: Any) -> Any:
    if isinstance(value, str):
        return json.loads(value)
    return value


def _agent_commands(value: Any) -> list[Any] | None:
    loaded = _json_value(value)
    if loaded is None:
        return None
    return list(loaded)


def _capabilities(value: Any) -> list[Any]:
    loaded = _json_value(value)
    if loaded is None:
        return []
    return list(loaded)


def _schema_pair(schema_id: Any, schema_version: Any) -> tuple[Any, Any]:
    if schema_id is None or schema_version is None:
        return None, None
    return schema_id, schema_version


class _InlineContent(NamedTuple):
    """Frozen inline content fields for one backfilled agent version."""

    prompt_template: Any
    model_backend_id: Any = None
    agent_commands: list[Any] | None = None
    token_budget: int | None = None
    parameter_schema_id: Any = None
    input_schema_id: Any = None
    input_schema_version: str | None = None
    output_schema_id: Any = None
    output_schema_version: str | None = None
    schema_profile: str | None = None
    required_environment_capabilities: list[Any] | None = None


def _build_inline_artifacts(
    *,
    agent_id: Any,
    version_id: Any,
    organisation_id: Any,
    version_no: int,
    source: str,
    content: _InlineContent,
) -> dict[str, Any]:
    capabilities = list(content.required_environment_capabilities or [])
    commands = list(content.agent_commands) if content.agent_commands is not None else None
    input_schema_id, input_schema_version = _schema_pair(content.input_schema_id, content.input_schema_version)
    output_schema_id, output_schema_version = _schema_pair(content.output_schema_id, content.output_schema_version)
    resolved = {
        "schema_version": _RESOLVED_MODEL_SCHEMA_VERSION,
        "kind": _INLINE_KIND,
        "agent_id": str(agent_id),
        "organisation_id": str(organisation_id),
        "parent_version_id": None,
        "harness": None,
        "model_class": None,
        "model_backend_id": _uuid_str(content.model_backend_id),
        "prompt_template": content.prompt_template,
        "agent_commands": commands,
        "token_budget": content.token_budget,
        "parameter_schema_id": _uuid_str(content.parameter_schema_id),
        "input_schema_id": _uuid_str(input_schema_id),
        "input_schema_version": input_schema_version,
        "output_schema_id": _uuid_str(output_schema_id),
        "output_schema_version": output_schema_version,
        "schema_profile": content.schema_profile,
        "required_environment_capabilities": capabilities,
        "permissions": {},
        "role_snippets": [],
        "guidance_snippets": [],
        "files": [],
        "mcp_servers": [],
        "secret_refs": [],
        "provenance": {
            "source": source,
            "frozen_backfill_schema": _FROZEN_BACKFILL_SCHEMA,
        },
    }
    bundle: dict[str, Any] = {
        "schemaVersion": _RUNNER_BUNDLE_SCHEMA_VERSION,
        "agentId": str(agent_id),
        "agentVersionId": str(version_id),
        "organisationId": str(organisation_id),
        "versionNo": version_no,
        "kind": _INLINE_KIND,
        "harness": None,
        "modelClass": None,
        "modelBackendId": _uuid_str(content.model_backend_id),
        "promptTemplate": content.prompt_template,
        "agentCommands": commands,
        "tokenBudget": content.token_budget,
        "parameterSchemaId": _uuid_str(content.parameter_schema_id),
        "inputSchemaId": _uuid_str(input_schema_id),
        "inputSchemaVersion": input_schema_version,
        "outputSchemaId": _uuid_str(output_schema_id),
        "outputSchemaVersion": output_schema_version,
        "schemaProfile": content.schema_profile,
        "requiredEnvironmentCapabilities": capabilities,
        "permissions": {},
        "files": [],
        "mcpServers": [],
    }
    resolved_text = _canonical_json_text(resolved)
    bundle_text = _canonical_json_text(bundle)
    return {
        "resolved_json": resolved,
        "resolved_text": resolved_text,
        "resolved_digest": _sha256_hex(resolved_text),
        "bundle_text": bundle_text,
        "bundle_digest": _sha256_hex(bundle_text),
    }


def _taken_slugs_by_org(rows: Sequence[Any]) -> dict[str, set[str]]:
    taken_by_org: dict[str, set[str]] = {}
    for row in rows:
        record = row._mapping
        org_key = str(record["organisation_id"])
        taken = taken_by_org.setdefault(org_key, set())
        if record["slug"] is not None:
            taken.add(str(record["slug"]))
    return taken_by_org


def _assign_slug_if_missing(connection: Any, record: Any, taken: set[str]) -> int:
    if record["slug"] is not None:
        return 0
    org_key = str(record["organisation_id"])
    slug = _collision_safe_slug(_slugify_agent_name(str(record["name"])), taken)
    taken.add(slug)
    connection.execute(_UPDATE_SLUG_SQL, {"slug": slug, "id": str(record["id"]), "organisation_id": org_key})
    return 1


def _insert_backfilled_version(connection: Any, record: Any, org_key: str, agent_key: str) -> None:
    org_id = record["organisation_id"]
    agent_id = record["id"]
    version_id = uuid.uuid4()
    commands = _agent_commands(record["agent_commands"])
    capabilities = _capabilities(record["required_environment_capabilities"])
    input_schema_id, input_schema_version = _schema_pair(record["input_schema_id"], record["input_schema_version"])
    output_schema_id, output_schema_version = _schema_pair(record["output_schema_id"], record["output_schema_version"])
    artifacts = _build_inline_artifacts(
        agent_id=agent_id,
        version_id=version_id,
        organisation_id=org_id,
        version_no=1,
        source="migration",
        content=_InlineContent(
            prompt_template=record["prompt_template"],
            model_backend_id=record["model_backend_id"],
            agent_commands=commands,
            token_budget=record["token_budget"],
            parameter_schema_id=record["parameter_schema_id"],
            input_schema_id=input_schema_id,
            input_schema_version=input_schema_version,
            output_schema_id=output_schema_id,
            output_schema_version=output_schema_version,
            schema_profile=record["schema_profile"],
            required_environment_capabilities=capabilities,
        ),
    )
    connection.execute(
        _INSERT_VERSION_SQL,
        {
            "id": str(version_id),
            "organisation_id": org_key,
            "agent_id": agent_key,
            "kind": _INLINE_KIND,
            "model_backend_id": _uuid_str(record["model_backend_id"]),
            "prompt_template": record["prompt_template"],
            "agent_commands": json.dumps(commands) if commands is not None else None,
            "token_budget": record["token_budget"],
            "parameter_schema_id": _uuid_str(record["parameter_schema_id"]),
            "input_schema_id": _uuid_str(input_schema_id),
            "input_schema_version": input_schema_version,
            "output_schema_id": _uuid_str(output_schema_id),
            "output_schema_version": output_schema_version,
            "schema_profile": record["schema_profile"],
            "required_environment_capabilities": json.dumps(capabilities),
            "resolved_json": artifacts["resolved_text"],
            "resolved_digest": artifacts["resolved_digest"],
            "bundle_text": artifacts["bundle_text"],
            "bundle_digest": artifacts["bundle_digest"],
            "source": "migration",
            "created_by": _uuid_str(record["account_id"]),
            "published_by": _uuid_str(record["account_id"]),
        },
    )
    connection.execute(_UPDATE_CURRENT_VERSION_SQL, {"version_id": str(version_id), "id": agent_key, "organisation_id": org_key})


def _backfill_agent_row(
    connection: Any,
    record: Any,
    v1_versions: dict[tuple[str, str], tuple[Any, str]],
    taken: set[str],
) -> tuple[int, int, int]:
    org_key = str(record["organisation_id"])
    agent_key = str(record["id"])
    kind = record["kind"]
    if kind not in (None, _INLINE_KIND):
        raise RuntimeError(f"agent {agent_key} has kind {kind!r}; only inline_llm agents can be backfilled")
    slugs_assigned = _assign_slug_if_missing(connection, record, taken)
    if record["current_version_id"] is not None:
        return 0, 0, slugs_assigned
    existing = v1_versions.get((org_key, agent_key))
    if existing is not None:
        if existing[1] != "published":
            raise RuntimeError(f"agent {agent_key} already has a non-published v1 version {existing[0]}")
        connection.execute(_UPDATE_CURRENT_VERSION_SQL, {"version_id": str(existing[0]), "id": agent_key, "organisation_id": org_key})
        return 0, 1, slugs_assigned
    _insert_backfilled_version(connection, record, org_key, agent_key)
    return 1, 0, slugs_assigned


def backfill_agent_rows(connection: Any, rows: Sequence[Any]) -> tuple[int, int, int]:
    """Apply the idempotent backfill to the fetched agent rows; returns created/linked/slug counts."""
    if not rows:
        return 0, 0, 0
    v1_rows = connection.execute(_SELECT_V1_SQL).all()  # migration-gate: data-only
    v1_versions: dict[tuple[str, str], tuple[Any, str]] = {(str(row[0]), str(row[1])): (row[2], str(row[3])) for row in v1_rows}
    taken_by_org = _taken_slugs_by_org(rows)
    versions_created = 0
    versions_linked = 0
    slugs_assigned = 0
    for row in rows:
        record = row._mapping
        created, linked, slugged = _backfill_agent_row(
            connection,
            record,
            v1_versions,
            taken_by_org[str(record["organisation_id"])],
        )
        versions_created += created
        versions_linked += linked
        slugs_assigned += slugged
    return versions_created, versions_linked, slugs_assigned


def upgrade() -> None:
    connection = op.get_bind()
    if connection.dialect.name != "postgresql":
        return
    rows = connection.execute(_SELECT_AGENTS_SQL).all()  # migration-gate: data-only
    backfill_agent_rows(connection, rows)


def downgrade() -> None:
    """Leave backfilled versions and slugs in place; the change is additive data."""
