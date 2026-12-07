"""A catalog search must finish all pages within one retry budget or report failure."""

import copy

import cdse_client as cdse
import httpx
import pytest

pytestmark = pytest.mark.unit


def page(scene, token=None):
    value = {"features": [{"id": scene, "properties": {"eo:cloud_cover": 1}}]}
    if token is not None:
        value["context"] = {"next": token}
    return (200, value, {})


def status(n, wait=None, error="provider unavailable"):
    return n, {"error": error}, {"Retry-After": wait} if wait is not None else {}


@pytest.fixture
def wire(monkeypatch):
    client = cdse.CdseClient(base_url="https://invalid.example")
    monkeypatch.setattr(client, "token", lambda: "token")
    monkeypatch.setenv("CDSE_PROCESS_RETRY_BASE_SECONDS", "1")
    monkeypatch.setenv("CDSE_PROCESS_RETRY_MAX_SECONDS", "5")
    calls, sleeps, replies = [], [], []
    monkeypatch.setattr(cdse.time, "sleep", sleeps.append)

    def send(url, *, json, **_):
        calls.append(copy.deepcopy(json))
        if not replies:
            pytest.fail("unexpected provider request")
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        code, data, headers = reply
        return httpx.Response(code, json=data, headers=headers, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", send)

    def lookup(*responses, retries=2, diagnostic=False):
        replies.extend(responses)
        return client.search_scenes(
            bbox=[44, 15, 44.1, 15.1],
            time_from="2025-01-01",
            time_to="2025-01-02",
            max_retries=retries,
            diagnostic_unfiltered=diagnostic,
        )

    return lookup, calls, sleeps


@pytest.mark.parametrize(
    "code,wait,expected", [(429, "3398", 3.398), (503, "2", 2), (502, None, 1), (504, None, 1)]
)
def test_retry_same_query_and_honor_wait(wire, code, wait, expected):
    lookup, calls, sleeps = wire
    assert [s["id"] for s in lookup(status(code, wait), page("ok"))] == ["ok"]
    assert sleeps == [expected] and len(calls) == 2 and calls[0] == calls[1]


@pytest.mark.parametrize("code", [400, 401, 403, 404, 422, 500])
def test_unrelated_or_terminal_error_does_not_downgrade_query(wire, code):
    lookup, calls, sleeps = wire
    with pytest.raises(cdse.CdseCatalogError) as err:
        lookup(status(code, error="invalid bbox"))
    assert err.value.upstream_status == code
    assert len(calls) == 1 and not sleeps


def test_recover_failed_cursor_without_repeating_first_page(wire):
    lookup, calls, sleeps = wire
    scenes = lookup(
        page("first", 5), httpx.ReadTimeout("delayed"), status(503, "2"), page("second")
    )
    assert [s["id"] for s in scenes] == ["first", "second"]
    assert [c.get("next") for c in calls] == [None, 5, 5, 5]
    assert calls[1] == calls[2] == calls[3] and sleeps == [1, 2]


def test_retry_budget_spans_first_page_and_all_following_pages(wire):
    lookup, calls, sleeps = wire
    with pytest.raises(cdse.CdseCatalogError) as err:
        lookup(status(429, "1000"), page("partial", 5), status(503), retries=1)
    assert err.value.upstream_status == 503
    assert [c.get("next") for c in calls] == [None, None, 5] and sleeps == [1]


@pytest.mark.parametrize("code,delay", [(429, "5001"), (503, "6")])
def test_provider_hold_longer_than_budget_does_not_sleep_or_retry_early(wire, code, delay):
    lookup, calls, sleeps = wire
    with pytest.raises(cdse.CdseCatalogError) as err:
        lookup(status(code, delay))
    assert err.value.upstream_status == code and len(calls) == 1 and not sleeps


def test_filter_compatibility_and_cursor_retry_preserve_spatial_and_temporal_constraints(wire):
    lookup, calls, sleeps = wire
    scenes = lookup(
        status(400, error={"code": "BadRequest", "message": "Unsupported filter-lang"}),
        page("first", "p2"),
        status(429, "400"),
        page("second"),
    )
    assert [s["id"] for s in scenes] == ["first", "second"]
    source, fallback, second, retry = calls
    assert source.keys() - fallback.keys() == {"fields", "filter", "filter-lang"}
    assert fallback == {k: source[k] for k in ("bbox", "collections", "datetime", "limit")}
    assert second == retry == dict(fallback, next="p2") and sleeps == [0.4]


@pytest.mark.parametrize(
    "case", ["cycle", "ceiling", "zero", "diagnostic", "linked_only", "empty_cursor"]
)
def test_partial_results_never_report_success(wire, monkeypatch, case):
    lookup, calls, sleeps = wire
    monkeypatch.setattr(cdse, "_CATALOG_MAX_PAGES", 2)
    if case == "cycle":
        replies = (page("first", "x"), page("second", "x"))
    elif case == "ceiling":
        replies = (page("first", 5), page("second", 10))
    elif case == "zero":
        replies = (page("first", 0), status(403))
    elif case == "diagnostic":
        replies = (page("first", "more"),)
    elif case == "empty_cursor":
        replies = (page("first", ""),)
    else:
        replies = (
            (
                200,
                {
                    "features": [{"id": "partial"}],
                    "links": [{"rel": "next", "href": "https://unrelated.example"}],
                },
                {},
            ),
        )
    with pytest.raises(cdse.CdseCatalogError):
        lookup(*replies, diagnostic=case == "diagnostic")
    assert len(calls) == len(replies) and not sleeps


def test_diagnostic_probes_do_not_retry_or_downgrade_on_transient_failure(wire):
    lookup, calls, sleeps = wire
    with pytest.raises(cdse.CdseCatalogError):
        lookup(status(429, "3398"), diagnostic=True)
    assert len(calls) == 1 and "filter" not in calls[0] and not sleeps


@pytest.mark.parametrize(
    "delay,expected", [("3398", 3.398), ("50000", 50.0), (None, None), ("unparseable", None)]
)
def test_retry_failure_exposes_upstream_hold_for_durable_dispatch(wire, delay, expected):
    lookup, calls, sleeps = wire
    with pytest.raises(cdse.CdseCatalogError) as err:
        lookup(status(429, delay), retries=0)
    assert err.value.upstream_status == 429 and err.value.retry_after_seconds == expected
    assert len(calls) == 1 and not sleeps
