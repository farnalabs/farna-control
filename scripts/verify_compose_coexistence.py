#!/usr/bin/env python3
"""Coexistence rehearsal: prove a previous release and the next release can serve one database.

FAR-3129. The upgrade rehearsal (``verify_compose_upgrade_rollback.py``) proves a
single-release cutover and the recovery path. It does NOT prove the window that
makes a rolling, zero-downtime upgrade possible: a previous release and the next
release both serving the SAME Postgres and the SAME Redis queue at the same
time. This harness builds that window against Docker Compose and asserts, with a
machine-readable and human-readable pass/fail matrix, what actually holds.

The assertion logic (seeding, A-D, evidence redaction, report rendering) lives in
``coexistence_assertions.py`` so the kind leg in
``deploy/kind/verify_kind_coexistence.py`` reuses it rather than duplicating it.

What it does (default: previous published release -> current HEAD build):

1. Bring up the previous release (``FROM``) with Postgres and Redis, and seed
   real state through its REST API: the organisation, a schema, a pipeline, one
   COMPLETED run, an in-flight run parked at a human gate, and an API key.
2. Read the in-flight run's event stream from the FROM instance (this is the
   client that later reconnects).
3. Migrate the database to the next release's (``TO``) single Alembic head with
   the product's own runner (``alembic upgrade heads``, which takes the
   product's migration advisory lock), while FROM keeps serving.
4. Bring up the TO release ALONGSIDE FROM, against the same database and Redis,
   on a different host port.
5. Assert:
   A. FROM serves the reads and the writes it supports against the new schema,
      hitting real endpoints, and reports a readiness body consistent with its
      own checks (a database ahead of the image is expected to report the
      ``migrations`` check degraded, not to crash).
   B. A run FROM enqueued and left parked is handed over and completed by TO,
      with exactly one human-gate review (no duplicate side effect).
   C. A client that read run events from FROM, disconnected, then reconnected to
      TO still receives the run's events across the gap from the durable
      ``run_events`` log.
   D. The state seeded before the migration is still readable and correct after
      it, through both releases, including the API key.

Exit status is 0 when every assertion matches its expectation (all expect
PASS), and 1 otherwise - an HTTP error or an empty replay fails assertion C.
The evidence directory holds
``matrix.json`` (machine-readable), ``report.txt`` (human-readable), a
``commands.jsonl`` transcript, and a pre-migration ``pg_dump``.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import platform
import re
import socket
import subprocess  # nosec B404 - fixed docker/curl argv lists, no shell
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

from coexistence_assertions import (
    AssertionResult,
    CoexistenceRehearsal,
    CommandResult,
    Evidence,
    RehearsalError,
    _generate_fernet_key,
    _parse_env_file,
    _redact,
    _tail,
    _write_final_evidence,
    build_worker_signal_script,
    render_matrix,
    render_report,
)

# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

#: Compose services this harness drives. The app copies are the two releases.
_POSTGRES_SERVICE = "postgres"
_REDIS_SERVICE = "redis"
_FROM_SERVICE = "from-app"
_TO_SERVICE = "to-app"

_POSTGRES_DB = "farna_control"
_POSTGRES_USER = "farna_control"

#: The previously published release used when neither --from-tag nor
#: --from-image is given. Documented in docs/operations/coexistence-rehearsal.md;
#: a rehearsal is meant to be re-pinned to the current previous release.
_DEFAULT_FROM_TAG = "v0.4.7"

#: Sentinel for "build the current HEAD as the next release".
_HEAD_SENTINEL = "head"
_HEAD_BUILD_TAG = "coexistence-head"

#: Bound the one-time HEAD image build so a wedged ``docker build`` is killed
#: rather than running until the job's 120-minute limit. Larger than the
#: per-command ``--timeout`` because a cold, loaded build legitimately takes
#: minutes.
_HEAD_BUILD_TIMEOUT_SECONDS = 1800

_IMAGE_REPO = "ghcr.io/farnalabs/farna-control"
_ALL_IN_ONE_DOCKERFILE = "deploy/docker/Dockerfile.all-in-one"

#: A schema the seeded pipeline's manual node writes its output against.
#: Re-exported from the shared assertion module for existing imports.
__all__ = [
    "AssertionResult",
    "CoexistenceRehearsal",
    "CommandResult",
    "Evidence",
    "Rehearsal",
    "RehearsalError",
    "_parse_env_file",
    "build_compose_command",
    "main",
    "parse_args",
    "render_matrix",
    "render_report",
]


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def _validate_image_ref(value: str, *, name: str) -> str:
    """Accept a tag or a full image reference; reject shell metacharacters.

    A bare tag (``v0.4.7``) becomes ``<repo>:<tag>``. A value containing a
    registry/repository separator is used verbatim. The value reaches argv
    elements only (no shell), but it is still validated so a typo cannot become
    a surprising image.
    """
    if not value or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/@-]*", value):
        raise RehearsalError(f"{name} is not a valid image tag or reference: {value!r}")
    if "/" in value or "@" in value or value.count(":") > 1:
        return value
    return f"{_IMAGE_REPO}:{value}"


def _safe_project_name(value: str) -> str:
    cleaned = re.sub(r"[^a-z0-9_-]+", "-", value.lower()).strip("-_")
    return (cleaned or "coexistence")[:60]


def _free_loopback_port() -> int:
    """Return a currently-free loopback TCP port."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _project_name_for(worktree: Path, evidence_dir: Path) -> str:
    digest = hashlib.sha256(f"{worktree}:{evidence_dir}:{os.getpid()}".encode()).hexdigest()[:10]
    return _safe_project_name(f"coexist-{digest}")


