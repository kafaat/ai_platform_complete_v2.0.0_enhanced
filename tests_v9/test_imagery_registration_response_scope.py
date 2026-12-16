"""Manual imagery registration acknowledges only committed, tenant-owned intents."""

from __future__ import annotations

import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.unit
_CORE = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
_BBOX = [44.0, 15.0, 44.1, 15.1]
_KEYS = ("bbox_west", "bbox_south", "bbox_east", "bbox_north")
_A = "00000000-0000-0000-0000-0000000000a1"
_B = "00000000-0000-0000-0000-0000000000b1"


class _Conn:
    def __init__(self, state, tenant):
        self.state = state
        self.tenant = tenant
        self.rows = dict(state.rows)
        self.wrote = False

    async def execute(self, sql, *args):
        assert "INSERT INTO imagery_automation_fields" in sql and "DO NOTHING" in sql
        field, tenant, *bbox = args
        assert tenant == self.tenant and self.state.owned[field] == tenant
        self.wrote = True
        if self.state.failure == "insert":
            raise RuntimeError("synthetic insert failure")
        if self.state.failure != "missing":
            self.rows.setdefault(field, (tenant, bbox))
        return "INSERT 0 1"

    async def fetchval(self, sql, *args):
        if "FROM fields" in sql:
            field, tenant = args
            assert tenant == self.tenant
            return 1 if self.state.owned.get(field) == tenant else None
        assert "COUNT(*)" in sql and "WHERE tenant_id = $1::uuid" in sql
        assert args == (self.tenant,)
        return sum(tenant == self.tenant for tenant, _ in self.rows.values())

    async def fetchrow(self, sql, *args):
        assert "WHERE field_id = $1 AND tenant_id = $2::uuid" in sql
        field, tenant = args
        assert tenant == self.tenant
        row = self.rows.get(field)
        return dict(zip(_KEYS, row[1], strict=True)) if row and row[0] == tenant else None


@pytest.fixture
def wired(monkeypatch):
    if str(_CORE) not in sys.path:
        sys.path.insert(0, str(_CORE))
    import api.main  # noqa: F401
    import api.routers.automation as automation
    from api.imagery_automation import ImageryAutomation

    tracker = ImageryAutomation()  # deliberately no jobs pool
    state = SimpleNamespace(owned={}, rows={}, failure=None, commits=0)

    @asynccontextmanager
    async def transaction(user):
        conn = _Conn(state, str(user.tenant_id))
        yield conn
        if conn.wrote:
            if state.failure == "commit":
                raise RuntimeError("synthetic commit failure")
            state.rows = conn.rows
            state.commits += 1

    monkeypatch.setattr(automation, "tenant_connection", transaction)
    monkeypatch.setattr(automation, "imagery_automation", tracker)
    return SimpleNamespace(mod=automation, tracker=tracker, state=state)


async def _register(wired, tenant, field="own-new", bbox=None):
    return await wired.mod.imagery_register_field_endpoint(
        req=SimpleNamespace(field_id=field, bbox=_BBOX if bbox is None else bbox),
        user=SimpleNamespace(tenant_id=tenant),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("tenant", "peer"), [(_A, _B), (_B, _A)])
async def test_imagery_registration_response_is_invariant_to_peer_occupancy(wired, tenant, peer):
    wired.state.owned["own-new"] = tenant
    wired.state.rows["own-existing"] = (tenant, _BBOX)
    first = await _register(wired, tenant)
    assert first["registered"] is True
    assert first["total_tracked"] == 2
    assert wired.state.rows["own-new"] == (tenant, _BBOX)
    wired.state.rows["peer-field"] = (peer, _BBOX)
    wired.state.rows["legacy-unowned"] = (None, _BBOX)
    assert await _register(wired, tenant) == first
    assert wired.state.commits == 2
    assert len(wired.state.rows) == 4
    assert wired.tracker.tracked_count() == 0  # scheduler alone recovers the committed intent


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["insert", "commit", "missing"])
async def test_no_success_or_memory_registration_when_persistence_fails(wired, failure):
    wired.state.owned["own-new"] = _A
    wired.state.failure = failure
    with pytest.raises(HTTPException) as exc:
        await _register(wired, _A)
    assert exc.value.status_code == 503
    assert wired.state.rows == {} and wired.state.commits == 0
    assert wired.tracker.tracked_count() == 0
    wired.state.failure = None
    assert (await _register(wired, _A))["registered"] is True
    assert wired.state.rows == {"own-new": (_A, _BBOX)}


@pytest.mark.asyncio
async def test_conflicting_bounds_do_not_overwrite_committed_registration(wired):
    wired.state.owned["own-new"] = _A
    wired.state.rows["own-new"] = (_A, _BBOX)
    with pytest.raises(HTTPException) as exc:
        await _register(wired, _A, bbox=[45.0, 16.0, 45.1, 16.1])
    assert exc.value.status_code == 409
    assert wired.state.rows == {"own-new": (_A, _BBOX)}
    assert wired.state.commits == 0 and wired.tracker.tracked_count() == 0


@pytest.mark.asyncio
async def test_foreign_field_is_rejected_before_registration(wired):
    wired.state.owned["own-new"] = _B
    with pytest.raises(HTTPException) as exc:
        await _register(wired, _A)
    assert exc.value.status_code == 404
    assert wired.state.rows == {} and wired.state.commits == 0
    assert wired.tracker.tracked_count() == 0


@pytest.mark.asyncio
async def test_unowned_conflict_never_reports_success(wired):
    wired.state.owned["own-new"] = _A
    wired.state.rows["own-new"] = (None, _BBOX)
    with pytest.raises(HTTPException) as exc:
        await _register(wired, _A)
    assert exc.value.status_code == 503
    assert wired.state.rows == {"own-new": (None, _BBOX)}
    assert wired.state.commits == 0 and wired.tracker.tracked_count() == 0
