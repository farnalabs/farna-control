"""Shared launcher-test helpers (FAR-676 dedup sweep).

Single home for the duplicated DoctorProbes factories, the upgrade-flow
helper seams, the deterministic monotonic clock helper, and the bodies the
per-file autouse reset/bypass fixtures delegate to. Every naming rule:

- ``all_pass_probes`` — the full injection used by the doctor check files
  (test_doctor.py, test_doctor_coverage_extra.py, upgrade-matrix wrapper).
- ``minimal_probes`` — only the ten required probes supply all-pass values;
  every optional probe keeps its dataclass default (used by the
  fault-injection and helpers files).
- ``upgrade_matrix_probes`` — the matrix variant (real ``"16"`` versions,
  nothing installed, launcher not running).
- ``_upgrade_*`` — the staged-release / seed / fetch / dump / restore
  helpers imported back by test_upgrade.py and test_upgrade_matrix.py.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from farna.launcher.doctor import DoctorProbes

_UPGRADE_SIGNING_KEY_HEX = "101acdeda0cd35fdb51f4dae6eff9838b2d07c97641e41a09deb72a2a1a2254d"


def all_pass_probes(**overrides: object) -> DoctorProbes:
    """The all-pass DoctorProbes injection (exact behavior-identical port)."""
    probes = DoctorProbes(
        disk_free_bytes=lambda _root: 40 * 1024 * 1024 * 1024,
        assert_writable=lambda _root: None,
        listening_on=lambda _port: ["127.0.0.1"],
        probe_postgres=lambda: None,
        role_violations=list,
        probe_redis=lambda: None,
        migrations_at_head=lambda: True,
        effective_uid=lambda: 1000,
        username_of_uid=lambda _uid: "operator",
        file_owner=lambda _path: "operator",
        secrets_mode=lambda _data_dir: 0o600,
        ambient_env_names=list,
        env_value=lambda _name: None,
        service_installed=lambda: False,
        service_enabled=lambda: False,
        service_linger=lambda: False,
        available_memory_bytes=lambda: 8 * 1024 * 1024 * 1024,
        data_dir_pg_version=lambda: "16.4",
        bundle_pg_version=lambda: "16.4",
        installed_bundle_pg_version=lambda: None,
        bundled_binaries=list,
        port_owner_description=lambda _port: None,
        second_install_hint=lambda: None,
        modulo_on_path=lambda: None,
        install_root=lambda: str(Path("/install")),
        degraded_reason=lambda: None,
        last_backup_at=lambda: time.time(),
        tls_expiry=lambda: time.time() + 400 * 86400,
        cloud_sync_hit=lambda _root: None,
        cwd_env_file=None,
        env_file_pinned=lambda: True,
        launcher_running=lambda: True,
    )
    for key, value in overrides.items():
        setattr(probes, key, value)
    return probes


def minimal_probes(**overrides: object) -> DoctorProbes:
    """Only the ten required probes carry all-pass values; the optional
    probes keep their dataclass defaults. Identity: u=op, owner=op."""
    probes = DoctorProbes(
        disk_free_bytes=lambda _r: 40 * 1024 * 1024 * 1024,
        assert_writable=lambda _r: None,
        listening_on=lambda _p: ["127.0.0.1"],
        probe_postgres=lambda: None,
        role_violations=list,
        probe_redis=lambda: None,
        migrations_at_head=lambda: True,
        effective_uid=lambda: 1000,
        username_of_uid=lambda _u: "op",
        file_owner=lambda _p: "op",
        launcher_running=lambda: True,
    )
    for key, value in overrides.items():
        setattr(probes, key, value)
    return probes


def upgrade_matrix_probes() -> DoctorProbes:
    """All-pass injected probes (the upgrade-matrix deltas: versions "16",
    nothing installed, launcher NOT running)."""
    return all_pass_probes(
        data_dir_pg_version=lambda: "16",
        bundle_pg_version=lambda: "16",
        installed_bundle_pg_version=lambda: "16",
        install_root=lambda: None,
        launcher_running=lambda: False,
    )


def clock_steps(*samples: float) -> Callable[[], float]:
    """A time.monotonic replacement: serve *samples* in order, then hold
    the last. Never wall-clock and never exhausts (a future call-count
    change cannot land StopIteration mid-test)."""
    values = list(samples)
    index = {"i": 0}

    def _now() -> float:
        current = values[min(index["i"], len(values) - 1)]
        index["i"] += 1
        return current

    return _now


def launcher_state_reset() -> Iterator[None]:
    """Snapshot boundaries for the pinned env file / first-boot guard and
    the get_settings cache (yield from inside a per-file autouse fixture)."""
    import farna.settings as settings_module
    from farna.settings import get_settings

    get_settings.cache_clear()
    yield
    settings_module._pinned_env_file = None
    settings_module._first_boot_guard = None
    get_settings.cache_clear()


def bypass_platform_seams(monkeypatch: pytest.MonkeyPatch, *module_names: str) -> None:
    """Patch ``assert_supported_platform`` to a no-op on the given launcher
    seam modules (Windows only — the refusal never fires elsewhere)."""
    if sys.platform != "win32":
        return
    import importlib

    for module_name in module_names:
        module = importlib.import_module(module_name)
        monkeypatch.setattr(module, "assert_supported_platform", lambda: None)


def _upgrade_release_fixture(staging: Path, target_version: str = "1.2.0") -> SimpleNamespace:
    """A staged target release: tarball + SIGNED manifest + the dev-key .sig."""
    import hashlib
    import json as json_module
    import tarfile as tarfile_module

    from farna.launcher import manifest as manifest_module

    bundle_root = staging / f"farna-control-{target_version}-linux-amd64"
    (bundle_root / "backend" / "src" / "farna" / "db" / "migrations").mkdir(parents=True)
    (bundle_root / "VERSION").write_text(f"bundle-v{target_version}\n", encoding="utf-8")
    (bundle_root / "launcher").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    for extra in ("pg/bin/postgres", "redis/redis-server"):
        extra_path = bundle_root / extra
        extra_path.parent.mkdir(parents=True, exist_ok=True)
        extra_path.write_bytes(b"bundled binary bytes\n")
    artifact_names = ("launcher", "VERSION", "pg/bin/postgres", "redis/redis-server")
    (bundle_root / "SHA256SUMS").write_text("", encoding="utf-8")
    digests = {artifact: hashlib.sha256((bundle_root / artifact).read_bytes()).hexdigest() for artifact in artifact_names}
    sums_payload = "".join(f"{digest}  {artifact}\n" for artifact, digest in digests.items())
    (bundle_root / "SHA256SUMS").write_text(sums_payload, encoding="utf-8")
    tarball_path = staging / f"farna-control-{target_version}-linux-amd64.tar.gz"
    with tarfile_module.open(tarball_path, "w:gz") as archive:
        archive.add(str(bundle_root), arcname=bundle_root.name)
    manifest_body = {
        "manifest_version": 1,
        "release": f"bundle-v{target_version}",
        "platform": "linux-amd64",
        "generated_at": "2026-09-10T00:00:00Z",
        "components": {"postgres": "16.10.1", "redis": "8.4.0", "python": "3.12.11"},
        "artifacts": [
            {
                "name": tarball_path.name,
                "sha256": hashlib.sha256(tarball_path.read_bytes()).hexdigest(),
                "version": target_version,
            },
            {
                "name": "pg/bin/postgres",
                "sha256": digests["pg/bin/postgres"],
                "version": "16.10.1",
            },
            {
                "name": "redis/redis-server",
                "sha256": digests["redis/redis-server"],
                "version": "8.4.0",
            },
        ],
    }
    manifest_payload = json_module.dumps(manifest_body, indent=2, sort_keys=True).encode("utf-8")
    manifest_path = staging / "RELEASE_MANIFEST.json"
    manifest_path.write_bytes(manifest_payload)
    signature = manifest_module.sign_release_bytes(manifest_payload, key_id=manifest_module._KEY_ID_CURRENT, private_key_hex=_UPGRADE_SIGNING_KEY_HEX)
    signature_path = staging / (manifest_module.MANIFEST_NAME + manifest_module.SIGNATURE_SUFFIX)
    signature_path.write_text(json_module.dumps(signature), encoding="utf-8")
    return SimpleNamespace(tarball=tarball_path, manifest=manifest_path, signature=signature_path)


def _upgrade_fetch_seam(release_fixture: SimpleNamespace) -> Callable[[str, Path], None]:
    """The flow's fetch seam (the staged release copies to the download paths)."""
    import shutil

    def _fetch(url: str, target: Path) -> None:
        mapping = {
            release_fixture.tarball.name: release_fixture.tarball,
            release_fixture.manifest.name: release_fixture.manifest,
            "RELEASE_MANIFEST.json.sig": release_fixture.signature,
        }
        shutil.copyfile(mapping[url.rsplit("/", 1)[-1]], target)

    return _fetch