def build_compose_command(compose_file: Path, project_name: str, env_file: Path, *args: str) -> list[str]:
    return [
        "docker",
        "compose",
        "-p",
        project_name,
        "--env-file",
        str(env_file),
        "-f",
        str(compose_file),
        *args,
    ]


class Rehearsal(CoexistenceRehearsal):
    """Compose-backed coexistence rehearsal."""

    def __init__(
        self,
        *,
        compose_file: Path,
        compose_dir: Path,
        env_file: Path,
        project_name: str,
        from_image: str,
        to_image: str,
        from_version: str,
        to_version: str,
        from_port: int,
        to_port: int,
        evidence: Evidence,
        timeout: int,
        extra_compose_files: list[Path] | None = None,
    ) -> None:
        super().__init__(
            env_file=env_file,
            project_name=project_name,
            from_image=from_image,
            to_image=to_image,
            from_version=from_version,
            to_version=to_version,
            from_port=from_port,
            to_port=to_port,
            evidence=evidence,
            timeout=timeout,
        )
        self.compose_file = compose_file
        # FAR-3149: additive compose overrides (e.g. a source bind-mount used by
        # the takeover measurement to A/B two source trees on one image). The
        # weekly rehearsal itself passes none, so its behaviour is unchanged.
        self.extra_compose_files = list(extra_compose_files or ())
        self.compose_dir = compose_dir
        self.command_cwd = compose_dir

    def compose(self, name: str, *args: str, expected: str = "success", timeout: int | None = None) -> CommandResult:
        argv = [
            "docker",
            "compose",
            "-p",
            self.project_name,
            "--env-file",
            str(self.env_file),
            "-f",
            str(self.compose_file),
            *(part for override in self.extra_compose_files for part in ("-f", str(override))),
            *args,
        ]
        return self.command(name, argv, expected=expected, timeout=timeout)

    # -- transport primitives ----------------------------------------------

    def psql(self, name: str, statement: str, *, expected: str = "success") -> CommandResult:
        return self.compose(
            name,
            "exec",
            "-T",
            _POSTGRES_SERVICE,
            "psql",
            "-U",
            _POSTGRES_USER,
            "-d",
            _POSTGRES_DB,
            "-v",
            "ON_ERROR_STOP=1",
            "-tA",
            "-c",
            statement,
            expected=expected,
        )

    def alembic_heads_in_image(self, name: str, service: str) -> str:
        result = self.compose(name, "run", "--rm", "--no-deps", "--entrypoint", "alembic", service, "heads")
        heads = {line[: -len("(head)")].strip() for line in result.stdout.splitlines() if line.strip().endswith("(head)")}
        if len(heads) != 1:
            raise RehearsalError(f"{name}: the image reports {len(heads)} Alembic head(s) {sorted(heads)!r}; expected exactly one")
        return next(iter(heads))

    def worker_log_text(self, release: str) -> str:
        service = "to-app" if release == "to" else "from-app"
        return self.compose(f"{release}-runs-worker-log", "logs", "--no-color", service, expected="captured").text

    def _signal_from_runs_worker(self, signal_name: str) -> dict[str, Any]:
        """Send a signal (by NAME) to the FROM instance's SAQ runs worker only.

        SIGSTOP/SIGCONT force the shared-queue drain to be performed by the TO
        instance: the job stays on the shared Redis queue, but only the TO runs
        worker is able to claim it while the FROM worker is stopped. This runs
        entirely inside the FROM container we own; it never signals a process
        on the host. The signal is named (never numeric) because Linux signal
        numbers differ from the historical values (SIGSTOP is 19, not 16): a
        numeric guess once killed the worker instead of freezing it. The
        reported ``states`` are the post-signal /proc states, so a caller can
        prove the worker was actually frozen (state ``T``), not merely signalled.
        """
        result = self.compose(
            f"from-runs-worker-{signal_name.lower()}",
            "exec",
            "-T",
            _FROM_SERVICE,
            "python",
            "-c",
            build_worker_signal_script(signal_name),
        )
        line = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else "{}"
        try:
            return json.loads(line)
        except json.JSONDecodeError:
            return {"signalled": [], "states": {}, "raw": line}

    def snapshot_database(self) -> None:
        destination = self.evidence.directory / "pre-migration.dump"
        result = self.compose("pg-dump-pre-migration", "exec", "-T", _POSTGRES_SERVICE, "pg_dump", "-U", _POSTGRES_USER, "-d", _POSTGRES_DB)
        destination.write_text(_redact(result.stdout, self.evidence.secrets), encoding="utf-8")
        if not result.stdout.strip():
            raise RehearsalError("pre-migration pg_dump produced no output")


