"""SCIM 2.0 support code that is independent of the HTTP surface.

The resource schema registry in :mod:`farna.scim.schema` is the single
description of every SCIM attribute this install understands. It is imported by
the routes (to render resources), and it is the foundation the filter parser,
the PATCH engine, discovery and validation build on.
"""
