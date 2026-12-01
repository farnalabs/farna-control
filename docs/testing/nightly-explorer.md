# Nightly read-only explorer (FAR-2707)

The nightly explorer walks the live product as a dedicated **read-only**
account and turns whatever it sees into evidence. It never performs a write
action and never spends sandbox or model budget in the target app: no run is
triggered, no assistant is invoked, no model is called.

The workflow is `.github/workflows/nightly-explorer.yml`. It runs at 03:30 UTC
and by manual dispatch, against one target (`https://control.farna.dev`).

## What runs

```
configs/nightly-explorer.json
        |
        v
scripts/explorer/drive.mjs      Node + Playwright: log in once, visit each
        |                       route, click only what safety.py allows,
        |                       capture errors, write redacted raw JSONL
        v
scripts/explorer/safety.py      the deny list; drive.mjs asks for a plan per
                                page and clicks ONLY plan.click
        |
        v
scripts/explorer/evidence.py    schema intake, second redaction pass,
                                fingerprints, findings store
        |
        v
scripts/explorer/triage.py      new vs recurring findings, false-positive
                                rate, issue body capped at 10 new findings
        |
        v
scripts/explorer/main.py        wires the steps, writes the artifact, opens
                                or refreshes ONE de-duplicated issue
```

## The safety rules

`safety.py` is the single source of truth. A control is clicked only when all
of the following hold:

- the current route's path contains none of `billing`, `integrations`, `admin`;
- the action is `click` (page visits are performed directly, not decided here);
- the href, if present, is in-app, is not on a denied route, and is not an
  absolute/`mailto:`/`tel:` URL;
- the accessible label contains no destructive verb (the required Run, Delete,
  Archive, Save, Invite, Connect, Disconnect, Rotate, Disable, Enable, Approve,
  Reject, Submit, Send, plus additional write verbs such as Create, Update,
  Edit, Confirm, Start, Stop, Upload) and no common inflection of one;
- the DOM role is one of `a`, `button`, `tab`, `menuitem`, `summary`, `link`.

`drive.mjs` does not re-implement this. It sends the page's candidate controls
to `python scripts/explorer/safety.py --plan`, clicks only the entries in the
plan's `click` array, and records every `skipped` entry with its reason. A
denied button is therefore never clicked by construction, not by convention.

## The evidence schema

Every record must carry all of these fields, or it is rejected:

| field | meaning |
| --- | --- |
| `run_id` | the run identifier |
| `build_sha` | the build under test |
| `environment` | the target (`control.farna.dev`) |
| `route` | the route being visited |
| `action` | `navigate`, `click` or `skipped` |
| `selector` | the control or route that produced the record |
| `step` | a non-negative integer, monotonic within the run |
| `timestamp` | ISO-8601 |
| `error_signature` | non-empty for an `error` record |
| `screenshot` | path to the captured screenshot, or empty |
| `console` | console excerpt (redacted) |
| `network` | network excerpt (redacted) |

`kind` is `ok`, `error` or `skipped`. Records that fail the schema are written
to `rejected.jsonl` with their reasons; they never reach the findings store.
A run where **no** record is valid fails loudly rather than reporting a clean
crawl.

Cookies, `Authorization` / `Set-Cookie` headers, Bearer and JWT tokens, URL
userinfo and tokenised query parameters are redacted before a record is
written, then redacted again at intake.

## Fingerprints and the findings store

The fingerprint is `sha256(route + action + normalised error signature)`. The
signature is lower-cased and volatile values (UUIDs, long hex ids, numbers,
whitespace) are normalised, so the same defect seen twice collapses to one
fingerprint.

The store (`.nightly-explorer/findings-store.json`) keeps, per fingerprint:

- `first_seen` / `last_seen` (ISO-8601);
- `count` (occurrences) and `run_count` (distinct runs);
- `accepted` - a human judgement that the finding is a false positive.

The store is the only cross-run state. The workflow restores and saves it with
`actions/cache`; it is also in the uploaded artifact.

## Triage and the issue

- **New findings**: fingerprints not present in the store before this run.
- **Repeat counts**: findings already in the store, with their occurrence and
  run counts.
- **False-positive rate**: `accepted / total` from the store. The default is
  zero accepted findings, so a fresh store reports `0.0%`, not "unmeasured".
- **Issue body cap**: at most the top 10 new findings are listed; the rest are
  summarised as "N more, see the artifact".

The run opens or refreshes **one** issue, found by its `[nightly-explorer]`
title prefix. It never opens one ticket per finding, and an all-clear run
opens nothing: the workflow's issue step is guarded by the crawl step's
`has_new` output. Raw JSONL, valid evidence, rejected records, the summary and
screenshots are uploaded as an artifact on every run, including failures.

## Running it locally

```bash
# Requires a read-only account; the driver refuses to start without one.
export EXPLORER_EMAIL=...
export EXPLORER_PASSWORD=...

pnpm --dir frontend install --frozen-lockfile
pnpm --dir frontend exec playwright install chromium

# Crawl, triage, and print the capped issue body without touching GitHub.
python scripts/explorer/main.py --stage run --report-only --print-issue-body

# Replay existing evidence (no browser, no credentials) through the same intake.
python scripts/explorer/main.py --raw-jsonl path/to/raw.jsonl --report-only --print-issue-body
```

`main.py` exits `0` on a completed run, `2` when it cannot run (missing
credentials, Playwright, driver failure, or no valid evidence), and `3` with
`--fail-on-new` when new findings exist.

## The agent-driver seam

The deterministic Playwright driver is what ships. `--driver agent` raises a
clear "agent driver not configured" error unless `EXPLORER_AGENT_CMD` names a
command that writes redacted evidence JSONL to `$EXPLORER_RAW_JSONL` and exits
0. An LLM-driven exploration driver is a documented follow-up; it is not
faked here.

## Tests

- `backend/tests/unit/scripts/test_explorer_evidence.py` - schema, redaction,
  fingerprint dedupe, store.
- `backend/tests/unit/scripts/test_explorer_safety.py` - the deny list, and
  that a denied button is skipped and never clicked.
- `backend/tests/unit/scripts/test_explorer_triage.py` - new/repeat counts,
  false-positive rate, issue-body cap.
- `backend/tests/architecture/test_nightly_explorer_workflow.py` - no
  `pull_request`, the cron, the credential preflight, `issues: write` and no
  broader permission, the guarded issue step and the artifact upload.
