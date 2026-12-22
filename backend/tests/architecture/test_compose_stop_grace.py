"""Architecture: a Compose stop must outlast the SAQ worker drain (FAR-3135).

Docker's default stop timeout is 10 seconds. The SAQ worker's own bounded
shutdown is a 30s job-drain grace plus up to a 60s cancellation hard deadline
(``_SHUTDOWN_GRACE_PERIOD_S`` + ``_CANCELLATION_HARD_DEADLINE_S``) and then the
FAR-1627 worker-shutdown handback — so with the default a Compose stop
SIGKILLs the worker mid-drain and orphans every in-flight run instead of
handing it back.

``stop_grace_period`` is the only Compose-side control, and in the all-in-one
release image it is not sufficient on its own: supervisord also caps each
child at its own ``stopwaitsecs`` (default 10s) and stops the programs
SEQUENTIALLY, so the container window must exceed the SUM of the programs'
windows (three SAQ worker programs since FAR-3543: ``saq-runs``,
``saq-runs-2``, ``saq-system``). These tests pin both halves, plus the packaged
release bundle (which is generated from ``docker-compose.prod.yml`` by
``scripts/package_compose_release.py`` and must carry the window through).
"""

from __future__ import annotations

import configparser
import re
import sys
from pathlib import Path

import pytest
import yaml

from farna.core.saq_worker import _CANCELLATION_HARD_DEADLINE_S, _SHUTDOWN_GRACE_PERIOD_S

# tests/architecture/ -> tests/ -> backend/ -> repo root.
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent

# Locate scripts/ by walking up (the repo root moved once already; a fixed
# parents[N] silently resolves to the wrong tree).
for _parent in Path(__file__).resolve().parents:
    _SCRIPT_PATH = _parent / "scripts" / "package_compose_release.py"
    if _SCRIPT_PATH.exists():
        break
else:  # pragma: no cover - the file is tracked
    raise RuntimeError("Could not find scripts/package_compose_release.py")

_SCRIPTS_DIR = _SCRIPT_PATH.parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from package_compose_release import transform_compose_content  # noqa: E402

#: SAQ's own worst-case graceful-shutdown window.
SAQ_DRAIN_CEILING_S = _SHUTDOWN_GRACE_PERIOD_S + _CANCELLATION_HARD_DEADLINE_S
#: Room for the FAR-1627 handback (per-org DB transactions) after cancellation.
HANDBACK_HEADROOM_S = 30
#: The minimum acceptable worker stop window: the ceiling plus handback room.
WORKER_STOP_WINDOW_MIN_S = SAQ_DRAIN_CEILING_S + HANDBACK_HEADROOM_S

_ROOT_COMPOSE = _REPO_ROOT / "docker-compose.yml"
_LOCAL_COMPOSE = _REPO_ROOT / "docker-compose.local.yml"
_PROD_COMPOSE = _REPO_ROOT / "deploy" / "compose" / "docker-compose.prod.yml"
_COEXISTENCE_COMPOSE = _REPO_ROOT / "deploy" / "compose" / "docker-compose.coexistence.yml"
_SUPERVISORD_CONF = _REPO_ROOT / "deploy" / "supervisor" / "supervisord.conf"

#: (compose file, service) pairs running a SAQ worker, i.e. the services whose
#: stop window must outlast the drain ceiling.
_WORKER_SERVICES: list[tuple[Path, str]] = [
    (_ROOT_COMPOSE, "saq-runner"),
    (_ROOT_COMPOSE, "saq-system"),
    (_LOCAL_COMPOSE, "saq-runner"),
    (_LOCAL_COMPOSE, "saq-system"),
    (_PROD_COMPOSE, "farna-control"),
    (_COEXISTENCE_COMPOSE, "from-app"),
    (_COEXISTENCE_COMPOSE, "to-app"),
]

#: (compose file, service) pairs running an all-in-one image whose container
#: grace must also exceed supervisord's sequential stop budget.
_ALL_IN_ONE_SERVICES: list[tuple[Path, str]] = [
    (_PROD_COMPOSE, "farna-control"),
    (_COEXISTENCE_COMPOSE, "from-app"),
    (_COEXISTENCE_COMPOSE, "to-app"),
]

#: (compose file, service, minimum window) for the non-worker app services.
_APP_SERVICES: list[tuple[Path, str, int]] = [
    (_ROOT_COMPOSE, "backend", 30),
    (_ROOT_COMPOSE, "frontend", 10),
]

_GRACE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m)?\s*$")


def _grace_seconds(value: object) -> float:
    """Parse a Compose duration (``60s``, ``1m30s``) into seconds."""
    if isinstance(value, (int, float)):
        return float(value)
    assert isinstance(value, str), f"unexpected stop_grace_period value: {value!r}"
    total = 0.0
    for part in value.strip().split():
        match = _GRACE_RE.match(part)
        assert match is not None, f"unparseable Compose duration: {value!r}"
        amount = float(match.group(1))
        unit = match.group(2) or "s"
        total += amount / 1000 if unit == "ms" else amount * 60 if unit == "m" else amount
    return total


def _services(path: Path) -> dict[str, dict[str, object]]:
    parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
    services = parsed.get("services")
    assert isinstance(services, dict), f"{path}: no services mapping"
    return services


