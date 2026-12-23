"""Unit tests for the read-only policy bundle guard (FLOOR-06)."""

from __future__ import annotations

import hashlib
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from farna.core.bundled_runner import policy_bundle_guard
from farna.core.bundled_runner.policy_bundle_guard import (
    POLICY_BUNDLE_CONTAINER_DIR,
    POLICY_BUNDLE_CONTAINER_PATH,
    POLICY_VIOLATION_EVENT_TYPE,
    PolicyBundleImmutabilityError,
    PolicyBundleTamperedError,
    build_policy_bundle_install_script,
    build_policy_bundle_verification_script,
    install_read_only_policy_bundle,
    is_protected_policy_bundle_path,
    policy_bundle_dir,
    policy_bundle_path,
    record_policy_violation_event,
    reject_policy_bundle_modification,
    verify_read_only_policy_bundle,
)
from farna.core.policy_bundle import (
    BAKED_CONTROL_PLANE_POLICY_BUNDLE,
    PolicyBundlePin,
    control_plane_policy_bundle_pin,
)
from farna.core.policy_decision import author_policy_bundle, control_plane_policy_bundle


class _Provider:
    def __init__(self, *results: SimpleNamespace) -> None:
        self._results = list(results) or [SimpleNamespace(exit_code=0, stdout="", stderr="")]
        self.commands: list[list[str]] = []

    async def exec_command(self, _ref: str, command: list[str], *, cmd_timeout: int | None = None) -> SimpleNamespace:
        self.commands.append(list(command))
        if len(self._results) > 1:
            return self._results.pop(0)
        return self._results[0]


def test_policy_bundle_paths_protect_the_whole_bundle_directory() -> None:
    root = "/tmp/workspace"
    assert policy_bundle_dir(root) == f"{root}/.farna/policy"
    assert policy_bundle_path(root) == f"{root}/.farna/policy/policy-bundle.json"
    assert is_protected_policy_bundle_path(policy_bundle_path(root), root)
    assert is_protected_policy_bundle_path(policy_bundle_dir(root), root)
    assert is_protected_policy_bundle_path(f"{root}/.farna/policy/../policy/other", root)
    assert is_protected_policy_bundle_path(f"//{policy_bundle_path(root).lstrip('/')}", root)
    assert is_protected_policy_bundle_path(".farna/policy/policy-bundle.json", root)
    assert not is_protected_policy_bundle_path(f"{root}/.farna/other", root)
    assert POLICY_BUNDLE_CONTAINER_DIR == "/home/user/.farna/policy"
    assert POLICY_BUNDLE_CONTAINER_PATH == "/home/user/.farna/policy/policy-bundle.json"


def test_install_and_verify_scripts_encode_read_only_and_digest_checks() -> None:
    pin = control_plane_policy_bundle_pin()
    install = build_policy_bundle_install_script(BAKED_CONTROL_PLANE_POLICY_BUNDLE)
    assert "chmod 0444" in install
    assert "chmod 0555" in install
    assert "exit 46" in install
    verify = build_policy_bundle_verification_script(pin, expected_artefact_sha256="b" * 64)
    assert "'444'" in verify
    assert "'555'" in verify
    assert "b" * 64 in verify
    assert "exit 45" in verify
    # The default expected artefact hash is the exact baked bytes hash.
    default_verify = build_policy_bundle_verification_script(pin)
    assert hashlib.sha256(BAKED_CONTROL_PLANE_POLICY_BUNDLE).hexdigest() in default_verify


async def test_install_writes_and_verifies_read_only_bundle() -> None:
    pin = control_plane_policy_bundle_pin()
    provider = _Provider()
    await install_read_only_policy_bundle(provider, "ws", pin=pin, bundle_bytes=BAKED_CONTROL_PLANE_POLICY_BUNDLE)
    assert len(provider.commands) == 2
    assert "policy-bundle-installed" in provider.commands[0][-1]
    assert "policy-bundle-ok" in provider.commands[1][-1]


def _mutated_pin(*, read_only: bool = True, artefact: str = "baked") -> PolicyBundlePin:
    pin = control_plane_policy_bundle_pin()
    if not read_only:
        object.__setattr__(pin, "read_only", False)
    if artefact != "baked":
        object.__setattr__(pin, "artefact", artefact)
    return pin


