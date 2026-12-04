"""Tier 1b seed download: bounded reads and a bounded total transfer.

The llama.cpp and LocalAI fixtures download the seed GGUF on the HOST. The
original code used ``urlretrieve``, which has NO timeout: a HuggingFace
connection that accepts and then stalls blocked the fixture until the
suite-level ``--timeout`` fired and failed the whole tier1b gate (merge-train
run 47374292107). ``download_gguf`` must bound every socket read and the whole
transfer so a stalled seed raises, letting the fixture record its existing
skip instead of failing the gate.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Self

import pytest

from tests.helpers import tier1b_backends


class _FakeResponse:
    """Scripted ``urlopen`` result: replay chunks, optionally raise on read."""

    def __init__(self, chunks: list[bytes], read_error: BaseException | None = None) -> None:
        self._chunks = list(chunks)
        self._read_error = read_error
        self.closed = False

    def read(self, _size: int) -> bytes:
        if self._read_error is not None:
            raise self._read_error
        if not self._chunks:
            return b""
        return self._chunks.pop(0)

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc_info: object) -> bool:
        self.closed = True
        return False


def _patch_urlopen(monkeypatch: pytest.MonkeyPatch, response: _FakeResponse) -> None:
    def fake_urlopen(_url: str, timeout: float) -> _FakeResponse:
        assert timeout == tier1b_backends.GGUF_DOWNLOAD_READ_TIMEOUT_SECONDS
        return response

    monkeypatch.setattr(tier1b_backends, "urlopen", fake_urlopen)


def test_download_gguf_writes_the_stream_to_dest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_urlopen(monkeypatch, _FakeResponse([b"abc", b"def", b""]))
    dest = tmp_path / "model.gguf"

    tier1b_backends.download_gguf("https://example.invalid/model.gguf", dest)

    assert dest.read_bytes() == b"abcdef"


def test_download_gguf_propagates_a_stalled_read(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A stalled socket is what urlretrieve never bounded; it must surface so the
    # fixture's ``except Exception`` records a skip rather than hanging.
    _patch_urlopen(monkeypatch, _FakeResponse([], read_error=TimeoutError("stalled")))

    with pytest.raises(TimeoutError, match="stalled"):
        tier1b_backends.download_gguf("https://example.invalid/model.gguf", tmp_path / "model.gguf")


def test_download_gguf_aborts_when_the_transfer_exceeds_its_total_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_urlopen(monkeypatch, _FakeResponse([b"x"] * 10))

    def fake_clock() -> Iterator[float]:
        # First call sets the deadline; the second is in budget; the third is past it.
        yield from (0.0, tier1b_backends.GGUF_DOWNLOAD_TOTAL_TIMEOUT_SECONDS / 2, 1e9)

    clock = fake_clock()
    monkeypatch.setattr(tier1b_backends, "monotonic", lambda: next(clock))

    with pytest.raises(TimeoutError, match="exceeded"):
        tier1b_backends.download_gguf("https://example.invalid/model.gguf", tmp_path / "model.gguf")