@pytest.mark.parametrize(("path", "service"), _WORKER_SERVICES, ids=[f"{p.name}:{s}" for p, s in _WORKER_SERVICES])
def test_every_worker_service_stop_window_outlasts_the_drain(path: Path, service: str) -> None:
    """A worker's ``stop_grace_period`` must exceed SAQ's drain + the handback.

    Docker's 10s default SIGKILLs the worker before the FAR-1627 handback can
    release its in-flight runs, which is the exact orphaning this ticket fixes.
    """
    config = _services(path)[service]
    assert "stop_grace_period" in config, f"{path.name}: {service} does not declare stop_grace_period — Docker's 10s default is shorter than SAQ's {SAQ_DRAIN_CEILING_S}s drain ceiling, so the handback never runs."
    window = _grace_seconds(config["stop_grace_period"])
    assert window >= WORKER_STOP_WINDOW_MIN_S, f"{path.name}: {service} stop_grace_period={config['stop_grace_period']} is shorter than SAQ's {SAQ_DRAIN_CEILING_S}s ceiling + {HANDBACK_HEADROOM_S}s handback headroom ({WORKER_STOP_WINDOW_MIN_S}s)."


@pytest.mark.parametrize(("path", "service", "minimum"), _APP_SERVICES, ids=[f"{p.name}:{s}" for p, s, _ in _APP_SERVICES])
def test_every_application_service_declares_a_stop_window(path: Path, service: str, minimum: int) -> None:
    """No Compose app service silently relies on Docker's 10s default."""
    config = _services(path)[service]
    assert "stop_grace_period" in config, f"{path.name}: {service} does not declare stop_grace_period"
    assert _grace_seconds(config["stop_grace_period"]) >= minimum, f"{path.name}: {service} stop_grace_period={config['stop_grace_period']} is below {minimum}s"


def _supervisord() -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(_SUPERVISORD_CONF, encoding="utf-8")
    return parser


def _supervisord_stop_budget_seconds() -> float:
    """The SUM of every program's ``stopwaitsecs`` (supervisord stops sequentially)."""
    parser = _supervisord()
    total = 0.0
    for section in parser.sections():
        if not section.startswith("program:"):
            continue
        # supervisord's default when unset is 10s — count it, so a program that
        # loses its explicit value cannot silently shrink the budget.
        total += float(parser.get(section, "stopwaitsecs", fallback="10"))
    return total


@pytest.mark.parametrize("program", ["program:saq-runs", "program:saq-runs-2", "program:saq-system"])
def test_supervisord_worker_stop_window_outlasts_the_drain(program: str) -> None:
    """supervisord's own per-program cap must not cut the SAQ drain short.

    A container-level ``stop_grace_period`` cannot help here: supervisord is
    PID 1 and SIGKILLs each child at its own ``stopwaitsecs`` (default 10s),
    long before the 90s drain ceiling.
    """
    parser = _supervisord()
    default = 10.0
    window = float(parser.get(program, "stopwaitsecs", fallback=str(default)))
    assert window >= WORKER_STOP_WINDOW_MIN_S, f"{_SUPERVISORD_CONF.name}: [{program}] stopwaitsecs={window:g}s is shorter than SAQ's {SAQ_DRAIN_CEILING_S}s drain ceiling + {HANDBACK_HEADROOM_S}s handback headroom."


@pytest.mark.parametrize(
    ("compose_path", "service"),
    _ALL_IN_ONE_SERVICES,
    ids=[f"{p.name}:{s}" for p, s in _ALL_IN_ONE_SERVICES],
)
def test_all_in_one_container_window_exceeds_supervisords_sequential_budget(compose_path: Path, service: str) -> None:
    """The container grace must exceed the SUM of the programs' stop windows.

    supervisord stops its programs one after another, so the container-level
    window has to cover three SAQ worker windows (two runs workers + the system
    worker since FAR-3543) plus the API and nginx windows, or Docker SIGKILLs
    supervisord (and the workers) mid-handback.
    """
    budget = _supervisord_stop_budget_seconds()
    config = _services(compose_path)[service]
    window = _grace_seconds(config["stop_grace_period"])
    assert window >= budget, f"{compose_path.name}: {service} stop_grace_period={config['stop_grace_period']} is shorter than supervisord's sequential stop budget ({budget:g}s summed over every program's stopwaitsecs)."


def test_release_bundle_keeps_the_stop_window() -> None:
    """The generated release bundle carries the window through.

    ``scripts/package_compose_release.py`` hard-pins the image tag and drops the
    watchdog service, but it must not lose ``stop_grace_period`` — the bundle is
    the shape a self-hoster actually stops.
    """
    transformed = transform_compose_content(_PROD_COMPOSE.read_text(encoding="utf-8"), "v0.0.0")
    parsed = yaml.safe_load(transformed)
    window = _grace_seconds(parsed["services"]["farna-control"]["stop_grace_period"])
    assert window >= _supervisord_stop_budget_seconds(), "the packaged compose bundle lost (or shrank) farna-control's stop_grace_period — a bundle stop would SIGKILL the SAQ workers mid-drain."
