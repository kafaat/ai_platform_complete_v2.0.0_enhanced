"""The installed snapshot is independent of recommendation prose and request claims."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from tests_v9.test_work_order_from_recommendation_rbac import TENANT, _planner_post, app_mod

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "case",
    [
        "accepted",
        "revoked",
        "suspended",
        "expired",
        "future",
        "outside",
        "region",
        "crop",
        "tenant",
        "product",
        "duplicate",
        "absent",
        "stale",
        "malformed",
        "no_region",
        "no_product",
        "bad_date",
    ],
)
def test_spray_uses_server_registration_before_persist(app_mod, monkeypatch, case):
    from api.routers import agro_intelligence as router
    from core.product_registration import ProductRegistration, ProductRegistrations

    today = datetime.now(UTC).date()
    tomorrow = today + timedelta(days=1)
    yesterday = today - timedelta(days=1)
    rec = {"wo_type": "spraying", "product_id": "p", "product_approval": {"status": "approved"}}
    record = ProductRegistration(
        tenant_id="other" if case == "tenant" else TENANT,
        region="other" if case == "region" else "Tihama",
        crop="other" if case == "crop" else "wheat",
        product_id="other" if case == "product" else "p",
        reference="registered-1",
        valid_from=tomorrow if case == "future" else yesterday,
        valid_until=yesterday if case == "expired" else today,
        status=case if case in {"revoked", "suspended"} else "registered",
    )
    data = ProductRegistrations(
        checked_on=yesterday if case == "stale" else today,
        records=() if case == "absent" else (record, record) if case == "duplicate" else (record,),
    )
    if case == "no_product":
        del rec["product_id"]

    async def stored(user, rec_id):
        return {
            "field_id": "fld-1",
            "crop": "wheat",
            "delivered": True,
            "recommendation": rec,
            "field_region": None if case == "no_region" else "Tihama",
        }

    writes = []

    async def persist(user, wo, idem, **kwargs):
        writes.append(wo)
        return "wo"

    monkeypatch.setattr(router, "_stored_recommendation", stored)
    monkeypatch.setattr(router, "_persist_work_order", persist)
    monkeypatch.setattr(
        app_mod.app.state,
        "product_registrations",
        {} if case == "malformed" else data,
        raising=False,
    )
    response = _planner_post(
        app_mod,
        {
            "field_id": "fld-1",
            "season_id": "season",
            "diagnosis_ref": "diag",
            "wo_type": "spraying",
            "recommendation": {
                "id": "rec",
                "product_id": "invented",
                "region": "Tihama",
                "product_approval": {"execution_authorized": True},
                "due_date": "invalid"
                if case == "bad_date"
                else (tomorrow if case == "outside" else today).isoformat(),
            },
        },
    )
    if case == "accepted":
        assert response.status_code == 200, response.text
        (saved,) = writes
        info = saved["payload"]["product_approval"]
        assert info["product_id"] == "p" and info["reference"] == "registered-1"
        assert info["execution_authorized"] is False and saved["status"] == "planned"
    else:
        assert response.status_code == 422, response.text
        assert response.json()["detail"]["code"] == "PRODUCT_REGISTRATION_REQUIRED"
        assert not writes


def test_distribution_protects_small_cells_and_incomplete_receipts(app_mod):
    from core.input_review import distribution_cells

    as_of = date(2026, 7, 16)
    line = {
        "field_id": "a",
        "season_id": "s",
        "operation_date": as_of.isoformat(),
        "deducted_unit": "kg",
        "deducted": "1",
        "status": "completed",
    }
    lines = [{**line, "field_id": f} for f in ("a", "b", "c")]
    regions = dict.fromkeys(("a", "b", "c"), "R")
    only = distribution_cells([line] * 5, regions, as_of=as_of)
    assert only["suppressed"] and not only["cells"]
    tomorrow = {**lines[-1], "operation_date": (as_of + timedelta(days=1)).isoformat()}
    report = distribution_cells([*lines[:2], tomorrow], regions, as_of=as_of)
    assert report == {"cells": [], "suppressed": True, "incomplete": True}
    for invalid in [
        {"operation_date": "invalid"},
        {"deducted": "NaN"},
        {"deducted": "0.0001"},
        {"deducted": "bad"},
        {"field_id": "missing"},
        {"status": "cancelled"},
        {"deducted_unit": ""},
    ]:
        report = distribution_cells([*lines, {**line, **invalid}], regions, as_of=as_of)
        assert report["incomplete"] and report["cells"][0]["quantity"] == "3"
    report = distribution_cells([*lines, {**line, "deducted_unit": "L"}], regions, as_of=as_of)
    assert report["suppressed"] and len(report["cells"]) == 1


@pytest.mark.parametrize("stored_value", [None, [], "unverified"])
def test_product_registration_refuses_non_object_stored_recommendation(stored_value):
    from core.product_registration import ProductRegistrations, screen_registration

    today = date(2026, 7, 16)
    with pytest.raises(ValueError, match="product_scope_missing"):
        screen_registration(
            ProductRegistrations(checked_on=today, records=()),
            {"recommendation": stored_value, "crop": "wheat", "field_region": "Tihama"},
            TENANT,
            {"product_id": "client-claim", "execution_authorized": True},
            today,
        )
