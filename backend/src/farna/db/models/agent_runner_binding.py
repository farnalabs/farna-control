import uuid

from sqlalchemy import ForeignKey, String, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from farna.db.models.base import OrgScoped


class AgentRunnerBinding(OrgScoped):
    """Per-agent Model Backend binding (FAR-592 / D6).

    At provision time each binding resolves one decrypted credential field of
    ``model_backend_id`` for ``target_env_var``; the value is sealed host-side
    in the egress broker token and never injected into the job container.

    The ``model_backends`` FK is RESTRICT at the DB level so a bound backend
    cannot be deleted while any binding references it (the CRUD pre-delete
    inventory shows the operator the count; the FK stays the race-proof
    backstop). ``agents`` cascades: deleting the agent removes its bindings.
    """

    __tablename__ = "agent_runner_bindings"
    __table_args__ = (
        UniqueConstraint(
            "organisation_id",
            "agent_id",
            "target_env_var",
            name="uq_agent_runner_bindings_org_agent_target",
        ),
    )

    agent_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("agents.id", ondelete="CASCADE"), nullable=False, index=True)
    model_backend_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("model_backends.id", ondelete="RESTRICT"), nullable=False, index=True)
    target_env_var: Mapped[str] = mapped_column(String(128), nullable=False)
    source_field: Mapped[str] = mapped_column(String(64), nullable=False)
    account_id: Mapped[uuid.UUID] = mapped_column(Uuid(), ForeignKey("accounts.id", ondelete="RESTRICT"), nullable=False, index=True)

    # Bindings live and die with their agent: no soft delete.
