"""Shared helpers for the launcher env-contract tests.

``test_env_contract.py`` and ``test_native_shim_env_contract.py`` both need the
set of env names ``farna.settings`` declares as a ``Field`` alias: a
``Field(..., validation_alias="FARNA_CONTROL_...")`` IS a read, because
pydantic-settings resolves that alias when the settings object is constructed.
The AST scan lives here once so the two suites cannot drift apart (a copy in
each was the FAR-3084 review finding).
"""

from __future__ import annotations

import ast
import re

from tests.helpers.env_prefixes import RETIRED_ENV_PREFIX

#: The canonical namespace a service-contract name carries. The retired prefix
#: is assembled in its shared helper so this file holds no bare legacy name.
_ENV_NAME_RE = re.compile(rf"^(?:FARNA_CONTROL_|{RETIRED_ENV_PREFIX})[A-Z0-9_]+$")


def settings_alias_names(source: str) -> set[str]:
    """Env-name literals ``source`` (``farna.settings``) declares as Field aliases."""
    tree = ast.parse(source)
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_field = (isinstance(func, ast.Attribute) and func.attr == "Field") or (isinstance(func, ast.Name) and func.id == "Field")
        if not is_field:
            continue
        for keyword in node.keywords:
            if keyword.arg not in {"alias", "validation_alias"}:
                continue
            value = keyword.value
            if isinstance(value, ast.Constant) and isinstance(value.value, str) and _ENV_NAME_RE.match(value.value):
                names.add(value.value)
    return names
