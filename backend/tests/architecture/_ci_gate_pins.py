"""Shared hardening for the CI gate-step pins (FAR-3257).

A *gate-step pin* asserts that a workflow step which runs a blocking check still
exists, still runs on the PRs it is meant for, and still cannot be made
advisory. Five pins enforce that shape against ``ci.yml``:

- the whole-tree brand scan (``test_workflow_structure``),
- the repo-wide ticket-id scanner (``test_workflow_structure``),
- the behaviour-bindings gate (``test_behaviour_bindings``),
- the product-map consistency scan (``test_product_map_consistency``), and
- the ticket-id comment ratchet (``test_ticket_id_comment_gate``).

The FAR-3202 brand guard was the first hardened pin. Its rejection arms are
generalised here so a fix to one arm lands for every pin at once, instead of
several copies drifting apart. The brand guard's rejection *semantics* are
preserved (its synthetic-fixture tests are the regression proof); the violation
wording is generalised so one label fits every gate, so it is not byte-identical
to the original brand-only strings.

Rejection arms a gate step can fall into:

- **missing** - no step runs the identifying command (as code); the gate is
  unwired. A token that only appears in a *comment* is not code: the step that
  used to run it is still named in the violation (from its raw mention) but the
  gate statement is judged absent, so commenting out a failing gate is caught.
- **ambiguous** - more than one step runs the gate; the guard cannot say which
  one is the gate, so a future edit could neuter the real one while the other
  stays green.
- **advisory** - ``continue-on-error`` at job or step level; a failure no longer
  fails the job. The job-level advisory arm is ALWAYS checked, even for a pin
  whose job is legitimately conditional.
- **swallowed exit** - a ``||`` no-op fallback (``|| true``, ``|| exit 0``,
  ``|| echo ...``) on the gate statement itself, on a compound terminator
  (``}``/``done``/``fi``) that closes the block containing the gate, or as a
  group fallback (``|| { echo ...; }``) that does not re-raise, so its non-zero
  exit is discarded.
- **unreachable** - a job-level ``if:``/``needs:`` or a step-level ``if:`` that
  can skip the gate on some PRs.

The job-level ``if:``/``needs:`` and the step-level ``if:`` arms are opt-out for
a pin whose gate is legitimately conditional. Two checks still apply to a conditional
step: an ``if:`` that is provably CONSTANT (a literal ``true``/``false``, a
trailing ``&& false``, a trailing ``|| true``) is rejected because it can never
depend on the run's outcome, and a caller may supply tokens the condition must
mention. The job-level advisory arm and the swallowed-exit checks are never
opted out.

The no-op check is scoped to the shell statements that carry the gate command
and the compound terminator that closes the gate's own block, so an auxiliary
best-effort read elsewhere in the same ``run`` block cannot be mistaken for a
swallowed gate failure. A comment is never treated as a shell statement: a
commented-out gate command yields the "gate statement absent" violation rather
than passing every arm.

Residual limit (Major 4): the step-``if:`` reachability check is a HEURISTIC.
It rejects a condition that is provably constant and, optionally, a condition
that omits the failure signals the caller relies on. It does NOT prove an
arbitrary condition is satisfiable: a condition such as
``needs.build.result == 'failure' && needs.build.result == 'success'`` is
unsatisfiable yet not provably constant, and is out of reach. A green pin here
means "no provably dead or obviously unrelated condition", NOT "the gate is
guaranteed to run".
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

#: A `||` arm that DISCARDS a step's exit status: `|| echo ...`, `|| true`,
#: `|| /bin/true`, `|| (true)`, `|| exit 0`, `|| :`. Matched against the
#: unquoted "code" view of a statement, so a `--body` that merely mentions
#: `|| echo` cannot trigger it. Shared by the notification guard and every
#: gate-step pin so the patterns cannot drift (FAR-3202, FAR-3257).
NOOP_FALLBACK = re.compile(
    r"\|\|\s*(?:"
    r"/bin/true\b"
    r"|\(?\s*true\b"
    r"|\(?\s*exit\s+0\b"
    r"|\(?\s*:(?![\w:])"
    r"|echo\b"
    r")"
)

#: Shell block bookkeeping for the following-compound-terminator swallow check
#: (FAR-3257, Major 3). ``{ cmd; } || true``, ``for ...; do cmd; done || true``
#: and ``if ...; then cmd; fi || true`` put the no-op ``||`` on the statement
#: that CLOSES the gate's block, not on the gate statement, so scanning only the
#: gate statement misses it. These recognise a block-opening keyword at the
#: start of a statement, a bare group/subshell opener and their closers. The
#: boundary characters keep ``${VAR}``, ``$(...)`` and ``$(( ))`` — whose braces
#: and parens are not shell blocks — from skewing the depth.
_STATEMENT_OPENER = re.compile(r"^\s*(?:do|then)\b")
_STATEMENT_CLOSER = re.compile(r"^\s*(?:done|fi|esac)\b")
_GROUP_OPEN = re.compile(r"(?:^|[\s;|&])\{(?=\s|$)")
_SUBSHELL_OPEN = re.compile(r"(?:^|[\s;|&])\((?=\s|$)")
_GROUP_CLOSE = re.compile(r"(?:^|[\s;])\}(?=\s|$|;)")
_SUBSHELL_CLOSE = re.compile(r"(?:^|[\s;])\)(?=\s|$|;)")

#: A ``||`` whose right-hand side is a group/subshell (``|| { echo ...; }``,
#: ``|| ( echo ... )``). Whether it swallows depends on whether the group
#: re-raises: ``|| { echo failed; exit 1; }`` propagates the failure and must not
#: be flagged, while ``|| { echo skipped; }`` exits 0 and does.
_GROUPED_FALLBACK = re.compile(r"\|\|\s*[{(]")
_FAILURE_BAIL = re.compile(r"\b(?:exit|return|false)\b")


def continue_on_error_enabled(value: object) -> bool:
    """True when a `continue-on-error` value can make a step or job non-blocking.

    GitHub accepts a boolean or an expression. Python ``True``, the string
    ``"true"``, and any non-literal expression all *can* evaluate truthy, so a
    blocking gate must reject them; only an explicit ``false`` / ``None`` (or
    the string ``"false"``) is safe. Checking ``is True`` alone lets a
    ``"true"``/expression value slip past the guard (FAR-3202).
    """
    if value is None or value is False:
        return False
    if isinstance(value, str):
        return value.strip().lower() not in ("", "false")
    return True


def shell_statements(run: str) -> list[tuple[str, str]]:
    """Split a ``run`` block into top-level shell statements.

    Returns ``(raw, code)`` pairs. ``code`` is the statement with quoted-string
    contents blanked out, so flags like ``--repo`` and operators like ``||`` are
    matched only where the shell would see them — a multi-line quoted
    notification body cannot masquerade as shell code, and a body that mentions
    ``|| echo`` cannot be mistaken for a fallback.

    Statements are split on an UNQUOTED, UNESCAPED newline or ``;``. A
    backslash-newline line continuation does not split; neither does a newline
    inside a quoted string (the FAR-1997 ``--body "..."`` spans several lines).
    """
    statements: list[tuple[str, str]] = []
    raw: list[str] = []
    code: list[str] = []
    in_single = False
    in_double = False
    in_comment = False
    escaped = False
    prev = "\n"

    def flush() -> None:
        statements.append(("".join(raw), "".join(code)))
        raw.clear()
        code.clear()

    for ch in run:
        if in_comment:
            raw.append(ch)
            if ch == "\n":
                in_comment = False
                flush()
                prev = "\n"
            continue
        if escaped:
            raw.append(ch)
            escaped = False
            prev = ch
            continue
        if ch == "\\" and not in_single:
            raw.append(ch)
            escaped = True
            prev = ch
            continue
        if in_single:
            raw.append(ch)
            prev = ch
            if ch == "'":
                in_single = False
            continue
        if in_double:
            raw.append(ch)
            prev = ch
            if ch == '"':
                in_double = False
            continue
        if ch in ("'", '"'):
            in_single = ch == "'"
            in_double = ch == '"'
            raw.append(ch)
            code.append(" ")
            prev = ch
            continue
        if ch == "#" and prev in (" ", "\t", "\n", ";"):
            # A shell comment is not code — an apostrophe or quote inside it
            # must not open a string that swallows the rest of the step.
            in_comment = True
            raw.append(ch)
            continue
        if ch in "\n;":
            flush()
            prev = "\n"
            continue
        raw.append(ch)
        code.append(ch)
        prev = ch
    flush()
    return statements


def _statements_carrying(stmt: tuple[str, str], token: str) -> bool:
    """True when a ``(raw, code)`` statement runs ``token`` as code, not a comment.

    ``code`` is the statement with quoted strings and comments removed. A
    comment-only statement has an empty ``code`` and must never count as the
    gate: commenting out a failing gate is the most likely way it is disabled.
    A real statement that carries the token in a quoted argument (``bash -c
    "… test_x.py"``) still counts, so ``raw`` is also consulted — but only for a
    statement that has code.
    """
    raw, code = stmt
    return bool(code.strip()) and (token in raw or token in code)


def _run_carries_token(run: str, token: str) -> bool:
    """True when ``run`` executes ``token`` in a non-comment statement."""
    return any(_statements_carrying(stmt, token) for stmt in shell_statements(run))


def locate_gate_steps(job: Mapping[str, Any], *, token: str, step_name: str | None = None) -> list[dict[str, Any]]:
    """Every step of ``job`` that carries the gate.

    A pin identifies its gate by ``step_name`` (when the step's name is the
    stable identifier) or by ``token`` — a script path or command fragment its
    ``run`` must contain. The caller decides which; exactly one step must match.

    Locating by ``token`` looks at the step's shell statements and ignores
    comment-only ones, so a step that merely mentions the token in a ``#``
    comment (for example a commented-out gate command) does not masquerade as
    the gate. :func:`gate_step_violations` still names that step from its raw
    mention so the resulting violation is precise.
    """
    steps = [step for step in (job.get("steps") or []) if isinstance(step, dict)]
    if step_name is not None:
        return [step for step in steps if step.get("name") == step_name]
    return [step for step in steps if _run_carries_token(str(step.get("run") or ""), token)]


def _steps_mentioning_token_outside_code(job: Mapping[str, Any], *, token: str, step_name: str | None = None) -> list[dict[str, Any]]:
    """Steps whose ``run`` mentions ``token`` only in a comment (or a blank line).

    Used to turn a commented-out gate into a precise "gate statement absent"
    violation against the step that used to run it, rather than a vague "no such
    step".
    """
    steps = [step for step in (job.get("steps") or []) if isinstance(step, dict)]
    if step_name is not None:
        steps = [step for step in steps if step.get("name") == step_name]
    return [step for step in steps if token in str(step.get("run") or "") and not _run_carries_token(str(step.get("run") or ""), token)]


def _block_delta(code: str) -> tuple[int, int]:
    """Openers and closers a single statement carries (see the regex comment)."""
    opens = len(_GROUP_OPEN.findall(code)) + len(_SUBSHELL_OPEN.findall(code))
    closes = len(_GROUP_CLOSE.findall(code)) + len(_SUBSHELL_CLOSE.findall(code))
    if _STATEMENT_OPENER.match(code):
        opens += 1
    if _STATEMENT_CLOSER.match(code):
        closes += 1
    return opens, closes


def _closing_terminator_index(codes: Sequence[str], gate_index: int) -> int:
    """Index of the statement that closes the block containing the gate, else -1.

    Tracks block depth from the start of the ``run`` block so a compound
    terminator that merely FOLLOWS the gate (a later, unrelated loop's ``done``)
    is not mistaken for the gate's own terminator. A terminator counts only when
    it drops the depth below the level that was open when the gate statement
    ran, i.e. it closes a block the gate is inside.
    """
    depth = 0
    for code in codes[:gate_index]:
        opens, closes = _block_delta(code)
        depth += opens - closes
    gate_opens, _gate_closes = _block_delta(codes[gate_index])
    open_at_gate = depth + gate_opens

    current = open_at_gate
    for index in range(gate_index + 1, len(codes)):
        opens, closes = _block_delta(codes[index])
        current += opens - closes
        if closes and current < open_at_gate:
            return index
    return -1


def _grouped_fallback_swallows(codes: Sequence[str], gate_index: int) -> str | None:
    """Text of a swallowing ``|| { ... }`` / ``|| ( ... )`` on the gate statement.

    ``bash gate.sh || { echo skipped; }`` and ``bash gate.sh || { echo failed;
    exit 1; }`` split differently, so the group's close (``}``/``)``) lands on a
    later statement. The group re-raises when it carries ``exit``/``return``/
    ``false``; when it carries none of those it always exits 0 and the gate's
    failure is discarded. Returns the swallowing text, or ``None`` when the gate
    statement has no group fallback or the group re-raises.
    """
    if not _GROUPED_FALLBACK.search(codes[gate_index]):
        return None
    parts = [codes[gate_index]]
    for index in range(gate_index + 1, len(codes)):
        parts.append(codes[index])
        if _GROUP_CLOSE.search(codes[index]) or _SUBSHELL_CLOSE.search(codes[index]):
            break
    text = " ".join(parts)
    return None if _FAILURE_BAIL.search(text) else text


def condition_is_constant(expression: str) -> bool:
    """True when a step ``if:`` is provably constant (Major 4).

    Rejects a literal ``true``/``false``, a condition ending in ``&& false``
    (always false) and a condition ending in ``|| true`` (always true). A
    conditional gate must depend on the run's outcome, so any of these is dead
    for its purpose. This is a HEURISTIC lower bound: an unsatisfiable
    expression built from real signals is out of reach.
    """
    expr = expression.strip()
    if expr.startswith("${{") and expr.endswith("}}"):
        expr = expr[3:-2].strip()
    if expr.lower() in ("true", "false"):
        return True
    return bool(re.search(r"(?:&&\s*false|\|\|\s*true)\s*$", expr, re.IGNORECASE))


def _run_tokens(run: str) -> set[str]:
    """``run``'s whitespace-split tokens with surrounding quotes stripped.

    A quoted path (``"tests/architecture/test_x.py"``) is otherwise a different
    token from its unquoted spelling, which would false-positive a required- or
    forbidden-token check.
    """
    return {token.strip("'\"") for token in run.split()}


def gate_step_violations(
    job: Mapping[str, Any],
    *,
    gate_label: str,
    token: str,
    job_label: str,
    step_condition_consequence: str,
    step_name: str | None = None,
    require_job_unconditional: bool = True,
    require_step_unconditional: bool = True,
    required_fragments: Sequence[tuple[str, str]] = (),
    required_run_tokens: Sequence[tuple[str, str]] = (),
    forbidden_run_tokens: Sequence[tuple[str, str]] = (),
    required_step_condition_tokens: Sequence[str] = (),
) -> list[str]:
    """Every way the named gate step can be made non-blocking or unreachable.

    A step is only a gate while three things hold: the job cannot be skipped,
    the step cannot be skipped, and a failing check cannot be swallowed. Each is
    checked here so a future edit that downgrades the gate fails loudly instead
    of leaving a pin that still passes.

    ``gate_label`` names the gate in step-level messages (``"brand"``,
    ``"behaviour-bindings"``); ``job_label`` names the owning job in job-level
    messages (``"the `backend-lint` job"``). ``step_condition_consequence``
    completes the step-level ``if:`` message with what a condition would skip.

    ``required_fragments`` / ``required_run_tokens`` add gate-specific shape
    checks as ``(value, detail)`` pairs; ``detail`` is appended verbatim to
    ``"the <gate_label> step "``. ``forbidden_run_tokens`` rejects a value that
    must not appear as a whole token (for example the whole test directory when
    only one file may run).

    ``required_step_condition_tokens`` names fragments a conditional step's
    ``if:`` must mention (the failure signals it relies on). It only applies
    when ``require_step_unconditional`` is false; a constant ``if:`` is rejected
    either way.

    Returns violation strings (each already indented for the caller's
    ``"\\n".join(...)`` assertion). An empty list means the gate is sound.
    """
    violations: list[str] = []
    # The job-level advisory arm is ALWAYS checked: opting a conditional job out
    # of the `if:`/`needs:` arms must not also let `continue-on-error: true`
    # silently neuter the gate (FAR-3257, Major 2).
    if continue_on_error_enabled(job.get("continue-on-error")):
        violations.append(f"  {job_label} is advisory (`continue-on-error: {job.get('continue-on-error')!r}`) - a failing {gate_label} gate would no longer fail the job")
    if require_job_unconditional:
        job_if = job.get("if")
        if job_if is not None:
            violations.append(f"  {job_label} carries an `if:` ({job_if!r}) - a job-level condition stops the {gate_label} gate running on some PRs")
        if "needs" in job:
            violations.append(f"  {job_label} carries a `needs:` - a skipped dependency would skip the {gate_label} gate")

    if step_name is not None:
        missing_target = f"step named {step_name!r} that runs {token!r}"
        ambiguous_target = f"steps named {step_name!r} that run {token!r}"
    else:
        missing_target = f"step running {token!r}"
        ambiguous_target = f"steps running {token!r}"
    matches = locate_gate_steps(job, token=token, step_name=step_name)
    if not matches:
        # A commented-out gate command is not code, so it no longer locates the
        # step. Report it precisely against the step that used to run it rather
        # than claiming no such step exists (FAR-3257, Major 1).
        if _steps_mentioning_token_outside_code(job, token=token, step_name=step_name):
            violations.append(f"  the {gate_label} step does not run {token!r} as a shell statement - the gate command is commented out or removed")
        else:
            violations.append(f"  {job_label} has no {missing_target} - the {gate_label} gate is no longer wired")
        return violations
    if len(matches) > 1:
        violations.append(f"  {job_label} has {len(matches)} {ambiguous_target} - the {gate_label} gate must be exactly one so the blocking guard is unambiguous")
        return violations

    step = matches[0]
    step_if = step.get("if")
    if require_step_unconditional and step_if is not None:
        violations.append(f"  the {gate_label} step carries an `if:` ({step_if!r}) - any condition (including `if: false`) {step_condition_consequence}; it must stay unconditional for a blocking gate")
    elif not require_step_unconditional and step_if is not None:
        # A conditional step is allowed, but the condition must be able to
        # depend on the run's outcome (not provably constant) and, when the
        # caller names them, must mention the failure signals it relies on
        # (FAR-3257, Major 4).
        if condition_is_constant(str(step_if)):
            violations.append(f"  the {gate_label} step's `if:` is provably constant ({step_if!r}) - it can never depend on the run's outcome and so cannot gate the pass correctly")
        if required_step_condition_tokens:
            missing_condition_tokens = [fragment for fragment in required_step_condition_tokens if fragment not in str(step_if)]
            if missing_condition_tokens:
                violations.append(f"  the {gate_label} step's `if:` does not reference {missing_condition_tokens!r} - the condition cannot depend on the failure signals it relies on")
    if continue_on_error_enabled(step.get("continue-on-error")):
        violations.append(f"  the {gate_label} step is advisory (`continue-on-error: {step.get('continue-on-error')!r}`) - a failing gate would no longer fail the job")

    run = str(step.get("run") or "")
    statements = shell_statements(run)
    codes = [code for _raw, code in statements]
    # A comment is not a shell statement: a commented-out gate command must not
    # satisfy the check (FAR-3257, Major 1).
    gate_indices = [index for index, stmt in enumerate(statements) if _statements_carrying(stmt, token)]
    if not gate_indices:
        violations.append(f"  the {gate_label} step does not run {token!r} as a shell statement - the gate command is commented out or removed")
    for index in gate_indices:
        code = codes[index]
        fallback = NOOP_FALLBACK.search(code)
        if fallback is not None:
            violations.append(f"  the {gate_label} step's run command can swallow a failure with a no-op fallback ({fallback.group(0)!r})")
            continue
        # The no-op `||` can sit on the statement that CLOSES the gate's block
        # (`{ ...; } || true`, `for ...; done || true`, `...; fi || true`) or on
        # a group fallback on the gate statement (`bash gate.sh || { echo; }`).
        terminator_index = _closing_terminator_index(codes, index)
        if terminator_index != -1:
            terminator_fallback = NOOP_FALLBACK.search(codes[terminator_index])
            if terminator_fallback is not None:
                violations.append(f"  the {gate_label} step's run command can swallow a failure with a no-op fallback on the compound terminator that closes it ({terminator_fallback.group(0)!r})")
                continue
        grouped = _grouped_fallback_swallows(codes, index)
        if grouped is not None:
            violations.append(f"  the {gate_label} step's run command can swallow a failure with a `||` group fallback that does not re-raise ({grouped.strip()!r})")

    for fragment, detail in required_fragments:
        if fragment not in run:
            violations.append(f"  the {gate_label} step {detail}")
    tokens = _run_tokens(run)
    for value, detail in required_run_tokens:
        if value not in tokens:
            violations.append(f"  the {gate_label} step {detail}")
    for value, detail in forbidden_run_tokens:
        if value in tokens:
            violations.append(f"  the {gate_label} step {detail}")
    return violations


#: The CI step that runs the ticket-id comment ratchet (FAR-3255).
TICKET_ID_COMMENT_RATCHET_SCRIPT = "scripts/run_check_ticket_id_comments.py"


def ticket_id_comment_gate_violations(job: Mapping[str, Any]) -> list[str]:
    """Every way the ticket-id comment ratchet gate can be made non-blocking or unreachable.

    The gate runs as a named step in ci.yml's ``workflow-contract`` job
    (FAR-3255). That job is legitimately gated on ``current-head-gate`` and
    needs ``changes`` for its sibling step, so the job-level ``if:``/``needs:``
    arms are opted out here and the job's own wiring is pinned separately by
    ``test_ticket_id_comment_gate``. The job-level advisory arm and every
    step-level arm still apply.
    """
    return gate_step_violations(
        job,
        gate_label="ticket-id comment ratchet",
        token=TICKET_ID_COMMENT_RATCHET_SCRIPT,
        job_label="the `workflow-contract` job",
        step_condition_consequence="can skip the ticket-id comment ratchet on some PRs",
        require_job_unconditional=False,
        required_fragments=[
            (
                "uv run --no-build --project backend --no-sync",
                "does not run against the synced venv via `uv run --no-build --project backend --no-sync`",
            ),
        ],
        required_run_tokens=[
            (
                TICKET_ID_COMMENT_RATCHET_SCRIPT,
                "does not name `scripts/run_check_ticket_id_comments.py` explicitly",
            ),
        ],
    )
