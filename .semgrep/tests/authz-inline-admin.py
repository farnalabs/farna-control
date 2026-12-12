# Fixture proving the `no-inline-admin-authz-check` ratchet fires on a new
# hand-rolled inline admin helper and stays silent on the sanctioned shapes.
#
# This file is NOT imported by the app or the test suite; it exists only for the
# semgrep rule test runner, which reads the expected-finding / no-finding
# annotation markers (ruleid / ok) on each case. Three route modules
# (admin.py, api_keys.py, service_accounts.py) carry a grandfathered
# `_require_admin` helper and are excluded by path in the rule; any OTHER module
# defining the helper is a new, unratified admin gate - exactly the regression
# this ratchet exists to catch, and exactly what these ruleid cases pin.


def unsafe_new_inline_sync_helper(principal):
    # ruleid: no-inline-admin-authz-check
    def _require_admin(principal):
        if principal.org_role != "admin":
            raise PermissionError("admin only")


async def unsafe_new_inline_async_helper(principal):
    # ruleid: no-inline-admin-authz-check
    async def _require_admin(principal):
        if principal.org_role != "admin":
            raise PermissionError("admin only")


def safe_central_dependency(principal, operation):
    # ok: no-inline-admin-authz-check
    require_permission(principal, operation)


def safe_differently_named_helper(principal):
    # ok: no-inline-admin-authz-check
    def _ensure_admin(principal):
        if principal.org_role != "admin":
            raise PermissionError("admin only")


def safe_helper_with_longer_name(principal):
    # ok: no-inline-admin-authz-check
    def _require_admin_scope(principal):
        if principal.org_role != "admin":
            raise PermissionError("admin only")
