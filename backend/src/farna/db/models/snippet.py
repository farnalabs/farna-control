"""Farna Agents snippet library models.

Snippet folders, snippets, immutable snippet versions, tags and the snippet-tag
join table.  All tables are org-scoped with database RLS on ``organisation_id``.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import (
    CheckConstraint,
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

from farna.db.models.base import FK_ACCOUNTS_ID, JSONB_COL, ONDELETE_SET_NULL, OrgScoped, SoftDeleteMixin

SNIPPET_KINDS: tuple[str, ...] = ("role", "guidance")
_NAME_NOT_EMPTY_SQL = "name <> ''"
_DELETED_AT_IS_NULL = "deleted_at IS NULL"


class SnippetFolder(SoftDeleteMixin, OrgScoped):
    """Org-scoped folder for snippets; folder names are unique per live workspace parent."""

    __tablename__ = "snippet_folders"
    __table_args__ = (
        UniqueConstraint("id", "organisation_id", name="uq_snippet_folders_id_organisation_id"),
        ForeignKeyConstraint(
            ["parent_id", "organisation_id"],
            ["snippet_folders.id", "snippet_folders.organisation_id"],
            ondelete="RESTRICT",
            name="fk_snippet_folders_parent",
        ),
        CheckConstraint(_NAME_NOT_EMPTY_SQL, name="ck_snippet_folders_name_not_empty"),
        Index(
            "uq_snippet_folders_live_name",
            text("organisation_id"),
            text("workspace_id"),
            text("coalesce(parent_id, '00000000-0000-0000-0000-000000000000')"),
            text("lower(name)"),
            unique=True,
            postgresql_where=text(_DELETED_AT_IS_NULL),
            sqlite_where=text(_DELETED_AT_IS_NULL),
        ),
        Index("ix_snippet_folders_parent_id", "parent_id"),
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)
    parent_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), nullable=True, default=None)
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=True, index=True)


class Snippet(SoftDeleteMixin, OrgScoped):
    """Org-scoped snippet identity; live slugs are unique per organisation."""

    __tablename__ = "snippets"
    __table_args__ = (
        UniqueConstraint("id", "organisation_id", name="uq_snippets_id_organisation_id"),
        CheckConstraint(f"kind IN ({', '.join(repr(value) for value in SNIPPET_KINDS)})", name="ck_snippets_kind"),
        CheckConstraint("slug <> ''", name="ck_snippets_slug_not_empty"),
        CheckConstraint(_NAME_NOT_EMPTY_SQL, name="ck_snippets_name_not_empty"),
        CheckConstraint("visibility IN ('org', 'team')", name="ck_snippets_visibility"),
        CheckConstraint("visibility = 'org' OR owner_team_id IS NOT NULL", name="ck_snippets_team_owner"),
        Index(
            "uq_snippets_org_slug_live",
            "organisation_id",
            "slug",
            unique=True,
            postgresql_where=text(_DELETED_AT_IS_NULL),
            sqlite_where=text(_DELETED_AT_IS_NULL),
        ),
        Index("ix_snippets_folder_id", "folder_id"),
        Index("ix_snippets_org_folder_updated", "organisation_id", "folder_id", "updated_at"),
    )

    folder_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey("snippet_folders.id", ondelete=ONDELETE_SET_NULL),
        nullable=True,
        default=None,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(255), nullable=False)
    kind: Mapped[str] = mapped_column(String(20), nullable=False)
    visibility: Mapped[str] = mapped_column(String(10), nullable=False, server_default="org")
    owner_team_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("teams.id", ondelete="RESTRICT"), nullable=True, index=True)
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(), ForeignKey("workspaces.id", ondelete="RESTRICT"), nullable=True, index=True)


class SnippetVersion(OrgScoped):
    """Immutable versioned snippet body and guidance config JSON."""

    __tablename__ = "snippet_versions"
    __table_args__ = (
        UniqueConstraint("id", "organisation_id", name="uq_snippet_versions_id_organisation_id"),
        UniqueConstraint("snippet_id", "version_no", name="uq_snippet_versions_snippet_version_no"),
        ForeignKeyConstraint(
            ["snippet_id", "organisation_id"],
            ["snippets.id", "snippets.organisation_id"],
            ondelete="RESTRICT",
            name="fk_snippet_versions_snippet",
        ),
        CheckConstraint("version_no > 0", name="ck_snippet_versions_version_no"),
        CheckConstraint("length(body_sha256) = 64", name="ck_snippet_versions_body_sha256_len"),
        Index("ix_snippet_versions_created_by", "created_by"),
    )

    snippet_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    body_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    config_json: Mapped[dict[str, Any]] = mapped_column(JSONB_COL, nullable=False, default=dict)
    created_by: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(),
        ForeignKey(FK_ACCOUNTS_ID, ondelete=ONDELETE_SET_NULL),
        nullable=True,
        default=None,
    )


class Tag(OrgScoped):
    """Org-scoped tag vocabulary for snippet filtering."""

    __tablename__ = "tags"
    __table_args__ = (
        UniqueConstraint("organisation_id", "name", name="uq_tags_org_name"),
        UniqueConstraint("id", "organisation_id", name="uq_tags_id_organisation_id"),
        CheckConstraint(_NAME_NOT_EMPTY_SQL, name="ck_tags_name_not_empty"),
    )

    name: Mapped[str] = mapped_column(String(255), nullable=False)


class SnippetTag(OrgScoped):
    """Join row attaching a tag to a snippet."""

    __tablename__ = "snippet_tags"
    __table_args__ = (
        ForeignKeyConstraint(
            ["snippet_id", "organisation_id"],
            ["snippets.id", "snippets.organisation_id"],
            ondelete="CASCADE",
            name="fk_snippet_tags_snippet",
        ),
        ForeignKeyConstraint(
            ["tag_id", "organisation_id"],
            ["tags.id", "tags.organisation_id"],
            ondelete="CASCADE",
            name="fk_snippet_tags_tag",
        ),
        UniqueConstraint("snippet_id", "tag_id", name="uq_snippet_tags_snippet_tag"),
        Index("ix_snippet_tags_tag_id", "tag_id"),
    )

    snippet_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
    tag_id: Mapped[uuid.UUID] = mapped_column(Uuid(), nullable=False)
