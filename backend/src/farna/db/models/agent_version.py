"""Farna Agents version and composition models.

An ``agent_versions`` row is an immutable published revision of an agent, with
drafts editable before publish.  Child tables carry the exact snippet, file,
MCP-server and secret-reference composition for a version and are write-once
once the parent version leaves draft.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.agent import _VALID_SCHEMA_PROFILES, AGENT_KINDS
from farna.db.models.base import FK_ACCOUNTS_ID, JSONB_COL, ONDELETE_SET_NULL, OrgScoped

AGENT_VERSION_STATUSES: tuple[str, ...] = ("draft", "published", "archived")
AGENT_VERSION_SOURCES: tuple[str, ...] = ("authored", "migration", "library", "import")
AGENT_VERSION_SNIPPET_MODES: tuple[str, ...] = ("include", "override", "append", "remove")
AGENT_VERSION_FILE_MODES: tuple[str, ...] = ("include", "override", "remove")
AGENT_VERSION_MCP_MODES: tuple[str, ...] = ("include", "override", "repin", "remove")
AGENT_VERSION_SECRET_REF_MODES: tuple[str, ...] = ("include", "override", "remove")

_SECRET_REF_PREFIX = "secretref://"
_AGENT_VERSIONS_ID = "agent_versions.id"
_AGENT_VERSIONS_ORG_ID = "agent_versions.organisation_id"


def _in_check(column: str, values: tuple[str, ...]) -> str:
    ordered = ", ".join(repr(value) for value in values)
    return f"{column} IN ({ordered})"


class AgentVersion(OrgScoped):
    """Immutable published agent revision; drafts remain editable."""

    __tablename__ = "agent_versions"
    __table_args__ = (
        UniqueConstraint("id", "organisation_id", name="uq_agent_versions_id_organisation_id"),
        UniqueConstraint("id", "agent_id", "organisation_id", name="uq_agent_versions_id_agent_id_organisation_id"),
        UniqueConstraint("organisation_id", "agent_id", "version_no", name="uq_agent_versions_org_agent_version_no"),
        ForeignKeyConstraint(
            ["agent_id", "organisation_id"],
            ["agents.id", "agents.organisation_id"],
            ondelete="RESTRICT",
            name="fk_agent_versions_agent",
        ),
        ForeignKeyConstraint(
            ["parent_version_id", "organisation_id"],
            [_AGENT_VERSIONS_ID, _AGENT_VERSIONS_ORG_ID],
            ondelete="RESTRICT",
            name="fk_agent_versions_parent",
        ),
        ForeignKeyConstraint(
            ["input_schema_id", "input_schema_version", "organisation_id"],
            ["schema_versions.schema_id", "schema_versions.version", "schema_versions.organisation_id"],
            ondelete="RESTRICT",
            name="fk_agent_versions_input_schema_version",
        ),
        ForeignKeyConstraint(
            ["output_schema_id", "output_schema_version", "organisation_id"],
            ["schema_versions.schema_id", "schema_versions.version", "schema_versions.organisation_id"],
            ondelete="RESTRICT",
            name="fk_agent_versions_output_schema_version",
        ),
        CheckConstraint(_in_check("status", AGENT_VERSION_STATUSES), name="ck_agent_versions_status"),
        CheckConstraint(_in_check("kind", AGENT_KINDS), name="ck_agent_versions_kind"),
        CheckConstraint(_in_check("source", AGENT_VERSION_SOURCES), name="ck_agent_versions_source"),
        CheckConstraint("version_no > 0", name="ck_agent_versions_version_no"),
        CheckConstraint("(input_schema_id IS NULL) = (input_schema_version IS NULL)", name="ck_agent_versions_input_schema_pair"),
        CheckConstraint("(output_schema_id IS NULL) = (output_schema_version IS NULL)", name="ck_agent_versions_output_schema_pair"),
        CheckConstraint("parent_version_id IS NULL OR parent_version_id <> id", name="ck_agent_versions_parent_not_self"),
        CheckConstraint("harness IS NULL OR kind = 'harness'", name="ck_agent_versions_harness_kind"),
        CheckConstraint(
            f"schema_profile IS NULL OR schema_profile IN ({', '.join(repr(value) for value in _VALID_SCHEMA_PROFILES)})",
            name="ck_agent_versions_schema_profile",
        ),
        CheckConstraint("token_budget IS NULL OR token_budget > 0", name="ck_agent_versions_token_budget"),
        CheckConstraint(
            "(resolved_digest IS NULL OR length(resolved_digest) = 64) AND (bundle_digest IS NULL OR length(bundle_digest) = 64)",
            name="ck_agent_versions_digest_lengths",
        ),
        CheckConstraint(
            "status = 'draft' OR (resolved_json IS NOT NULL AND resolved_digest IS NOT NULL AND bundle_text IS NOT NULL AND bundle_digest IS NOT NULL AND published_at IS NOT NULL AND (kind <> 'harness' OR harness IS NOT NULL))",
            name="ck_agent_versions_published_artifacts",
        ),
        Index("ix_agent_versions_org_agent_status", "organisation_id", "agent_id", "status"),
        Index("ix_agent_versions_parent_version_id", "parent_version_id"),
        Index("ix_agent_versions_model_backend_id", "model_backend_id"),
        Index("ix_agent_versions_parameter_schema_id", "parameter_schema_id"),
        Index("ix_agent_versions_input_schema_pin", "input_schema_id", "input_schema_version", "organisation_id"),
        Index("ix_agent_versions_output_schema_pin", "output_schema_id", "output_schema_version", "organisation_id"),
        Index("ix_agent_versions_created_by", "created_by"),
        Index("ix_agent_versions_published_by", "published_by"),
    )

    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, server_default="draft", default="draft")
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    parent_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True, default=None)
    harness: Mapped[str | None] = mapped_column(String(50), nullable=True, default=None)
    model_class: Mapped[str | None] = mapped_column(String(100), nullable=True, default=None)
    model_backend_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("model_backends.id", ondelete="RESTRICT"),
        nullable=True,
        default=None,
    )
    prompt_template: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    agent_commands: Mapped[list[str] | None] = mapped_column(JSONB_COL, nullable=True, default=None)
    token_budget: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    parameter_schema_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("parameter_schemas.id", ondelete="RESTRICT"),
        nullable=True,
        default=None,
    )
    input_schema_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True, default=None)
    input_schema_version: Mapped[str | None] = mapped_column(String(50), nullable=True, default=None)
    output_schema_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True, default=None)
    output_schema_version: Mapped[str | None] = mapped_column(String(50), nullable=True, default=None)
    schema_profile: Mapped[str | None] = mapped_column(String(30), nullable=True, default=None)
    required_environment_capabilities: Mapped[list[str]] = mapped_column(JSONB_COL, nullable=False, default=list)
    permissions_json: Mapped[dict[str, Any]] = mapped_column(JSONB_COL, nullable=False, default=dict)
    resolved_json: Mapped[dict[str, Any] | None] = mapped_column(JSONB_COL, nullable=True, default=None)
    resolved_digest: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    bundle_text: Mapped[str | None] = mapped_column(Text, nullable=True, default=None)
    bundle_digest: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    source: Mapped[str] = mapped_column(String(20), nullable=False, server_default="authored", default="authored")
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey(FK_ACCOUNTS_ID, ondelete=ONDELETE_SET_NULL),
        nullable=True,
        default=None,
    )
    published_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey(FK_ACCOUNTS_ID, ondelete=ONDELETE_SET_NULL),
        nullable=True,
        default=None,
    )
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, default=None)


class AgentVersionSnippet(OrgScoped):
    """Ordered snippet-version reference with explicit composition mode."""

    __tablename__ = "agent_version_snippets"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agent_version_id", "organisation_id"],
            [_AGENT_VERSIONS_ID, _AGENT_VERSIONS_ORG_ID],
            ondelete="CASCADE",
            name="fk_agent_version_snippets_version",
        ),
        ForeignKeyConstraint(
            ["snippet_version_id", "organisation_id"],
            ["snippet_versions.id", "snippet_versions.organisation_id"],
            ondelete="RESTRICT",
            name="fk_agent_version_snippets_snippet_version",
        ),
        CheckConstraint(_in_check("mode", AGENT_VERSION_SNIPPET_MODES), name="ck_agent_version_snippets_mode"),
        CheckConstraint("ordinal >= 0", name="ck_agent_version_snippets_ordinal"),
        CheckConstraint("target_key <> ''", name="ck_agent_version_snippets_target_key_not_empty"),
        UniqueConstraint("agent_version_id", "ordinal", name="uq_agent_version_snippets_version_ordinal"),
        Index(
            "uq_agent_version_snippets_target_override_remove",
            "agent_version_id",
            "target_key",
            unique=True,
            postgresql_where=text("mode IN ('override', 'remove')"),
            sqlite_where=text("mode IN ('override', 'remove')"),
        ),
        Index("ix_agent_version_snippets_snippet_version_id", "snippet_version_id"),
    )

    agent_version_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    snippet_version_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    mode: Mapped[str] = mapped_column(String(20), nullable=False)
    target_key: Mapped[str] = mapped_column(String(255), nullable=False)
    ordinal: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class AgentVersionFile(OrgScoped):
    """Text file carried by an agent version; paths are unique case-insensitively."""

    __tablename__ = "agent_version_files"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agent_version_id", "organisation_id"],
            [_AGENT_VERSIONS_ID, _AGENT_VERSIONS_ORG_ID],
            ondelete="CASCADE",
            name="fk_agent_version_files_version",
        ),
        CheckConstraint("length(sha256) = 64", name="ck_agent_version_files_sha256_len"),
        CheckConstraint(_in_check("mode", AGENT_VERSION_FILE_MODES), name="ck_agent_version_files_mode"),
        CheckConstraint("coalesce(mode, 'include') = 'remove' OR (content IS NOT NULL AND sha256 IS NOT NULL AND length(sha256) = 64)", name="ck_agent_version_files_mode_payload"),
        CheckConstraint(
            "path <> '' AND path NOT LIKE '/%' AND path NOT LIKE '~%' AND path NOT LIKE '%:%' AND path NOT LIKE '% %' "
            "AND path <> '.' AND path <> '..' AND path NOT LIKE './%' AND path NOT LIKE '../%' AND path NOT LIKE '%/./%' "
            "AND path NOT LIKE '%/../%' AND path NOT LIKE '%/.' AND path NOT LIKE '%/..' AND path NOT LIKE '%./%' "
            "AND path NOT LIKE '%.' AND length(replace(path, '\\', '')) = length(path)",
            name="ck_agent_version_files_path_shape",
        ),
        Index("uq_agent_version_files_version_path", "agent_version_id", text("lower(path)"), unique=True),
    )

    agent_version_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    path: Mapped[str] = mapped_column(String(1024), nullable=False)
    mode: Mapped[str | None] = mapped_column(String(20), nullable=True, server_default="include", default="include")
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)


class AgentVersionMcpServer(OrgScoped):
    """MCP server reference pinned to an observed tools hash."""

    __tablename__ = "agent_version_mcp_servers"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agent_version_id", "organisation_id"],
            [_AGENT_VERSIONS_ID, _AGENT_VERSIONS_ORG_ID],
            ondelete="CASCADE",
            name="fk_agent_version_mcp_servers_version",
        ),
        ForeignKeyConstraint(
            ["mcp_server_id", "organisation_id"],
            ["mcp_servers.id", "mcp_servers.organisation_id"],
            ondelete="RESTRICT",
            name="fk_agent_version_mcp_servers_server",
        ),
        CheckConstraint("tools_hash IS NULL OR length(tools_hash) = 64", name="ck_agent_version_mcp_servers_tools_hash_len"),
        CheckConstraint(_in_check("mode", AGENT_VERSION_MCP_MODES), name="ck_agent_version_mcp_servers_mode"),
        UniqueConstraint("agent_version_id", "mcp_server_id", name="uq_agent_version_mcp_servers_version_server"),
        Index("ix_agent_version_mcp_servers_mcp_server_id", "mcp_server_id"),
    )

    agent_version_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    mcp_server_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    mode: Mapped[str | None] = mapped_column(String(20), nullable=True, server_default="include", default="include")
    tools_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    allowed_tools_json: Mapped[list[str] | None] = mapped_column(JSONB_COL, nullable=True, default=None)


class AgentVersionSecretRef(OrgScoped):
    """Reference-only secret binding for an agent version (never a literal value)."""

    __tablename__ = "agent_version_secret_refs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["agent_version_id", "organisation_id"],
            [_AGENT_VERSIONS_ID, _AGENT_VERSIONS_ORG_ID],
            ondelete="CASCADE",
            name="fk_agent_version_secret_refs_version",
        ),
        UniqueConstraint("agent_version_id", "env_var", name="uq_agent_version_secret_refs_version_env_var"),
        CheckConstraint("env_var <> ''", name="ck_agent_version_secret_refs_env_var_not_empty"),
        CheckConstraint(_in_check("mode", AGENT_VERSION_SECRET_REF_MODES), name="ck_agent_version_secret_refs_mode"),
        CheckConstraint(
            f"substr(secret_key, 1, {len(_SECRET_REF_PREFIX)}) = '{_SECRET_REF_PREFIX}' AND length(secret_key) > {len(_SECRET_REF_PREFIX)} AND length(secret_key) <= 255 AND secret_key NOT LIKE '% %'",
            name="ck_agent_version_secret_refs_reference_only",
        ),
        CheckConstraint(
            f"coalesce(mode, 'include') = 'remove' OR (secret_key IS NOT NULL AND substr(secret_key, 1, {len(_SECRET_REF_PREFIX)}) = '{_SECRET_REF_PREFIX}' AND length(secret_key) > {len(_SECRET_REF_PREFIX)} AND secret_key NOT LIKE '% %')",
            name="ck_agent_version_secret_refs_mode_payload",
        ),
    )

    agent_version_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    env_var: Mapped[str] = mapped_column(String(255), nullable=False)
    mode: Mapped[str | None] = mapped_column(String(20), nullable=True, server_default="include", default="include")
    secret_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    purpose: Mapped[str | None] = mapped_column(String(255), nullable=True, default=None)
