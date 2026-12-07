"""Harvest season filter must be applied by the owner before pagination (synthetic SQL adapter)."""

from __future__ import annotations

import asyncio
import re
import sqlite3
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("tenant", "field", "season", "status", "offset", "expected"),
    [
        ("a", "pivot-a", "wheat-2025", None, 0, ["old-2"]),
        ("a", "pivot-a", "wheat-2025", None, 1, ["old-1"]),
        ("a", "pivot-a", "wheat-2025", "sold", 0, ["old-1"]),
        ("a", "pivot-a", "missing", None, 0, []),
        ("a", "pivot-a", None, None, 0, ["unbound"]),
        ("b", "pivot-a", "wheat-2025", None, 0, ["foreign"]),
        ("b", "pivot-b", "wheat-2025", None, 0, []),
        ("a", "pivot-b", "wheat-2025", None, 0, ["other-field"]),
    ],
)
def test_owner_filters_before_pagination(monkeypatch, tenant, field, season, status, offset, expected):
    from api.routers import harvest_traceability as owner

    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.execute(
        "CREATE TABLE raw_lots (tenant text, harvest_lot_id text, field_id text, "
        "season_id text, status text, harvest_date text)"
    )
    db.executemany(
        "INSERT INTO raw_lots VALUES (?, ?, ?, ?, ?, ?)",
        [
            ("a", f"new-{i:03}", "pivot-a", "wheat-2026", "stored", "2026-10-01")
            for i in range(110)
        ]
        + [
            ("a", "old-2", "pivot-a", "wheat-2025", "stored", "2025-10-02"),
            ("a", "old-1", "pivot-a", "wheat-2025", "sold", "2025-10-01"),
            ("a", "unbound", "pivot-a", None, "stored", "2026-11-01"),
            ("a", "other-field", "pivot-b", "wheat-2025", "stored", "2025-12-01"),
            ("b", "foreign", "pivot-a", "wheat-2025", "stored", "2025-12-01"),
        ],
    )
    db.create_function("current_tenant", 0, lambda: tenant)
    db.execute("CREATE VIEW harvest_lots AS SELECT * FROM raw_lots WHERE tenant=current_tenant()")

    class Conn:
        async def fetch(self, sql, *args):
            ordered = []

            def bind(match):
                ordered.append(args[int(match[1]) - 1])
                return "?"

            return db.execute(re.sub(r"\$(\d+)", bind, sql), ordered).fetchall()

    @asynccontextmanager
    async def scoped(user):
        assert user.tenant_id == tenant
        yield Conn()

    monkeypatch.setattr(owner, "tenant_connection", scoped)
    monkeypatch.setattr(owner, "_HARVEST_LOT_SELECT", "harvest_lot_id, field_id, season_id, status")
    monkeypatch.setattr(owner, "_row_to_harvest_lot", dict)
    try:
        rows = asyncio.run(
            owner.list_harvest_lots(
                field_id=field,
                season_id=season,
                status=status,
                limit=1,
                offset=offset,
                user=SimpleNamespace(tenant_id=tenant),
            )
        )
        assert [row["harvest_lot_id"] for row in rows] == expected
    finally:
        db.close()
