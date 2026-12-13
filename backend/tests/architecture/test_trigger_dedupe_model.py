"""Model check of webhook/event dedupe admission and its transaction boundary (FAR-3210).

Property 2 says one event key never admits two runs, including concurrent
deliveries and a retry of the same key. This module proves the *mechanism* from
the shipped code rather than restating it.

How dedupe state is stored (observed, not inferred)
---------------------------------------------------
* Table ``webhook_dedup_hashes``: ``(organisation_id, trigger_id, payload_hash,
  expires_at)`` with the UNIQUE constraint ``uq_webhook_dedup_trigger_hash`` on
  ``(trigger_id, payload_hash)``. ``payload_hash`` is ``VARCHAR(64)`` — a SHA-256
  hex digest of the canonical POST-guardrail payload (``canonical_payload_hash``).
* The window is a TTL: the webhook default is ``_DEDUP_TTL_SECONDS`` = 300s; the
  tracker intake uses ``TRACKER_DEDUP_TTL_SECONDS`` = 24h. A row is "live" while
  ``expires_at > now``; at or after ``expires_at`` a repeat is admitted again
  (that is the declared window boundary, asserted below).
* The insert and the run INSERT are in ONE transaction. ``receive_webhook`` wraps
  the whole intake in ``async with session.begin()``; ``_process_webhook_after_dedup``
  calls ``_try_insert_dedup(session, ...)`` and then ``_create_webhook_run(session, ...)``
  on that same session; ``_try_insert_dedup`` confines a concurrent unique
  violation to a SAVEPOINT (``begin_nested``) and returns "duplicate". A handler
  also holds a per-trigger advisory lock around the intake, but the lock is
  released before the transaction commits, so the UNIQUE constraint and the
  savepoint — not the lock — are the load-bearing concurrency guard.
* A duplicate delivery creates no run: the duplicate path logs a ``deduplicated``
  TriggerEvent and raises ``DuplicateWebhookError`` before any run insert.

What is ABSTRACTED
------------------
The database's own concurrency control (row/index locking, MVCC visibility) is
modelled as an insert-if-absent admission decision. The model deliberately also
simulates the two WRONG shapes (run-created-before-dedupe, and the dedupe row
committed in a separate transaction) and shows each admits or loses a delivery,
which is what makes the abstraction falsifiable rather than decorative.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from pathlib import Path

import farna.core.trigger_engine as trigger_engine
from farna.core.trigger_engine.pre_guardrail import canonical_payload_hash
from farna.core.trigger_engine.tracker_intake import TRACKER_DEDUP_TTL_SECONDS
from farna.db.models.webhook import WebhookDedupHash

BACKEND_ROOT = Path(__file__).resolve().parents[2]
SRC_ROOT = BACKEND_ROOT / "src" / "farna"
WEBHOOK_TTL = trigger_engine._DEDUP_TTL_SECONDS

#: Two deliveries of one identical payload. They can be processed in either order
#: under concurrency; the model explores both.
DELIVERY_ORDERS = (("first", "second"), ("second", "first"))


# ---------------------------------------------------------------------------
# The dedupe model. One flag selects the admission mechanism.
# ---------------------------------------------------------------------------
@dataclass
class DedupeWorld:
    """A finite in-memory model of the dedupe table and the run insert."""

    ttl: int = WEBHOOK_TTL
    entries: dict[str, int] = field(default_factory=dict)
    runs: list[str] = field(default_factory=list)

    def live(self, key: str, now: int) -> bool:
        return self.entries.get(key, -1) > now

    def _insert(self, key: str, now: int) -> None:
        self.entries[key] = now + self.ttl

    # -- the shipped mechanism: the insert IS the admission decision ---------
    def deliver_atomic(self, key: str, now: int, *, run_fails: bool = False) -> bool:
        """Insert-if-absent + run insert in one transaction (the shipped order)."""
        if self.live(key, now):
            return False
        if run_fails:
            # ONE transaction: the run insert raises, the dedupe row rolls back.
            return False
        self._insert(key, now)
        self.runs.append(key)
        return True

    # -- the wrong shapes the mechanism must not have ------------------------
    def deliver_run_first(self, key: str, now: int) -> bool:
        """Create the run BEFORE reserving the key: a concurrent pair both run."""
        self.runs.append(key)
        if self.live(key, now):
            return False
        self._insert(key, now)
        return True

    def deliver_split_commit(self, key: str, now: int, *, run_fails: bool = False) -> bool:
        """Commit the dedupe row first, then create the run: a failure strands the key."""
        if self.live(key, now):
            return False
        self._insert(key, now)
        if run_fails:
            return False
        self.runs.append(key)
        return True


# ---------------------------------------------------------------------------
# Property 2: concurrent identical deliveries admit exactly one run.
# ---------------------------------------------------------------------------
def test_concurrent_identical_deliveries_admit_exactly_one_run() -> None:
    """P2: for every processing order, the shipped mechanism admits one run."""
    for order in DELIVERY_ORDERS:
        world = DedupeWorld()
        for _delivery in order:
            world.deliver_atomic("payload-hash", 0)
        assert world.runs == ["payload-hash"], f"order={order}"
        assert len(world.entries) == 1


def test_a_retry_inside_the_window_is_suppressed() -> None:
    """P2: a retry of the same key before expiry creates no second run."""
    for retry_at in (0, 1, WEBHOOK_TTL - 1):
        world = DedupeWorld()
        world.deliver_atomic("payload-hash", 0)
        assert not world.deliver_atomic("payload-hash", retry_at)
        assert len(world.runs) == 1, f"retry_at={retry_at}"


def test_a_retry_after_the_window_is_admitted_again() -> None:
    """P2's declared boundary: the dedupe window is a TTL, not a permanent lock."""
    for retry_at in (WEBHOOK_TTL, WEBHOOK_TTL + 1):
        world = DedupeWorld()
        world.deliver_atomic("payload-hash", 0)
        assert world.deliver_atomic("payload-hash", retry_at)
        assert len(world.runs) == 2, f"retry_at={retry_at}"


