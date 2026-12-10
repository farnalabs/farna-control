# Dependency Update Policy

## Scope

This policy covers all runtime and development dependencies for the Farna Control backend (`backend/pyproject.toml` + `backend/uv.lock`) and frontend (`frontend/package.json` + `frontend/pnpm-lock.yaml`).

## CVE Severity Classification

| Severity | CVSS Range | Definition |
|----------|-----------|------------|
| Critical | 9.0–10.0 | Remote code execution, auth bypass, data exfiltration |
| High     | 7.0–8.9   | SSRF, privilege escalation, sensitive data exposure |
| Medium   | 4.0–6.9   | DoS, limited info disclosure, reflected XSS |
| Low      | 0.1–3.9   | Local file read, theoretical attacks, mitigated-by-default |

Severity is taken from the advisory's CVSS score. If no CVSS is available, severity is assessed by the security team based on exploitability and blast radius.

## Response SLAs

| Severity | Fix Deadline | Notification |
|----------|-------------|-------------|
| Critical | 72 hours    | #security-alert immediately |
| High     | 7 days      | #security-alert within 24h |
| Medium   | 30 days     | Tracked in delivery plan |
| Low      | Next release | Triaged on next audit run |

The clock starts when the advisory is published to a trusted source (GitHub Advisory Database, OSV, NVD).

## Scanning Schedule

Three automated scanners run in `.github/workflows/ci.yml` on every push to `main` and every PR to `main`:

- **`pip-audit`** over the backend environment, with a bounded retry on transient PyPI service errors.
- **Trivy filesystem scan** of the whole repository at `CRITICAL,HIGH` severity with `ignore-unfixed: true`; any finding fails the check.
- **`pnpm audit --audit-level=critical`** for the frontend. The step is skipped when no frontend file changed, and an unreachable npm registry is downgraded to a warning rather than failing the build (a real critical advisory still fails closed).

`.github/workflows/deploy.yml` runs the same `pip-audit` and `pnpm audit --audit-level=critical` gates before a deployment is promoted. There is no scheduled weekly dependency scan.

**Manual**: `uv run pip-audit` (from `backend/`) and `cd frontend && pnpm audit` can be run locally at any time.

### How the CI gate relates to the SLAs

The gates above are the ones that actually stop a change: `pip-audit` fails on any known vulnerable package in the resolved backend environment, Trivy fails on CRITICAL/HIGH findings that have a fix available, and `pnpm audit` fails on critical frontend advisories. A finding that reaches the Critical (72 hours) or High (7 days) SLA therefore normally blocks merge or deploy before the deadline. The SLAs bound how long a finding may remain open when it is unfixed upstream, exempted by the `ignore-unfixed` policy, or carried on the approved override list.

## How to Handle a False Positive

1. **Verify**: Confirm the CVE does not apply in Farna Control's deployment context (e.g., Windows-only vulnerability on Linux, feature not used).
2. **Document**: Add a row to the approved exceptions table below with the CVE ID, affected package, reason, and reviewer.
3. **Suppress**: Add the CVE ID to `pip-audit`'s `--ignore-vuln` list in the CI workflow. The repo uses `pip-audit` (not the `safety` tool), so there is no `.safety-policy.yml`.

### Approved CVE Override List

| CVE / ID | Package | Reason | Reviewer | Date |
|----------|---------|--------|----------|------|
| GHSA-53pm-wgxf-c6qf | wcmatch | Dev-only polynomial ReDoS when matching an attacker-controlled filename against a multi-star pattern. wcmatch is transitive via `semgrep` and is excluded from production (`uv sync --no-dev` in the Dockerfile); semgrep pins `wcmatch~=8.3`, so the fixed 11.2 cannot be installed. Suppressed in the CI `Lint (Backend)` and deploy `pip-audit` gates. | Branch Fixer Bot | 2026-11-21 |
| PYSEC-2026-4403 (CVE-2026-111182 / GHSA-8w9h-qcf8-jg86) | orjson | Hash-collision key substitution in `orjson.loads()`: a colliding key can be written to the wrong field and hide or overwrite an authorization field, bypassing access control. Affects 2.0.10 through 3.13.0. orjson is a transitive runtime dependency of the LangGraph stack (`langgraph-checkpoint-postgres`, `langgraph-sdk`, `langsmith`), so it cannot be removed; 3.13.0 is the latest release on PyPI with no fixed version published (checked 2026-12-10). Suppressed in the CI `Lint (Backend)` and deploy `pip-audit` gates. Revisit within the High-SLA window and remove as soon as a fixed orjson ships. | Branch Fixer Bot | 2026-12-10 |
| PYSEC-2026-4404 (CVE-2026-111186 / GHSA-gxwc-9pfr-x84p) | orjson | Heap buffer overflow in `orjson.dumps()` when serializing strings followed by numbers in compact format — can crash the process or leak data from an earlier request. Same package, fleet constraint and no-fix status as PYSEC-2026-4403. Suppressed in the CI and deploy `pip-audit` gates. | Branch Fixer Bot | 2026-12-10 |
| PYSEC-2026-4405 (CVE-2026-111189 / GHSA-xx49-6mph-j9xm) | orjson | Use-after-free in `orjson.loads()` when decoding a released `memoryview` — can crash the process or expose memory from another request. Affects 3.5.0 through 3.13.0. Same package, fleet constraint and no-fix status as PYSEC-2026-4403. Suppressed in the CI and deploy `pip-audit` gates. | Branch Fixer Bot | 2026-12-10 |
| PYSEC-2026-4406 (CVE-2026-120506 / GHSA-x24x-6cph-g679) | orjson | Heap buffer overflow in `orjson.dumps()` when closing nested arrays in compact format. Affects 3.10.6 through 3.13.0. Same package, fleet constraint and no-fix status as PYSEC-2026-4403. Suppressed in the CI and deploy `pip-audit` gates. | Branch Fixer Bot | 2026-12-10 |

## Dependency Update Workflow

1. Run `uv run pip-audit` (from `backend/`) and `cd frontend && pnpm audit` before any dependency change.
2. Prefer patch-level updates within the same major version. Major version bumps require a PR with migration notes.
3. Pin transitive dependencies only when they carry a CVE that cannot be resolved by updating the direct dependency.
4. After updating, rerun the full test suite: `uv run pytest` and `cd frontend && pnpm test:unit`.

## Previous Audit Findings

### Backend (June 2026)

| Package | From | To | CVE(s) Fixed |
|---------|------|----|-------------|
| langgraph | 0.2.28 | ≥1.0.10 | PYSEC-2026-83 / CVE-2026-28277 – RCE via msgpack checkpoint deserialization |
| langgraph-checkpoint | 1.0.12 | ≥3.0.0 | CVE-2025-64439 – RCE via jsonplus deserialization |
| langgraph-checkpoint | 1.0.12 | ≥4.0.0 | CVE-2026-27794 – RCE via pickle deserialization |
| langchain-openai | 0.3.35 | ≥1.1.14 | PYSEC-2026-76 / CVE-2026-41488 – SSRF via TOCTOU in image URL fetch |

### Frontend (June 2026)

| Package | From | To | Advisory |
|---------|------|----|----------|
| esbuild | 0.27.7 | ≥0.28.1 | GHSA-g7r4-m6w7-qqqr – Windows dev server arbitrary file read (Low) |
