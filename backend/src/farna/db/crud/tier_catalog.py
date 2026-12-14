"""CRUD for TierCatalog and FeatureFlagCatalog."""

from typing import Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.models.tier_catalog import FeatureFlagCatalog, TierCatalog


async def list_tiers(session: AsyncSession) -> list[dict[str, Any]]:
    result = await session.execute(select(TierCatalog).order_by(TierCatalog.rank))
    return [
        {
            "tier_id": t.tier_id,
            "label": t.label,
            "rank": t.rank,
            "requires_license": t.requires_license,
            "description": t.description,
        }
        for t in result.scalars().all()
    ]


async def get_feature_flag(name: str, session: AsyncSession) -> dict[str, Any] | None:
    result = await session.execute(select(FeatureFlagCatalog).where(FeatureFlagCatalog.name == name))
    flag = result.scalar_one_or_none()
    if flag is None:
        return None
    return {
        "name": flag.name,
        "description": flag.description,
        "tier_id": flag.tier_id,
        "depends_on": flag.depends_on,
        "is_active": flag.is_active,
    }


async def list_feature_flags(session: AsyncSession) -> list[dict[str, Any]]:
    result = await session.execute(select(FeatureFlagCatalog).order_by(FeatureFlagCatalog.name))
    return [
        {
            "name": f.name,
            "description": f.description,
            "tier_id": f.tier_id,
            "depends_on": f.depends_on,
            "is_active": f.is_active,
        }
        for f in result.scalars().all()
    ]


async def set_feature_flag_is_active(session: AsyncSession, name: str, is_active: bool) -> bool:
    """Persist the per-install availability of one feature-flag catalogue row.

    Writes ``feature_flag_catalog.is_active`` — the instance-layer kill switch,
    NOT the organisation ``feature_overrides`` map. Returns ``True``
    when a catalogue row with ``name`` was updated and ``False`` when no such
    row exists. The caller owns the transaction.
    """
    result = await session.execute(update(FeatureFlagCatalog).where(FeatureFlagCatalog.name == name).values(is_active=is_active).returning(FeatureFlagCatalog.name))
    return result.scalar_one_or_none() is not None
