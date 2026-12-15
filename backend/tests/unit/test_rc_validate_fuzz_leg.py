"""Contract gate for the retargeted RC validation fuzz leg (FAR-2800).

CI never executes ``rc-validate.yml`` on a pull request (it is dispatched during
a release), so these assertions are the only thing that keeps the leg's shape in
place.

What is pinned:

* the leg fuzzes the RC's OWN disposable stack - no production host is named
  anywhere in the workflow, and no deployment-only secret is required;
* the artefact under test is the immutable RC tag (never ``latest``);
* the stack is booted the same way the other acceptance legs boot theirs (the
  packaged release bundle plus the shipped ``init-env.sh``), waits on the app's
  own ``/healthz/ready`` with a bounded budget, and a boot failure reports the
  container logs rather than a bare timeout;
* account, organisation and credential are bootstrapped from the stack itself
  through the shipped smoke path - never from a production credential;
* the sweep runs TWICE, as two matrix entries on their own stacks: an
  unauthenticated pass that presents no credential and an authenticated pass that
  presents the seeded token on every request (FAR-2800's policy);
* the status policy itself lives in ``scripts/rc_fuzz_policy.py`` and is applied
  by the ``SCHEMATHESIS_HOOKS`` extension, replacing the built-in
  ``status_code_conformance`` check;
* the fuzz step is blocking (no ``if:``, no ``continue-on-error``) and bounded;
* teardown is ``if: always()`` and runs last, with the logs and the Schemathesis
  report scrubbed of the credential, then uploaded as artefacts;
* the deploy-identity machinery merged for the wrong premise (FAR-2800's
  selector, its deploy.yml identity job and its ``deploy_run_id`` input) is gone,
  and nothing references it.

FAR-2849 adds four pins, because the first real run hit its timeout with no
report and produced false auth findings on the SPA fallback:

* the blocking pass completes within a bounded budget - failure shrinking is
  disabled and a non-blocking evidence pass has its own cap under a job budget
  that covers both;
* the fuzzed schema is filtered to the paths the shipped nginx config proxies,
  so a non-proxied path (the SPA fallback, e.g. ``/dashboard``) can never
  produce an auth result;
* the blocking gate keeps ``not_a_server_error``, the real auth checks and
  ``response_schema_conformance`` hard (the ticket's "responses match declared
  schemas for authenticated requests");
* the remaining MEDIUM conformance checks run as a separate, non-blocking
  evidence pass, so they no longer decide the release.
"""

from __future__ import annotations

import contextlib
import io
import json
import re
import sys
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parents[3]
RC_VALIDATE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "rc-validate.yml"
DEPLOY_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "deploy.yml"
POLICY_MODULE = REPO_ROOT / "scripts" / "rc_fuzz_policy.py"
CHECKS_MODULE = REPO_ROOT / "scripts" / "rc_fuzz_checks.py"

_FUZZ_JOB = "rc-fuzz"
_MARKER_JOB = "rc-validated"
_FUZZ_STEP = "Schemathesis fuzz against the RC's own stack"
_READY_STEP = "Wait for the stack to report ready"
_BOOTSTRAP_STEP = "Bootstrap the fuzz account, organisation and credential"
_BOOT_STEP = "Start the RC's own disposable stack"
_PACKAGE_STEP = "Package the exact RC compose bundle"
_SCRUB_STEP = "Scrub the credential out of the evidence"
_UPLOAD_STEP = "Upload the fuzz report and stack logs"
_ISOLATION_STEP = "Prove the org-scoped isolation contract"
_TEARDOWN_STEP = "Tear down the disposable stack"
_EVIDENCE_STEP = "Conformance and stateful evidence (non-blocking)"

#: The blocking gate's checks: no 5xx, authentication is enforced against the
#: proxied surface, the authenticated response matches the declared schema, and
#: the status policy (which replaces ``status_code_conformance`` and blocks a
#: 401 WITH the seeded token). FAR-2849: this set is the release decision and is
#: never weakened - ``not_a_server_error`` in particular is never excluded or
#: downgraded. ``response_schema_conformance`` stays here because it is part of
#: the ticket's acceptance ("responses match declared schemas for authenticated
#: requests"); rc2 measured 1848 successes / 0 failures, so it adds no flood risk.
#:
#: The gate selects this set as ``--checks all`` MINUS the evidence and replaced
#: checks (see ``_EVIDENCE_CHECKS`` / ``_REPLACED_CHECK``), NOT by naming each
#: member in ``--checks``. ``status_policy`` is a CUSTOM check registered by the
#: ``SCHEMATHESIS_HOOKS`` extension: a custom name is only a valid ``--checks``
#: choice after that module has registered it, so naming it there made the whole
#: invocation fail at click-validation time whenever the hook load order changed
#: ("invalid choice: status_policy", before a single request). ``all`` expands to
#: every registered check, so it selects the policy once the hook is loaded; a
#: hook that fails to import still aborts the run, so the policy is never skipped.
_BLOCKING_CHECKS = frozenset(
    {
        "not_a_server_error",
        "ignored_auth",
        "missing_required_header",
        "response_schema_conformance",
        "status_policy",
    }
)

