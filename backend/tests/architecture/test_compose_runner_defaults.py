"""Architecture test: default two SAQ runs workers across Compose and the image.

FAR-3543. The native launcher defaults to two ``runs`` workers (via
``SAQ_RUNS_WORKER_COUNT`` in ``Settings``); the container paths must match:

* ``docker-compose.yml`` (root stack) and ``docker-compose.local.yml`` scale
  ``saq-runner`` to two replicas by default and pass the same count to the
  worker so the deployment-wide local-agent concurrency total is split across
  workers rather than multiplied;
* both worker services in those files default ``SAQ_WORKER_DB_POOL_SIZE`` to
  20 so the connection budget (2 runs x 20 + system 20 + API pool 30 = 90)
  stays within the bundled Postgres default ``max_connections=100``;
* the all-in-one image's ``supervisord.conf`` runs two distinct ``runs``
  worker programs (``saq-runs`` and ``saq-runs-2``, indexes 0 and 1, separate
  logs) and leaves ``saq-system`` without a count/index;
* ``deploy/compose/docker-compose.prod.yml`` and the coexistence stack give the
  all-in-one container a 420s stop window that exceeds supervisord's 405s
  sequential stop budget (3 x 120s workers + 35s API + 10s nginx);
* the packaged release bundle keeps that stop window and its quickstart
  describes two runs workers plus the system worker.

Run from ``backend/``:
``uv run pytest tests/architecture/test_compose_runner_defaults.py``.
"""

from __future__ import annotations

import configparser
import re
import sys
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_ROOT_COMPOSE = _REPO_ROOT / "docker-compose.yml"
_LOCAL_COMPOSE = _REPO_ROOT / "docker-compose.local.yml"
_PROD_COMPOSE = _REPO_ROOT / "deploy" / "compose" / "docker-compose.prod.yml"
_COEXISTENCE_COMPOSE = _REPO_ROOT / "deploy" / "compose" / "docker-compose.coexistence.yml"
_SUPERVISORD_CONF = _REPO_ROOT / "deploy" / "supervisor" / "supervisord.conf"

for _parent in Path(__file__).resolve().parents:
    _SCRIPT_PATH = _parent / "scripts" / "package_compose_release.py"
    if _SCRIPT_PATH.exists():
        break
else:  # pragma: no cover - the file is tracked
    raise RuntimeError("Could not find scripts/package_compose_release.py")

_SCRIPTS_DIR = _SCRIPT_PATH.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from package_compose_release import generate_quickstart_md, transform_compose_content  # noqa: E402

_REPLICA_DEFAULT_RE = re.compile(r"^\$\{SAQ_RUNS_WORKER_COUNT:-(?P<default>\d+)\}$")
_POOL_DEFAULT_RE = re.compile(r"^\$\{SAQ_WORKER_DB_POOL_SIZE:-(?P<default>\d+)\}$")
_ENV_PAIR_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)="([^"]*)"')

_COMPOSE_WITH_RUNS_REPLICAS = (_ROOT_COMPOSE, _LOCAL_COMPOSE)
_WORKER_POOL_SERVICES = (
    (_ROOT_COMPOSE, "saq-runner"),
    (_ROOT_COMPOSE, "saq-system"),
    (_LOCAL_COMPOSE, "saq-runner"),
    (_LOCAL_COMPOSE, "saq-system"),
    (_PROD_COMPOSE, "farna-control"),
    (_COEXISTENCE_COMPOSE, "from-app"),
    (_COEXISTENCE_COMPOSE, "to-app"),
)


def _compose(path: Path) -> dict:
    if not path.exists():
        pytest.skip(f"Compose file not present: {path.relative_to(_REPO_ROOT)}")
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _service(path: Path, service: str) -> dict:
    services = _compose(path).get("services") or {}
    assert service in services, f"{path.relative_to(_REPO_ROOT)} has no service {service!r}"
    return services[service]


def _replica_default(value: object) -> int:
    """Resolve a compose replica value, accepting the interpolated default form."""
    if isinstance(value, bool):
        raise AssertionError(f"replicas must not be a bool, got {value!r}")
    if isinstance(value, int):
        return value
    assert isinstance(value, str), f"replicas must be an int or ${{VAR:-N}} interpolation, got {value!r}"
    match = _REPLICA_DEFAULT_RE.match(value.strip())
    assert match is not None, f"replicas={value!r} is not an integer or a ${{SAQ_RUNS_WORKER_COUNT:-N}} interpolation"
    return int(match.group("default"))


def _pool_default(value: object) -> int:
    """Resolve a pool-size value, accepting the interpolated default form."""
    if isinstance(value, bool):
        raise AssertionError(f"pool size must not be a bool, got {value!r}")
    if isinstance(value, int):
        return value
    assert isinstance(value, str), f"pool size must be an int or ${{VAR:-N}} interpolation, got {value!r}"
    match = _POOL_DEFAULT_RE.match(value.strip())
    assert match is not None, f"pool size {value!r} is not an integer or a ${{SAQ_WORKER_DB_POOL_SIZE:-N}} interpolation"
    return int(match.group("default"))


def _duration_seconds(value: object) -> float:
    assert isinstance(value, str), f"expected a Compose duration string, got {value!r}"
    assert value.endswith("s"), f"expected a seconds duration, got {value!r}"
    return float(value[:-1])


