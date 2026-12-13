"""Shared hardening for the CI gate-step pins (FAR-3257).

A *gate-step pin* asserts that a workflow step which runs a blocking check still
exists, still runs on the PRs it is meant for, and still cannot be made
advisory. Four pins enforce that shape against three workflows:

- the whole-tree brand scan (``test_workflow_structure``),
- the behaviour-bindings gate (``test_behaviour_bindings``),
- the product-map consistency scan (``test_product_map_consistency``), and
- the merge-train repair pass (``test_merge_train_failure_loop``).

The FAR-3202 brand guard was the first hardened pin. Its rejection arms are
generalised here so a fix to one arm lands for every pin at once, instead of
four copies drifting apart. The brand guard's behaviour and messages are
preserved (its synthetic-fixture tests are the regression proof).

Rejection arms a gate step can fall into:

- **missing** - no step runs the identifying command; the gate is unwired.
- **ambiguous** - more than one step matches; the guard cannot say which one is
  the gate, so a future edit could neuter the real one while the other stays green.
- **advisory** - ``continue-on-error`` at job or step level; a failure no longer
  fails the job.
- **swallowed exit** - a ``||`` no-op fallback (``|| true``, ``|| exit 0``,
  ``|| echo ...``) on the gate statement itself, so its non-zero exit is discarded.
- **unreachable** - a job-level ``if:``/``needs:`` or a step-level ``if:`` that
  can skip the gate on some PRs.

The job-level arms and the step-level ``if:`` arm are opt-out for a pin whose
gate is legitimately conditional (the merge-train repair pass only runs on a
failed train, for example). The no-op check is scoped to the shell statements
that actually carry the gate command, so an auxiliary best-effort read elsewhere
in the same ``run`` block cannot be mistaken for a swallowed gate failure.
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


def locate_gate_steps(job: Mapping[str, Any], *, token: str, step_name: str | None = None) -> list[dict[str, Any]]:
    """Every step of ``job`` that carries the gate.

    A pin identifies its gate by ``step_name`` (when the step's name is the
    stable identifier) or by ``token`` — a script path or command fragment its
    ``run`` must contain. The caller decides which; exactly one step must match.
    """
    steps = [step for step in (job.get("steps") or []) if isinstance(step, dict)]
    if step_name is not None:
        return [step for step in steps if step.get("name") == step_name]
    return [step for step in steps if token in str(step.get("run") or "")]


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

    Returns violation strings (each already indented for the caller's
    ``"\\n".join(...)`` assertion). An empty list means the gate is sound.
    """
    violations: list[str] = []
    if require_job_unconditional:
        if "if" in job:
            violations.append(f"  {job_label} carries an `if:` ({job.get('if')!r}) - a job-level condition stops the {gate_label} gate running on some PRs")
        if "needs" in job:
            violations.append(f"  {job_label} carries a `needs:` - a skipped dependency would skip the {gate_label} gate")
        if continue_on_error_enabled(job.get("continue-on-error")):
            violations.append(f"  {job_label} is advisory (`continue-on-error: {job.get('continue-on-error')!r}`) - a failing {gate_label} gate would no longer fail the job")

    if step_name is not None:
        missing_target = f"step named {step_name!r} that runs {token!r}"
        ambiguous_target = f"steps named {step_name!r} that run {token!r}"
    else:
        missing_target = f"step running {token!r}"
        ambiguous_target = f"steps running {token!r}"
    matches = locate_gate_steps(job, token=token, step_name=step_name)
    if not matches:
        violations.append(f"  {job_label} has no {missing_target} - the {gate_label} gate is no longer wired")
        return violations
    if len(matches) > 1:
        violations.append(f"  {job_label} has {len(matches)} {ambiguous_target} - the {gate_label} gate must be exactly one so the blocking guard is unambiguous")
        return violations

    step = matches[0]
    if require_step_unconditional and "if" in step:
        violations.append(f"  the {gate_label} step carries an `if:` ({step.get('if')!r}) - any condition (including `if: false`) {step_condition_consequence}; it must stay unconditional for a blocking gate")
    if continue_on_error_enabled(step.get("continue-on-error")):
        violations.append(f"  the {gate_label} step is advisory (`continue-on-error: {step.get('continue-on-error')!r}`) - a failing gate would no longer fail the job")

    run = str(step.get("run") or "")
    gate_statements = [(raw, code) for raw, code in shell_statements(run) if token in raw or token in code]
    if not gate_statements:
        violations.append(f"  the {gate_label} step does not run {token!r} as a shell statement - the gate command was removed")
    for _raw, code in gate_statements:
        fallback = NOOP_FALLBACK.search(code)
        if fallback is not None:
            violations.append(f"  the {gate_label} step's run command can swallow a failure with a no-op fallback ({fallback.group(0)!r})")

    for fragment, detail in required_fragments:
        if fragment not in run:
            violations.append(f"  the {gate_label} step {detail}")
    tokens = run.split()
    for value, detail in required_run_tokens:
        if value not in tokens:
            violations.append(f"  the {gate_label} step {detail}")
    for value, detail in forbidden_run_tokens:
        if value in tokens:
            violations.append(f"  the {gate_label} step {detail}")
    return violations
