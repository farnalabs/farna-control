"""ModuloPostgresSaver — AsyncPostgresSaver with org_id column isolation.

Adds ``organisation_id`` to the checkpoint tables (``checkpoints``,
``checkpoint_blobs``, ``checkpoint_writes``; created unqualified so they resolve
through the session ``search_path``), scopes every read and write with an
explicit ``organisation_id`` predicate bound from the saver's own org, and
encrypts checkpoint JSON at rest via Fernet. Resolves the alpha limitation where
DB-privileged admins could read any tenant's checkpoints.

Two deliberate, documented properties of these tables — do not change either
without reading this:

* **Their privileges come from DEFAULT PRIVILEGES, not from a migration.**
  Alembic never creates them (``setup()`` does, inside the backend lifespan), so
  on a fresh install no migration can name them and ``farna_control_app`` owns
  them. ``farna.db.bootstrap_role`` therefore scopes its ``ALTER DEFAULT
  PRIVILEGES`` to the app role as the CREATOR, which is what lets the cross-org
  system role touch them: the stale-run-recovery sweep's zero-progress arm is a
  ``NOT EXISTS (SELECT 1 FROM checkpoints ...)`` leg, Fernet rotation rewrites
  all three, and run retention / org deletion purge them. A new
  runtime-created table inherits that template automatically; a table created
  by any OTHER role does not. A restore recreates them under the admin role,
  so the same bootstrap hands them back to the app role: ``setup()`` has to own
  them to run its ``ALTER TABLE`` / ``CREATE INDEX`` statements.
* **They carry no RLS policy, deliberately.** ADR 070's org-first invariant
  covers the tables Alembic owns; these are runtime-managed and outside it, and
  ``tests/integration/test_rls_policy_gate.py`` pins the census of RLS-carrying
  tenant tables (so enabling RLS here is a reviewed act that must update that
  count and the comment naming these tables). The content is genuinely
  tenant-identifiable (``organisation_id``, ``thread_id``, the payload), so
  isolation is enforced in SQL by the explicit predicate every statement binds,
  and the payload is encrypted at rest under the startup-required Fernet key.
  Enabling RLS would require every saver connection — ``setup()`` included — to
  set ``app.organisation_id`` first, or every read would silently return zero
  rows.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from typing import Any, cast

from cryptography.fernet import Fernet, InvalidToken
from langgraph.checkpoint.base import (
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    get_checkpoint_id,
)
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

from farna.migration_gate.checkpointer import CHECKPOINTER_MIGRATION_VERSION

_CHECKPOINT_SELECT_SQL = """
SELECT
    organisation_id,
    thread_id,
    checkpoint,
    checkpoint_ns,
    checkpoint_id,
    parent_checkpoint_id,
    metadata,
    (
        SELECT array_agg(array[bl.channel::bytea, bl.type::bytea, bl.blob])
        FROM jsonb_each_text(checkpoint -> 'channel_versions')
        INNER JOIN checkpoint_blobs bl
            ON bl.organisation_id = checkpoints.organisation_id
            AND bl.thread_id = checkpoints.thread_id
            AND bl.checkpoint_ns = checkpoints.checkpoint_ns
            AND bl.channel = jsonb_each_text.key
            AND bl.version = jsonb_each_text.value
    ) AS channel_values,
    (
        SELECT
        array_agg(array[cw.task_id::text::bytea, cw.channel::bytea, cw.type::bytea, cw.blob]
                   ORDER BY cw.task_id, cw.idx)
        FROM checkpoint_writes cw
        WHERE cw.organisation_id = checkpoints.organisation_id
            AND cw.thread_id = checkpoints.thread_id
            AND cw.checkpoint_ns = checkpoints.checkpoint_ns
            AND cw.checkpoint_id = checkpoints.checkpoint_id
    ) AS pending_writes,
    (
        SELECT array_agg(array[cw.type::bytea, cw.blob] ORDER BY cw.idx)
        FROM checkpoint_writes cw
        WHERE cw.organisation_id = checkpoints.organisation_id
            AND cw.thread_id = checkpoints.thread_id
            AND cw.checkpoint_ns = checkpoints.checkpoint_ns
            AND cw.checkpoint_id = checkpoints.parent_checkpoint_id
            AND cw.channel = '__pregel_tasks'
    ) AS pending_sends
