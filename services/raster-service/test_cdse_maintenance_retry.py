"""Process API maintenance: retry transient status, honoring the caller's wait budget."""

import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import cdse_client as cdse
import httpx
import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize(
    "retry_after,expected_sleep",
    [("numeric", 2.0), ("http-date", 2.0), ("not a date", 1.0), (None, 1.0)],
)
def test_retry_delay_and_recovery(monkeypatch, status, retry_after, expected_sleep):
    now = datetime(2026, 12, 4, tzinfo=UTC)
    monkeypatch.setattr(time, "time", lambda: now.timestamp())
    if retry_after == "numeric":
        retry_after = "2000" if status == 429 else "2"
    if retry_after == "http-date":
        retry_after = format_datetime(now + timedelta(seconds=2), usegmt=True)
    responses = [(status, retry_after), (200, None)]
    client, calls, sleeps = _setup(monkeypatch, responses)
    assert _call(client) == b"ok"
    assert calls == [status, 200]
    assert sleeps == [expected_sleep]


@pytest.mark.parametrize("status", [429, 503])
def test_long_retry_after_defers_without_sleeping_or_retrying_early(monkeypatch, status):
    client, calls, sleeps = _setup(
        monkeypatch, [(status, "600000" if status == 429 else "600"), (200, None)]
    )
    with pytest.raises(httpx.HTTPStatusError) as err:
        _call(client)
    assert err.value.response.status_code == status
    assert calls == [status] and not sleeps


def test_repeated_maintenance_exhausts_one_retry_budget(monkeypatch):
    client, calls, sleeps = _setup(monkeypatch, [(503, None)] * 4)
    with pytest.raises(httpx.HTTPStatusError):
        _call(client)
    assert calls == [503, 503, 503]
    assert sleeps == [1, 2]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 422, 500])
def test_other_http_errors_not_automatically_replayed(monkeypatch, status):
    client, calls, sleeps = _setup(monkeypatch, [(status, None), (200, None)])
    with pytest.raises(httpx.HTTPStatusError):
        _call(client)
    assert calls == [status] and not sleeps


def _setup(monkeypatch, sequence):
    calls, sleeps = [], []
    monkeypatch.setenv("CDSE_PROCESS_MAX_RETRIES", "2")
    monkeypatch.setenv("CDSE_PROCESS_RETRY_BASE_SECONDS", "1")
    monkeypatch.setenv("CDSE_PROCESS_RETRY_MAX_SECONDS", "4")
    monkeypatch.setenv("CDSE_PROCESS_MIN_INTERVAL_SECONDS", "0")
    monkeypatch.setattr(cdse.time, "sleep", sleeps.append)
    replies = iter(sequence)

    def send(url, **kwargs):
        status, header = next(replies)
        calls.append(status)
        return httpx.Response(
            status,
            request=httpx.Request("POST", url),
            content=b"ok",
            headers={"Retry-After": header} if header else {},
        )

    monkeypatch.setattr(httpx, "post", send)
    client = cdse.CdseClient(base_url="https://example.test")
    client._token, client._token_exp = "fixture", time.time() + 3600
    return client, calls, sleeps


def _call(client):
    return client.process_index(
        index="ndvi",
        bbox=[44, 15, 44.0015, 15.0015],
        time_from="2026-10-01T00:00:00Z",
        time_to="2026-10-01T23:59:59Z",
    )


def test_sentinel_hub_documented_milliseconds(monkeypatch):
    client, calls, sleeps = _setup(monkeypatch, [(429, "3398"), (200, None)])
    assert _call(client) == b"ok"
    assert sleeps == [3.398] and calls == [429, 200]