@pytest.mark.parametrize(
    ("pin", "reason"),
    [
        (_mutated_pin(read_only=False), "policy_bundle_not_read_only"),
        (_mutated_pin(artefact="writable"), "policy_bundle_not_read_only"),
        (object(), "policy_bundle_pin_invalid"),
    ],
)
async def test_install_and_verify_refuse_non_read_only_pins(pin: object, reason: str) -> None:
    provider = _Provider()
    with pytest.raises(PolicyBundleImmutabilityError) as install_exc:
        await install_read_only_policy_bundle(provider, "ws", pin=pin, bundle_bytes=BAKED_CONTROL_PLANE_POLICY_BUNDLE)  # type: ignore[arg-type]
    assert install_exc.value.reason == reason
    with pytest.raises(PolicyBundleImmutabilityError) as verify_exc:
        await verify_read_only_policy_bundle(provider, "ws", pin=pin)  # type: ignore[arg-type]
    assert verify_exc.value.reason == reason
    assert not provider.commands


async def test_verify_rejects_invalid_or_mismatched_baked_bundle() -> None:
    pin = control_plane_policy_bundle_pin()
    provider = _Provider()
    with pytest.raises(PolicyBundleImmutabilityError) as invalid_exc:
        await verify_read_only_policy_bundle(provider, "ws", pin=pin, bundle_bytes=b"not-json")
    assert invalid_exc.value.reason == "baked_bundle_invalid"
    authored = author_policy_bundle(bundle_id="other", version="1", rules=())
    mismatched_pin = PolicyBundlePin(bundle_id="other", version="9", digest=authored.digest)
    with pytest.raises(PolicyBundleImmutabilityError) as mismatch_exc:
        await verify_read_only_policy_bundle(provider, "ws", pin=mismatched_pin, bundle_bytes=authored.to_baked_bytes())
    assert mismatch_exc.value.reason == "baked_bundle_does_not_match_pin"
    assert not provider.commands


async def test_install_rejects_invalid_or_mismatched_baked_bundle() -> None:
    pin = control_plane_policy_bundle_pin()
    provider = _Provider()
    with pytest.raises(PolicyBundleImmutabilityError) as invalid_exc:
        await install_read_only_policy_bundle(provider, "ws", pin=pin, bundle_bytes=b"not-json")
    assert invalid_exc.value.reason == "baked_bundle_invalid"
    authored = author_policy_bundle(bundle_id="other", version="1", rules=())
    mismatched_pin = PolicyBundlePin(bundle_id="other", version="9", digest=authored.digest)
    with pytest.raises(PolicyBundleImmutabilityError) as mismatch_exc:
        await install_read_only_policy_bundle(provider, "ws", pin=mismatched_pin, bundle_bytes=authored.to_baked_bytes())
    assert mismatch_exc.value.reason == "baked_bundle_does_not_match_pin"
    assert not provider.commands


async def test_install_failure_surfaces_reason() -> None:
    pin = control_plane_policy_bundle_pin()
    provider = _Provider(SimpleNamespace(exit_code=46, stdout="", stderr="policy_bundle_already_present"))
    with pytest.raises(PolicyBundleImmutabilityError) as exc_info:
        await install_read_only_policy_bundle(provider, "ws", pin=pin, bundle_bytes=BAKED_CONTROL_PLANE_POLICY_BUNDLE)
    assert exc_info.value.reason.startswith("install_failed:46")


@pytest.mark.parametrize(
    ("exit_code", "reason"),
    [
        (41, "bundle_missing_or_replaced"),
        (42, "bundle_not_regular_file"),
        (43, "bundle_not_read_only"),
        (44, "bundle_directory_not_read_only"),
        (45, "bundle_digest_mismatch"),
        (99, "bundle_verification_failed:99"),
    ],
)
async def test_verify_maps_failure_exit_codes(exit_code: int, reason: str) -> None:
    pin = control_plane_policy_bundle_pin()
    provider = _Provider(SimpleNamespace(exit_code=exit_code, stdout="", stderr="detail"))
    with pytest.raises(PolicyBundleTamperedError) as exc_info:
        await verify_read_only_policy_bundle(provider, "ws", pin=pin)
    assert exc_info.value.reason == reason


async def test_verify_records_violation_event_on_tamper(monkeypatch: pytest.MonkeyPatch) -> None:
    pin = control_plane_policy_bundle_pin()
    provider = _Provider(SimpleNamespace(exit_code=45, stdout="", stderr="policy_bundle_digest_mismatch"))
    recorder = AsyncMock(return_value=True)
    monkeypatch.setattr(policy_bundle_guard, "record_policy_violation_event", recorder)
    org_id = uuid.uuid4()
    run_id = str(uuid.uuid4())
    with pytest.raises(PolicyBundleTamperedError):
        await verify_read_only_policy_bundle(
            provider,
            "ws",
            pin=pin,
            session_factory=object(),
            org_id=org_id,
            run_id=run_id,
            phase="post_exec",
        )
    recorder.assert_awaited_once()
    kwargs = recorder.await_args.kwargs
    assert kwargs["operation"] == "modify_or_replace"
    assert kwargs["reason"] == "bundle_digest_mismatch"
    assert kwargs["phase"] == "post_exec"
    assert kwargs["run_id"] == run_id