FROM checkpoints
"""

_UPSERT_CHECKPOINTS_SQL = """
    INSERT INTO checkpoints
        (organisation_id, thread_id, checkpoint_ns, checkpoint_id,
         parent_checkpoint_id, checkpoint, metadata)
    VALUES (%s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (organisation_id, thread_id, checkpoint_ns, checkpoint_id)
    DO UPDATE SET
        checkpoint = EXCLUDED.checkpoint,
        metadata = EXCLUDED.metadata;
"""

_UPSERT_CHECKPOINT_BLOBS_SQL = """
    INSERT INTO checkpoint_blobs
        (organisation_id, thread_id, checkpoint_ns, channel, version, type, blob)
    VALUES (%s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (organisation_id, thread_id, checkpoint_ns, channel, version)
    DO UPDATE SET
        type = EXCLUDED.type,
        blob = EXCLUDED.blob;
"""

_UPSERT_CHECKPOINT_WRITES_SQL = """
    INSERT INTO checkpoint_writes
        (organisation_id, thread_id, checkpoint_ns, checkpoint_id,
         task_id, idx, channel, type, blob)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
    ON CONFLICT (organisation_id, thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
    DO UPDATE SET
        channel = EXCLUDED.channel,
        type = EXCLUDED.type,
        blob = EXCLUDED.blob;
"""

# Schema DDL ONLY. ``ModuloPostgresSaver.MIGRATIONS`` — the list ``setup()``
# actually executes — is this list PLUS :data:`_AUTOVACUUM_TUNING_SQL` below,
# so the performance tuning always runs AFTER the CREATEs it depends on.
_MIGRATION_SQL: list[str] = [
    "CREATE TABLE IF NOT EXISTS checkpoint_migrations (v INTEGER PRIMARY KEY);",
    """
    CREATE TABLE IF NOT EXISTS checkpoints (
        organisation_id UUID NOT NULL,
        thread_id TEXT NOT NULL,
        checkpoint_ns TEXT NOT NULL DEFAULT '',
        checkpoint_id TEXT NOT NULL,
        parent_checkpoint_id TEXT,
        type TEXT,
        checkpoint JSONB NOT NULL,
        metadata JSONB NOT NULL DEFAULT '{}',
        PRIMARY KEY (organisation_id, thread_id, checkpoint_ns, checkpoint_id)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS checkpoint_blobs (
        organisation_id UUID NOT NULL,
        thread_id TEXT NOT NULL,
        checkpoint_ns TEXT NOT NULL DEFAULT '',
        channel TEXT NOT NULL,
        version TEXT NOT NULL,
        type TEXT NOT NULL,
        blob BYTEA,
        PRIMARY KEY (organisation_id, thread_id, checkpoint_ns, channel, version)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS checkpoint_writes (
        organisation_id UUID NOT NULL,
        thread_id TEXT NOT NULL,
        checkpoint_ns TEXT NOT NULL DEFAULT '',
        checkpoint_id TEXT NOT NULL,
        task_id TEXT NOT NULL,
        idx INTEGER NOT NULL,
        channel TEXT NOT NULL,
        type TEXT,
        blob BYTEA NOT NULL,
        PRIMARY KEY (organisation_id, thread_id, checkpoint_ns,
                     checkpoint_id, task_id, idx)
    );
    """,
    "ALTER TABLE checkpoint_blobs ALTER COLUMN blob DROP NOT NULL;",
    # Indexes for org-scoped queries
    "CREATE INDEX IF NOT EXISTS ix_checkpoints_org_thread ON checkpoints (organisation_id, thread_id, checkpoint_ns);",
    "CREATE INDEX IF NOT EXISTS ix_checkpoint_blobs_org ON checkpoint_blobs (organisation_id, thread_id);",
    ("CREATE INDEX IF NOT EXISTS ix_checkpoint_writes_org ON checkpoint_writes (organisation_id, thread_id, checkpoint_id);"),
    # created_at for the nightly checkpoint retention job (idempotent — safe to
    # re-run because setup() executes every migration on each startup).
    "ALTER TABLE checkpoints ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT now();",
    "ALTER TABLE checkpoint_blobs ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT now();",
    "ALTER TABLE checkpoint_writes ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT now();",
]

#: :data:`CHECKPOINTER_MIGRATION_VERSION` (imported from
#: ``farna.migration_gate.checkpointer`` so the readiness module can read it
#: without pulling LangGraph into the API layer) is the highest index in
#: :data:`_MIGRATION_SQL` that :meth:`setup` records in ``checkpoint_migrations``.
#: The database's recorded version is ``SELECT MAX(v) FROM checkpoint_migrations``;
#: readiness (ADR 072) compares the two and reports any skew as ``degraded``,
#: never ``unavailable``.
#:
#: Statement indices are the existing ``checkpoint_migrations.v`` convention
#: (the LangGraph base class records one row per migration index). Never
#: reorder or remove an existing ``_MIGRATION_SQL`` entry: append new additive
#: entries, recorded as the next higher index, and bump the version constant.
#: Additive-only is enforced by
#: ``tests/unit/pipeline_engine/test_modulo_saver.py::TestCheckpointerDDLIsExpandOnly``
#: using the same ``farna.migration_gate`` classifier as the Alembic gate.
#:
#: The autovacuum tuning statements are deliberately NOT versioned: they are
#: performance reloptions, not schema shape, and a tuning failure is a logged
#: warning that must not manufacture a false version skew.

#: Dedicated (int4, int4) advisory-lock key that serialises concurrent pod
#: boots running the checkpointer DDL (multi-replica rollouts). Distinct from
#: the migration lock (72001, 1), the integration-fixture lock (72002, 1) and
#: the bootstrap lock (72003, 1). ``pg_try_advisory_lock`` + bounded polling is
#: the codebase convention: a bare blocking ``pg_advisory_lock`` under a client
#: timeout races server-side acquisition against the client.
_CHECKPOINTER_DDL_LOCK_KEY: tuple[int, int] = (72004, 1)
_CHECKPOINTER_DDL_LOCK_POLL_ATTEMPTS = 240
_CHECKPOINTER_DDL_LOCK_POLL_INTERVAL = 0.5

_ACQUIRE_DDL_LOCK_SQL = "SELECT pg_try_advisory_lock(%s, %s) AS acquired"
_RELEASE_DDL_LOCK_SQL = "SELECT pg_advisory_unlock(%s, %s)"
_RECORD_MIGRATION_VERSION_SQL = "INSERT INTO checkpoint_migrations (v) VALUES (%s) ON CONFLICT (v) DO NOTHING"


class _CheckpointerDDLLockTimeoutError(RuntimeError):
    """Raised when the checkpointer DDL advisory lock cannot be acquired in time."""


# ---------------------------------------------------------------------------
# Per-table autovacuum tuning for the runtime-created checkpoint tables
# (FAR-1442)
# ---------------------------------------------------------------------------

#: The tuning applied to ``checkpoints`` and ``checkpoint_writes``.
#:
#: SINGLE SOURCE OF TRUTH for the startup path: every statement in
#: :data:`_AUTOVACUUM_TUNING_SQL` is rendered from this mapping by
#: :func:`autovacuum_set_clause`, so ``setup()`` cannot drift from itself.
#:
#: Alembic revision ``0279_table_autovacuum_tuning`` carries the same values
#: for the ALREADY-DEPLOYED path (it runs before this module ever sees the
#: database). It does not import this mapping: a migration is a frozen
#: historical artefact and must not change behaviour when application
#: constants evolve (repo convention, stated in 0192/0193/0215), and
#: import-linter's ``db-does-not-import-core`` contract forbids a
#: ``farna.db`` module importing ``farna.core`` anyway. The two sides are
#: therefore pinned identical by
#: ``tests/unit/pipeline_engine/test_modulo_saver.py::TestCheckpointAutovacuumTwin``
#: — edit one without the other and CI fails.
#:
#: Values are justified in migration 0279's module docstring (measured
#: production churn: ``checkpoints`` 9,436 MB / ``checkpoint_writes`` 5,893 MB
#: with 2.18M lifetime deletes). Every value must be a BARE Postgres literal
#: (numeric or boolean) — :func:`autovacuum_set_clause` emits it verbatim, so
#: a value needing quoting would have to change the renderer too.
#:
#: ``autovacuum_vacuum_cost_delay`` is deliberately ABSENT: it defaults to
#: 2 ms (PostgreSQL 12+), so pinning it would only re-state the default, and
#: a per-table pin would silently override an operator who raised the delay
#: globally to protect their own I/O budget. The cost figures in 0279's
#: docstring are therefore stated *at the default 2 ms delay*.
CHECKPOINT_AUTOVACUUM_TUNING: dict[str, str] = {
    "autovacuum_vacuum_scale_factor": "0.02",
    "autovacuum_analyze_scale_factor": "0.01",
    "autovacuum_vacuum_cost_limit": "10000",
}

#: The tables carrying :data:`CHECKPOINT_AUTOVACUUM_TUNING`, in a fixed order
#: so the startup log (and migration 0279's log) is deterministic.
CHECKPOINT_AUTOVACUUM_TABLES: tuple[str, ...] = ("checkpoints", "checkpoint_writes")


def autovacuum_set_clause(tuning: Mapping[str, str]) -> str:
    """Render ``tuning`` as the option list of ``ALTER TABLE ... SET (...)``.

    Values are emitted verbatim, so each must be a bare Postgres literal
    (numeric or boolean), never text that needs quoting.
    """
    return ", ".join(f"{key} = {value}" for key, value in tuning.items())


def _checkpoint_autovacuum_sql(table: str) -> str:
    """Boot-time tuning statement for one runtime-created checkpoint table.

    This is the FRESH-INSTALL path that migration 0279 cannot reach:
    ``deploy/fly/entrypoint.sh`` runs ``alembic upgrade heads`` BEFORE
    ``uvicorn`` starts, so on a brand-new database 0279 meets a schema with
    no checkpoint tables, skips them, records itself applied and never
    replays. This statement runs at every application boot AFTER the CREATEs
    in :data:`_MIGRATION_SQL` (``MIGRATIONS`` orders them that way), which is
    what actually lands the tuning for a new install.

    It is a PLAIN ``ALTER TABLE ... SET`` — deliberately NOT wrapped in a
    plpgsql ``DO`` block with an in-SQL ``RAISE WARNING``. These statements
    run through psycopg3 (``AsyncPostgresSaver.from_conn_string``), which
    discards server NOTICEs and WARNINGs unless a notice handler is
    registered — none is registered anywhere in ``backend/src`` — and it
    replaces libpq's default stderr printer at connect, so a ``RAISE
    WARNING`` inside the SQL would reach nobody at all. Python is therefore
    the only logging site that works: :meth:`ModuloPostgresSaver.setup`
    catches the raised error, logs a WARNING naming the table and the error,
    and continues with the next statement. An absent table surfaces here as
    ``UndefinedTable`` and is logged exactly the same way.

    Re-running is a no-op: ``ALTER TABLE ... SET`` merges the named options
    into any existing reloption set and re-SETTING the same value changes
    nothing (pinned by
    ``tests/integration/test_migration_0279_table_autovacuum_tuning.py``).
    """
    clause = autovacuum_set_clause(CHECKPOINT_AUTOVACUUM_TUNING)
    return f'ALTER TABLE public."{table}" SET ({clause});'


#: Every boot-time tuning statement begins with this prefix; no schema-DDL
#: statement in :data:`_MIGRATION_SQL` does. :func:`_autovacuum_tuning_target`
#: uses it to tell a tuning failure (log a WARNING, keep going) apart from a
#: schema-DDL failure (re-raise, so the boot's own failure signal stays true).
_TUNING_PREFIX = 'ALTER TABLE public."'


def _autovacuum_tuning_target(statement: str) -> str | None:
    """Table named by a boot-time tuning ``ALTER``, or ``None`` for schema DDL.

    Returns ``None`` for anything that is not shaped like a tuning statement,
    so an unexpected statement is treated as schema DDL (fail loudly) rather
    than silently downgraded to a warning.
    """
    if not statement.lstrip().startswith(_TUNING_PREFIX):
        return None
    start = len(_TUNING_PREFIX)
    end = statement.find('"', start)
    return statement[start:end] if end > start else None


#: Boot-time autovacuum tuning, DERIVED from :data:`CHECKPOINT_AUTOVACUUM_TUNING`.
#: Appended after the schema DDL in :data:`_MIGRATION_SQL` via
#: ``ModuloPostgresSaver.MIGRATIONS``.
_AUTOVACUUM_TUNING_SQL: list[str] = [_checkpoint_autovacuum_sql(table) for table in CHECKPOINT_AUTOVACUUM_TABLES]


def _serialize_checkpoint(checkpoint: Checkpoint) -> str:
    return json.dumps(checkpoint, default=str, sort_keys=True)


def _deserialize_checkpoint(raw: str) -> Checkpoint:
    return cast("Checkpoint", json.loads(raw))


_log = logging.getLogger(__name__)

# Bound on a single reconnect attempt (monkeypatchable in tests). A reconnect
# that hangs past this budget must NOT surface as a bare timeout — the retry
# sites re-raise the ORIGINAL error instead (see aput / aput_writes).
_RECONNECT_TIMEOUT_SECONDS = 10.0

# Bound on the number of the most recent conversation messages retained in a
# checkpoint. LangGraph re-persists the ENTIRE growing ``messages`` /
# ``__root__`` channel value at every superstep, so a long interactive run's
# checkpoints grow quadratically (each superstep re-dumps the whole
# accumulated transcript). For an interactive (HITL) pipeline the checkpoint
# exists so an interrupted run can resume at the human-approval point; the
# state needed for that resume is carried in ``run_context`` / ``artifacts``
# / ``_hitl_decision``, NOT the full chat transcript. Bounding the tail keeps
# resume correct while capping steady-state size (FAR-432 item 4b).
_CHECKPOINT_MESSAGE_TRIM_TAIL = 100


def _trim_checkpoint_channels(checkpoint: Checkpoint) -> None:
    """Trim the voluminous conversational channel(s) in a checkpoint payload.

    Applied just before serialization in :meth:`ModuloPostgresSaver.aput` so
    the persisted checkpoint never re-dumps the full accumulated conversation.
    Only the conversational ``messages`` list is bounded — every other channel
    (``run_context``, ``artifacts``, ``_hitl_decision``, …) is preserved, so a
    resume sees the identical state apart from a truncated, redundant
    transcript.

    Handles both shapes LangGraph produces for a conversational state:
      - a top-level ``channel_values["messages"]`` list, and
      - a ``channel_values["__root__"]`` dict (an ``Annotated[dict, reducer]``
        state schema is stored under the root channel) whose value nests a
        ``messages`` list.

    The value is trimmed to the last :data:`_CHECKPOINT_MESSAGE_TRIM_TAIL`
    entries. Mutates ``checkpoint`` in place and returns ``None`` (the
    checkpoint is a per-superstep snapshot handed to the checkpointer; the
    in-memory graph state is unaffected, so the running graph still sees the
    full history and only the persisted copy is bounded).
    """
    channel_values = checkpoint.get("channel_values")
    if not isinstance(channel_values, dict):
        return
    messages = channel_values.get("messages")
    if isinstance(messages, (list, tuple)) and len(messages) > _CHECKPOINT_MESSAGE_TRIM_TAIL:
        channel_values["messages"] = messages[-_CHECKPOINT_MESSAGE_TRIM_TAIL:]
    root = channel_values.get("__root__")
    if isinstance(root, dict):
        root_messages = root.get("messages")
        if isinstance(root_messages, (list, tuple)) and len(root_messages) > _CHECKPOINT_MESSAGE_TRIM_TAIL:
            root["messages"] = root_messages[-_CHECKPOINT_MESSAGE_TRIM_TAIL:]


class ModuloPostgresSaver(AsyncPostgresSaver):
    """PostgresSaver with org_id isolation, SET LOCAL enforcement, and encryption.

    Usage:
        saver = ModuloPostgresSaver(conn, organisation_id=org_id,
                                    fernet_key=settings.fernet_key)
        await saver.setup()
        # Use saver as a drop-in replacement for AsyncPostgresSaver
    """

    SELECT_SQL = _CHECKPOINT_SELECT_SQL
    UPSERT_CHECKPOINTS_SQL = _UPSERT_CHECKPOINTS_SQL
    UPSERT_CHECKPOINT_BLOBS_SQL = _UPSERT_CHECKPOINT_BLOBS_SQL
    UPSERT_CHECKPOINT_WRITES_SQL = _UPSERT_CHECKPOINT_WRITES_SQL
    #: Everything ``setup()`` executes, in order: the schema DDL first (so
    #: the checkpoint tables exist), then the boot-time autovacuum tuning.
    #: Keep it an explicit copy — ``_MIGRATION_SQL`` alone is what the
    #: schema-only fixtures replay. Class-level to match the base class'
    #: declaration (RUF012 is suppressed for that reason only).
    MIGRATIONS = [*_MIGRATION_SQL, *_AUTOVACUUM_TUNING_SQL]  # noqa: RUF012

    def __init__(
        self,
        conn: Any,
        *,
        organisation_id: uuid.UUID,
        fernet_key: str | None = None,
        fernet_key_old: str | None = None,
        conn_string: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(conn, **kwargs)
        self._org_id = organisation_id
        self._conn_string = conn_string
        # Serializes _reconnect() so concurrent callers (parallel aput on a
        # stale conn) perform ONE reconnection and the rest skip via the
        # stale double-check. Scoped to _reconnect() ONLY — never wraps a
        # cursor block (the base AsyncPostgresSaver._cursor already holds
        # self.lock; nesting would deadlock).
        self._reconnect_lock = asyncio.Lock()
        self._fernet = Fernet(fernet_key.encode()) if fernet_key else None
        self._fernet_old = Fernet(fernet_key_old.encode()) if fernet_key_old else None
        if fernet_key is None:
            _log.warning(
                "checkpoint.encryption_disabled",
                extra={"detail": "No Fernet key configured — checkpoint data stored in plaintext"},
            )

    # ------------------------------------------------------------------
    # Encryption helpers
    # ------------------------------------------------------------------

    def _encrypt_checkpoint(self, checkpoint: Checkpoint) -> str:
        serialized = _serialize_checkpoint(checkpoint)
        if self._fernet is not None:
            encrypted = self._fernet.encrypt(serialized.encode())
            return json.dumps({"__encrypted__": True, "data": encrypted.decode()})
        return serialized

    def _decrypt_checkpoint(self, raw: str | dict[str, Any]) -> Checkpoint:
        if isinstance(raw, dict):
            if raw.get("__encrypted__") and self._fernet is not None:
                plain = self._decrypt_with_fallback(raw["data"].encode())
                return _deserialize_checkpoint(plain.decode())
            return cast("Checkpoint", raw)
        if isinstance(raw, str) and raw.startswith('{"__encrypted__"'):
            try:
                wrapper = json.loads(raw)
                if wrapper.get("__encrypted__") and self._fernet is not None:
                    plain = self._decrypt_with_fallback(wrapper["data"].encode())
                    return _deserialize_checkpoint(plain.decode())
            except (json.JSONDecodeError, KeyError, InvalidToken):
                _log.exception("checkpoint.decrypt_failed")
                raise
        return _deserialize_checkpoint(raw)

    def _encrypt_blob(self, blob: bytes) -> bytes:
        if self._fernet is not None:
            return self._fernet.encrypt(blob)
        return blob

    def _decrypt_with_fallback(self, ciphertext: bytes) -> bytes:
        """Decrypt with primary key, falling back to old key on InvalidToken."""
        if self._fernet is None:
            return ciphertext
        try:
            return self._fernet.decrypt(ciphertext)
        except InvalidToken:
            if self._fernet_old is not None:
                return self._fernet_old.decrypt(ciphertext)
            raise

    def _decrypt_blobs(self, blobs: Any) -> dict[str, Any] | None:
        if not blobs:
            return None
        result: dict[str, Any] = {}
        for blob in blobs:
            if len(blob) >= 3:
                raw = blob[2] or None
                if raw is not None and self._fernet is not None:
                    try:
                        raw = self._decrypt_with_fallback(raw)
                    except InvalidToken:
                        _log.warning("blob.decrypt_fallback", exc_info=True)
                result[blob[0].decode()] = raw
        return result

    def _decrypt_writes(self, writes: Any) -> list[tuple[str, str, bytes]] | None:
        if not writes:
            return None
        result: list[tuple[str, str, bytes]] = []
        for w in writes:
            if len(w) >= 4:
                raw = w[3]
                if self._fernet is not None:
                    try:
                        raw = self._decrypt_with_fallback(raw)
                    except InvalidToken:
                        _log.warning("write.decrypt_fallback", exc_info=True)
                result.append((w[1].decode(), w[2].decode(), raw))
        return result

    # ------------------------------------------------------------------
    # Override: setup — run modified migrations
    # ------------------------------------------------------------------

    async def _acquire_ddl_lock(self, cur: Any) -> None:
        """Acquire the checkpointer DDL advisory lock with bounded polling.

        Serialises concurrent pod boots so two replicas cannot race the same
        DDL. Raises :class:`_CheckpointerDDLLockTimeoutError` when the budget
        is exhausted — a boot that could not take the lock logs
        ``startup.checkpointer_init_failed`` and readiness reports the
        checkpointer degraded rather than proceeding unlocked.
        """
        for attempt in range(_CHECKPOINTER_DDL_LOCK_POLL_ATTEMPTS):
            await cur.execute(_ACQUIRE_DDL_LOCK_SQL, _CHECKPOINTER_DDL_LOCK_KEY)
            row = await cur.fetchone()
            if row is not None and row["acquired"]:
                return
            if attempt + 1 < _CHECKPOINTER_DDL_LOCK_POLL_ATTEMPTS:
                await asyncio.sleep(_CHECKPOINTER_DDL_LOCK_POLL_INTERVAL)
        timeout = _CHECKPOINTER_DDL_LOCK_POLL_ATTEMPTS * _CHECKPOINTER_DDL_LOCK_POLL_INTERVAL
        raise _CheckpointerDDLLockTimeoutError(
            f"Timed out after {timeout:g}s waiting for the checkpointer DDL advisory lock {_CHECKPOINTER_DDL_LOCK_KEY}",
        )

    async def _release_ddl_lock(self, cur: Any) -> None:
        """Release the checkpointer DDL advisory lock held on this connection."""
        await cur.execute(_RELEASE_DDL_LOCK_SQL, _CHECKPOINTER_DDL_LOCK_KEY)

    async def setup(self) -> None:
        """Run Modulo-specific migrations, then the boot-time autovacuum tuning.

        Every statement is executed on every boot, so each one must be
        idempotent (``CREATE ... IF NOT EXISTS``, ``ADD COLUMN IF NOT
        EXISTS``, re-``SET`` of the same reloptions). Runs after alembic has
        finished — see :func:`_checkpoint_autovacuum_sql` for why the
        checkpoint tables' tuning has to live here.

        Concurrency: the whole DDL run is serialised under the dedicated
        :data:`_CHECKPOINTER_DDL_LOCK_KEY` advisory lock, so two pods booting
        together cannot race the same DDL (the second waits for the first and
        then re-runs the idempotent statements).

        Versioning: after each successful schema-DDL statement its index is
        recorded in ``checkpoint_migrations.v`` with ``ON CONFLICT DO NOTHING``.
        The database's ``MAX(v)`` is therefore the version record readiness
        compares with :data:`CHECKPOINTER_MIGRATION_VERSION`; an older image
        booted against a newer database reads a higher ``MAX(v)`` and reports
        ahead, degraded (ADR 072).

        The DDL list is frozen additive-only: new entries may only expand the
        schema, never drop, rename, narrow, set NOT NULL on an existing table,
        or build a non-concurrent index on a populated table. That rule is
        enforced by ``TestCheckpointerDDLIsExpandOnly`` using the shared
        ``farna.migration_gate`` classifier.

        Failure policy — Python is the logging site:

        * a schema-DDL failure RAISES, so ``main.py`` logs
          ``startup.checkpointer_init_failed`` with the traceback and does
          NOT log ``startup.checkpointer_initialised`` — the boot keeps a
          truthful signal that the schema is broken;
        * an autovacuum-tuning failure is a performance reloption, never a
          reason to fail a boot: it is logged as a WARNING carrying the
          statement's table and the error, and the loop CONTINUES, so one
          table's failure never skips the other table's tuning.

        The WARNING is emitted HERE rather than inside the SQL: the
        statements run over psycopg3, which discards server notices unless a
        notice handler is registered (none is registered in
        ``backend/src``), so a ``RAISE WARNING`` in the statement would
        reach nobody — the exact silent-skip this logging site replaces.
        """
        async with self._cursor() as cur:
            await self._acquire_ddl_lock(cur)
            try:
                for index, migration in enumerate(self.MIGRATIONS):
                    try:
                        await cur.execute(migration)
                    except Exception as exc:
                        table = _autovacuum_tuning_target(migration)
                        if table is None:
                            raise
                        _log.warning(
                            "checkpoint.autovacuum_tuning_failed",
                            extra={"table": table, "error": str(exc)[:300]},
                        )
                        continue
                    if index <= CHECKPOINTER_MIGRATION_VERSION:
                        await cur.execute(_RECORD_MIGRATION_VERSION_SQL, (index,))
            finally:
                try:
                    await self._release_ddl_lock(cur)
                except Exception:
                    # Best-effort release after the DDL run: the lock is
                    # connection-scoped and drops with the connection, so a
                    # release failure must never mask the setup outcome.
                    _log.warning("checkpoint.ddl_lock_release_failed", exc_info=True)

    # ------------------------------------------------------------------
    # Override: aget_tuple — filter by org_id
    # ------------------------------------------------------------------

    async def aget_tuple(self, config: dict[str, Any]) -> CheckpointTuple | None:  # type: ignore[override]
        thread_id = config["configurable"]["thread_id"]
        checkpoint_id = get_checkpoint_id(config)  # type: ignore[arg-type]
        checkpoint_ns = config["configurable"].get("checkpoint_ns", "")

        if checkpoint_id:
            where = "WHERE organisation_id = %s AND thread_id = %s AND checkpoint_ns = %s AND checkpoint_id = %s"
            args: tuple[Any, ...] = (self._org_id, thread_id, checkpoint_ns, checkpoint_id)
        else:
            where = "WHERE organisation_id = %s AND thread_id = %s AND checkpoint_ns = %s ORDER BY checkpoint_id DESC LIMIT 1"
            args = (self._org_id, thread_id, checkpoint_ns)

        async with self._cursor() as cur:
            await cur.execute(
                self.SELECT_SQL + " " + where,
                args,
                binary=True,
            )

            async for value in cur:
                checkpoint = self._decrypt_checkpoint(value["checkpoint"])
                return CheckpointTuple(
                    {
                        "configurable": {
                            "thread_id": thread_id,
                            "checkpoint_ns": checkpoint_ns,
                            "checkpoint_id": value["checkpoint_id"],
                        }
                    },
                    checkpoint,
                    value["metadata"],
                    (
                        {
                            "configurable": {
                                "thread_id": thread_id,
                                "checkpoint_ns": checkpoint_ns,
                                "checkpoint_id": value["parent_checkpoint_id"],
                            }
                        }
                        if value.get("parent_checkpoint_id")
                        else None
                    ),
                    (self._load_writes(value["pending_writes"]) if value.get("pending_writes") else None),
                )
        return None

    # ------------------------------------------------------------------
    # Override: alist — filter by org_id
    # ------------------------------------------------------------------

    async def alist(  # type: ignore[override]
        self,
        config: dict[str, Any],
        *,
        filter: dict[str, Any] | None = None,
        before: dict[str, Any] | None = None,
        limit: int | None = None,
    ) -> AsyncIterator[CheckpointTuple]:
        del filter
        thread_id = config["configurable"]["thread_id"]
        checkpoint_ns = config["configurable"].get("checkpoint_ns", "")
        before_id = get_checkpoint_id(before) if before else None  # type: ignore[arg-type]

        where = "WHERE organisation_id = %s AND thread_id = %s AND checkpoint_ns = %s"
        args: list[Any] = [self._org_id, thread_id, checkpoint_ns]

        if before_id:
            where += " AND checkpoint_id < %s"
            args.append(before_id)

        where += " ORDER BY checkpoint_id DESC"

        if limit is not None:
            where += f" LIMIT {int(limit)}"

        async with self._cursor() as cur:
            await cur.execute(self.SELECT_SQL + " " + where, args, binary=True)
            async for value in cur:
                checkpoint = self._decrypt_checkpoint(value["checkpoint"])
                yield CheckpointTuple(
                    {
                        "configurable": {
                            "thread_id": thread_id,
                            "checkpoint_ns": checkpoint_ns,
                            "checkpoint_id": value["checkpoint_id"],
                        }
                    },
                    checkpoint,
                    value["metadata"],
                    (
                        {
                            "configurable": {
                                "thread_id": thread_id,
                                "checkpoint_ns": checkpoint_ns,
                                "checkpoint_id": value["parent_checkpoint_id"],
                            }
                        }
                        if value.get("parent_checkpoint_id")
                        else None
                    ),
                    (self._load_writes(value["pending_writes"]) if value.get("pending_writes") else None),
                )

    # ------------------------------------------------------------------
    # Override: aput — encrypt and write with org_id
    # ------------------------------------------------------------------

    async def _aput_write_with_retry(
        self,
        *,
        thread_id: str,
        checkpoint_ns: str,
        checkpoint_id: Any,
        parent_checkpoint_id: Any,
        encrypted_checkpoint: str,
        metadata: CheckpointMetadata,
    ) -> None:
        """Write the checkpoint UPSERT, retrying once on a connection drop.

        2-attempt retry on a connection-drop OperationalError, mirroring the
        previous inline logic: the drop typically fires at CURSOR ACQUIRE inside
        ``_cursor`` (or the execute), so the WHOLE ``async with self._cursor()``
        block is wrapped. Reconnect is bounded by
        ``_RECONNECT_TIMEOUT_SECONDS``; a timed-out reconnect re-raises the
        ORIGINAL OperationalError (never a bare timeout).
        """
        for _attempt in range(2):
            try:
                async with self._cursor() as cur:
                    await cur.execute(
                        self.UPSERT_CHECKPOINTS_SQL,
                        (
                            self._org_id,
                            thread_id,
                            checkpoint_ns,
                            checkpoint_id,
                            parent_checkpoint_id,
                            encrypted_checkpoint,
                            json.dumps(metadata, default=str),
                        ),
                    )
                return
            except Exception as exc:
                is_conn_drop = type(exc).__name__ == "OperationalError"
                if _attempt == 0 and is_conn_drop and self._conn_string:
                    _log.warning(
                        "checkpoint.aput_retry",
                        extra={"error": str(exc)[:300]},
                    )
                    try:
                        await self._reconnect()
                    except TimeoutError:
                        # A reconnect that hung past the budget must not surface
                        # as a bare timeout replacing the real error — re-raise
                        # the ORIGINAL OperationalError.
                        raise exc from None
                    continue
                raise

    async def aput(  # type: ignore[override]
        self,
        config: dict[str, Any],
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: dict[str, str | int | float | bool] | None = None,
    ) -> dict[str, Any]:
        """Write a checkpoint, retrying once on a connection-drop OperationalError.

        The write path (aput / aput_writes) reconnects + retries because a
        dropped connection there would fail the whole run. The READ paths
        (aget_tuple / alist / setup) are NOT retried: the ``_cursor`` stale
        pre-check covers pre-detected drops, and mid-flight read drops are out
        of scope (a read failure surfaces to the caller for LangGraph to
        decide).
        """
        thread_id = config["configurable"]["thread_id"]
        checkpoint_ns = config["configurable"].get("checkpoint_ns", "")
        checkpoint_id = config["configurable"].get("checkpoint_id")
        parent_checkpoint_id = config["configurable"].get("parent_checkpoint_id")
        parent_config = config["configurable"].get("parent_config")

        if parent_config:
            parent_checkpoint_id = parent_config["configurable"].get("checkpoint_id")

        if not checkpoint_id:
            nv = new_versions or {}
            channel = next(iter(nv.keys())) if nv else ""
            current = nv.get(channel) if nv else None
            checkpoint_id = self.get_next_version(current, channel)  # type: ignore[arg-type]

        _trim_checkpoint_channels(checkpoint)
        encrypted_checkpoint = self._encrypt_checkpoint(checkpoint)

        await self._aput_write_with_retry(
            thread_id=thread_id,
            checkpoint_ns=checkpoint_ns,
            checkpoint_id=checkpoint_id,
            parent_checkpoint_id=parent_checkpoint_id,
            encrypted_checkpoint=encrypted_checkpoint,
            metadata=metadata,
        )
        return {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": checkpoint_id,
            }
        }

    # ------------------------------------------------------------------
    # Override: aput_writes — write with org_id
    # ------------------------------------------------------------------

    async def aput_writes(  # type: ignore[override]
        self,
        config: dict[str, Any],
        writes: list[tuple[str, Any]],
        task_id: str,
    ) -> None:
        thread_id = config["configurable"]["thread_id"]
        checkpoint_ns = config["configurable"].get("checkpoint_ns", "")
        checkpoint_id = config["configurable"]["checkpoint_id"]

        for _attempt in range(2):
            try:
                async with self._cursor() as cur:
                    for idx, (channel, value) in enumerate(writes):
                        type_str, blob_bytes = self.serde.dumps_typed(value)
                        encrypted = self._encrypt_blob(blob_bytes)
                        await cur.execute(
                            self.UPSERT_CHECKPOINT_WRITES_SQL,
                            (
                                self._org_id,
                                thread_id,
                                checkpoint_ns,
                                checkpoint_id,
                                task_id,
                                idx,
                                channel,
                                type_str,
                                encrypted,
                            ),
                        )
                return
            except Exception as exc:
                is_conn_drop = type(exc).__name__ == "OperationalError"
                if _attempt == 0 and is_conn_drop:
                    _log.warning(
                        "checkpoint.aput_writes_retry",
                        extra={"error": str(exc)[:300]},
                    )
                    await self._reconnect()
                    continue
                raise

    # ------------------------------------------------------------------
    # Retry helpers — reconnect after a connection-drop OperationalError
    # ------------------------------------------------------------------

    async def _reconnect(self) -> None:
        """Re-establish the DB connection after a connection-drop OperationalError.

        Lock-serialized (``self._reconnect_lock``) with a stale double-check
        inside the lock: when two coroutines detect the same stale connection,
        the first performs the reconnect and the second observes the fresh
        connection and skips — one ``AsyncConnection.connect`` instead of two.
        The connect itself is bounded by :data:`_RECONNECT_TIMEOUT_SECONDS`;
        a timeout closes the (old) connection and re-raises ``TimeoutError`` so
        the retry call sites can fall back to the ORIGINAL error.
        """
        if not self._conn_string:
            return
        async with self._reconnect_lock:
            # Double-check inside the lock: a concurrent coroutine may have
            # already reconnected while we waited — skip rather than replace a
            # fresh connection / leak a second one.
            if not self._connection_is_stale():
                return
            with suppress(Exception):
                await self.conn.close()
            try:
                # Match the AsyncPostgresSaver.from_conn_string connection setup
                from psycopg import AsyncConnection
                from psycopg.rows import dict_row

                self.conn = await asyncio.wait_for(
                    AsyncConnection.connect(
                        self._conn_string,
                        autocommit=True,
                        prepare_threshold=0,
                        row_factory=dict_row,
                    ),
                    timeout=_RECONNECT_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                # Clean up before re-raising: the old conn was already closed;
                # make sure nothing half-open survives.
                with suppress(Exception):
                    await self.conn.close()
                _log.exception("checkpoint.reconnect_timeout")
                raise

    def _connection_is_stale(self) -> bool:
        """True when the current DB connection can no longer be used."""
        conn = getattr(self, "conn", None)
        if conn is None:
            return False
        return bool(getattr(conn, "closed", False) or getattr(conn, "broken", False))

    @asynccontextmanager
    async def _cursor(self, *, pipeline: bool = False) -> AsyncIterator[Any]:
        """Create a DB cursor, transparently reconnecting a stale connection.

        Long-running pipeline runs can idle the DB connection until the server
        closes it; the inherited AsyncPostgresSaver._cursor then raises
        ``psycopg.OperationalError: the connection is closed`` on the next
        checkpoint write (aput/aget_tuple/alist/setup), failing the whole run.
        Detect the stale connection up front and reconnect before opening a
        cursor. Only reconnects when a conn_string is available; without one
        the base behavior (raise) is preserved. The reconnect is
        lock-serialized + timeout-bounded inside :meth:`_reconnect`, so
        concurrent callers dedupe and a hung reconnect is bounded.
        """
        if self._conn_string and self._connection_is_stale():
            _log.warning(
                "checkpoint.cursor_reconnect",
                extra={"detail": "stale DB connection detected; reconnecting before cursor"},
            )
            await self._reconnect()
        async with super()._cursor(pipeline=pipeline) as cur:
            yield cur

    # ------------------------------------------------------------------
    # Override: from_conn_string — passes org_id and fernet_key
    # ------------------------------------------------------------------

    @classmethod
    @asynccontextmanager
    async def from_conn_string(  # type: ignore[override]
        cls,
        conn_string: str,
        *,
        organisation_id: uuid.UUID,
        fernet_key: str | None = None,
        fernet_key_old: str | None = None,
    ) -> AsyncIterator[ModuloPostgresSaver]:
        """Create a ModuloPostgresSaver from a connection string."""
        async with AsyncPostgresSaver.from_conn_string(conn_string) as base:
            yield cls(
                base.conn,
                organisation_id=organisation_id,
                fernet_key=fernet_key,
                fernet_key_old=fernet_key_old,
                conn_string=conn_string,
            )

    # ------------------------------------------------------------------
    # Sync overrides (delegate to async with org_id enforcement)
    # ------------------------------------------------------------------

    def get_tuple(self, config: dict[str, Any]) -> CheckpointTuple | None:  # type: ignore[override]
        return cast("CheckpointTuple | None", self._run_sync(self.aget_tuple(config)))

    def list(  # type: ignore[override]
        self,
        config: dict[str, Any],
        *,
        filter: dict[str, Any] | None = None,
        before: dict[str, Any] | None = None,
        limit: int | None = None,
    ) -> Sequence[CheckpointTuple]:
        return cast(
            "Sequence[CheckpointTuple]",
            self._run_sync(self._alist_sync(config, filter=filter, before=before, limit=limit)),
        )

    async def _alist_sync(
        self,
        config: dict[str, Any],
        *,
        filter: dict[str, Any] | None = None,
        before: dict[str, Any] | None = None,
        limit: int | None = None,
    ) -> list[CheckpointTuple]:  # type: ignore[valid-type]
        return [item async for item in self.alist(config, filter=filter, before=before, limit=limit)]

    def put(  # type: ignore[override]
        self,
        config: dict[str, Any],
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: dict[str, str | int | float | bool] | None = None,
    ) -> dict[str, Any]:
        return cast(
            "dict[str, Any]",
            self._run_sync(self.aput(config, checkpoint, metadata, new_versions=new_versions)),
        )

    def put_writes(  # type: ignore[override]
        self,
        config: dict[str, Any],
        writes: list[tuple[str, Any]],  # type: ignore[valid-type]
        task_id: str,
    ) -> None:
        self._run_sync(self.aput_writes(config, writes, task_id))

    @staticmethod
    def _run_sync(coro: Any) -> Any:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)
        raise RuntimeError("ModuloPostgresSaver sync methods must not be called from an async context. Use the async variants (aget_tuple, aput, etc.) instead.")

    def _load_blobs(self, blobs: Any) -> dict[str, Any] | None:  # type: ignore[override]
        return self._decrypt_blobs(blobs)

    def _load_writes(self, writes: Any) -> list[tuple[str, str, bytes]] | None:  # type: ignore[override, valid-type]
        return self._decrypt_writes(writes)