def _write_env_file(
    path: Path,
    *,
    from_image: str,
    to_image: str,
    from_version: str,
    to_version: str,
    from_port: int,
    to_port: int,
    extra_env: dict[str, str] | None = None,
) -> set[str]:
    """Generate the compose interpolation + application environment."""
    db_password = os.environ.get("FARNA_CONTROL_DB_PASSWORD") or uuid.uuid4().hex
    secret_key = os.environ.get("SECRET_KEY") or (uuid.uuid4().hex + uuid.uuid4().hex)
    # FERNET_KEY must be a real Fernet key: urlsafe base64 of 32 bytes.
    fernet_key = os.environ.get("FERNET_KEY") or _generate_fernet_key()
    saq_user = os.environ.get("SAQ_AUTH_USERNAME") or "rehearsal"
    saq_password = os.environ.get("SAQ_AUTH_PASSWORD") or uuid.uuid4().hex
    admin_email = "admin@farna.dev"
    admin_password = os.environ.get("REHEARSAL_ADMIN_PASSWORD") or f"Rehearsal-{uuid.uuid4().hex}"
    values = {
        "FARNA_CONTROL_DB_PASSWORD": db_password,
        "SECRET_KEY": secret_key,
        "FERNET_KEY": fernet_key,
        "SAQ_AUTH_USERNAME": saq_user,
        "SAQ_AUTH_PASSWORD": saq_password,
        "FARNA_CONTROL_USERS": f"{admin_email}:{admin_password}",
        "FROM_IMAGE": from_image,
        "TO_IMAGE": to_image,
        "FROM_VERSION": from_version,
        "TO_VERSION": to_version,
        "FROM_PORT": str(from_port),
        "TO_PORT": str(to_port),
        "FARNA_CONTROL_LOG_LEVEL": os.environ.get("FARNA_CONTROL_LOG_LEVEL", "info"),
    }
    if extra_env:
        values.update(extra_env)
    path.write_text("".join(f"{key}={value}\n" for key, value in values.items()), encoding="utf-8")
    return {db_password, secret_key, fernet_key, saq_password, admin_password, *(extra_env or {}).values()}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--compose-file", type=Path, default=Path(__file__).resolve().parents[1] / "deploy" / "compose" / "docker-compose.coexistence.yml")
    parser.add_argument("--from-tag", default=os.environ.get("FROM_TAG", _DEFAULT_FROM_TAG), help="previous published release tag (default: %(default)s)")
    parser.add_argument("--to-tag", default=os.environ.get("TO_TAG", _HEAD_SENTINEL), help="next release tag, or 'head' to build the current checkout (default: %(default)s)")
    parser.add_argument("--from-image", help="full image reference for the previous release (overrides --from-tag)")
    parser.add_argument("--to-image", help="full image reference for the next release (overrides --to-tag)")
    parser.add_argument("--from-port", type=int, help="host port for the previous release (default: a free loopback port)")
    parser.add_argument("--to-port", type=int, help="host port for the next release (default: a free loopback port)")
    parser.add_argument("--evidence-dir", type=Path, required=True)
    parser.add_argument("--timeout", type=int, default=180, help="per-command timeout (seconds)")
    parser.add_argument("--project-name", help="compose project name (default: derived from worktree + pid)")
    parser.add_argument("--keep", action="store_true", help="skip teardown (debugging only)")
    parser.add_argument("--no-build", action="store_true", help="never build HEAD; require an explicit published --to-tag/--to-image")
    return parser.parse_args(argv)


