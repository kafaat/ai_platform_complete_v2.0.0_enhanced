"""The Sentinel Hub rate-limit exception applies to its APIs, not the identity provider."""

import cdse_client as cdse
import httpx
import pytest
from cdse_retry_policy import retry_delay


@pytest.mark.parametrize(
    "stage,status,header,expected",
    [
        ("identity", 429, "3398", 3398),
        ("process", 429, "3398", 3.398),
        ("identity", 503, "50", 50),
        ("process", 503, "50", 50),
        ("identity", 403, "10", None),
    ],
)
def test_actual_client_marks_rate_limiter_boundary(monkeypatch, stage, status, header, expected):
    identity = "https://id.fixture.invalid/token"
    api = "https://api.fixture.invalid"
    client = cdse.CdseClient(token_url=identity, base_url=api)
    monkeypatch.setattr(cdse, "_cdse_credentials", lambda: ("fixture", "fixture"))
    monkeypatch.setenv("CDSE_PROCESS_MIN_INTERVAL_SECONDS", "0")
    calls = []

    def respond(url, **_):
        calls.append(url)
        request = httpx.Request("POST", url)
        if url == identity and stage == "process":
            return httpx.Response(
                200, request=request, json={"access_token": "fixture", "expires_in": 600}
            )
        return httpx.Response(status, request=request, headers={"Retry-After": header})

    monkeypatch.setattr(httpx, "post", respond)
    with pytest.raises(httpx.HTTPStatusError) as failed:
        client.process_index(
            index="ndvi",
            bbox=[44, 15, 44.001, 15.001],
            time_from="2025-01-01",
            time_to="2025-01-02",
            externally_scheduled=True,
        )
    assert retry_delay(failed.value) == expected
    assert calls == ([identity] if stage == "identity" else [identity, api + "/api/v1/process"])
