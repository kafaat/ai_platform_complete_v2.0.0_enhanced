"""Who set the smallest change the map classifies (ADR-0064), and what is said when it is unread."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import db_persist
import field_pair_review
import pytest

from shared.agronomy import agronomic_settings


def _ask(index="ndvi", *, said=(), tenant="t-1"):
    request = SimpleNamespace(index=index, slight_threshold=0.1, model_fields_set={"index", *said})
    return asyncio.run(field_pair_review.change_from(tenant, request))


@pytest.mark.parametrize(
    "asked", [{"index": "ndmi"}, {"tenant": None}, {"said": ["slight_threshold"]}]
)
def test_the_farms_ndvi_value_is_not_looked_up_for_what_it_does_not_govern(monkeypatch, asked):
    async def looked():
        raise AssertionError("looked up")

    monkeypatch.setattr(db_persist, "_connect", looked)
    expected = "request" if "said" in asked else "service_default"
    assert _ask(**asked) == (0.1, expected)


@pytest.mark.parametrize("fails_at", ["no database", "the tenant", "the read"])
def test_a_farms_value_that_cannot_be_read_is_said_and_the_connection_goes_back(
    monkeypatch, fails_at
):
    closed = []

    async def close():
        closed.append(True)

    async def execute(*_):
        if fails_at == "the tenant":
            raise OSError("gone")

    async def read(*_):
        raise OSError("gone")

    async def connect():
        if fails_at == "no database":
            return None
        return SimpleNamespace(execute=execute, close=close)

    monkeypatch.setattr(db_persist, "_connect", connect)
    monkeypatch.setattr(agronomic_settings, "read_settings", read)
    assert _ask() == (0.1, "service_default_farm_value_unread")
    assert closed == ([] if fails_at == "no database" else [True])