def _resolve_images(args: argparse.Namespace, repo_root: Path) -> tuple[str, str, str, str]:
    if args.from_image:
        from_image = _validate_image_ref(args.from_image, name="--from-image")
        from_version = args.from_tag
    else:
        from_image = _validate_image_ref(args.from_tag, name="--from-tag")
        from_version = args.from_tag

    if args.to_image:
        to_image = _validate_image_ref(args.to_image, name="--to-image")
        to_version = args.to_tag
    elif args.to_tag == _HEAD_SENTINEL:
        if args.no_build:
            raise RehearsalError("--to-tag head needs a build; pass --to-image/--to-tag, or drop --no-build")
        to_image = _build_head_image(repo_root)
        to_version = _HEAD_BUILD_TAG
    else:
        to_image = _validate_image_ref(args.to_tag, name="--to-tag")
        to_version = args.to_tag
    return from_image, to_image, from_version, to_version


def _build_head_image(repo_root: Path) -> str:
    """Build the current checkout as the all-in-one image and return its ref."""
    image = _validate_image_ref(f"{_IMAGE_REPO}:{_HEAD_BUILD_TAG}", name="--to-image")
    argv = [
        "docker",
        "build",
        "-f",
        str(repo_root / _ALL_IN_ONE_DOCKERFILE),
        "-t",
        image,
        str(repo_root),
    ]
    print(f"Building current HEAD as {image} ...", flush=True)
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=_HEAD_BUILD_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        raise RehearsalError(f"HEAD build exceeded {_HEAD_BUILD_TIMEOUT_SECONDS}s and was killed") from exc
    if result.returncode != 0:
        raise RehearsalError(f"HEAD build failed with exit {result.returncode}: {_tail(result.stderr, limit=800)}")
    return image


def _teardown(compose_file: Path, project_name: str, env_file: Path, compose_dir: Path, *, timeout: int, evidence: Evidence) -> None:
    argv = build_compose_command(compose_file, project_name, env_file, "down", "--volumes", "--remove-orphans", "--timeout", "30")
    try:
        result = subprocess.run(argv, cwd=compose_dir, env=dict(os.environ), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout, check=False)
        evidence.record(CommandResult("teardown", tuple(argv), result.returncode, result.stdout or "", result.stderr or ""), outcome="teardown" if result.returncode == 0 else f"teardown-exit:{result.returncode}")
        print(f"Teardown project {project_name}: exit {result.returncode}", flush=True)
    except subprocess.TimeoutExpired:
        print(f"Teardown of {project_name} timed out; containers may remain", file=sys.stderr)


def _run_rehearsal(args: argparse.Namespace) -> int:
    compose_file = args.compose_file.resolve()
    if not compose_file.is_file():
        raise RehearsalError(f"compose file does not exist: {compose_file}")
    compose_dir = compose_file.parent
    repo_root = compose_file.resolve().parents[2]

    evidence_dir = args.evidence_dir.resolve()
    evidence_dir.mkdir(parents=True, exist_ok=True)

    from_image, to_image, from_version, to_version = _resolve_images(args, repo_root)

    from_port = args.from_port or _free_loopback_port()
    to_port = args.to_port
    if to_port is None:
        to_port = _free_loopback_port()
        while to_port == from_port:
            to_port = _free_loopback_port()

    project_name = _safe_project_name(args.project_name) if args.project_name else _project_name_for(compose_file.parent, evidence_dir)
    # The generated environment file holds the rehearsal's secrets (DB
    # password, SECRET_KEY, FERNET_KEY, admin password). Keep it OUTSIDE the
    # evidence directory, which is uploaded as a CI artifact, and delete it in
    # the finally block.
    env_dir = Path(tempfile.mkdtemp(prefix="coexistence-env-"))
    env_file = env_dir / "compose.env"
    env_secrets = _write_env_file(env_file, from_image=from_image, to_image=to_image, from_version=from_version, to_version=to_version, from_port=from_port, to_port=to_port)
    evidence = Evidence(evidence_dir, secrets=env_secrets)
    rehearsal = Rehearsal(
        compose_file=compose_file,
        compose_dir=compose_dir,
        env_file=env_file,
        project_name=project_name,
        from_image=from_image,
        to_image=to_image,
        from_version=from_version,
        to_version=to_version,
        from_port=from_port,
        to_port=to_port,
        evidence=evidence,
        timeout=args.timeout,
    )
    meta = {
        "from_image": from_image,
        "to_image": to_image,
        "from_version": from_version,
        "to_version": to_version,
        "compose_file": str(compose_file),
        "project_name": project_name,
        "from_port": from_port,
        "to_port": to_port,
        "host": f"{platform.node()} ({platform.platform()})",
        "worktree": str(repo_root),
    }
    step_error: Exception | None = None
    try:
        _execute(rehearsal)
    except Exception as exc:  # recorded, then reraised after the matrix is written
        step_error = exc
        raise
    finally:
        if not args.keep:
            _teardown(compose_file, project_name, env_file, compose_dir, timeout=args.timeout, evidence=evidence)
        _shutil_rmtree(env_dir)
        matrix = render_matrix(rehearsal.result, meta)
        if step_error is not None:
            matrix["step_error"] = f"{type(step_error).__name__}: {step_error}"
            matrix["passed_expectations"] = False
        report = _write_final_evidence(evidence_dir, matrix, evidence.secrets)
        print()
        print(report)
        if step_error is not None:
            print(_redact(f"rehearsal stopped before the matrix completed: {type(step_error).__name__}: {step_error}", evidence.secrets), file=sys.stderr)
    return 0 if matrix["passed_expectations"] else 1


