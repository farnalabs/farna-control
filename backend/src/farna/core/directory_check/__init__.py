"""Report-only comparison of team membership with an identity provider directory.

SCIM is push only, so a change the provider never sends is invisible. A check
reads the directory with a read-only credential and reports differences. It
never adds, removes, changes or deactivates anything.

This is deliberately not a connector: the credential must not be reachable from
a pipeline.
"""
