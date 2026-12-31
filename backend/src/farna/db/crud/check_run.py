"""CRUD for CheckResult records."""

from typing import Any

from sqlalchemy import and_, select
from sqlalchemy.ext.asyncio import AsyncSession

from farna.db.models.check import Check
from farna.db.models.check_result import CheckResult


def non_guardrail_rows_clause() -> Any:
    """Exclude guardrail rows only, KEEPING ``outcome='error'`` rows.

    Use this in aggregates that must exclude errors from the pass-rate
    denominator while still counting them separately (ADR 066 D18).
    """
    checks_table = Check.__table__
    return CheckResult.check_id.not_in(select(checks_table.c.id).where(checks_table.c.check_type == "guardrail"))


def non_guardrail_check_results_clause() -> Any:
    """The check_results quality-consumer contract (FAR-223 item 11 §4d; ADR 066 D18).

    Guardrail results are stored in check_results (rows whose ``check_id`` points
    at an ``check_type='guardrail'`` definition). EVERY consumer must either
    explicitly include or exclude them. This clause EXCLUDES guardrail rows —
    the default for normal-check surfaces, whose pass-rate / failure counting
    break on guardrail semantics (a regex guardrail's ``passed=True`` means the
    pattern MATCHED = a violation, inverted from a normal check).

    The guardrail set is read from ``checks`` — the storage source since the
    FAR-1100/1101 check-definition cutover (migration ``0254``) and the table
    ``check_results.check_id`` actually references through the composite FK
    ``fk_check_results_check_org`` (migration ``0294``). The legacy
    ``check_definitions`` table is a frozen pre-cutover snapshot that no write
    path touches, so sourcing the exclusion from it silently no-ops for every
    post-cutover guardrail and lets inverted-semantics rows into pass rates
    (FAR-1725).

    The sub-select is deliberately Core-level (``Check.__table__``): an ORM
    ``select(Check.id)`` would pick up the global soft-delete loader criteria
    (``deleted_at IS NULL``) and drop soft-deleted guardrails from the
    exclusion set, re-leaking their stored results. A guardrail's ``passed``
    stays inverted after the definition is retired, so soft-deleted
    definitions must stay excluded too.

    ADR 066 D18: an ``outcome='error'`` row records that the judge produced NO
    verdict — an instrument failure, not a failed check — so it is excluded
    from every quality aggregate's numerator AND denominator (a ``passed``
    projection of ``False`` would otherwise count it as a failure). One shared
    clause keeps every consumer consistent instead of per-endpoint patches.

    ``is_distinct_from`` (SQL: ``IS DISTINCT FROM``) rather than ``!=`` is
    deliberate: ``outcome`` was nullable during the FAR-2040 expand rollout
    (closed by FAR-2058 stage 2, migration ``0335``, which backfills NULL rows
    from ``passed`` and sets the column NOT NULL), and a plain inequality
    evaluates to NULL for legacy rows, silently dropping every pre-``outcome``
    pass/fail result from every pass rate.
    """
    checks_table = Check.__table__
    return and_(
        CheckResult.check_id.not_in(select(checks_table.c.id).where(checks_table.c.check_type == "guardrail")),
        CheckResult.outcome.is_distinct_from("error"),
    )


async def get_run_checks(
    session: AsyncSession,
    run_id: Any,
) -> list[CheckResult]:
    """Check results for a run, EXCLUDING guardrail AND error rows (consumer contract).

    The MCP ``get_run_checks`` surface shows normal check outcomes; guardrail
    interception results are surfaced via the run-detail ``guardrail_summary``
    instead (item 11). ``outcome='error'`` rows are the failed instrument, not
    a verdict, so they are excluded here too (ADR 066 D18).
    """
    result = await session.execute(select(CheckResult).where(CheckResult.run_id == run_id, non_guardrail_check_results_clause()).order_by(CheckResult.evaluated_at.desc()))
    return list(result.scalars().all())


async def get_checks_for_runs(
    session: AsyncSession,
    *,
    org_id: Any,
    run_ids: list[Any],
) -> list[CheckResult]:
    """Org-scoped check results (excl. guardrails) across a set of runs.

    The coverage-gap read-model groups by ``run_id`` so the same check's score
    spread can be measured across the variants in one batch. The explicit
    ``organisation_id`` predicate is the BYPASSRLS isolation control (plus
    ``set_rls_org`` as defense-in-depth), so a cross-org run can never be
    pulled into the spread. Guardrail rows and judge error rows are excluded
    per the consumer contract — guardrail ``passed`` semantics are inverted (a
    match = a violation) and an error row produced no verdict (ADR 066 D18).
    """
    if not run_ids:
        return []
    result = await session.execute(
        select(CheckResult)
        .where(
            CheckResult.run_id.in_(run_ids),
            CheckResult.organisation_id == org_id,
            non_guardrail_check_results_clause(),
        )
        .order_by(CheckResult.evaluated_at)
    )
    return list(result.scalars().all())
