import uuid
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import JSONB_COL, JSONB_COL_NONE_AS_NULL, OrgScoped, SoftDeleteMixin

# Repeated FK ondelete behaviour (S1192).
_ONDELETE_SET_NULL = "SET NULL"

# FAR-900: valid schema_profile values — MUST match get_args(SchemaProfile) from
# farna.core.schema_registry.rendering.  Kept static here because the DB layer
# must not import core (import-linter contract).  A test asserts consistency.
_VALID_SCHEMA_PROFILES = ("verbatim", "provider-strict", "runtime-sdk")

AGENT_KINDS: tuple[str, ...] = ("inline_llm", "harness")


class Agent(SoftDeleteMixin, OrgScoped):
    __tablename__ = "agents"
    __table_args__ = (
        ForeignKeyConstraint(
            ["input_schema_id", "input_schema_version", "organisation_id"],
            [
                "schema_versions.schema_id",
                "schema_versions.version",
                "schema_versions.organisation_id",
            ],
            name="fk_agents_input_schema_version",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["output_schema_id", "output_schema_version", "organisation_id"],
            [
                "schema_versions.schema_id",
                "schema_versions.version",
                "schema_versions.organisation_id",
            ],
            name="fk_agents_output_schema_version",
            ondelete="RESTRICT",
        ),
        CheckConstraint("token_budget IS NULL OR token_budget > 0", name="ck_agents_token_budget"),
        CheckConstraint("max_input_length IS NULL OR max_input_length > 0", name="ck_agents_max_input_length"),
        # FAR-900: schema_profile must be one of the valid literal values.
        CheckConstraint(
            "schema_profile IS NULL OR schema_profile IN ('verbatim', 'provider-strict', 'runtime-sdk')",
            name="ck_agents_schema_profile",
        ),
        CheckConstraint(
            "kind IS NOT NULL AND kind IN (" + ", ".join(repr(value) for value in AGENT_KINDS) + ")",
            name="ck_agents_kind",
        ),
        CheckConstraint("visibility IN ('org', 'team')", name="ck_agents_visibility"),
        CheckConstraint("visibility = 'org' OR owner_team_id IS NOT NULL", name="ck_agents_team_owner"),
        Index("uq_agents_id_organisation_id", "id", "organisation_id", unique=True),
        Index(
            "uq_agents_org_slug_live",
            "organisation_id",
            "slug",
            unique=True,
            postgresql_where=text("slug IS NOT NULL AND deleted_at IS NULL"),
            sqlite_where=text("slug IS NOT NULL AND deleted_at IS NULL"),
        ),
    )

    is_executable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    prompt_always_visible: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    template_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("composite_templates.id", ondelete=_ONDELETE_SET_NULL), nullable=True, default=None)
    agent_commands: Mapped[list[str] | None] = mapped_column(JSONB_COL, nullable=True, default=None)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(String(2000))
    input_schema_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    input_schema_version: Mapped[str | None] = mapped_column(String(50), nullable=True)
    output_schema_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True)
    output_schema_version: Mapped[str | None] = mapped_column(String(50), nullable=True)
    prompt_template: Mapped[str] = mapped_column(Text, nullable=False)
    prompt_version_history: Mapped[list[dict[str, Any]]] = mapped_column(JSONB_COL, nullable=False, default=list)
    model_backend_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("model_backends.id", ondelete="RESTRICT"), nullable=True, index=True)
    connector_type_refs: Mapped[list[dict[str, Any]]] = mapped_column(JSONB_COL, nullable=False, default=list)
    required_environment_capabilities: Mapped[list[str]] = mapped_column(JSONB_COL, nullable=False, default=list)
    catalogue_source: Mapped[dict[str, Any] | None] = mapped_column(JSONB_COL_NONE_AS_NULL, nullable=True, default=None)
    checks: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB_COL, nullable=True, default=None)
    retry_policy: Mapped[dict[str, Any]] = mapped_column(JSONB_COL, nullable=False, default=dict)
    max_input_length: Mapped[int | None] = mapped_column(Integer)
    token_budget: Mapped[int | None] = mapped_column(Integer)
    library_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("library_primitives.id", ondelete=_ONDELETE_SET_NULL), index=True)
    parameter_schema_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("parameter_schemas.id", ondelete="RESTRICT"), nullable=True, index=True)
    collection_install_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("collection_install.install_id", ondelete=_ONDELETE_SET_NULL), nullable=True, index=True)
    account_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False, index=True)
    # FAR-900: Agent-level default schema_profile.  NULL = verbatim (identity).
    # Node-level schema_profile overrides this; absent on both = verbatim.
    schema_profile: Mapped[str | None] = mapped_column(String(30), nullable=True, default=None)
    slug: Mapped[str | None] = mapped_column(String(255), nullable=True, default=None)
    kind: Mapped[str | None] = mapped_column(String(20), nullable=True, server_default="inline_llm", default="inline_llm")
    current_version_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True, default=None, index=True)
    visibility: Mapped[str] = mapped_column(String(10), nullable=False, server_default="org")
    owner_team_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("teams.id", ondelete="RESTRICT"), nullable=True, index=True)
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=True, index=True)
