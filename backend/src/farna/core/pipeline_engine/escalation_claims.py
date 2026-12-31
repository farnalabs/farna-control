"""Shared durable claim lookup for escalation resume context.

LangGraph discards in-place ``state[...]`` mutations made inside a node before
``interrupt()``, so escalation pending context is not read back from graph
state. The executor stamps the summary-only escalation context onto the fired
claim's ``gate_config_json`` at fire time; resume paths read it back from the
durable claim through :func:`load_escalation_gate_config`.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from farna.db.rls import set_rls_execution_context, set_rls_org

_log = logging.getLogger(__name__)


async def load_escalation_gate_config(
    session_factory: Callable[..., Any] | None,
    *,
    run_id: Any,
    org_id: Any,
    review_id: str,
) -> dict[str, Any] | None:
    """Read one claim's ``gate_config_json`` for an escalation review.

    Returns ``None`` when the session context is incomplete, the claim row or
    its config is missing, or the best-effort read fails (logged as a warning).
    ``CancelledError`` propagates.
    """
    if session_factory is None or run_id is None or org_id is None or not review_id:
        return None
    try:
        from sqlalchemy import select

        from farna.db.models.hitl_claim import HitlClaim

        async with session_factory() as session, session.begin():
            await set_rls_org(session, org_id)
            await set_rls_execution_context(session)
            gate_config = (
                await session.execute(
                    select(HitlClaim.gate_config_json).where(
                        HitlClaim.run_id == run_id,
                        HitlClaim.review_id == review_id,
                        HitlClaim.organisation_id == org_id,
                    )
                )
            ).scalar_one_or_none()
    except asyncio.CancelledError:
        raise
    except Exception:
        _log.warning(
            "escalation_claims.gate_config_lookup_failed",
            extra={"review_id": review_id, "run_id": str(run_id)},
            exc_info=True,
        )
        return None
    return gate_config if isinstance(gate_config, dict) else None
