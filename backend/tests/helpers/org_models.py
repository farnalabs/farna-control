"""Single source of truth for the org-scoped model enumeration (FAR-3118).

Both the behavioural property sweep
(``tests/unit/test_tenancy_sweep_property.py``) and the architecture wiring gate
(``tests/architecture/test_tenancy_scope_wiring.py``) must recognise "every
concrete mapped model that carries an ``organisation_id`` column". Keeping that
derivation in one place stops the two gates from drifting: a change to how a
model is recognised as org-scoped takes effect in both at once.
"""

from __future__ import annotations

from typing import Any

import farna.db.models  # noqa: F401  (populate Base.registry with every model)
from farna.db.models.base import Base


def org_scoped_models() -> list[type[Any]]:
    """Every concrete mapped model that carries an ``organisation_id`` column.

    Derived from the live SQLAlchemy registry, never a hand-maintained list, so a
    newly-added org-scoped model joins every dependent sweep automatically.
    """
    models: list[type[Any]] = []
    for mapper in Base.registry.mappers:
        cls = mapper.class_
        # Own-dict check, matching how SQLAlchemy decides to register a mapper
        # (``OrgScoped`` sets ``__abstract__`` in its own dict; concrete
        # subclasses inherit it and must not be skipped).
        if cls.__dict__.get("__abstract__"):
            continue
        if "organisation_id" in {attr.key for attr in mapper.column_attrs}:
            models.append(cls)
    return models
