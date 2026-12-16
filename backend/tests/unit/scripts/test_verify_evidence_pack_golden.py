"""Golden-fixture guard: an already-issued evidence pack must still verify (FAR-3261).

``test_verify_evidence_pack_parity.py`` builds its fixtures with the CURRENT
exporter at test time, so the exporter and both verifiers move together: a change
that breaks verification of a pack issued by an EARLIER release would pass CI.

This test instead runs against FROZEN packs committed under
``backend/tests/fixtures/evidence_packs/``. Each pack was minted once by a real
``build_evidence_pack`` (with its own ephemeral keypair, whose public half is
committed and whose private half was discarded) and is never rebuilt here. The
property an auditor relies on - a pack issued by an earlier release still verifies
years later - is therefore pinned: a format change in the exporter or either
verifier that would break an old pack fails this test.

For every fixture it:

1. loads the frozen pack and its committed public key;
2. runs the platform ``verify_evidence_pack`` and asserts the outcome and exit
   code match ``expected.json``;
3. runs ``scripts/verify_evidence_pack.py`` as a subprocess with the current
   interpreter and asserts the same exit code, the same outcome, and that its
   ``--json`` result dict equals the platform result dict.

The platform helpers are imported lazily (inside :func:`_api`) rather than at
module scope for the same reason the parity test documents: ruff classifies
``farna`` as first-party from ``backend/`` and third-party from the repo root, so
a top-level ``farna`` import block cannot satisfy both invocations.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

#: The repository-root standalone verifier under test.
SCRIPT = Path(__file__).resolve().parents[4] / "scripts" / "verify_evidence_pack.py"

#: The frozen-fixture directory (a sibling of the ``tests`` package).
FIXTURES = Path(__file__).resolve().parents[2] / "fixtures" / "evidence_packs"

#: The pack file each fixture directory carries.
PACK_NAME = "evidence-pack.json"


def _api() -> SimpleNamespace:
    """Import the platform verification helpers (lazily; see the module docstring)."""
    from farna.cli._verify_command import exit_code_for_result
    from farna.core.evidence_pack import verify_evidence_pack

    return SimpleNamespace(exit_code_for_result=exit_code_for_result, verify_evidence_pack=verify_evidence_pack)


def _expected() -> dict[str, dict[str, Any]]:
    return json.loads((FIXTURES / "expected.json").read_text(encoding="utf-8"))


def _fixture_ids() -> list[str]:
    return sorted(_expected())


def _read_pack(name: str) -> dict[str, Any]:
    return json.loads((FIXTURES / name / PACK_NAME).read_text(encoding="utf-8"))


def _public_key() -> str:
    return (FIXTURES / "public_key.pem").read_text(encoding="utf-8")


def _run_script(pack_path: Path, key_path: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv, no shell, fixture-controlled inputs
        [sys.executable, str(SCRIPT), str(pack_path), "--public-key", str(key_path), "--json"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


def test_every_expected_fixture_is_present_with_a_pack_and_key() -> None:
    """The manifest, the three packs and the public key are all committed."""
    expected = _expected()
    assert sorted(expected) == ["outcome_not_verified", "tampered", "valid"]
    for name in expected:
        assert (FIXTURES / name / PACK_NAME).is_file()
    assert (FIXTURES / "public_key.pem").is_file()
    # The private half of the fixture keypair must never be committed.
    assert not list(FIXTURES.rglob("*.key"))
    assert not list(FIXTURES.rglob("*private*"))


@pytest.mark.parametrize("name", _fixture_ids())
def test_frozen_pack_verifies_on_platform_and_standalone_verifier(name: str) -> None:
    """Both verifiers reproduce the recorded verdict for the frozen pack."""
    api = _api()
    expectation = _expected()[name]
    expected_outcome = expectation["outcome"]
    expected_exit = expectation["exit_code"]

    pack = _read_pack(name)
    public_key_pem = _public_key()

    # 1. Platform verifier: the outcome and exit code match the frozen record.
    platform = api.verify_evidence_pack(pack, public_key_pem=public_key_pem)
    assert platform.outcome == expected_outcome
    assert api.exit_code_for_result(platform) == expected_exit

    # 2. Standalone verifier, run as its own process: same exit code, same
    #    outcome, and a byte-identical --json result dict to the platform.
    pack_path = FIXTURES / name / PACK_NAME
    key_path = FIXTURES / "public_key.pem"
    completed = _run_script(pack_path, key_path)
    standalone = json.loads(completed.stdout)
    assert completed.returncode == expected_exit, completed.stderr
    assert standalone["outcome"] == expected_outcome
    assert standalone == platform.to_dict()
