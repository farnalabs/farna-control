"""Structured reason reporting for fail-closed 503 responses.

The canonical implementation lives in ``farna.core.db_error_reporting`` (shared
by core and API callers); this module keeps the historical import path.
"""

from farna.core.db_error_reporting import log_service_unavailable

__all__ = ["log_service_unavailable"]
