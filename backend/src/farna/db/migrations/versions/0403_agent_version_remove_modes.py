"""FAR-3518 - explicit remove operations on agent version composition children.

Adds the nullable ``mode`` operation column to ``agent_version_files``,
``agent_version_mcp_servers`` and ``agent_version_secret_refs`` so a child
version can explicitly remove an inherited file, MCP server or secret
reference.  File content/hash and secret reference key become nullable only
for ``remove`` rows; a ``mode`` payload CHECK keeps every include/override row
carrying its full data.  Existing rows default to ``include``.

Revision ID: 0403_agent_version_remove_modes
Revises: 0394_agent_bundle_grants
Create Date: 2026-12-22
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision: str = "0403_agent_version_remove_modes"
down_revision: str | None = "0394_agent_bundle_grants"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_DEFAULT_MODE_SQL = "'include'"
_ADD_FILE_MODE_CHECK_SQL = "ALTER TABLE public.agent_version_files ADD CONSTRAINT ck_agent_version_files_mode CHECK (mode IS NULL OR mode IN ('include', 'override', 'remove')) NOT VALID"
_ADD_FILE_PAYLOAD_CHECK_SQL = "ALTER TABLE public.agent_version_files ADD CONSTRAINT ck_agent_version_files_mode_payload CHECK (coalesce(mode, 'include') = 'remove' OR (content IS NOT NULL AND sha256 IS NOT NULL AND length(sha256) = 64)) NOT VALID"
_ADD_MCP_MODE_CHECK_SQL = "ALTER TABLE public.agent_version_mcp_servers ADD CONSTRAINT ck_agent_version_mcp_servers_mode CHECK (mode IS NULL OR mode IN ('include', 'override', 'repin', 'remove')) NOT VALID"
_ADD_SECRET_MODE_CHECK_SQL = "ALTER TABLE public.agent_version_secret_refs ADD CONSTRAINT ck_agent_version_secret_refs_mode CHECK (mode IS NULL OR mode IN ('include', 'override', 'remove')) NOT VALID"
_ADD_SECRET_PAYLOAD_CHECK_SQL = "ALTER TABLE public.agent_version_secret_refs ADD CONSTRAINT ck_agent_version_secret_refs_mode_payload CHECK (coalesce(mode, 'include') = 'remove' OR (secret_key IS NOT NULL AND substr(secret_key, 1, length('secretref://')) = 'secretref://' AND length(secret_key) > length('secretref://') AND secret_key NOT LIKE '% %')) NOT VALID"
_VALIDATE_FILE_MODE_CHECK_SQL = "ALTER TABLE public.agent_version_files VALIDATE CONSTRAINT ck_agent_version_files_mode"
_VALIDATE_FILE_PAYLOAD_CHECK_SQL = "ALTER TABLE public.agent_version_files VALIDATE CONSTRAINT ck_agent_version_files_mode_payload"
_VALIDATE_MCP_MODE_CHECK_SQL = "ALTER TABLE public.agent_version_mcp_servers VALIDATE CONSTRAINT ck_agent_version_mcp_servers_mode"
_VALIDATE_SECRET_MODE_CHECK_SQL = "ALTER TABLE public.agent_version_secret_refs VALIDATE CONSTRAINT ck_agent_version_secret_refs_mode"
_VALIDATE_SECRET_PAYLOAD_CHECK_SQL = "ALTER TABLE public.agent_version_secret_refs VALIDATE CONSTRAINT ck_agent_version_secret_refs_mode_payload"


def upgrade() -> None:
    op.add_column(
        "agent_version_files",
        sa.Column("mode", sa.String(length=20), nullable=True, server_default=sa.text(_DEFAULT_MODE_SQL)),
    )
    op.add_column(
        "agent_version_mcp_servers",
        sa.Column("mode", sa.String(length=20), nullable=True, server_default=sa.text(_DEFAULT_MODE_SQL)),
    )
    op.add_column(
        "agent_version_secret_refs",
        sa.Column("mode", sa.String(length=20), nullable=True, server_default=sa.text(_DEFAULT_MODE_SQL)),
    )
    op.execute("ALTER TABLE public.agent_version_files ALTER COLUMN content DROP NOT NULL")  # migration-gate: additive-sql
    op.execute("ALTER TABLE public.agent_version_files ALTER COLUMN sha256 DROP NOT NULL")  # migration-gate: additive-sql
    op.execute("ALTER TABLE public.agent_version_secret_refs ALTER COLUMN secret_key DROP NOT NULL")  # migration-gate: additive-sql
    op.execute(_ADD_FILE_MODE_CHECK_SQL)  # migration-gate: additive-sql
    op.execute(_ADD_FILE_PAYLOAD_CHECK_SQL)  # migration-gate: additive-sql
    op.execute(_ADD_MCP_MODE_CHECK_SQL)  # migration-gate: additive-sql
    op.execute(_ADD_SECRET_MODE_CHECK_SQL)  # migration-gate: additive-sql
    op.execute(_ADD_SECRET_PAYLOAD_CHECK_SQL)  # migration-gate: additive-sql
    op.execute(_VALIDATE_FILE_MODE_CHECK_SQL)  # migration-gate: additive-sql
    op.execute(_VALIDATE_FILE_PAYLOAD_CHECK_SQL)  # migration-gate: additive-sql
    op.execute(_VALIDATE_MCP_MODE_CHECK_SQL)  # migration-gate: additive-sql
    op.execute(_VALIDATE_SECRET_MODE_CHECK_SQL)  # migration-gate: additive-sql
    op.execute(_VALIDATE_SECRET_PAYLOAD_CHECK_SQL)  # migration-gate: additive-sql


def downgrade() -> None:
    op.execute("DELETE FROM public.agent_version_files WHERE mode = 'remove'")
    op.execute("DELETE FROM public.agent_version_mcp_servers WHERE mode = 'remove'")
    op.execute("DELETE FROM public.agent_version_secret_refs WHERE mode = 'remove'")
    op.execute("ALTER TABLE public.agent_version_files DROP CONSTRAINT IF EXISTS ck_agent_version_files_mode")
    op.execute("ALTER TABLE public.agent_version_files DROP CONSTRAINT IF EXISTS ck_agent_version_files_mode_payload")
    op.execute("ALTER TABLE public.agent_version_mcp_servers DROP CONSTRAINT IF EXISTS ck_agent_version_mcp_servers_mode")
    op.execute("ALTER TABLE public.agent_version_secret_refs DROP CONSTRAINT IF EXISTS ck_agent_version_secret_refs_mode")
    op.execute("ALTER TABLE public.agent_version_secret_refs DROP CONSTRAINT IF EXISTS ck_agent_version_secret_refs_mode_payload")
    op.execute("ALTER TABLE public.agent_version_files ALTER COLUMN content SET NOT NULL")
    op.execute("ALTER TABLE public.agent_version_files ALTER COLUMN sha256 SET NOT NULL")
    op.execute("ALTER TABLE public.agent_version_secret_refs ALTER COLUMN secret_key SET NOT NULL")
    op.drop_column("agent_version_secret_refs", "mode")
    op.drop_column("agent_version_mcp_servers", "mode")
    op.drop_column("agent_version_files", "mode")
