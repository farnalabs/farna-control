from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from types import CodeType

from farna.core.conformance_kit import contracts

_CLASSIC_PAT = re.compile(r"ghp_[A-Za-z0-9]{36}")


def _constants(value: object) -> Iterator[object]:
    if isinstance(value, CodeType):
        for item in value.co_consts:
            yield from _constants(item)
    elif isinstance(value, (tuple, frozenset)):
        for item in value:
            yield from _constants(item)
    else:
        yield value


def test_compiled_contracts_hold_no_token_shaped_constant() -> None:
    source_path = Path(contracts.__file__)
    code = compile(source_path.read_text(encoding="utf-8"), str(source_path), "exec")
    strings = [item for item in _constants(code) if isinstance(item, str)]

    assert contracts.GOVERNANCE_ENVELOPE_SCHEMA in strings
    assert not [item for item in strings if _CLASSIC_PAT.search(item)]
    assert _CLASSIC_PAT.fullmatch(contracts.SEEDED_CONFORMANCE_CREDENTIAL)
