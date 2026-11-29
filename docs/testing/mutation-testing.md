# Mutation testing: the diff-scoped gate and the weekly trend

FAR-2706. Coverage proves a changed line *runs*; it never proves a test *checks*
it. A test can execute a branch, assert nothing about it, and still count towards
the 89% project floor and the 98% changed-line floor. Mutation testing is the only
metric that measures test strength rather than test presence.

It is also the most expensive metric we have, so this repository never computes a
repo-wide mutation score. Full-suite mutation is tens of thousands of core-hours,
and 5-15% of mutants are *equivalent* - the mutated code behaves exactly like the
original - so an absolute score measures as much noise as signal. The controls are:

| control | question it answers | workflow |
| --- | --- | --- |
| diff-scoped gate | did THIS pull request leave new logic unverified? | `.github/workflows/mutation-diff.yml` |
| weekly per-module trend | is each high-value module's kill rate holding? | `.github/workflows/mutation-testing.yml` |

Both are driven by `scripts/run_diff_mutation.py`. The gate is **advisory until
the repository variable `MUTATION_DIFF_BLOCKING` is set** (see
[Advisory to blocking](#advisory-to-blocking)).

---

## 1. The mapping: changed lines to mutants

The harness is deterministic; there is no model in the loop. Four steps, each
independently unit-tested in `backend/tests/unit/scripts/test_run_diff_mutation.py`:

1. **git diff -> changed lines.** `git diff --unified=0 <base> -- backend/src/farna`
   is parsed into `{file: {new-side line numbers}}`. A pure deletion is attributed
   to the line it sits before, so deleting a statement inside a function still
   attributes to that function. A hunk header that cannot be parsed, or output that
   is not a diff at all, **fails closed** - never a silent pass.
2. **lines -> enclosing functions.** The *current* file is parsed with `ast`, and
   function spans are collected exactly the way mutmut 3 walks a module: module
   body, recursing only into class bodies. A function nested inside another
   function is not its own unit - mutmut mutates it as part of the enclosing
   function's trampoline - so it is not a scope of its own. A span starts at the
   first decorator, so editing a decorator attributes to the decorated function.
3. **function -> mutant key prefix.** A mutant's key is
   `<module>.<mangled function name>__mutmut_<n>`, where the mangled name is
   `x_<fn>` for a module-level function and `x\u01c1<Class>\u01c1<fn>` for a
   method (nested classes use the dotted class path). `__init__.py` drops its
   package suffix, matching mutmut's own key naming. The separator, the mangling
   and the exit-code/status table are pinned against the installed mutmut by the
   unit tests, so a mutmut upgrade that changes them fails a test instead of
   silently blinding the gate.
4. **results -> new survivors.** Mutant verdicts are read from mutmut's own
   `backend/mutants/**/*.meta` store (the same data `mutmut results` prints). A
   survivor is *new* when it falls inside a changed function's prefix and is not
   listed in the reviewed baseline.

Two honest limits are reported, never hidden:

- **Changes outside a function** (module constants, imports, decorators on
  unmodified functions) generate no mutant at all. The run says so per file.
- **Functions mutmut never mutates** - anything decorated other than
  `@staticmethod`/`@classmethod` (so `@property`, `@lru_cache`, route decorators),
  and `__getattribute__`/`__setattr__`/`__new__` - cannot be gated. The run names
  them too.

The scope of the gate is the *mutable surface* from `backend/pyproject.toml`:

```toml
[tool.mutmut]
source_paths = ["src/farna/"]          # copy root: mutmut copies this whole tree so the mutated package stays importable
only_mutate = [                        # the real surface: only these files generate mutants
  "src/farna/db/rls.py",
  "src/farna/core/license.py",
  "src/farna/core/graph_validator/*",
]
```

Mutmut copies every file under `source_paths` into `mutants/` and only mutates what
passes `only_mutate`. Narrowing `source_paths` itself breaks the import of the
mutated package (the rest of `farna` disappears from `mutants/src/farna`), so the
copy root stays the whole package and the surface is `only_mutate`. A change under
`backend/src/farna/` that is not in `only_mutate` is reported as *outside the
mutation surface (not gated)* - it is visible, not silently covered.

Widening the surface costs wall clock on every pull request. Measure the added
generation time, keep the diff budget within its ceiling, and record the decision
on the ticket.

## 2. The budget

The gate runs with a **12-minute wall-clock budget** (`--budget-minutes`, enforced
range 10-15). The budget covers everything mutmut does, on a cold CI cache:

| phase | measured on 4 vCPU (Linux) |
| --- | --- |
| generate mutants for the configured surface | ~250 s |
| run the test selection once to map tests to mutants | ~120 s |
| run the mutants of the changed functions | the remainder |

Those are the numbers that justify the size of `only_mutate`: every added module
is paid in the generation phase, on every pull request. Once the generation and
stats phases are cache-warm (a second run in the same checkout), a scoped run is
seconds.

If the budget is exhausted, the wrapper exits **2** ("inconclusive"). That is not
a pass: the run is not evidence of anything. While the check is advisory the job
still reports red for it; after the blocking flip the remedy is to split the pull
request (fewer changed functions) rather than raise the budget past 15 minutes.

## 3. The baseline, and how to shrink it

`backend/tests/architecture/mutation_survivor_baseline.json` has two sections:

```json
{
  "version": 1,
  "survivors": {
    "farna.core.graph_validator.mask_sentinel.x_find_mask_sentinel_values__mutmut_4": {
      "ticket": "FAR-2706",
      "reviewed": "2026-11-29",
      "reason": "equivalent: the mutant only changes a redundant membership test"
    }
  },
  "kill_rate": {
    "farna.core.graph_validator": {"min_rate": 0.65, "ticket": "FAR-2706", "reviewed": "2026-11-29"},
    "farna.db.rls": {"min_rate": 0.65, "ticket": "FAR-2706", "reviewed": "2026-11-29"}
  }
}
```

- Every entry names the **ticket** that triaged it and the **date** a human last
  reviewed it. An entry without both is rejected; the file does not accept
  anonymous growth.
- The file is **shrink-only**, enforced by `scripts/run_check_ratchet_baseline.py`
  (ratchets `mutation-survivor-baseline` and `mutation-kill-rate-baseline`):
  adding a survivor, removing a kill-rate floor or lowering one is a *loosening*
  and fails the pull request that tries it. Removing a survivor or raising a
  floor is a tightening and always passes.

Adding an entry is a deliberate, reviewed acceptance - never a way to get green.
Triage every survivor into exactly one of:

| class | what it means | action |
| --- | --- | --- |
| **real gap** | a test executes the code and does not constrain it | add a test that **fails without the mutation**; the survivor disappears and the baseline shrinks |
| **unreachable** | no input can reach the mutated path | delete the dead code, or a `# pragma: no mutate` with the reason; do not baseline it |
| **equivalent** | the mutation cannot change behaviour | the only class that belongs in `survivors`, with the proof in `reason` |

Shrinking the file is the goal of every triage. A survivor left in the baseline
is a test that does not exist yet.

## 4. Advisory to blocking

`MUTATION_DIFF_BLOCKING` is a repository variable (Settings > Secrets and
variables > Actions > Variables), default unset.

| value | behaviour |
| --- | --- |
| unset / any other value | job runs, annotates every new survivor, and reports its true result; its failure does not block the pull request |
| `true` | a new survivor is a blocking failure |

The flip is a deliberate decision, not a default:

1. Run the gate advisory for a few weeks and triage every new survivor it reports;
   a survivor left untriaged is the signal that the surface or the tests need work
   before the check can block.
2. Confirm the observed false-positive rate is zero (an equivalent mutant the
   triage missed shows up as repeated baseline growth).
3. Set `MUTATION_DIFF_BLOCKING=true` and announce it. From then on, a new survivor
   blocks; budget exhaustion (exit 2) blocks too, which is why the surface is kept
   small enough to finish.

The workflow uses `continue-on-error` gated on that variable, which is the one
deliberate exception to `.semgrep/continue-on-error-in-ci.yaml`: the failure is not
masked (the check is red and annotated), only its ability to block the merge is
gated, and that gate is an explicit repository decision.

## 5. The weekly trend

`.github/workflows/mutation-testing.yml` runs every Sunday at 04:00 UTC (and on
demand) over the whole configured surface, computes each module's kill rate, and
fails when a module falls below its committed floor:

```
killed / (killed + survived + timeout + suspicious + segfault)
```

`no tests`, `skipped` and `not checked` are excluded from the denominator: those
mutants never had a test to run, and counting them would let an untested module
look strong. Raise a floor when the suite improves; it can never be lowered.

## 6. Running it locally

```bash
cd backend
uv sync --frozen

# Gate a branch against origin/main (10-15 minute budget):
uv run --no-build --no-sync python ../scripts/run_diff_mutation.py \
  --base origin/main --budget-minutes 12 --json-out /tmp/mutation-diff.json

# Weekly-style per-module trend:
uv run --no-build --no-sync python ../scripts/run_diff_mutation.py \
  --kill-rate --modules "farna.core.graph_validator,farna.db.rls" --budget-minutes 60

# See the surviving mutant as a diff (then write the test that kills it):
uv run --no-build --no-sync mutmut show <mutant-name>
```

mutmut 3 refuses to run on native Windows; use WSL or the Linux CI runner. Exit
codes: `0` clean, `1` new survivor / regression / fail-closed error, `2` budget
exhausted (inconclusive), `3` configuration error.

## 7. Explicit non-goals

- **No repo-wide mutation score.** Tens of thousands of core-hours, and 5-15%
  equivalent mutants make an absolute number uninterpretable. The gate only asks
  whether *this change* left new logic unverified.
- **No attempt to kill equivalent mutants.** They are triaged into the baseline
  with a reason, not chased.
- **No other mutation engines.** Not Stryker, not PIT - mutmut is the only
  supported runner here.