async def test_reject_policy_bundle_modification_records_event_and_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    pin = control_plane_policy_bundle_pin()
    recorder = AsyncMock(return_value=True)
    monkeypatch.setattr(policy_bundle_guard, "record_policy_violation_event", recorder)
    run_id = uuid.uuid4()
    with pytest.raises(PolicyBundleImmutabilityError) as exc_info:
        await reject_policy_bundle_modification(
            session_factory=object(),
            org_id=uuid.uuid4(),
            run_id=run_id,
            pin=pin,
            operation="replace",
            target_path=POLICY_BUNDLE_CONTAINER_PATH,
        )
    assert exc_info.value.reason == f"mutation_refused:{POLICY_BUNDLE_CONTAINER_PATH}"
    recorder.assert_awaited_once()
    assert recorder.await_args.kwargs["operation"] == "replace"


async def test_record_policy_violation_event_records_payload_and_skips_missing_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pin = control_plane_policy_bundle_pin()
    assert not await record_policy_violation_event(session_factory=None, org_id=None, run_id=None, pin=pin, operation="replace", reason="refused")
    assert not await record_policy_violation_event(
        session_factory=object(),
        org_id="not-a-uuid",
        run_id="also-not",
        pin=pin,
        operation="replace",
        reason="refused",
    )
    from farna.core.audit_logger import background

    append = AsyncMock(return_value=True)
    monkeypatch.setattr(background, "append_background_audit_event", append)
    org_id = uuid.uuid4()
    run_id = uuid.uuid4()
    recorded = await record_policy_violation_event(
        session_factory=object(),
        org_id=str(org_id),
        run_id=str(run_id),
        pin=pin,
        operation="replace",
        reason="mutation_refused",
        target_path=POLICY_BUNDLE_CONTAINER_PATH,
        phase="write_attempt",
    )
    assert recorded is True
    append.assert_awaited_once()
    kwargs = append.await_args.kwargs
    assert kwargs["event_type"] == POLICY_VIOLATION_EVENT_TYPE
    assert kwargs["resource_type"] == "run"
    assert kwargs["resource_id"] == run_id
    assert kwargs["payload_json"]["policy_bundle_digest"] == pin.digest
    assert kwargs["payload_json"]["operation"] == "replace"
    assert kwargs["payload_json"]["target_path"] == POLICY_BUNDLE_CONTAINER_PATH
    assert kwargs["payload_json"]["phase"] == "write_attempt"
    assert kwargs["payload_json"]["provenance"] == "observed"


async def test_verify_accepts_arbitrary_valid_bundle_pin() -> None:
    bundle = author_policy_bundle(bundle_id="custom", version="2", rules=control_plane_policy_bundle().rules)
    pin = PolicyBundlePin(bundle_id=bundle.bundle_id, version=bundle.version, digest=bundle.digest)
    provider = _Provider(SimpleNamespace(exit_code=0, stdout="policy-bundle-ok", stderr=""))
    await verify_read_only_policy_bundle(provider, "ws", pin=pin, bundle_bytes=bundle.to_baked_bytes())
    assert provider.commands


async def test_verify_rejects_invalid_custom_bundle_bytes() -> None:
    bundle = author_policy_bundle(bundle_id="custom", version="2", rules=control_plane_policy_bundle().rules)
    pin = PolicyBundlePin(bundle_id=bundle.bundle_id, version="9", digest=bundle.digest)
    provider = _Provider()
    with pytest.raises(PolicyBundleImmutabilityError) as exc_info:
        await verify_read_only_policy_bundle(provider, "ws", pin=pin, bundle_bytes=bundle.to_baked_bytes())
    assert exc_info.value.reason == "baked_bundle_does_not_match_pin"
    assert not provider.commands


async def test_record_policy_violation_event_allows_optional_fields_to_be_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    from farna.core.audit_logger import background

    append = AsyncMock(return_value=True)
    monkeypatch.setattr(background, "append_background_audit_event", append)
    assert await record_policy_violation_event(
        session_factory=object(),
        org_id=uuid.uuid4(),
        run_id=uuid.uuid4(),
        pin=None,
        operation="write",
        reason="mutation_refused",
    )
    payload = append.await_args.kwargs["payload_json"]
    assert "policy_bundle_digest" not in payload
    assert "target_path" not in payload
    assert "phase" not in payload
