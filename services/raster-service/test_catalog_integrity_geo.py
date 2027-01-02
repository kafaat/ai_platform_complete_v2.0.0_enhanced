import httpx
import pytest
from cdse_client import CdseCatalogError, CdseClient


def page(*ids, **extra):
    return {
        "features": [{"id": i, "properties": {"eo:cloud_cover": 2}} for i in ids],
        **extra,
    }


def search(monkeypatch, *pages, diagnostic=False):
    replies = iter(pages)
    client = CdseClient()
    monkeypatch.setattr(client, "token", lambda: "offline")

    def reply(*args, **kw):
        p = next(replies)
        return httpx.Response(200, json=p) if isinstance(p, dict) else p

    monkeypatch.setattr(httpx, "post", reply)
    return client.search_scenes(
        bbox=[43, 14, 44, 15],
        time_from="2026-10-01",
        time_to="2026-10-31",
        max_retries=0,
        diagnostic_unfiltered=diagnostic,
    )


@pytest.mark.parametrize(
    "bad",
    [
        page(""),
        page("   "),
        page("a", "a"),
        page(numberReturned=1),
        page(numberMatched=3),
        page("a", numberMatched=False),
        page("a", numberMatched=0),
        page("a", numberReturned=True),
        page("a", context={"returned": 2}),
        page(numberMatched=-1),
        page(numberReturned=0.0),
        page("a", links=[{"rel": "next"}]),
        httpx.Response(200, text="<html>Denied</html>"),
        httpx.Response(503),
        httpx.Response(429),
    ],
)
def test_invalid_catalog(monkeypatch, bad):
    with pytest.raises(CdseCatalogError) as err:
        search(monkeypatch, bad)
    assert err.value.reason in {
        "invalid_response",
        "incomplete_pagination",
        "http_error",
    }


@pytest.mark.parametrize(
    "end",
    [
        page("a"),
        page(),
        page("b", numberMatched=3),
        page("b", context={"next": 1}),
        httpx.Response(503),
    ],
)
def test_no_partial(monkeypatch, end):
    with pytest.raises(CdseCatalogError) as err:
        search(monkeypatch, page("a", numberMatched=2, context={"next": 1}), end)
    assert err.value.reason in {
        "invalid_response",
        "incomplete_pagination",
        "http_error",
    }


def test_complete(monkeypatch):
    rows = search(
        monkeypatch,
        page("a", numberMatched=2, context={"next": 1}),
        page("b", numberReturned=1),
    )
    assert [f["id"] for f in rows] == ["a", "b"]


@pytest.mark.parametrize(
    "valid",
    [page(), page(numberMatched=0), page(numberReturned=0, context={"returned": 0})],
)
def test_empty(monkeypatch, valid):
    assert search(monkeypatch, valid) == []


@pytest.mark.parametrize(
    "pages",
    [
        [page(numberMatched=False)],
        [page("a", numberMatched=3, context={"next": 1}), page("b", numberMatched=2)],
        [page("a", numberMatched=0, context={"next": 1})],
    ],
)
def test_inconsistent_total_fails_before_requesting_more(monkeypatch, pages):
    with pytest.raises(CdseCatalogError) as err:
        search(monkeypatch, *pages)
    assert err.value.reason in {"invalid_response", "incomplete_pagination"}


@pytest.mark.parametrize(
    "bad",
    [
        page(" a"),
        page("a ", "a"),
        page("a", context={"matched": 2}),
        page("a", numberMatched=1, context={"matched": 0}),
        page("a", context={"matched": True}),
        page(context={"matched": -1}),
        page("a", type="Feature"),
        page("a", features=[{"id": "a", "collection": "sentinel-1-grd"}]),
        page("a", features=[{"id": "a", "type": "Collection"}]),
    ],
)
def test_bad_envelope(monkeypatch, bad):
    with pytest.raises(CdseCatalogError) as e:
        search(monkeypatch, bad)
    assert e.value.reason in {"invalid_response", "incomplete_pagination"}


def test_context_total_held_across_pages(monkeypatch):
    with pytest.raises(CdseCatalogError, match="incomplete_pagination"):
        search(monkeypatch, page("a", context={"next": 1, "matched": 3}), page("b"))


def test_cloud_filter_after_count_check(monkeypatch):
    cloudy = page("a", context={"matched": 2, "next": 1})
    cloudy["features"][0]["properties"]["eo:cloud_cover"] = 95
    assert [x["id"] for x in search(monkeypatch, cloudy, page("b", numberMatched=2))] == ["b"]


@pytest.mark.parametrize(
    "code,delay,expected",
    [
        (429, "3398", "4"),
        (503, "17", "17"),
        (429, "50000", "50"),
        (429, "bad", None),
        (503, None, None),
        (429, "0", "0"),
    ],
)
def test_catalog_retry_http(monkeypatch, code, delay, expected):
    import asyncio

    import cdse_client
    import stac_search
    from fastapi import HTTPException

    client = CdseClient()
    monkeypatch.setattr(cdse_client, "get_client", lambda: client)
    monkeypatch.setattr(client, "token", lambda: "offline")
    monkeypatch.setenv("CDSE_PROCESS_MAX_RETRIES", "0")
    headers = {"Retry-After": delay} if delay is not None else {}
    monkeypatch.setattr(httpx, "post", lambda *a, **kw: httpx.Response(code, headers=headers))
    with pytest.raises(HTTPException) as e:
        asyncio.run(
            stac_search.stac_search_cdse([43, 14, 44, 15], "2026-10-01", "2026-10-31", 40, 10)
        )
    assert e.value.status_code == 503
    assert e.value.detail["upstream_status"] == code
    assert (e.value.headers or {}).get("Retry-After") == expected


@pytest.mark.parametrize("continued", [False, True])
def test_partial_content_is_not_a_complete_catalog_page(monkeypatch, continued):
    pages = [page("a", context={"next": 1})] if continued else []
    pages.append(httpx.Response(206, json=page("b")))
    with pytest.raises(CdseCatalogError) as err:
        search(monkeypatch, *pages)
    assert err.value.reason == "incomplete_pagination"
    assert err.value.upstream_status == 206


@pytest.mark.parametrize("status", [202, 204, 205, 207])
@pytest.mark.parametrize("mode", ["initial", "continued", "diagnostic"])
def test_only_a_completed_search_can_prove_absence(monkeypatch, status, mode):
    pages = [page("a", context={"next": 1})] if mode == "continued" else []
    pages.append(httpx.Response(status, json=page()))
    with pytest.raises(CdseCatalogError, match="incomplete_pagination") as err:
        search(monkeypatch, *pages, diagnostic=mode == "diagnostic")
    assert err.value.upstream_status == status


@pytest.mark.parametrize("rel", ["NEXT", "Next", " next ", None, "", 3])
def test_unresolved_or_malformed_continuation_cannot_certify_a_page(monkeypatch, rel):
    last = page("b", links=[{"rel": rel, "href": "https://example.invalid/next"}])
    with pytest.raises(CdseCatalogError) as err:
        search(monkeypatch, page("a", context={"next": 1}), last)
    assert err.value.reason in {"incomplete_pagination", "invalid_response"}


def test_valid_link_relations_use_the_documented_continuation_token(monkeypatch):
    first = page("a", links=[{"rel": "Next"}], context={"next": "p2"})
    last = page("b", links=[{"rel": "self"}, {"rel": "prev"}])
    assert [item["id"] for item in search(monkeypatch, first, last)] == ["a", "b"]
