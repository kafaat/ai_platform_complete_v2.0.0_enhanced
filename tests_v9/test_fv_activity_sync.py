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


def scan(db, grant, handler, **kwargs):
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        return sync(db, client, grant, **WHO, rescan=True, **kwargs)


def test_rescan_hides_only_unobserved_layer_and_scope(db, grant):
    other = grant.model_copy(update={"field_id": "two", "external_field": "fv2"})
    run(db, grant, page(ITEM))
    run(db, other, page(dict(ITEM, fieldIds=["fv2"])))

    def handler(req):
        assert not req.headers.get("X-Next-Token")
        if req.url.path.endswith("asApplied"):
            return httpx.Response(200, json={"results": []}, headers={"X-Next-Token": "new"})
        return page(ITEM)(req)

    receipt = scan(db, grant, handler)
    assert receipt["unobserved"] == 1
    assert receipt["status"] == "INDEXED_METADATA_ONLY"
    first, second = portfolio(db, [grant, other], **WHO)
    assert first["layer_counts"] == dict(asApplied=0, asPlanted=1, asHarvested=1)
    assert sum(second["layer_counts"].values()) == 3
    run(db, grant, page(ITEM))
    assert portfolio(db, [grant], **WHO) == [first]
    with pytest.raises(ValueError, match="conflicting"):
        scan(db, grant, page(dict(ITEM, length=45)))
    assert scan(db, grant, page(ITEM))["restored"] == 1
    assert sum(portfolio(db, [grant], **WHO)[0]["layer_counts"].values()) == 3


@pytest.mark.parametrize("status", [304, 401, 503])
def test_rescan_failure_rolls_back_missing_and_cursors(db, grant, status):
    run(db, grant, page(ITEM))
    before = list(db.iterdump())

    def handler(req):
        if req.url.path.endswith("asHarvested"):
            if req.headers.get("X-Next-Token"):
                return httpx.Response(status)
            return httpx.Response(206, json={"results": []}, headers={"X-Next-Token": "partial"})
        return httpx.Response(200, json={"results": []}, headers={"X-Next-Token": "new"})

    with pytest.raises((ValueError, RuntimeError)):
        scan(db, grant, handler)
    assert list(db.iterdump()) == before


@pytest.mark.parametrize("when", [1, 3])
def test_revoke_after_response_rolls_back(db, grant, when):
    run(db, grant, page(ITEM))
    before = list(db.iterdump())
    requests = []
    registry = [grant]

    def handler(req):
        requests.append(req)
        if len(requests) == when:
            registry.clear()
        return httpx.Response(200, json={"results": []})

    with pytest.raises(PermissionError):
        scan(db, grant, handler, load_registry=lambda: registry)
    assert len(requests) == when
    assert list(db.iterdump()) == before


@pytest.mark.parametrize(
    "change",
    [
        {},
        {"revoked": True},
        {"boundary_revision": "new"},
        {"external_field": "other"},
        {"farm_id": "two"},
        {"season_id": "other"},
    ],
)
def test_ambiguous_registry_fails_closed(db, grant, change):
    run(db, grant, page(ITEM))
    registry = [grant, grant.model_copy(update=change)]
    assert portfolio(db, registry, **WHO) == []
    with pytest.raises(PermissionError):
        scan(db, grant, lambda req: pytest.fail("network"), load_registry=lambda: registry)


def test_rescan_confirms_only_after_all_pages(db, grant):
    run(db, grant, page(ITEM))

    def handler(req):
        if req.headers.get("X-Next-Token") == "next":
            return page(ITEM)(req)
        return httpx.Response(206, json={"results": []}, headers={"X-Next-Token": "next"})

    result = scan(db, grant, handler)
    assert result["unobserved"] == 0 and result["repeated"] == 3


def test_registry_rejects_duplicate_revocation(tmp_path, grant):
    from scripts.ops.fv_activity_sync import _load_registry

    path = tmp_path / "grants.json"
    good = "[" + grant.model_dump_json() + "]"
    path.write_text(good, encoding="utf-8")
    assert _load_registry(path) == [grant]
    path.write_text(
        good.replace('"revoked":false', '"revoked":true,"revoked":false'), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="ambiguous"):
        _load_registry(path)


def test_new_index_out_of_scope_revision_blocks_old_reentry(db, grant):
    moved = dict(ITEM, fieldIds=["unrelated"], updatedAt="2026-03-03T00:00:00Z")
    with pytest.raises(ValueError, match="conflicting"):
        scan(db, grant, lambda req: httpx.Response(200, json={"results": [moved, ITEM]}))
    assert not db.execute("SELECT * FROM fv_activity").fetchall()
    assert scan(db, grant, page(moved))["ignored"] == 3
    assert ITEM["id"] not in str(list(db.iterdump()))
    assert "unrelated" not in str(list(db.iterdump()))
    for t in (ITEM["updatedAt"], moved["updatedAt"]):
        with pytest.raises(ValueError, match="conflicting"):
            run(db, grant, page(dict(ITEM, updatedAt=t)))
    assert not sum(portfolio(db, [grant], **WHO)[0]["layer_counts"].values())
    assert run(db, grant, page(dict(ITEM, updatedAt="2026-03-04T00:00:00Z")))["indexed"] == 3
    assert db.execute("SELECT COUNT(*) FROM fv_activity").fetchone() == (3,)


def test_ambiguous_last_layer_preserves_inventory(db, grant):
    run(db, grant, page(ITEM))
    before = list(db.iterdump())
    replies = iter([b'{"results":[]}', b'{"results":[]}', b'{"results":[{}],"results":[]}'])
    with pytest.raises(ValueError, match="ambiguous"):
        scan(db, grant, lambda req: httpx.Response(200, content=next(replies)))
    assert list(db.iterdump()) == before
    assert not db.in_transaction


@pytest.mark.skipif(not hasattr(sqlite3.Connection, "autocommit"), reason="Python 3.12+")
def test_sync_refuses_unmanaged_transactions(grant):
    with closing(sqlite3.connect(":memory:", autocommit=True)) as db:
        with pytest.raises(ValueError, match="dedicated"):
            run(db, grant, page(ITEM))
        assert not db.in_transaction