def _shutil_rmtree(path: Path) -> None:
    import shutil

    with contextlib.suppress(OSError):
        shutil.rmtree(path, ignore_errors=True)


def _execute(rehearsal: Rehearsal) -> None:
    rehearsal.command("docker-version", ["docker", "version"], expected="success")

    # 1. Previous release, with its own Postgres and Redis.
    rehearsal.compose("up-from", "up", "-d", "--remove-orphans", _FROM_SERVICE)
    rehearsal.wait_ready("from-ready", rehearsal.from_port)

    # 2. Seed real state and start the in-flight run.
    rehearsal._seed(rehearsal.from_port)
    from_token = rehearsal.login("from-api-login-events", rehearsal.from_port)
    from_events: list[dict[str, Any]] = []
    from_events_read_error: str | None = None
    try:
        from_events = rehearsal.read_run_events("from-events-before-disconnect", rehearsal.from_port, from_token, rehearsal._seeded["inflight_run_id"], 0)
    except (RehearsalError, subprocess.SubprocessError) as exc:
        from_events_read_error = str(exc)
        print(
            f"::warning::previous release events pre-read failed; continuing without it: {_redact(from_events_read_error, rehearsal.evidence.secrets)}",
            file=sys.stderr,
        )

    # 3. Migrate the database with the product's own runner, FROM still serving.
    rehearsal.snapshot_database()
    rehearsal.write_probe_row()
    before = rehearsal.database_revisions("database-revisions-before-migration")
    to_head = rehearsal.alembic_heads_in_image("to-image-heads", _TO_SERVICE)
    rehearsal.compose("migrate-alignment", "run", "--rm", "--no-deps", "--entrypoint", "python", _TO_SERVICE, "-m", "farna.db.alignment")
    rehearsal.compose("migrate", "run", "--rm", "--no-deps", "--entrypoint", "alembic", _TO_SERVICE, "upgrade", "heads", timeout=max(rehearsal.timeout, 900))
    after = rehearsal.database_revisions("database-revisions-after-migration")
    if after != (to_head,):
        raise RehearsalError(f"the database is at {', '.join(after) or '<none>'} after migrating, expected the TO head {to_head!r} (was {', '.join(before) or '<none>'})")

    # 4. The next release alongside the previous one, same database and Redis.
    rehearsal.compose("up-to-alongside", "up", "-d", "--remove-orphans", _TO_SERVICE)
    rehearsal.wait_ready("to-ready", rehearsal.to_port)

    # 5. Assertions.
    from_token = rehearsal.login("from-api-login-assert", rehearsal.from_port)
    to_token = rehearsal.login("to-api-login-assert", rehearsal.to_port)
    rehearsal.assert_from_serves(from_token)
    rehearsal.assert_from_readiness()
    rehearsal.assert_handover(to_token)
    rehearsal.assert_queue_shared(from_token)
    rehearsal.assert_events_across_reconnect(to_token, from_events, from_events_read_error=from_events_read_error)
    rehearsal.assert_seeded_data(from_token, to_token, rehearsal._api_key_value)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        return _run_rehearsal(args)
    except (RehearsalError, subprocess.TimeoutExpired) as exc:
        print(f"coexistence rehearsal could not complete: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130) from None