def _upgrade_dump_seam(data_dir: Path, *, recorded_heads: list[str] | None = None) -> Callable[..., Any]:
    """The ENFORCED pre-upgrade dump seam (a verified, non-empty snapshot)."""
    import json as json_module

    from farna.launcher.upgrade import SnapshotRef

    heads = recorded_heads or ["3ab2c1d"]
    payload = b"-- the enforced dump\n-- PostgreSQL database dump complete\n"

    def _dump(
        data_dir,
        *,
        bin_dir=None,
        output_dir=None,
        release=None,
        target_heads=None,
        target_bundle=None,
    ):
        # target_heads / target_bundle are part of the production seam
        # (pre_upgrade_dump decides "pending" against the TARGET release). This
        # fake always returns a snapshot, so it accepts and ignores them; a
        # fake that omits them TypeErrors the whole flow on POSIX-only tests.
        snapshot_dir = data_dir / "pre-upgrade-dump-fake-1"
        snapshot_dir.mkdir()
        (snapshot_dir / "database.sql").write_bytes(payload)
        (snapshot_dir / "manifest.json").write_text(json_module.dumps({"dump_bytes": len(payload)}), encoding="utf-8")
        (snapshot_dir / "backup-info.json").write_text(
            json_module.dumps({"schema_versions": heads, "dump_bytes": len(payload)}),
            encoding="utf-8",
        )
        return SnapshotRef(
            directory=snapshot_dir,
            dump_path=snapshot_dir / "database.sql",
            checksum="0" * 64,
            bytes=len(payload),
            schema_heads=list(heads),
            created_at="fake-dump-epoch",
        )

    return _dump