def _supervisord() -> configparser.ConfigParser:
    if not _SUPERVISORD_CONF.exists():
        pytest.skip(f"supervisord config not present: {_SUPERVISORD_CONF.relative_to(_REPO_ROOT)}")
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(_SUPERVISORD_CONF, encoding="utf-8")
    return parser


def _program_environment(parser: configparser.ConfigParser, program: str) -> dict[str, str]:
    raw = parser.get(program, "environment")
    return dict(_ENV_PAIR_RE.findall(raw))


@pytest.mark.parametrize("compose_path", _COMPOSE_WITH_RUNS_REPLICAS, ids=[p.name for p in _COMPOSE_WITH_RUNS_REPLICAS])
def test_saq_runner_defaults_to_two_replicas(compose_path: Path) -> None:
    """Root and local compose default saq-runner to two runs workers (FAR-3543)."""
    service = _service(compose_path, "saq-runner")
    deploy = service.get("deploy")
    assert isinstance(deploy, dict), f"{compose_path.name}: saq-runner must declare deploy.replicas"
    assert _replica_default(deploy.get("replicas")) == 2, f"{compose_path.name}: saq-runner deploy.replicas must default to 2 (FAR-3543)"
    environment = service.get("environment") or {}
    assert environment.get("SAQ_RUNS_WORKER_COUNT") == "${SAQ_RUNS_WORKER_COUNT:-2}", f"{compose_path.name}: saq-runner must pass SAQ_RUNS_WORKER_COUNT defaulting to 2 so the local concurrency total is split across runs workers"


@pytest.mark.parametrize(
    ("compose_path", "service_name"),
    _WORKER_POOL_SERVICES,
    ids=[f"{p.name}:{s}" for p, s in _WORKER_POOL_SERVICES],
)
def test_worker_services_default_the_db_pool_to_20(compose_path: Path, service_name: str) -> None:
    """Bundled Postgres accepts 100 connections; each worker pool defaults to the 20 floor."""
    environment = _service(compose_path, service_name).get("environment") or {}
    assert "SAQ_WORKER_DB_POOL_SIZE" in environment, f"{compose_path.name}: {service_name} must pin SAQ_WORKER_DB_POOL_SIZE (default 20), or Settings' 65-connection default blows the 100-connection budget"
    assert _pool_default(environment["SAQ_WORKER_DB_POOL_SIZE"]) == 20, f"{compose_path.name}: {service_name} must default SAQ_WORKER_DB_POOL_SIZE to 20"


def test_supervisord_runs_two_distinct_runs_worker_programs() -> None:
    """The all-in-one image runs two runs workers (indexes 0/1) with distinct logs."""
    parser = _supervisord()
    for program in ("program:saq-runs", "program:saq-runs-2"):
        assert parser.has_section(program), f"supervisord.conf has no [{program}]"
    first = _program_environment(parser, "program:saq-runs")
    second = _program_environment(parser, "program:saq-runs-2")

    assert first.get("SAQ_RUNS_WORKER_COUNT") == "2"
    assert second.get("SAQ_RUNS_WORKER_COUNT") == "2"
    assert first.get("SAQ_RUNS_WORKER_INDEX") == "0"
    assert second.get("SAQ_RUNS_WORKER_INDEX") == "1"
    assert parser.get("program:saq-runs", "command") == parser.get("program:saq-runs-2", "command")
    assert parser.get("program:saq-runs", "stopwaitsecs") == "120"
    assert parser.get("program:saq-runs-2", "stopwaitsecs") == "120"
    for key in ("stdout_logfile", "stderr_logfile"):
        first_log = parser.get("program:saq-runs", key)
        second_log = parser.get("program:saq-runs-2", key)
        assert first_log != second_log
        assert "saq-runs-2" in second_log

    system_env = _program_environment(parser, "program:saq-system")
    assert "SAQ_RUNS_WORKER_COUNT" not in system_env
    assert "SAQ_RUNS_WORKER_INDEX" not in system_env


def test_prod_and_coexistence_stop_windows_are_420_seconds() -> None:
    """Both all-in-one stacks outlast supervisord's 405s sequential stop budget."""
    assert _duration_seconds(_service(_PROD_COMPOSE, "farna-control").get("stop_grace_period")) == 420.0
    assert _duration_seconds(_service(_COEXISTENCE_COMPOSE, "from-app").get("stop_grace_period")) == 420.0
    assert _duration_seconds(_service(_COEXISTENCE_COMPOSE, "to-app").get("stop_grace_period")) == 420.0


def test_packaged_bundle_keeps_the_stop_window_and_worker_programs() -> None:
    """The release bundle's compose keeps 420s; the image ships both runs programs."""
    transformed = transform_compose_content(_PROD_COMPOSE.read_text(encoding="utf-8"), "v0.0.0")
    packaged = yaml.safe_load(transformed)
    assert _duration_seconds(packaged["services"]["farna-control"]["stop_grace_period"]) == 420.0

    parser = _supervisord()
    assert parser.has_section("program:saq-runs")
    assert parser.has_section("program:saq-runs-2")
    dockerfile = (_REPO_ROOT / "deploy" / "docker" / "Dockerfile.all-in-one").read_text(encoding="utf-8")
    assert "deploy/supervisor/supervisord.conf" in dockerfile


def test_packaged_quickstart_names_the_two_runs_workers_and_system_worker() -> None:
    """The generated quickstart describes the shipped three-worker count."""
    md = generate_quickstart_md("0.4.0", "v0.4.0")
    assert "two `runs` SAQ workers" in md
    assert "system SAQ worker" in md
    assert "both SAQ workers" not in md
