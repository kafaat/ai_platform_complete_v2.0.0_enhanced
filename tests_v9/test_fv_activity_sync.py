"""Contract tests with FieldView v4 envelopes. No vendor data."""

import sqlite3
from contextlib import closing

import httpx
import pytest

from scripts.ops.fv_activity_sync import Binding, portfolio, sync

pytestmark = pytest.mark.unit
WHO = {"tenant": "tenant", "advisor": "operator"}


@pytest.fixture
def grant():
    return Binding(
        tenant_id="tenant",
        advisor_id="operator",
        farm_id="farm",
        field_id="one",
        season_id="w1",
        crop="wheat",
        owner="385f197a-f7ff-4e16-aa91-97bf85deae71",
        external_field="fv1",
        start="2026-01-01T00:00:00Z",
        end="2026-06-01T00:00:00Z",
        expires="2099-01-01T00:00:00Z",
        revoked=False,
        boundary_revision="r1",
    )


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as conn:
        yield conn


ITEM = dict(
    id="01946708-ecaa-7bdc-9224-36c8631cda49",
    fieldIds=["fv1"],
    startTime="2026-03-01T00:00:00Z",
    endTime="2026-03-01T00:01:00Z",
    updatedAt="2026-03-01T01:00:00Z",
    length=20,
)


def run(db, grant, handler):
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return sync(db, client, grant, **WHO)


def page(row):
    return lambda r: httpx.Response(200, json={"results": [row]}, headers={"X-Next-Token": "poll"})


def test_move_and_replay(db, grant):
    assert run(db, grant, page(ITEM))["indexed"] == 3
    assert run(db, grant, page(ITEM))["repeated"] == 3
    assert sum(portfolio(db, [grant], **WHO)[0]["layer_counts"].values()) == 3
    run(db, grant, page(dict(ITEM, fieldIds=["unrelated"], updatedAt="2026-03-02T00:00:00Z")))
    with pytest.raises(ValueError, match="conflicting"):
        run(db, grant, page(ITEM))
    assert not sum(portfolio(db, [grant], **WHO)[0]["layer_counts"].values())
    assert "unrelated" not in str(list(db.iterdump()))


@pytest.mark.parametrize("status", [206, 304, 401, 403, 429, 503])
def test_abort_all_layers(db, grant, status):
    def handler(req):
        if not req.url.path.endswith("asHarvested"):
            return page(ITEM)(req)
        if req.headers.get("X-Next-Token"):
            return httpx.Response(status, json={"results": []})
        return httpx.Response(206, json={"results": [ITEM]}, headers={"X-Next-Token": "first"})

    with pytest.raises((ValueError, RuntimeError)):
        run(db, grant, handler)
    for table in ("fv_cursor", "fv_activity"):
        assert not db.execute("SELECT 1 FROM " + table).fetchall()


def test_poll(db, grant):
    def handler(req):
        assert req.url.host == "platform.climate.com"
        assert req.url.params["resourceOwnerId"] == str(grant.owner)
        cursor = req.headers.get("X-Next-Token")
        if cursor == "poll":
            return httpx.Response(304)
        if cursor == "more":
            return page(ITEM)(req)
        return httpx.Response(206, json={"results": []}, headers={"X-Next-Token": "more"})

    assert run(db, grant, handler)["indexed"] == 3
    assert run(db, grant, handler)["indexed"] == 0


@pytest.mark.parametrize(
    "change", [{"revoked": True}, {"tenant_id": "other"}, {"advisor_id": "other"}]
)
def test_no_grant(db, grant, change):
    run(db, grant, page(ITEM))
    foreign = grant.model_copy(update=change)
    assert portfolio(db, [foreign], **WHO) == []
    with pytest.raises(PermissionError):
        run(db, foreign, lambda req: pytest.fail("request issued"))