def _upgrade_restore_head(text: str) -> str:
    """The 'Exact manual restore command:' line's full payload."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.strip().startswith("Exact manual restore command:"):
            for subsequent in lines[i + 1 :]:
                if subsequent.strip():
                    return subsequent.strip()
    raise ValueError("no restore command found in refusal text")


def _upgrade_seed_install_root(install_root: Path, previous_version: str = "1.1.0") -> None:
    """An existing install: versions/<previous> + a resolvable `current` link."""
    previous_dir = install_root / "versions" / previous_version
    (previous_dir / "pg" / "bin").mkdir(parents=True)
    (previous_dir / "launcher").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (install_root / "current").symlink_to(f"versions/{previous_version}")


def _upgrade_seed_data_dir(data_dir: Path) -> None:
    """A bootstrapped-shaped data dir (state.json + secrets + pgdata)."""
    import json as json_module

    from farna.launcher.state import LauncherState, save_state

    hmac_key = bytes(range(32))
    data_dir.mkdir()
    (data_dir / "secrets.json").write_text(
        json_module.dumps(
            {
                "postgres_password": "pw",
                "redis_password": "rw",
                "state_hmac_key": hmac_key.hex(),
            }
        ),
        encoding="utf-8",
    )
    save_state(
        LauncherState(postgres_port=15432, redis_port=16379, api_port=18000),
        data_dir / "state.json",
        hmac_key,
    )
    pgdata = data_dir / "pgdata"
    pgdata.mkdir()
    (pgdata / "PG_VERSION").write_text("16\n", encoding="utf-8")


class FakeKernel32:
    """Deterministic kernel32 stand-in for the Windows named-mutex tests.

    Replaces ONLY the OS-call layer, so the real ``win_lock`` state machine
    (the recursive-ownership registry, abandoned recovery, probe release and
    the FILETIME conversion) runs on Linux. It is a test double for the
    operating system, never a re-implementation of the logic under test.
    """

    def __init__(self) -> None:
        self.created: list[str] = []
        self.closed: list[int] = []
        self.release_calls: list[int] = []
        #: mutex name -> the WaitForSingleObject result the OS "returns".
        self.wait_results: dict[str, int] = {}
        #: pid -> the process creation time as one 64-bit FILETIME value.
        self.process_times: dict[int, int] = {}
        self.create_fails = False
        self.release_fails = False
        self.open_process_fails = False
        self.get_process_times_fails = False
        self._next_handle = 0x100
        self._handles: dict[int, str] = {}
        self._process_handles: dict[int, int] = {}

    def CreateMutexW(  # noqa: N802 — the real Win32 API name
        self, _attributes: object, _initial_owner: object, name: str
    ) -> int:
        if self.create_fails:
            return 0
        self.created.append(name)
        handle = self._next_handle
        self._next_handle += 1
        self._handles[handle] = name
        return handle

    def WaitForSingleObject(  # noqa: N802 — the real Win32 API name
        self, handle: int, _milliseconds: int
    ) -> int:
        from farna.launcher import win_lock

        return self.wait_results.get(self._handles[handle], win_lock._WAIT_OBJECT_0)

    def ReleaseMutex(  # noqa: N802 — the real Win32 API name
        self, handle: int
    ) -> int:
        self.release_calls.append(handle)
        return 0 if self.release_fails else 1

    def CloseHandle(  # noqa: N802 — the real Win32 API name
        self, handle: int
    ) -> int:
        self.closed.append(handle)
        self._handles.pop(handle, None)
        self._process_handles.pop(handle, None)
        return 1

    def OpenProcess(  # noqa: N802 — the real Win32 API name
        self, _access: int, _inherit: object, pid: int
    ) -> int:
        if self.open_process_fails or pid not in self.process_times:
            return 0
        handle = self._next_handle
        self._next_handle += 1
        self._process_handles[handle] = pid
        return handle

    def GetProcessTimes(  # noqa: N802 — the real Win32 API name
        self, handle: int, creation: Any, _exit: Any, _kernel: Any, _user: Any
    ) -> int:
        if self.get_process_times_fails:
            return 0
        # ``creation`` is a ctypes.byref over a c_uint64; ``_obj`` is the
        # pointed-at instance the fake fills in, exactly as the Win32 call does.
        creation._obj.value = self.process_times[self._process_handles[handle]]
        return 1


def install_fake_win_kernel32(monkeypatch: pytest.MonkeyPatch) -> FakeKernel32:
    """Point ``win_lock``'s OS-call seam at a fresh :class:`FakeKernel32`.

    Also resets the module's process-ownership registry so one test's held
    mutex cannot leak into the next (the registry is process-global by design).
    """
    from farna.launcher import win_lock

    fake = FakeKernel32()
    monkeypatch.setattr(win_lock, "_kernel32", lambda: fake)
    monkeypatch.setattr(win_lock, "_OWNED", {})
    return fake


class FakeWindowsSupervision:
    """Deterministic stand-in for ``supervisor``'s Windows OS-call seam.

    Replaces ONLY the Win32 calls (Job Object, process table, image name,
    terminate, console-handler install), so the real supervision STATE MACHINE
    (job lifecycle, descendant walk, identity dispatch) runs on Linux, exactly
    as :class:`FakeKernel32` does for ``win_lock``.
    """

    def __init__(self) -> None:
        self.created_jobs: list[int] = []
        self.bound_jobs: list[int] = []
        self.assigned: list[tuple[int, int]] = []
        self.terminated_jobs: list[int] = []
        self.closed_handles: list[int] = []
        self.terminated_pids: list[int] = []
        #: The ``(pid, parent_pid)`` table ``process_table`` returns.
        self.table: list[tuple[int, int]] = []
        #: pid -> the executable path ``image_name`` returns.
        self.images: dict[int, str | None] = {}
        #: Registered console handlers.
        self.ctrl_handlers: list[Callable[[int], bool]] = []
        self.fail_create = False
        self.fail_assign = False
        self.fail_table = False
        self.fail_image = False
        self.fail_console = False
        self._next_handle = 0x200

    def _new_handle(self) -> int:
        handle = self._next_handle
        self._next_handle += 1
        return handle

    def create_job(self) -> int:
        from farna.launcher.supervisor import WindowsSupervisionError

        if self.fail_create:
            raise WindowsSupervisionError("create_job failed")
        handle = self._new_handle()
        self.created_jobs.append(handle)
        return handle

    def bind_kill_on_close(self, job: int) -> None:
        self.bound_jobs.append(job)

    def assign_process(self, job: int, pid: int) -> None:
        from farna.launcher.supervisor import WindowsSupervisionError

        if self.fail_assign:
            raise WindowsSupervisionError("assign failed")
        self.assigned.append((job, pid))

    def terminate_job(self, job: int) -> None:
        self.terminated_jobs.append(job)

    def close_handle(self, handle: int) -> None:
        self.closed_handles.append(handle)

    def terminate_process(self, pid: int) -> None:
        self.terminated_pids.append(pid)

    def process_table(self) -> list[tuple[int, int]]:
        from farna.launcher.supervisor import WindowsSupervisionError

        if self.fail_table:
            raise WindowsSupervisionError("table failed")
        return list(self.table)

    def image_name(self, pid: int) -> str | None:
        from farna.launcher.supervisor import WindowsSupervisionError

        if self.fail_image:
            raise WindowsSupervisionError("image failed")
        return self.images.get(pid)

    def install_console_ctrl_handler(self, handler: Callable[[int], bool]) -> None:
        from farna.launcher.supervisor import WindowsSupervisionError

        if self.fail_console:
            raise WindowsSupervisionError("console failed")
        self.ctrl_handlers.append(handler)


def install_fake_windows_supervision(monkeypatch: pytest.MonkeyPatch) -> FakeWindowsSupervision:
    """Point ``supervisor``'s Windows-supervision seam at a fresh fake.

    Also resets the process-global Job-Object handle so one test's job cannot
    leak into the next.
    """
    from farna.launcher import supervisor

    fake = FakeWindowsSupervision()
    monkeypatch.setattr(supervisor, "_windows_supervision", lambda: fake)
    monkeypatch.setattr(supervisor, "_LAUNCHER_JOB", None)
    return fake
