"""Signed, tenant-bound NDVI summaries prepared ahead of the first request."""

import hmac
import json
import math

MAX_BYTES = 131072


def check(stats):
    """Raises ``ValueError`` for figures no snapshot may hold."""
    if type(stats) is not dict or set(stats) != {"min", "mean", "max"}:
        raise ValueError("invalid statistics")
    if (
        not all(
            type(v) in (float, int) and -1 <= v <= 1 and math.isfinite(v) for v in stats.values()
        )
        or not stats["min"] <= stats["mean"] <= stats["max"]
    ):
        raise ValueError("invalid range")


class Snapshot:
    def __init__(self, secret: bytes):
        if type(secret) is not bytes or len(secret) < 32:
            raise ValueError("invalid signing key")
        self._secret = secret

    def _tag(self, tenant, data):
        if type(tenant) is not str or not tenant.strip() or len(tenant) > 256:
            raise ValueError("invalid tenant")
        scope = tenant.encode()
        return hmac.digest(
            self._secret,
            b"ndvi-summary-v1\0" + len(scope).to_bytes(2, "big") + scope + data,
            "sha256",
        )

    def build(self, tenant, entries):
        if type(entries) is not dict or not 1 <= len(entries) <= 256:
            raise ValueError("invalid partition")
        rows = {}
        for key, stats in entries.items():
            if type(key) is not bytes or len(key) != 32:
                raise ValueError("invalid key")
            check(stats)
            rows[key.hex()] = stats
        data = json.dumps(rows, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
        return self._tag(tenant, data) + data

    def restore(self, tenant, payload):
        if type(payload) is not bytes or not 32 < len(payload) <= MAX_BYTES:
            raise ValueError("invalid envelope")
        data = payload[32:]
        if not hmac.compare_digest(self._tag(tenant, data), payload[:32]):
            raise ValueError("invalid binding")
        rows = json.loads(data)
        if not isinstance(rows, dict):
            raise ValueError("invalid rows")
        entries = {bytes.fromhex(k): v for k, v in rows.items()}
        if self.build(tenant, entries) != payload:
            raise ValueError("noncanonical snapshot")
        return entries
