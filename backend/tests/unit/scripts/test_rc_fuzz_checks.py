"""Wiring tests for the Schemathesis status-policy hook (FAR-3071).

``scripts/rc_fuzz_checks.py`` imports ``schemathesis`` and ``rc_fuzz_reporting``
at module load, so these tests stub both in ``sys.modules`` and import the real
hook module. That keeps the test free of the Schemathesis runtime while still
proving the thing the policy tests cannot: that the hook reads a ``402``'s
problem body and accepts the status ONLY when it is the plan gate's
``feature_required`` answer.

The pair that matters most:

* a ``402`` carrying ``urn:problem:modulo:feature_required`` passes (the
  documented refusal on a plan-gated route), and
* any other ``402`` (a different problem type, or an unreadable body) fails.

The rest of the status policy is covered by ``test_rc_fuzz_policy.py``; these
tests exercise the hook seam only.
"""

from __future__ import annotations

import importlib
import sys
import types
from collections.abc import Iterator

import pytest
from rc_fuzz_policy import AUTHENTICATED

_NOT_FEATURE_REQUIRED_BODY = b'{"type": "urn:problem:modulo:payment_required"}'


def _pass_through(target: object = None) -> object:
    """Stand in for ``@schemathesis.check`` / ``@schemathesis.hook`` (identity)."""
    if callable(target):
        return target

    def _decorate(func: object) -> object:
        return func

    return _decorate


@pytest.fixture
def hook(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[types.ModuleType, list[dict[str, object]]]]:
    """Import the real hook module with Schemathesis and the recorder stubbed."""
    calls: list[dict[str, object]] = []

    fake_reporting = types.ModuleType("rc_fuzz_reporting")
    fake_reporting.PASS = AUTHENTICATED

    def _record(**kwargs: object) -> None:
        calls.append(kwargs)

    fake_reporting.record = _record

    fake_schemathesis = types.ModuleType("schemathesis")
    fake_schemathesis.check = _pass_through
    fake_schemathesis.hook = _pass_through

    monkeypatch.setitem(sys.modules, "rc_fuzz_reporting", fake_reporting)
    monkeypatch.setitem(sys.modules, "schemathesis", fake_schemathesis)
    monkeypatch.setenv("FUZZ_JWT", "seed-token")
    monkeypatch.delenv("RC_FUZZ_ORG_ID", raising=False)
    sys.modules.pop("rc_fuzz_checks", None)
    module = importlib.import_module("rc_fuzz_checks")
    try:
        yield module, calls
    finally:
        sys.modules.pop("rc_fuzz_checks", None)


class _FakeOperation:
    def __init__(self, label: str) -> None:
        self.label = label


class _FakeCase:
    def __init__(self, *, method: str = "GET", label: str = "GET /api/v1/assistant/chat") -> None:
        self.method = method
        self.operation = _FakeOperation(label)
        self.path_parameters: dict[str, str] = {}


class _FakeResponse:
    def __init__(self, status_code: int, *, content: bytes = b"", authorization: str = "Bearer seed-token") -> None:
        self.status_code = status_code
        self.content = content
        headers = {"Authorization": authorization} if authorization else {}
        self.request = types.SimpleNamespace(headers=headers)


def test_a_feature_required_402_passes_and_records_its_allowance(hook: tuple[types.ModuleType, list[dict[str, object]]]) -> None:
    module, calls = hook
    body = f'{{"type": "{module.FEATURE_REQUIRED_PROBLEM_TYPE}"}}'.encode()

    assert module.status_policy(None, _FakeResponse(402, content=body), _FakeCase()) is None

    assert calls[-1]["status_code"] == 402
    assert calls[-1]["is_finding"] is False
    assert calls[-1]["credential_sent"] is True
    # The allowance is reported with its reason, so a green run shows what it applied.
    assert module.FEATURE_REQUIRED_PROBLEM_TYPE in str(calls[-1]["allowance_reason"])


def test_a_402_with_a_different_problem_type_fails(hook: tuple[types.ModuleType, list[dict[str, object]]]) -> None:
    module, calls = hook

    with pytest.raises(AssertionError, match="feature_required"):
        module.status_policy(None, _FakeResponse(402, content=_NOT_FEATURE_REQUIRED_BODY), _FakeCase())

    assert calls[-1]["is_finding"] is True
    assert calls[-1]["allowance_reason"] is None


def test_a_402_with_an_unreadable_body_fails(hook: tuple[types.ModuleType, list[dict[str, object]]]) -> None:
    module, calls = hook

    with pytest.raises(AssertionError, match="feature_required"):
        module.status_policy(None, _FakeResponse(402, content=b"<html>not a problem document</html>"), _FakeCase())

    assert calls[-1]["is_finding"] is True


def test_a_5xx_still_fails_through_the_hook(hook: tuple[types.ModuleType, list[dict[str, object]]]) -> None:
    module, calls = hook

    with pytest.raises(AssertionError, match="5xx"):
        module.status_policy(None, _FakeResponse(503, content=b""), _FakeCase())

    assert calls[-1]["is_finding"] is True


def test_a_414_passes_through_the_hook(hook: tuple[types.ModuleType, list[dict[str, object]]]) -> None:
    # 414 is the transport rejecting an over-long request line before routing;
    # the application never sees it, so the hook must not record a finding.
    module, calls = hook

    assert module.status_policy(None, _FakeResponse(414, content=b""), _FakeCase(label="GET /api/v1/metrics/web-vitals/timeseries")) is None

    assert calls[-1]["status_code"] == 414
    assert calls[-1]["is_finding"] is False


def test_a_non_get_case_is_not_judged(hook: tuple[types.ModuleType, list[dict[str, object]]]) -> None:
    module, calls = hook

    assert module.status_policy(None, _FakeResponse(500), _FakeCase(method="POST", label="POST /api/v1/x")) is None

    assert not calls


@pytest.mark.parametrize(
    "body",
    [
        b'{"type": "urn:problem:modulo:feature_required"}',
        '{"type": "urn:problem:modulo:feature_required"}',
        {"type": "urn:problem:modulo:feature_required"},
    ],
    ids=["bytes", "string", "mapping"],
)
def test_problem_type_from_body_reads_bytes_strings_and_mappings(hook: tuple[types.ModuleType, list[dict[str, object]]], body: object) -> None:
    module, _calls = hook

    assert module.problem_type_from_body(body) == module.FEATURE_REQUIRED_PROBLEM_TYPE


@pytest.mark.parametrize(
    "body",
    [None, b"", b"not json", b"[]", b'{"type": 5}', b'{"type": ""}', "[]", 42],
    ids=["none", "empty-bytes", "not-json", "json-list", "type-not-string", "type-empty-string", "json-str-list", "non-body-int"],
)
def test_problem_type_from_body_returns_none_for_an_unreadable_problem(hook: tuple[types.ModuleType, list[dict[str, object]]], body: object) -> None:
    module, _calls = hook

    assert module.problem_type_from_body(body) is None
