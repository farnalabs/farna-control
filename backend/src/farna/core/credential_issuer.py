"""Run-scoped credential issuance seam (FAR-1690, slice A1).

Every sandbox dispatch mints a short-TTL, run-scoped credential through this
seam. The default provider is :class:`ModuloCredentialIssuer`, which wraps the
existing FAR-296 ``mint_run_api_key`` / ``revoke_run_api_key`` machinery. An
external broker (Vault / cloud STS) is an ADDITIVE provider behind the same
:class:`CredentialIssuer` protocol — it is deliberately NOT wired in v1 (a
self-hosted-only product must not require a broker to function).

Issuance provenance (binding guardrail)
---------------------------------------
Every issued credential carries a typed issuance provenance:

* ``self_minted`` — Farna Control minted the credential itself (``attested``;
  the minting code path is the evidence). The legacy value ``modulo_minted``
  is still accepted on the read side until the drop release; this release never
  writes it.
* ``broker_issued`` — an external broker issued it (``declared``; Farna Control
  only *reports* the broker's claim, it cannot observe the broker's mint).

``observed`` is NEVER a valid issuance provenance: Modulo does not observe an
external mint, it either performs it (attested) or is told about it (declared).
:class:`IssuedRunCredential` admits ONLY the ``attested``/``declared``
attestation kinds — every other value, ``observed`` included, is rejected at
construction so a forbidden/unlisted value cannot enter the run metadata.

The provenance is stamped where the run actually reads its credential — the
``FARNA_CONTROL_CREDENTIAL_PROVENANCE`` sandbox env var (kept unspoofable by the
reserved-env-var denylist) — in addition to riding on the returned credential
handle.

Dependency-light by design: stdlib, typing, and the dependency-free
``farna.util`` leaf at import time; the DB / auth modules are imported lazily
inside the provider methods so this module can be imported from the
dependency-light dispatch path without pulling them in.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol, cast, runtime_checkable

from farna.util.uuid import coerce_uuid

_log = logging.getLogger(__name__)

# --- Issuance provenance vocabulary (declare once, validate at the boundary) --

#: Wire value stamped on a self-minted credential (the sandbox env var and the
#: ``credential.issued`` telemetry event). Brand-free by design so the next
#: product rename never touches it: rename the CONSTANT if you like, never the
#: value.
ISSUANCE_PROVENANCE_SELF_MINTED = "self_minted"
ISSUANCE_PROVENANCE_BROKER_ISSUED = "broker_issued"

#: Legacy value written by releases before the rebrand. Still ACCEPTED on the
#: read side (telemetry replay/import, an in-flight sandbox script) until the
#: drop release; never written by this release. The persisted-value migration
#: plan keeps this alias until R3. Do not reintroduce it as a write value.
ISSUANCE_PROVENANCE_SELF_MINTED_LEGACY = "modulo_minted"

ISSUANCE_PROVENANCES: frozenset[str] = frozenset(
    {
        ISSUANCE_PROVENANCE_SELF_MINTED,
        ISSUANCE_PROVENANCE_SELF_MINTED_LEGACY,
        ISSUANCE_PROVENANCE_BROKER_ISSUED,
    }
)

# The evidence class of a provenance value. ``attested`` = Modulo performed the
# mint; ``declared`` = Modulo reports a third party's claim. ``observed`` is
# forbidden for issuance (see module docstring): it is not a member of the
# admitted set, so :class:`IssuedRunCredential` rejects it at construction.
PROVENANCE_KIND_ATTESTED = "attested"
PROVENANCE_KIND_DECLARED = "declared"

# The admitted attestation kinds, validated positively (allowlist). A denylist
# that rejected only ``observed`` would silently admit any other unlisted kind
# (a typo, a future taxonomy value used out of context); the allowlist cannot.
PROVENANCE_KINDS: frozenset[str] = frozenset({PROVENANCE_KIND_ATTESTED, PROVENANCE_KIND_DECLARED})

# The sandbox env var the run reads its issuance provenance from. Reserved via
# ``db.runner_binding_constraints.RESERVED_ENV_VAR_PREFIXES`` (``FARNA_CONTROL_``) and
# the exact-name denylist, so a node's ``env_vars``/binding cannot spoof it.
RUN_CREDENTIAL_PROVENANCE_ENV = "FARNA_CONTROL_CREDENTIAL_PROVENANCE"


@dataclass(frozen=True)
class IssuedRunCredential:
    """A credential issued for exactly one run.

    ``secret`` is the raw credential value. It is excluded from ``repr`` and
    from equality so it is never rendered in a log line, a checkpoint, or a
    test failure message; the caller injects it into the workspace env and
    never persists it.
    """

    run_id: uuid.UUID
    node_id: str
    secret: str = field(repr=False, compare=False)
    provenance: str = ISSUANCE_PROVENANCE_SELF_MINTED
    provenance_kind: str = PROVENANCE_KIND_ATTESTED
    issuer: str = "farna_control"
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.provenance not in ISSUANCE_PROVENANCES:
            raise ValueError(f"invalid issuance provenance {self.provenance!r}; valid values: {sorted(ISSUANCE_PROVENANCES)}")
        if self.provenance_kind not in PROVENANCE_KINDS:
            raise ValueError(f"invalid issuance provenance kind {self.provenance_kind!r}; valid values: {sorted(PROVENANCE_KINDS)}")


@runtime_checkable
class CredentialIssuer(Protocol):
    """The issuance seam: issue-for-run / revoke-for-run / describe.

    A provider is either Modulo-minted (the default) or an external broker.
    ``revoke_for_run`` is wired into the terminalisation path with the
    ``RunTeardownSeal`` slice (FAR-1690 A3); the seam declares it now so the
    revoke leg has one owner when it lands.
    """

    name: str
    provenance: str

    async def issue_for_run(
        self,
        *,
        session_factory: Callable[..., Any] | None,
        org_id: str | uuid.UUID,
        run_id: str | uuid.UUID,
        node_id: str,
        sandbox_timeout: int,
    ) -> IssuedRunCredential | None:
        """Issue a run-scoped credential, or ``None`` (fail-open — never raises)."""
        ...  # pragma: no cover - Protocol stub body, never executed

    async def revoke_for_run(self, session: Any, *, run_id: uuid.UUID, org_id: uuid.UUID) -> int:
        """Revoke every credential linked to *run_id*; returns the count revoked."""
        ...  # pragma: no cover - Protocol stub body, never executed

    async def issue_agent_bundle_grant(
        self,
        *,
        session_factory: Callable[..., Any] | None,
        org_id: str | uuid.UUID,
        run_id: str | uuid.UUID,
        node_id: str | uuid.UUID,
        attempt_id: str,
        agent_version_id: str | uuid.UUID,
        sandbox_timeout: int,
    ) -> Any:
        """Mint a fail-closed per-attempt agent bundle-fetch grant."""
        ...  # pragma: no cover - Protocol stub body, never executed

    def describe(self) -> Mapping[str, str]:
        """Provider metadata (name + provenance + evidence kind) for run telemetry."""
        ...  # pragma: no cover - Protocol stub body, never executed


class ModuloCredentialIssuer:
    """Default provider: a Modulo-minted, run-scoped runner-role API key.

    Wraps the FAR-296 machinery: the account is resolved from the run row
    (falling back to the org's first active admin), the TTL is
    ``max(15 min, node_timeout + 5 min)`` capped by the org max, and the key is
    linked to the run via ``OrgApiKey.run_id`` so the existing finalisation
    revoke and compensating sweep already cover it.
    """

    name: str = "farna_control"
    provenance: str = ISSUANCE_PROVENANCE_SELF_MINTED

    async def issue_for_run(
        self,
        *,
        session_factory: Callable[..., Any] | None,
        org_id: str | uuid.UUID,
        run_id: str | uuid.UUID,
        node_id: str,
        sandbox_timeout: int,
    ) -> IssuedRunCredential | None:
        """Mint a run-scoped runner-role API key. Fail-open: ``None`` on any failure.

        The raw key value is returned to the caller only, which injects it into
        the sandbox envs — it is NEVER logged, checkpointed, or placed in
        LangGraph state.
        """
        if session_factory is None:
            return None
        org_uuid = coerce_uuid(org_id)
        if org_uuid is None:
            return None
        run_uuid = coerce_uuid(run_id)
        if run_uuid is None:
            return None
        try:
            from farna.auth.api_key import mint_run_api_key
            from farna.db.background import background_session
            from farna.db.crud.run import get_run_api_key_ttl_seconds

            ttl_seconds = await get_run_api_key_ttl_seconds(session_factory, org_uuid, sandbox_timeout)
            # ADR 070 §3: run-scoped credential issuance is background machinery.
            # The run read (``_resolve_account_id``) targets the team-scoped
            # ``runs`` table, so the session carries org scope PLUS the
            # execution-context grant — an org-only read would see no row for a
            # team-owned run and issue nothing.
            async with background_session(org_uuid, session_factory=cast("Any", session_factory)) as session:
                account_id = await self._resolve_account_id(session, run_uuid, org_uuid)
                if account_id is None:
                    return None
                # KEYS-04: immediate revocation gate before any token is issued.
                # A run whose linked key was revoked (or whose owner state /
                # grant state is revoked) cannot mint a replacement credential.
                from farna.auth.api_key import run_token_mint_denial

                denial = await run_token_mint_denial(
                    session,
                    org_id=org_uuid,
                    run_id=run_uuid,
                    owner_account_id=account_id,
                )
                if denial is not None:
                    _log.warning(
                        "credential_issuer.mint_denied",
                        extra={
                            "run_id": str(run_id),
                            "node_id": node_id,
                            "org_id": str(org_id),
                            "reason": denial,
                        },
                    )
                    return None
                minted = await mint_run_api_key(
                    session,
                    org_id=org_uuid,
                    run_id=run_uuid,
                    node_id=node_id,
                    account_id=account_id,
                    ttl_seconds=ttl_seconds,
                )
                if minted is None:
                    return None
                _key_row, full_key = minted
                return IssuedRunCredential(
                    run_id=run_uuid,
                    node_id=node_id,
                    secret=full_key,
                    provenance=self.provenance,
                    provenance_kind=PROVENANCE_KIND_ATTESTED,
                    issuer=self.name,
                    expires_at=datetime.now(UTC) + timedelta(seconds=ttl_seconds),
                )
        except asyncio.CancelledError:
            raise
        except Exception:
            _log.exception(
                "credential_issuer.modulo_issue_failed",
                extra={"run_id": str(run_id), "node_id": node_id, "org_id": str(org_id)},
            )
            return None

    @staticmethod
    async def _resolve_account_id(
        session: Any,
        run_uuid: uuid.UUID,
        org_uuid: uuid.UUID,
    ) -> uuid.UUID | None:
        """Resolve the run's triggering account; fall back to the first active admin.

        The per-run key acts as the run's triggering user; a run with no
        ``account_id`` (webhook/cron child runs are legitimately NULL) falls
        back to the org's first active admin — still a REAL account row, never
        a fabricated identity. Returns None when neither exists.
        """
        from sqlalchemy import text as sql_text

        row = (
            await session.execute(
                sql_text("SELECT account_id FROM runs WHERE id=:rid AND organisation_id=:oid"),
                {"rid": str(run_uuid), "oid": str(org_uuid)},
            )
        ).fetchone()
        account_id_raw = row[0] if row else None
        if account_id_raw is None:
            admin_row = (
                await session.execute(
                    sql_text("SELECT a.id FROM accounts a JOIN org_memberships om ON om.account_id = a.id WHERE om.organisation_id=:oid AND om.role='admin' AND om.deactivated_at IS NULL ORDER BY a.created_at LIMIT 1"),
                    {"oid": str(org_uuid)},
                )
            ).fetchone()
            account_id_raw = admin_row[0] if admin_row else None
        if account_id_raw is None:
            return None
        return uuid.UUID(str(account_id_raw))

    async def revoke_for_run(self, session: Any, *, run_id: uuid.UUID, org_id: uuid.UUID) -> int:
        """Revoke every Modulo-minted credential linked to *run_id* (FAR-296)."""
        from farna.auth.api_key import revoke_run_api_key

        return await revoke_run_api_key(session, run_id=run_id, org_id=org_id)

    async def issue_agent_bundle_grant(
        self,
        *,
        session_factory: Callable[..., Any] | None,
        org_id: str | uuid.UUID,
        run_id: str | uuid.UUID,
        node_id: str | uuid.UUID,
        attempt_id: str,
        agent_version_id: str | uuid.UUID,
        sandbox_timeout: int,
    ) -> Any:
        """Mint a dedicated agent bundle-fetch grant, failing closed on any error."""
        from farna.core.agent_bundle_grants import AgentBundleGrantError, mint_agent_bundle_grant

        if session_factory is None:
            raise AgentBundleGrantError("agent_bundle_grant_context_missing", "session factory is required for bundle grant minting")
        try:
            return await mint_agent_bundle_grant(
                session_factory,
                org_id=org_id,
                run_id=run_id,
                node_id=node_id,
                attempt_id=attempt_id,
                agent_version_id=agent_version_id,
                sandbox_timeout=sandbox_timeout,
            )
        except asyncio.CancelledError:
            raise
        except AgentBundleGrantError:
            raise
        except Exception as exc:
            _log.exception(
                "credential_issuer.bundle_grant_mint_failed",
                extra={"run_id": str(run_id), "node_id": str(node_id), "org_id": str(org_id)},
            )
            raise AgentBundleGrantError("agent_bundle_grant_mint_failed", type(exc).__name__) from exc

    def describe(self) -> Mapping[str, str]:
        """Provider metadata for run telemetry (never carries a secret)."""
        return {
            "issuer": self.name,
            "provenance": self.provenance,
            "provenance_kind": PROVENANCE_KIND_ATTESTED,
        }


async def assert_run_broker_token_mintable(
    *,
    session_factory: Callable[..., Any] | None,
    org_id: str | uuid.UUID,
    run_id: str | uuid.UUID,
) -> None:
    """Refuse to mint a new broker token when the run's key state denies it (KEYS-04).

    Invoked at every async dispatch seam BEFORE ``build_container_egress_env``
    mints the per-run token. A security-revoked run key (or a revoked owner
    state or grant state) denies the mint — fail closed — and no token is
    issued. With no session context (``session_factory is None``) dispatch has
    no DB-backed key state to consult and the gate is a no-op.

    Lives here (not in ``core.egress_broker``) so the egress broker module keeps
    its dependency-light import graph — runtime providers import the broker and
    the connectors layer must not transitively import the auth layer.
    """
    from farna.auth.api_key import async_run_token_mint_denial
    from farna.core.egress_broker import EgressTokenMintDeniedError

    denial = await async_run_token_mint_denial(session_factory=session_factory, org_id=org_id, run_id=run_id)
    if denial is not None:
        _log.warning(
            "egress_broker.token_mint_denied",
            extra={"run_id": str(run_id), "org_id": str(org_id), "reason": denial},
        )
        raise EgressTokenMintDeniedError(denial)


def default_credential_issuer() -> CredentialIssuer:
    """Return the default (Modulo-minted) credential issuer."""
    return ModuloCredentialIssuer()