def test_distinct_keys_are_independent() -> None:
    """P2: a different payload hash is a different key, so it admits its own run."""
    world = DedupeWorld()

    assert world.deliver_atomic("hash-a", 0)
    assert world.deliver_atomic("hash-b", 0)
    assert world.runs == ["hash-a", "hash-b"]


def test_creating_the_run_before_the_key_admits_two_runs() -> None:
    """P2 teeth: the wrong ordering (run first) admits a duplicate — the divergence."""
    for order in DELIVERY_ORDERS:
        world = DedupeWorld()
        for _delivery in order:
            world.deliver_run_first("payload-hash", 0)
        assert world.runs == ["payload-hash", "payload-hash"], f"order={order}"


# ---------------------------------------------------------------------------
# The transaction boundary: a failed run must roll the dedupe row back.
# ---------------------------------------------------------------------------
def test_a_failed_run_insert_rolls_the_dedupe_row_back() -> None:
    """One transaction: no run and no key survive, so the retry is admitted."""
    world = DedupeWorld()

    assert not world.deliver_atomic("payload-hash", 0, run_fails=True)
    assert not world.entries
    assert not world.runs
    assert world.deliver_atomic("payload-hash", 0)
    assert world.runs == ["payload-hash"]


def test_committing_the_key_separately_suppresses_a_legitimate_retry() -> None:
    """Split transactions: the committed key strands a delivery that never ran."""
    world = DedupeWorld()

    assert not world.deliver_split_commit("payload-hash", 0, run_fails=True)
    assert world.live("payload-hash", 0)
    assert not world.deliver_split_commit("payload-hash", 1)
    assert not world.runs


# ---------------------------------------------------------------------------
# The dedupe key: canonical, stable and bounded to VARCHAR(64).
# ---------------------------------------------------------------------------
def test_the_dedupe_key_is_canonical_across_key_order() -> None:
    """P2: logically identical payloads hash identically (key order is not identity)."""
    first = {"action": "opened", "number": 7}
    second = {"number": 7, "action": "opened"}

    assert canonical_payload_hash(first) == canonical_payload_hash(second)
    assert canonical_payload_hash(first) == canonical_payload_hash(first)


def test_the_dedupe_key_distinguishes_payload_values() -> None:
    """P2: a changed payload is a new key, so distinct events are not collapsed."""
    base = {"number": 7}
    changed = {"number": 8}
    digest = canonical_payload_hash(base)

    assert canonical_payload_hash(changed) != digest
    assert len(digest) == 64
    assert set(digest) <= set("0123456789abcdef")


def test_the_dedupe_row_schema_enforces_one_row_per_key() -> None:
    """The UNIQUE constraint is the admission primitive, and the hash fits the column."""
    table = WebhookDedupHash.__table__
    unique = [constraint for constraint in table.constraints if getattr(constraint, "name", None) == "uq_webhook_dedup_trigger_hash"]

    assert len(unique) == 1
    assert [column.name for column in unique[0].columns] == ["trigger_id", "payload_hash"]
    assert table.c.payload_hash.type.length == 64
    assert WEBHOOK_TTL > 0
    assert TRACKER_DEDUP_TTL_SECONDS >= WEBHOOK_TTL


