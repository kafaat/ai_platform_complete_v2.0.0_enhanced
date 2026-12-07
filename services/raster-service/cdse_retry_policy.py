"""Classify provider failures without depending on the worker or the processing runtime."""

import httpx


def retry_delay(exc):
    """None means terminal. A positive upstream hold must never be capped to retry sooner."""
    from cdse_client import CdseCatalogError, _retry_after_seconds

    if isinstance(exc, httpx.TransportError):
        return 0.0
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in {429, 502, 503, 504}:
        return _retry_after_seconds(
            exc.response.headers.get("Retry-After"),
            0,
            status=exc.response.status_code,
            sentinel_hub=not exc.response.extensions.get("sahool_cdse_identity", False),
        )
    if isinstance(exc, CdseCatalogError) and (
        exc.upstream_status in {429, 502, 503, 504} or exc.reason in {"transport_error", "timeout"}
    ):
        return getattr(exc, "retry_after_seconds", None) or 0.0
    return None
