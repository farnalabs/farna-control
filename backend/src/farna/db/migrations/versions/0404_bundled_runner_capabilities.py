"""Backfill runner capability tokens onto existing live seeded profiles.

FAR-3520 makes harness agent versions require the effective EnvironmentProfile
to advertise ``harness:<target>`` plus the version's required capabilities. New
orgs seed the Bundled Runner (Docker) and Kubernetes Runner profiles with
``harness:opencodev1`` and ``bootstrapper:farna-bootstrapper``, but an upgraded
deployment already carries live seeded rows with ``capabilities_json = []``
(seeding is idempotent and skips existing rows; capabilities are operator-owned
in drift and apply). Without this backfill the first harness agent fails at
snapshot mint against that pre-existing default profile.

The backfill unions the two shipped capability tokens into every live seeded
runner profile row (``runner_docker`` identifies the seeded Docker template and
the ``kubernetes`` row is seeded when it carries the ``Kubernetes Runner``
name), preserving existing operator-configured tokens and their order,
deduplicating any token the operator already declared.

Migration numbering note: this backfill was authored on top of
``0393_snapshot_agent_pins``. On merge with main's concurrent migration chain
its numbering and parent were reconciled: it is now numbered ``0404`` and
parents main's head ``0395_secret_use_grandfather``.

Downgrade: intentionally a no-op. The union cannot be reversed losslessly
because an operator may already have advertised either token before this
upgrade, and removing a capability token from a live profile could strand an
agent or runner that now relies on it.

Revision ID: 0404_bundled_runner_capabilities
Revises: 0395_secret_use_grandfather
Create Date: 2026-12-22
"""

from __future__ import annotations

from alembic import op

revision: str = "0404_bundled_runner_capabilities"
down_revision: str | None = "0395_secret_use_grandfather"
branch_labels: tuple[str, ...] | None = None
depends_on: tuple[str, ...] | None = None

_BACKFILL_SQL = """
UPDATE public.environment_profiles AS profile
SET capabilities_json = merged.capabilities_json
FROM (
    SELECT dedup.id,
           COALESCE(jsonb_agg(to_jsonb(dedup.token) ORDER BY dedup.first_position), '[]'::jsonb) AS capabilities_json
    FROM (
        SELECT existing.id,
               tokens.token,
               MIN(tokens.position) AS first_position
        FROM public.environment_profiles AS existing
        CROSS JOIN LATERAL jsonb_array_elements_text(
            (CASE WHEN jsonb_typeof(existing.capabilities_json) = 'array' THEN existing.capabilities_json ELSE '[]'::jsonb END)
            || '["harness:opencodev1", "bootstrapper:farna-bootstrapper"]'::jsonb
        ) WITH ORDINALITY AS tokens(token, position)
        WHERE existing.deleted_at IS NULL
          AND (
              existing.provider_type = 'runner_docker'
              OR (existing.provider_type = 'kubernetes' AND existing.name = 'Kubernetes Runner')
          )
        GROUP BY existing.id, tokens.token
    ) AS dedup
    GROUP BY dedup.id
) AS merged
WHERE profile.id = merged.id
"""


def upgrade() -> None:
    # migration-gate: data-only
    op.execute(_BACKFILL_SQL)


def downgrade() -> None:
    """Convergent union backfill; see the module docstring for why no reversal is applied."""