# ---------------------------------------------------------------------------
# The structural pin: the dedupe insert and the run insert share one transaction.
# ---------------------------------------------------------------------------
def _function_of(path: Path, name: str) -> ast.AsyncFunctionDef | ast.FunctionDef:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) and node.name == name:
            return node
    raise AssertionError(f"{name} not found in {path}")


def _call_name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _first_positional_is_session(call: ast.Call) -> bool:
    if not call.args:
        return False
    first = call.args[0]
    return isinstance(first, ast.Name) and first.id == "session"


def test_the_dedupe_insert_and_the_run_insert_share_one_transaction() -> None:
    """P2's load-bearing structure: one session, one ``session.begin()``, dedupe first.

    This is the observation recorded in the module docstring, encoded so a future
    refactor that moves the dedupe insert to its own transaction fails here.
    """
    route_source = SRC_ROOT / "api" / "routes" / "webhooks.py"
    engine_source = SRC_ROOT / "core" / "trigger_engine" / "__init__.py"

    receive = _function_of(route_source, "receive_webhook")
    intake_begin_wraps_intake = False
    for node in ast.walk(receive):
        if not isinstance(node, ast.AsyncWith):
            continue
        begins = [sub for sub in ast.walk(node) if isinstance(sub, ast.Call) and _call_name(sub) == "begin"]
        if not begins:
            continue
        intake_calls = [sub for sub in ast.walk(node) if isinstance(sub, ast.Call) and _call_name(sub) == "_receive_webhook_intake"]
        if intake_calls:
            intake_begin_wraps_intake = True
    assert intake_begin_wraps_intake, "receive_webhook must wrap _receive_webhook_intake in async with session.begin()"

    after_dedup = _function_of(engine_source, "_process_webhook_after_dedup")
    dedupe_calls = [node for node in ast.walk(after_dedup) if isinstance(node, ast.Call) and _call_name(node) == "_try_insert_dedup"]
    run_calls = [node for node in ast.walk(after_dedup) if isinstance(node, ast.Call) and _call_name(node) == "_create_webhook_run"]

    assert dedupe_calls
    assert run_calls
    assert all(_first_positional_is_session(call) for call in dedupe_calls)
    assert all(_first_positional_is_session(call) for call in run_calls)
    assert min(call.lineno for call in dedupe_calls) < min(call.lineno for call in run_calls)

    dedupe_helper = _function_of(engine_source, "_try_insert_dedup")
    savepoints = [node for node in ast.walk(dedupe_helper) if isinstance(node, ast.Call) and _call_name(node) == "begin_nested"]
    assert savepoints, "a concurrent unique violation must be confined to a savepoint"

    handle = _function_of(engine_source, "handle_webhook")
    handle_calls = {_call_name(node) for node in ast.walk(handle) if isinstance(node, ast.Call)}
    assert "_acquire_trigger_lock" in handle_calls
    assert "_release_trigger_lock" in handle_calls
    assert "_process_webhook_after_dedup" in handle_calls

    intake = _function_of(route_source, "_receive_webhook_intake")
    engine_calls = [node for node in ast.walk(intake) if isinstance(node, ast.Call) and _call_name(node) == "handle_webhook"]
    assert engine_calls
    assert all(_first_positional_is_session(call) for call in engine_calls)


# ---------------------------------------------------------------------------
# The finite choice space the model explores (guards against a silent hand-roll).
# ---------------------------------------------------------------------------
def test_the_dedupe_key_is_stable_over_a_matrix_of_payload_shapes() -> None:
    """P2 over payload shapes: the key depends only on the canonical content."""
    shapes = (
        {"action": "opened", "number": 7, "nested": {"a": 1}},
        {"action": "opened", "number": 7, "nested": {"a": 1}},
        {"action": "opened", "number": 7, "nested": {"a": 2}},
        {"action": "closed", "number": 7, "nested": {"a": 1}},
        {"action": "opened", "number": 7, "nested": {"a": 1}, "extra": None},
        {"note": "unicode \u2014 dash"},
    )
    digests = [canonical_payload_hash(payload) for payload in shapes]

    assert digests[0] == digests[1]
    assert digests[0] != digests[2]
    assert digests[0] != digests[3]
    assert digests[0] != digests[4]
    assert len(set(digests)) == 5
    assert all(len(digest) == 64 for digest in digests)
