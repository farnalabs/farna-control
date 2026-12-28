"""Sandbox-agent execution package FAR-3163).

The first cut of the ``sandbox_agent`` subpackage starts by moving the sandbox
execution cluster out of :mod:`farna.core.pipeline_engine.node_runner` into
:mod:`farna.core.pipeline_engine.sandbox_agent.execution`. ``node_runner``
re-imports and re-exports every moved name, so this is a pure move with no
behaviour change.
"""
