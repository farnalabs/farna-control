"""Canonical graph node field contract shared by the compiler and import path.

The API write model (``PipelineGraphNode``) validates these fields at write
time, but snapshots and imported graphs can bypass that boundary. The runtime
compiler rejects unknown node keys via
:func:`farna.core.pipeline_engine.graph_cache._reject_unknown_graph_fields`, the
validator mirrors it, and the workflow import path strips them *before*
persistence — so every boundary reads one definition.

The single definition lives in :mod:`farna.core.graph_validator._types`, a
dependency-free leaf, so the validator can reuse it without importing this
package (which pulls in the graph runtime). This module re-exports it for the
import path and existing callers; it deliberately defines no second copy.
"""

from __future__ import annotations

from farna.core.graph_validator._types import _GRAPH_NODE_FIELDS

__all__ = ["_GRAPH_NODE_FIELDS"]
