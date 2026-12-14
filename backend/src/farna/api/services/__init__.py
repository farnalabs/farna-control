"""Application services: transactional use cases the API layer drives.

A route owns HTTP concerns only - dependency injection, status codes, response
shapes and the mapping from a domain refusal to an HTTP response. A use case
that has to talk to several persistence collaborators, in a specific order,
inside the caller's transaction belongs in a service module here, not in the
route module.

These modules are internal to the API layer: nothing outside ``farna.api`` may
import them.
"""