#: The MEDIUM conformance / stateful checks that moved to the non-blocking
#: evidence pass. FAR-2849: these are reported, never decision-making.
_EVIDENCE_CHECKS = frozenset(
    {
        "content_type_conformance",
        "response_headers_conformance",
        "negative_data_rejection",
        "positive_data_acceptance",
        "unsupported_method",
        "allow_header_conformance",
        "use_after_free",
        "ensure_resource_availability",
    }
)

#: The built-in status check is replaced by the status policy in BOTH passes:
#: it counts a correct 401/402 refusal as a defect, which is why it must never
#: decide the gate.
_REPLACED_CHECK = "status_code_conformance"

_CHECK_ARGUMENT = re.compile(r"(?<![\w-])--checks\s+([A-Za-z0-9_,]+)")
_EXCLUDE_CHECK_ARGUMENT = re.compile(r"(?<![\w-])--exclude-checks\s+([A-Za-z0-9_,]+)")

_REMOVED_FILES = (
    ".github/scripts/select_rc_deploy_run.py",
    "backend/tests/unit/scripts/test_select_rc_deploy_run.py",
    "backend/tests/unit/test_rc_validate_deploy_selection.py",
)

#: Tokens that existed only for the removed deploy-identity machinery.
_REMOVED_TOKENS = (
    "select_rc_deploy_run",
    "release-identity",
    "record-release-identity",
    "deploy_run_id",
    "RC_PENTEST",
)

#: The removed dispatch input. Scoped to workflow files: ``wait_minutes`` is
#: also an unrelated local variable in an installer test.
_REMOVED_DISPATCH_INPUTS = ("wait_minutes",)

#: These two contract modules must NAME the removed tokens to assert their
#: absence, so they are never part of their own reference scan.
_SCAN_EXCLUDED = frozenset(
    {
        "backend/tests/unit/test_rc_validate_fuzz_leg.py",
        "backend/tests/unit/test_release_dispatch_and_deploy_identity.py",
    }
)


