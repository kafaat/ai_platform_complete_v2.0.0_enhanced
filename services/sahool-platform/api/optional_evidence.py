"""A missing or temporarily unavailable owner may never supply a positive proof."""

import asyncio
import logging


async def read_optional(conn, source, limitations, reader, *args, **kwargs):
    """Keep a failed optional statement out of the transaction issuing the receipt.

    Only local timeouts, canceled statements and busy locks degrade. Privilege errors,
    cancellation of the request, scope conflicts and lost transactions must propagate.
    """
    try:
        async with conn.transaction():
            async with asyncio.timeout(2):
                return await reader(conn, *args, **kwargs)
    except Exception as exc:
        if not isinstance(exc, TimeoutError) and getattr(exc, "sqlstate", None) not in {
            "57014",
            "55P03",
        }:
            raise
        logging.warning("Timed out reading recommendation source %s", source)
        limitations.append(source + "_unavailable")
        return None