def _workflow() -> dict[str, Any]:
    loaded = yaml.safe_load(RC_VALIDATE_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(loaded, dict), "rc-validate.yml must parse to a mapping"
    return loaded


def _job(job_id: str) -> dict[str, Any]:
    job = _workflow()["jobs"][job_id]
    assert isinstance(job, dict)
    return job


def _fuzz_job() -> dict[str, Any]:
    return _job(_FUZZ_JOB)


def _steps() -> list[dict[str, Any]]:
    steps = _fuzz_job().get("steps") or []
    assert isinstance(steps, list)
    return steps


def _step(step_name: str) -> dict[str, Any]:
    matches = [step for step in _steps() if step.get("name") == step_name]
    assert len(matches) == 1, f"expected exactly one {step_name!r} step, found {len(matches)}"
    return dict(matches[0])


def _run(step_name: str) -> str:
    return str(_step(step_name).get("run") or "")


def _job_text() -> str:
    """The fuzz job's own YAML text, so a token check cannot match a sibling job."""
    text = RC_VALIDATE_WORKFLOW.read_text(encoding="utf-8")
    start = text.index(f"\n  {_FUZZ_JOB}:")
    return text[start:]


def _checks(step_name: str) -> frozenset[str]:
    """The exact ``--checks`` set a step names (never inferred from ``all``)."""
    matches = _CHECK_ARGUMENT.findall(_run(step_name))
    assert len(matches) == 1, f"expected exactly one --checks argument in {step_name!r}, found {len(matches)}"
    return frozenset(matches[0].split(","))


def _excluded_checks(step_name: str) -> frozenset[str]:
    """The exact ``--exclude-checks`` set a step names."""
    matches = _EXCLUDE_CHECK_ARGUMENT.findall(_run(step_name))
    assert len(matches) == 1, f"expected exactly one --exclude-checks argument in {step_name!r}, found {len(matches)}"
    return frozenset(matches[0].split(","))


def _schema_filter_source() -> str:
    """The shipped schema-filter program, extracted from the fuzz step.

    It is EXECUTED (see ``_run_schema_filter``) rather than only read, because a
    comment or a text assertion cannot prove that a non-proxied path is actually
    dropped before any check runs.
    """
    script = _run(_FUZZ_STEP)
    start = script.index("<<'PY'")
    body_start = script.index("\n", start) + 1
    body_end = script.index("\nPY\n", body_start)
    return script[body_start:body_end]


def _run_schema_filter(
    document: dict[str, Any],
    tmp_path: Path,
    config_paths: tuple[Path, ...] | None = None,
) -> tuple[int, dict[str, Any] | None, str]:
    source = tmp_path / "openapi.json"
    target = tmp_path / "openapi-proxied.json"
    source.write_text(json.dumps(document), encoding="utf-8")
    if config_paths is None:
        config_paths = (
            REPO_ROOT / "deploy" / "nginx" / "all-in-one.conf",
            REPO_ROOT / "deploy" / "nginx" / "default.conf",
        )
    previous_argv = sys.argv
    sys.argv = ["schema-filter.py", str(source), str(target), *(str(path) for path in config_paths)]
    namespace: dict[str, Any] = {"__name__": "__main__", "__file__": "schema-filter.py"}
    stdout = io.StringIO()
    stderr = io.StringIO()
    try:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                exec(compile(_schema_filter_source(), "schema-filter.py", "exec"), namespace)  # noqa: S102
            except SystemExit as exc:
                if isinstance(exc.code, int):
                    return_code = int(exc.code)
                else:
                    # An uncaught ``sys.exit("message")`` is printed to stderr by
                    # the interpreter; capture it so the test can assert WHY.
                    return_code = 1
                    stderr.write(str(exc.code))
            else:
                return_code = 0
    finally:
        sys.argv = previous_argv
    filtered = json.loads(target.read_text(encoding="utf-8")) if target.exists() else None
    return return_code, filtered, stdout.getvalue() + stderr.getvalue()


def _openapi_with(paths: dict[str, Any]) -> dict[str, Any]:
    return {"openapi": "3.1.0", "info": {"title": "rc", "version": "0"}, "paths": paths}


def _get_operation() -> dict[str, Any]:
    return {"get": {"responses": {"200": {"description": "ok"}}}}


# ---------------------------------------------------------------------------
# The leg targets the RC's own stack, not a deployed host
# ---------------------------------------------------------------------------


def test_the_workflow_names_no_production_host() -> None:
    text = RC_VALIDATE_WORKFLOW.read_text(encoding="utf-8")

    assert "control.farna.dev" not in text, "the fuzz leg must not depend on a deployed environment"
    assert "RC_PENTEST_USERNAME" not in text, "the leg must not need a deployment-only credential secret"
    assert "RC_PENTEST_PASSWORD" not in text
    assert "secrets." not in _job_text(), "the fuzz leg must bootstrap every credential it needs on the runner"
    assert f"\n  {_FUZZ_JOB}:" in text


def test_the_leg_still_runs_after_both_acceptance_legs() -> None:
    needs = _fuzz_job().get("needs")

    assert needs == ["clean-host-compose", "docker-upgrade-rollback"]


def test_the_fuzz_target_is_the_local_stack() -> None:
    script = _run(_FUZZ_STEP)

    assert "schemathesis run" in script
    # The loopback target, never a deployed host.
    assert '--url "http://127.0.0.1:${PORT}"' in script
    # The app's public surface does not serve the schema, so it is read from the
    # container's own loopback and written into the evidence directory.
    assert 'docker compose -f docker-compose.prod.yml exec -T "$APP_SERVICE"' in script
    assert '"http://127.0.0.1:8000/openapi.json"' in script
    # FAR-2849: the unfiltered document is kept as evidence, but only the
    # proxied-path filtered document is ever fuzzed - a non-proxied path (e.g.
    # the SPA fallback) is not an auth result at all.
    assert '> "$evidence_dir/schemathesis/openapi.json"' in script
    assert '"$evidence_dir/schemathesis/openapi-proxied.json"' in script
    assert 'schemathesis run "$evidence_dir/schemathesis/openapi-proxied.json"' in script
    assert 'schemathesis run "$evidence_dir/schemathesis/openapi.json"' not in script
    assert "if not paths:" in script
    # The example budget is still bounded by measurement (a full GET sweep runs
    # ~3358 cases in ~16 minutes at 5 examples per operation), and shrinking is
    # disabled so a failing sweep cannot spend the whole cap shrinking.
    assert "--include-method GET" in script
    # FAR-2849: the gate is `all` minus the evidence + replaced checks, never an
    # explicit allowlist that names the custom `status_policy` check.
    assert _checks(_FUZZ_STEP) == frozenset({"all"})
    assert _excluded_checks(_FUZZ_STEP) == _EVIDENCE_CHECKS | {_REPLACED_CHECK}
    assert "--max-examples 5" in script
    # Redirects are not followed by a budget: Schemathesis raises
    # TooManyRedirects at --max-redirects 0 (a network error, not a status), so
    # the redirecting operations are EXCLUDED instead (see the policy table).
    assert "--max-redirects" not in script
    # The exclusion list is derived from the policy module's EXCLUDED_OPERATIONS
    # table, one entry per line with a reason, rather than living only here.
    assert 'python3 "$GITHUB_WORKSPACE/rc-harness/scripts/rc_fuzz_policy.py" exclude-args > "$exclude_args_file"' in script
    assert 'mapfile -t exclude_args < "$exclude_args_file"' in script
    assert '"${exclude_args[@]}"' in script
    assert '--exclude-path "/api/v1/events"' not in script
    assert "--no-shrink" in script
    # The report is an artefact even when the checks fail. These are the report
    # formats Schemathesis 4.25.2 actually offers (junit + the NDJSON event
    # stream); 3.x spellings like --base-url/--method/--report-json-path do not
    # exist in it and would exit 2 with "No such option".
    assert "--report junit,ndjson" in script
    assert '--report-junit-path "$evidence_dir/schemathesis/junit.xml"' in script
    assert '--report-ndjson-path "$evidence_dir/schemathesis/events.ndjson"' in script


def test_the_target_image_comes_from_the_rc_tag_and_never_latest() -> None:
    script = _run(_PACKAGE_STEP)
    job_text = _job_text()

    assert '--tag "$RC_TAG"' in script
    assert '--version "$version"' in script
    assert 'grep -F "image: ghcr.io/farnalabs/farna-control:${RC_TAG}"' in script
    # No floating reference: the image reference always carries the RC tag.
    assert "farna-control:latest" not in job_text
    assert "farna-control:stable" not in job_text
    assert "TAG=latest" not in job_text
    # The image is pulled by tag from this RC's bundle, never rebuilt locally.
    assert "docker build" not in job_text


# ---------------------------------------------------------------------------
# Two passes, two stacks: the policy and its inputs
# ---------------------------------------------------------------------------


def test_the_sweep_runs_as_two_passes_on_their_own_stacks() -> None:
    matrix = _fuzz_job()["strategy"]["matrix"]["include"]
    env = _fuzz_job()["env"]

    passes = [entry["pass"] for entry in matrix]
    assert passes == ["unauthenticated", "authenticated"]
    # Distinct loopback ports, and a compose project per pass: neither pass can
    # reach the other's stack, so the authenticated pass' state mutations cannot
    # affect anything else.
    ports = [entry["port"] for entry in matrix]
    assert len(set(ports)) == len(ports)
    assert "${{ matrix.pass }}" in env["COMPOSE_PROJECT_NAME"]
    assert env["RC_FUZZ_PASS"] == "${{ matrix.pass }}"
    # Both passes must report even if the first fails.
    assert _fuzz_job()["strategy"]["fail-fast"] is False


def test_only_the_authenticated_pass_presents_the_credential() -> None:
    script = _run(_FUZZ_STEP)

    # The header is added conditionally on the pass, never unconditionally (that
    # would make the unauthenticated pass meaningless) and never from a file the
    # second pass could forget to read.
    assert 'if [ "$RC_FUZZ_PASS" = "authenticated" ]; then' in script
    assert 'auth_args+=(--header "Authorization: Bearer ${FUZZ_JWT}")' in script
    assert '"${auth_args[@]}"' in script


def test_the_status_policy_lives_in_one_module_and_replaces_the_builtin_check() -> None:
    script = _run(_FUZZ_STEP)

    assert POLICY_MODULE.is_file(), "the status policy module must exist"
    assert CHECKS_MODULE.is_file(), "the Schemathesis extension must exist"
    # Loaded through the documented extension hook, from the harness checkout (the
    # policy belongs to the validator, not to the artefact under test).
    assert 'export SCHEMATHESIS_HOOKS="$GITHUB_WORKSPACE/rc-harness/scripts/rc_fuzz_checks.py"' in script
    # The built-in status check is replaced, not merely supplemented: it is the one
    # that counted a correct 401/402 refusal as a defect.
    assert "--exclude-checks status_code_conformance" in script
    # Per-pass artefacts, written by the extension at interpreter exit.
    assert 'export RC_FUZZ_REPORT_PATH="$evidence_dir/schemathesis/policy-report.txt"' in script
    assert 'export RC_FUZZ_FINDINGS_JSON="$evidence_dir/schemathesis/findings.json"' in script
    # A run that died before writing them produced no verdict and must not pass.
    assert 'test -s "$evidence_dir/schemathesis/policy-report.txt"' in script
    assert 'test -s "$evidence_dir/schemathesis/findings.json"' in script


def test_the_sweep_is_bounded_so_two_passes_fit() -> None:
    script = _run(_FUZZ_STEP)
    step = _step(_FUZZ_STEP)
    job = _fuzz_job()

    # A per-step budget AND a job budget; two passes are separate jobs, so each
    # gets the full step budget instead of sharing one. FAR-2849: the job budget
    # also covers the non-blocking evidence pass (capped at 30).
    assert step.get("timeout-minutes") == 45
    assert job.get("timeout-minutes") == 100
    # A request timeout, so a slow answer cannot consume the whole budget.
    assert "--request-timeout 15" in script
    # No retry storm: a slow answer stays visible instead of spending 4x the
    # timeout on it (measured: retries turned one 10s timeout into 40s).
    assert "--request-retries 0" in script
    # Load pinned to the runner's vCPU count.
    assert "--workers 2" in script
    # The SSE endpoint never completes its body, so it is excluded by the
    # policy-derived array (the path is not duplicated in this workflow).
    assert 'python3 "$GITHUB_WORKSPACE/rc-harness/scripts/rc_fuzz_policy.py" exclude-args' in script


def test_the_harness_is_checked_out_separately_from_the_artefact() -> None:
    steps = _steps()
    checkout_steps = [step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@")]

    assert len(checkout_steps) == 2, "one checkout for the RC tag, one for the policy harness"
    rc_checkout, harness_checkout = checkout_steps
    assert rc_checkout["with"]["ref"] == "${{ inputs.rc_tag }}"
    assert harness_checkout["with"]["ref"] == "${{ github.sha }}"
    assert harness_checkout["with"]["path"] == "rc-harness"
    # The harness checkout must not smuggle the deploy credentials anywhere.
    assert harness_checkout["with"].get("persist-credentials") is False


def test_the_credential_outlives_the_sweep_and_the_stack_proves_it() -> None:
    env = _fuzz_job()["env"]
    boot = _run(_BOOT_STEP)
    bootstrap = _run(_BOOTSTRAP_STEP)

    # The product default (15 minutes) is shorter than a pass, so the disposable
    # stack is given a lifetime that outlives the step budget.
    assert env["FUZZ_TOKEN_MINUTES"] == "180"
    assert "printf 'FARNA_CONTROL_ACCESS_TOKEN_MINUTES=%s\\n' \"$FUZZ_TOKEN_MINUTES\" >> .env" in boot
    # ...and the RUNNING container is asked, so a name the application does not
    # read cannot pass unnoticed.
    assert "printenv FARNA_CONTROL_ACCESS_TOKEN_MINUTES" in bootstrap
    assert '"$token_minutes" -lt "$FUZZ_TOKEN_MINUTES"' in bootstrap


# ---------------------------------------------------------------------------
# Booting, readiness and bootstrap reuse the shipped harness
# ---------------------------------------------------------------------------


def test_the_stack_is_booted_from_the_packaged_bundle() -> None:
    script = _run(_BOOT_STEP)

    # Same boot path as the clean-host and matrix legs: the shipped bundle, its
    # own generated secrets, then compose up.
    assert "./init-env.sh" in script
    assert "docker compose -f docker-compose.prod.yml up -d" in script
    # TWO throwaway accounts seeded into THIS stack only, from a per-run value:
    # the promoted sweep credential and the plain org admin the isolation probe
    # uses.
    assert "printf 'FARNA_CONTROL_USERS=%s:%s,%s:%s\\n' \\" in script
    assert '"$FUZZ_EMAIL" "$fuzz_password" "$FUZZ_ISOLATION_EMAIL" "$fuzz_password" >> .env' in script
    assert "openssl rand -hex" in script
    assert 'echo "::add-mask::${fuzz_password}"' in script


def test_the_sweep_credential_is_a_verified_system_admin() -> None:
    """The fixture, not the policy, is what removes correct role-denial 403s."""
    env = _fuzz_job()["env"]
    bootstrap = _run(_BOOTSTRAP_STEP)

    assert env["FUZZ_EMAIL"] == "admin"
    # A second, deliberately non-system account: a system admin reaches any org,
    # so only a plain org admin can prove foreign-org isolation.
    assert env["FUZZ_ISOLATION_EMAIL"] != env["FUZZ_EMAIL"]
    assert env["FUZZ_FOREIGN_ORG_ID"] == "00000000-0000-0000-0000-000000000000"
    # Promotion happens BEFORE the token is minted (the claim is read from the
    # row at login) and its RETURNING value is asserted.
    assert "UPDATE accounts SET is_system_admin = true WHERE email = '${FUZZ_EMAIL}' RETURNING is_system_admin;" in bootstrap
    assert 'if [ "$promoted" != "t" ]; then' in bootstrap
    login_at = bootstrap.index("/api/v1/auth/login")
    promote_at = bootstrap.index("UPDATE accounts SET is_system_admin = true")
    assert promote_at < login_at, "the promotion must precede the login that mints the token"
    # End-to-end proof against a strict system-admin-only read: a 403 here fails
    # bootstrap rather than being absorbed by the status policy.
    assert "/api/v1/admin/feature-flags" in bootstrap
    assert 'if [ "$system_admin_status" != "200" ]; then' in bootstrap


def test_the_org_scoped_operations_are_sent_to_the_callers_own_org() -> None:
    bootstrap = _run(_BOOTSTRAP_STEP)

    # The own org id is read from the API and exported under the name the
    # Schemathesis hook reads.
    assert '${base}/api/v1/admin/org"' in bootstrap
    assert 'echo "RC_FUZZ_ORG_ID=${own_org_id}" >> "$GITHUB_ENV"' in bootstrap


def test_a_plain_org_admin_proves_own_org_and_foreign_org_are_different() -> None:
    script = _run(_ISOLATION_STEP)
    names = [candidate.get("name") for candidate in _steps()]

    # Runs AFTER the sweep so a genuine defect cannot withhold the fuzz evidence,
    # and is blocking (no `if:`, no `continue-on-error`).
    assert names.index(_FUZZ_STEP) < names.index(_ISOLATION_STEP)
    step = _step(_ISOLATION_STEP)
    assert "if" not in step
    assert "continue-on-error" not in step
    # Own organisation must be reachable; the foreign one must be refused.
    assert '"${base}/api/v1/admin/orgs/${RC_FUZZ_ORG_ID}/license"' in script
    assert '"${base}/api/v1/admin/orgs/${FUZZ_FOREIGN_ORG_ID}/license"' in script
    assert 'if [ "$own_status" -lt 200 ] || [ "$own_status" -ge 300 ]; then' in script
    assert 'if [ "$foreign_status" != "403" ]; then' in script


def test_readiness_waits_on_the_app_endpoint_with_a_bounded_budget() -> None:
    script = _run(_READY_STEP)

    assert 'ready_url="http://127.0.0.1:${PORT}/healthz/ready"' in script
    assert "for attempt in $(seq 1 60); do" in script
    assert '"$code" = "200"' in script


def test_a_boot_failure_surfaces_the_container_logs() -> None:
    script = _run(_READY_STEP)
    diagnostics = _run("Capture stack diagnostics")

    # The readiness timeout reports what the containers said, then fails.
    assert "docker compose -f docker-compose.prod.yml logs" in script
    assert "::error::" in script
    assert script.rstrip().endswith("exit 1")
    # ...and an always-on capture step keeps the same evidence as an artefact,
    # including when a step before readiness died.
    assert _step("Capture stack diagnostics")["if"] == "always()"
    assert "docker compose -f docker-compose.prod.yml ps" in diagnostics
    assert "docker compose -f docker-compose.prod.yml logs" in diagnostics
    assert '"$evidence_dir/stack/containers.log"' in diagnostics


def test_the_bootstrap_uses_the_shipped_smoke_path() -> None:
    script = _run(_BOOTSTRAP_STEP)

    assert '"$GITHUB_WORKSPACE/scripts/smoke-compose.sh"' in script
    # Secrets travel in the environment, never in argv.
    assert 'FARNA_CONTROL_SMOKE_EMAIL="$FUZZ_EMAIL" FARNA_CONTROL_SMOKE_PASSWORD="$FUZZ_PASSWORD"' in script
    assert "--password" not in script
    # The service names and DB coordinates are taken from the packaged compose
    # (so a renamed service/user still works) and CR-stripped: a stray carriage
    # return turns the database name into "farna_control\r", which psql reports
    # as missing.
    assert "| tr -d '\\r' > \"$RUNNER_TEMP/stack-coordinates.txt\"" in script
    assert 'read -r db_service db_user db_name app_service < "$RUNNER_TEMP/stack-coordinates.txt"' in script
    assert 'echo "APP_SERVICE=${app_service}" >> "$GITHUB_ENV"' in script
    assert '--db-service "$db_service"' in script
    assert '--db-name "$db_name"' in script
    # The account is seeded by the boot seeder (which also creates the default
    # organisation); the credential is created against the stack's own API.
    assert "/api/v1/auth/login" in script
    assert "/api/v1/model-backends" in script
    assert '"$credential_status" != "201"' in script
    # The token is masked in the log and never echoed.
    assert 'echo "::add-mask::${token}"' in script


# ---------------------------------------------------------------------------
# FAR-2849: completion, proxy filtering, and blocking policy
# ---------------------------------------------------------------------------


def test_the_blocking_pass_has_a_bounded_completion_budget() -> None:
    job = _fuzz_job()
    fuzz = _step(_FUZZ_STEP)
    evidence = _step(_EVIDENCE_STEP)

    # A job budget that covers boot + the blocking pass + the evidence pass.
    assert job.get("timeout-minutes") == 100
    assert fuzz.get("timeout-minutes") == 45
    assert evidence.get("timeout-minutes") == 30
    # Shrinking is what consumed the previous run's budget; both passes disable it.
    assert "--no-shrink" in _run(_FUZZ_STEP)
    assert "--no-shrink" in _run(_EVIDENCE_STEP)
    # A run that dies before writing its verdict must not pass: main's non-empty
    # report checks are the enforcement, so they stay.
    assert 'test -s "$evidence_dir/schemathesis/policy-report.txt"' in _run(_FUZZ_STEP)
    assert 'test -s "$evidence_dir/schemathesis/findings.json"' in _run(_FUZZ_STEP)
    # The report survives a killed step, so the evidence still explains it.
    assert _step(_UPLOAD_STEP)["if"].startswith("always()")


def test_the_schema_filter_excludes_non_proxied_paths(tmp_path: Path) -> None:
    document = _openapi_with(
        {
            "/api/v1/pipelines": _get_operation(),
            "/.well-known/oauth-authorization-server": _get_operation(),
            "/mcp/tools": _get_operation(),
            "/healthz/ready": _get_operation(),
            "/scim/v2/Groups": _get_operation(),
            "/dashboard": _get_operation(),
        }
    )

    return_code, filtered, output = _run_schema_filter(document, tmp_path)

    assert return_code == 0
    assert filtered is not None
    kept = set(filtered["paths"])
    assert kept == {
        "/api/v1/pipelines",
        "/.well-known/oauth-authorization-server",
        "/mcp/tools",
        "/healthz/ready",
        "/scim/v2/Groups",
    }
    # /scim is a shipped proxied prefix now that every front door routes it, so
    # its paths stay in the fuzzed surface. Only the SPA fallback is non-proxied
    # and must never be fuzzed.
    assert "/scim/v2/Groups" in kept
    assert "/dashboard" not in kept
    assert "non-proxied path(s)" in output


def test_the_schema_filter_rejects_an_openapi_without_proxied_paths(tmp_path: Path) -> None:
    # Only SPA-fallback paths: fuzzing them would score the fallback, so the
    # filter must refuse rather than quietly produce an empty schema.
    document = _openapi_with({"/dashboard": _get_operation(), "/pipelines": _get_operation()})

    return_code, filtered, output = _run_schema_filter(document, tmp_path)

    assert return_code != 0
    assert filtered is None
    assert "refusing to fuzz the SPA fallback" in output


def test_the_blocking_checks_keep_server_errors_and_real_auth_hard() -> None:
    checks = _checks(_FUZZ_STEP)
    excluded = _excluded_checks(_FUZZ_STEP)

    # `all` selects every registered check; the gate is defined by what it does
    # NOT exclude, so the release-decision set can never be silently dropped.
    assert checks == frozenset({"all"})
    # No blocking check is excluded, so every one of them runs in the gate.
    assert _BLOCKING_CHECKS.isdisjoint(excluded)
    assert "not_a_server_error" not in excluded
    assert "ignored_auth" not in excluded
    assert "missing_required_header" not in excluded
    # The ticket's acceptance includes "responses match declared schemas for
    # authenticated requests", so schema conformance is part of the gate.
    assert "response_schema_conformance" not in excluded
    # status_policy is a CUSTOM check selected by `all` only once the
    # SCHEMATHESIS_HOOKS extension has registered it, so pin the registration at
    # its source: without the decorator, `all` would run the gate with no policy.
    checks_source = CHECKS_MODULE.read_text(encoding="utf-8")
    assert "@schemathesis.check" in checks_source
    assert "def status_policy(" in checks_source
    # The replaced built-in check and the MEDIUM checks never decide the gate.
    assert _REPLACED_CHECK in excluded
    assert _EVIDENCE_CHECKS.issubset(excluded)


def test_a_withdrawn_share_capped_allowance_fails_the_leg() -> None:
    """FAR-2957: a cap breach is invisible to Schemathesis, so the step re-reads it.

    A share-capped allowance (429) is not a per-response finding: a single 429 is
    the limiter answering correctly, and whether the allowance was EARNED is only
    knowable once the whole pass has been recorded. The extension writes that
    verdict into the findings JSON at interpreter exit, so the step must re-derive
    it there - otherwise a pass over its cap exits 0 and the leg passes.
    """
    script = _run(_FUZZ_STEP)

    assert 'rc-harness/scripts/rc_fuzz_policy.py" report' in script, "the pass verdict must be re-read through the tested policy module"
    assert '--pass-name "$RC_FUZZ_PASS"' in script
    assert '--findings "$evidence_dir/schemathesis/findings.json"' in script
    # The verdict is read AFTER the sweep, and a recorded finding FAILS the step:
    # no `|| true`, no swallowed exit code, no exit-0 tail.
    assert script.index("schemathesis run") < script.index('rc_fuzz_policy.py" report')
    assert "exit 1" in script
    assert not script.rstrip().endswith("exit 0"), "the blocking fuzz step must not end by forcing success"
    # The cap and the allowance live in the policy module, never in this workflow.
    policy_source = POLICY_MODULE.read_text(encoding="utf-8")
    assert "RATE_LIMIT_SHARE_CAP_PERCENT" in policy_source
    assert "share_cap_percent=" in policy_source


def test_non_proxied_paths_cannot_produce_an_auth_result(tmp_path: Path) -> None:
    # The filter is the mechanism: a non-proxied SPA path is dropped BEFORE any
    # check runs, so no check - auth or otherwise - can classify it. Proven by
    # executing the shipped filter, not by reading its text.
    document = _openapi_with({"/api/v1/auth/login": _get_operation(), "/dashboard": _get_operation()})

    _, filtered, _ = _run_schema_filter(document, tmp_path)

    assert filtered is not None
    assert "/dashboard" not in filtered["paths"]
    assert "/api/v1/auth/login" in filtered["paths"]


def test_the_schema_filter_treats_caret_tilde_as_a_prefix(tmp_path: Path) -> None:
    # `^~` is a PREFIX modifier (it only suppresses regex evaluation), not a
    # regex location. Treating `^~` as the location token would silently drop the
    # prefix it names while the filter still exits 0, so the API auth surface
    # would quietly stop being fuzzed. A bare `/api/` in `location ^~ /api/`
    # must survive the filter.
    config = tmp_path / "nginx.conf"
    config.write_text(
        "server {\n  location ^~ /api/ {\n    proxy_pass http://app;\n  }\n  location / {\n    try_files $uri /index.html;\n  }\n}\n",
        encoding="utf-8",
    )
    document = _openapi_with({"/api/v1/pipelines": _get_operation(), "/dashboard": _get_operation()})

    return_code, filtered, output = _run_schema_filter(document, tmp_path, (config,))

    assert return_code == 0
    assert filtered is not None
    assert set(filtered["paths"]) == {"/api/v1/pipelines"}
    assert "/api/" in output, "the `^~` prefix must be reported as a proxied prefix"


def test_medium_conformance_checks_are_non_blocking_evidence() -> None:
    script = _run(_EVIDENCE_STEP)

    assert _checks(_EVIDENCE_STEP) == _EVIDENCE_CHECKS
    assert _step(_EVIDENCE_STEP)["if"] == "always()"
    # `continue-on-error` is banned by .semgrep/continue-on-error-in-ci.yaml, so
    # non-blocking is achieved explicitly: the Schemathesis exit is captured, a
    # recorded finding is reported as a warning, and the step always exits 0.
    assert "continue-on-error" not in _step(_EVIDENCE_STEP)
    assert "rc=${PIPESTATUS[0]}" in script
    assert "::warning::" in script
    assert script.rstrip().endswith("exit 0")
    assert "--no-shrink" in script
    assert 'schemathesis run "$evidence_dir/schemathesis/openapi-proxied.json"' in script
    # The bounded load profile and the SSE exclusion carry into the evidence pass.
    assert '--exclude-path "/api/v1/events"' in script
    assert "--request-timeout 15" in script
    assert "--request-retries 0" in script
    assert "--workers 2" in script
    # The evidence pass presents the credential exactly as the blocking pass does.
    assert 'if [ "$RC_FUZZ_PASS" = "authenticated" ]; then' in script
    assert 'auth_args+=(--header "Authorization: Bearer ${FUZZ_JWT}")' in script
    assert '"${auth_args[@]}"' in script
    assert _REPLACED_CHECK not in _checks(_EVIDENCE_STEP)
    # Schema conformance is blocking, so the evidence pass must not run it twice.
    assert "response_schema_conformance" not in _checks(_EVIDENCE_STEP)


# ---------------------------------------------------------------------------
# The fuzz step is blocking; scrubbing, teardown and evidence are unconditional
# ---------------------------------------------------------------------------


def test_the_fuzz_step_cannot_be_skipped_or_made_non_blocking() -> None:
    step = _step(_FUZZ_STEP)

    assert "if" not in step, "the fuzz step must run whenever its predecessors succeed"
    assert "continue-on-error" not in step
    assert _fuzz_job().get("continue-on-error") is None
    assert step.get("timeout-minutes") is not None, "a hung fuzz run must be bounded"


def test_the_credential_is_scrubbed_before_anything_is_uploaded() -> None:
    steps = _steps()
    names = [candidate.get("name") for candidate in steps]
    scrub = _step(_SCRUB_STEP)
    upload = _step(_UPLOAD_STEP)

    assert scrub["if"] == "always()"
    # The scrub runs the tested policy helper, not an inline sed.
    assert '"$GITHUB_WORKSPACE/rc-harness/scripts/rc_fuzz_policy.py" scrub' in str(scrub["run"])
    assert '--evidence-dir "${RUNNER_TEMP}/rc-fuzz-evidence"' in str(scrub["run"])
    # ...and a failed scrub withholds the artefact rather than shipping a leak.
    assert "steps.scrub.outcome != 'failure'" in str(upload["if"])
    assert names.index(_SCRUB_STEP) < names.index(_UPLOAD_STEP)


def test_teardown_is_always_and_runs_last() -> None:
    step = _step(_TEARDOWN_STEP)
    names = [candidate.get("name") for candidate in _steps()]

    assert step["if"] == "always()"
    assert "--volumes" in str(step["run"])
    assert "--remove-orphans" in str(step["run"])
    # Logs are captured while the containers exist, so teardown comes last.
    assert names[-1] == _TEARDOWN_STEP
    assert names.index(_UPLOAD_STEP) < names.index(_TEARDOWN_STEP)


def test_the_report_and_logs_are_uploaded_per_pass() -> None:
    step = _step(_UPLOAD_STEP)

    assert step["if"].startswith("always()")
    assert step["with"]["path"] == "${{ runner.temp }}/rc-fuzz-evidence"
    # Per pass, so two artefacts never collide at the run level.
    assert step["with"]["name"] == "alpha-rc-fuzz-${{ matrix.pass }}-${{ github.run_id }}"


def test_the_validation_marker_is_a_separate_job_that_needs_every_pass() -> None:
    marker = _job(_MARKER_JOB)
    names = [step.get("name") for step in marker["steps"]]

    # Gone from the fuzz job: a matrix entry must never write the tag twice.
    assert "Record validation success (validated/<rc_tag> marker)" not in [step.get("name") for step in _steps()]
    assert marker["needs"] == [_FUZZ_JOB], "a skipped or failed pass must withhold the marker"
    assert marker["permissions"] == {"contents": "write"}
    assert "Record validation success (validated/<rc_tag> marker)" in names
    assert "validated/${RC_TAG}" in str(marker["steps"][-1]["run"])


# ---------------------------------------------------------------------------
# The removed deploy-identity machinery is gone, and nothing references it
# ---------------------------------------------------------------------------


def test_the_removed_deploy_identity_files_are_gone() -> None:
    for relative in _REMOVED_FILES:
        assert not (REPO_ROOT / relative).exists(), f"{relative} must be removed"


def test_deploy_workflow_no_longer_records_a_release_identity() -> None:
    workflow = yaml.safe_load(DEPLOY_WORKFLOW.read_text(encoding="utf-8"))

    assert isinstance(workflow, dict)
    assert "record-release-identity" not in workflow["jobs"]
    assert "release-identity" not in DEPLOY_WORKFLOW.read_text(encoding="utf-8")


def _scanned_files() -> list[Path]:
    patterns = (
        ".github/workflows/*.yml",
        ".github/scripts/*.py",
        "scripts/*.py",
        "scripts/*.sh",
        "backend/tests/unit/*.py",
        "backend/tests/unit/scripts/*.py",
        "backend/tests/architecture/*.py",
    )
    files: list[Path] = []
    for pattern in patterns:
        files.extend(sorted(REPO_ROOT.glob(pattern)))
    assert files, "the reference scan found no files to scan"
    return files


def test_nothing_references_the_removed_deploy_identity_machinery() -> None:
    violations: list[str] = []
    for path in _scanned_files():
        key = path.relative_to(REPO_ROOT).as_posix()
        if key in _SCAN_EXCLUDED:
            continue
        text = path.read_text(encoding="utf-8")
        tokens = _REMOVED_TOKENS
        if key.startswith(".github/workflows/"):
            tokens = (*_REMOVED_TOKENS, *_REMOVED_DISPATCH_INPUTS)
        for token in tokens:
            if token in text:
                violations.append(f"  {key}: {token}")

    assert not violations, "removed deploy-identity machinery is still referenced:\n" + "\n".join(violations)
