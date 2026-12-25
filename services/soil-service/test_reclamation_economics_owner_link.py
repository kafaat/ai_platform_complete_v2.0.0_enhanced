"""P3 planning-only linkage: the soil owner supplies the gypsum quantity."""

import asyncio
from unittest.mock import AsyncMock, call

import p3_products as owner
import pytest

from shared.contracts.soil.p3 import ReclamationEconomicsRequest


def _request(**overrides):
    return ReclamationEconomicsRequest(
        **{
            "tenant_id": "tenant-a",
            "field_id": "pivot-a",
            "area_ha": 50,
            "water_cost_per_m3": 0.1,
            "energy_cost_per_kwh": 0.2,
            "gypsum_cost_per_tonne": 120,
            "drainage_cost_per_ha": 1000,
            "leveling_cost_per_ha": 300,
            "stone_removal_cost_per_ha": 200,
            "expected_annual_margin_per_ha": 800,
            "expected_reclamation_assessment_id": "rap-a",
            **overrides,
        }
    )


def _assessment():
    return {
        "product_id": "rap-a",
        "tenant_id": "tenant-a",
        "field_id": "pivot-a",
        "assessment_version": "reclamation-v1+gypsum-scenario.v1",
        "geometry_hash": "geometry-a",
        "provenance": {
            "drainage_need_source": "caller_asserted",
            "gypsum_scenario": {
                "status": "estimated",
                "estimate": {"gypsum_t_per_ha": 2.5},
                "input_basis": "synthetic",
                "source_ref": "synthetic:sample-a",
                "input_quality": "caller_supplied_unverified",
                "execution_authorized": False,
                "local_compliance_evaluated": False,
            },
        },
    }


def _stored(**tables):
    """``p3_store.latest`` over the named tables; any other table holds nothing for the field."""

    async def latest(_pool, *, table, tenant_id, field_id):
        return tables.get(table)

    return AsyncMock(side_effect=latest)


def test_uses_owner_quantity_and_preserves_planning_only_semantics():
    req = _request()
    bound, evidence = owner.bind_reclamation_gypsum(req, _assessment())
    assert req.gypsum_t_per_ha == 0
    assert bound.gypsum_t_per_ha == 2.5
    assert evidence["product_id"] == "rap-a"
    assert evidence["execution_authorized"] is False
    assert evidence["local_compliance_evaluated"] is False
    assert owner.build_reclamation_economics(bound).scenarios[-1].capex == 15000


@pytest.mark.parametrize(
    "override",
    [
        {"product_id": "rap-b"},
        {"tenant_id": "tenant-b"},
        {"field_id": "pivot-b"},
        {"geometry_hash": ""},
        {"assessment_version": ""},
    ],
)
def test_rejects_mismatched_assessment(override):
    with pytest.raises(ValueError):
        owner.bind_reclamation_gypsum(_request(), {**_assessment(), **override})


@pytest.mark.parametrize(
    "override",
    [
        {"status": "not_evaluated"},
        {"estimate": None},
        {"estimate": {"gypsum_t_per_ha": True}},
        {"estimate": {"gypsum_t_per_ha": -1}},
        {"estimate": {"gypsum_t_per_ha": float("nan")}},
        {"estimate": {"gypsum_t_per_ha": float("inf")}},
        {"input_quality": "verified"},
        {"input_basis": "unsupported"},
        {"execution_authorized": True},
        {"local_compliance_evaluated": True},
        {"source_ref": ""},
    ],
)
def test_rejects_unusable_scenario(override):
    assessment = _assessment()
    assessment["provenance"]["gypsum_scenario"].update(override)
    with pytest.raises(ValueError):
        owner.bind_reclamation_gypsum(_request(), assessment)


def test_missing_source_and_manual_conflict():
    with pytest.raises(ValueError):
        owner.bind_reclamation_gypsum(_request(), None)
    with pytest.raises(ValueError):
        owner.bind_reclamation_gypsum(_request(gypsum_t_per_ha=0), _assessment())


def test_zero_is_valid_when_explicitly_estimated():
    assessment = _assessment()
    assessment["provenance"]["gypsum_scenario"]["estimate"]["gypsum_t_per_ha"] = 0
    bound, evidence = owner.bind_reclamation_gypsum(_request(), assessment)
    assert bound.gypsum_t_per_ha == evidence["gypsum_t_per_ha"] == 0


def test_owner_route_reads_scoped_assessment_and_costs_exact_quantity(monkeypatch):
    from routers import p3_products as routes

    pool = object()
    monkeypatch.setattr(routes.main, "_pool", pool)
    monkeypatch.setattr(routes, "_scope", AsyncMock(return_value="tenant-a"))
    latest = _stored(soil_reclamation_assessments=_assessment())
    save = AsyncMock(return_value={"saved": True})
    monkeypatch.setattr(routes.p3_store, "latest", latest)
    monkeypatch.setattr(routes.p3_store, "save", save)
    req = _request(drainage_required=False)
    assert asyncio.run(routes.economics("pivot-a", req, "token")) == {"saved": True}
    latest.assert_any_await(
        pool, table="soil_reclamation_assessments", tenant_id="tenant-a", field_id="pivot-a"
    )
    kwargs = save.await_args.kwargs
    assert kwargs["tenant_id"] == "tenant-a"
    assert kwargs["field_id"] == "pivot-a"
    assert kwargs["version"] == "reclamation-economics-owner-gypsum-v1"
    assert kwargs["payload"]["scenarios"][-1]["capex"] == 15000
    source = kwargs["payload"]["provenance"]["gypsum_quantity_source"]
    assert source["assessment_content_digest"] == routes._identity(_assessment())
    assert source["execution_authorized"] is False
    first_identity = kwargs["identity_hash"]
    changed = _assessment()
    changed["provenance"]["gypsum_scenario"]["estimate"]["gypsum_t_per_ha"] = 3
    monkeypatch.setattr(routes.p3_store, "latest", _stored(soil_reclamation_assessments=changed))
    asyncio.run(routes.economics("pivot-a", req, "token"))
    assert save.await_args.kwargs["identity_hash"] != first_identity


def test_owner_route_rejects_stale_assessment_without_save(monkeypatch):
    from fastapi import HTTPException
    from routers import p3_products as routes

    monkeypatch.setattr(routes.main, "_pool", object())
    monkeypatch.setattr(routes, "_scope", AsyncMock(return_value="tenant-a"))
    monkeypatch.setattr(routes.p3_store, "latest", AsyncMock(return_value=None))
    save = AsyncMock()
    monkeypatch.setattr(routes.p3_store, "save", save)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(routes.economics("pivot-a", _request(), "token"))
    assert exc.value.status_code == 409
    save.assert_not_awaited()


def test_manual_route_preserves_legacy_identity_without_owner_lookup(monkeypatch):
    from routers import p3_products as routes

    monkeypatch.setattr(routes.main, "_pool", object())
    monkeypatch.setattr(routes, "_scope", AsyncMock(return_value="tenant-a"))
    latest = AsyncMock()
    save = AsyncMock()
    monkeypatch.setattr(routes.p3_store, "latest", latest)
    monkeypatch.setattr(routes.p3_store, "save", save)
    req = _request(expected_reclamation_assessment_id=None, gypsum_t_per_ha=2)
    asyncio.run(routes.economics("pivot-a", req, "token"))
    latest.assert_not_awaited()
    kwargs = save.await_args.kwargs
    assert kwargs["version"] == "reclamation-economics-v1"
    assert kwargs["identity_hash"] == routes._identity(req.model_dump(mode="json"))
    assert "expected_reclamation_assessment_id" not in req.model_dump(mode="json")
    assert kwargs["payload"]["scenarios"][-1]["capex"] == 12000


def _drainage_assessment(**overrides):
    return {
        "product_id": "dap-a",
        "tenant_id": "tenant-a",
        "field_id": "pivot-a",
        "geometry_hash": "geometry-a",
        "assessment_version": "drainage-v1",
        "drainage_need": "surface",
        "limitations": [],
        "prerequisites": [],
        "blocked_actions": [],
        "provenance": {
            "method": "governed_multi_evidence_screening",
            "engineering_design": False,
            "requires_field_verification": True,
        },
        **overrides,
    }


@pytest.mark.parametrize(
    "need,required,full_capex",
    [
        ("none", False, 0),
        ("surface", True, 50000),
        ("subsurface", True, 50000),
        ("combined", True, 50000),
    ],
)
def test_drainage_screening_prices_allowance(need, required, full_capex):
    req = _request(expected_reclamation_assessment_id=None, expected_drainage_assessment_id="dap-a")
    effective, evidence = owner.bind_reclamation_drainage(
        req, _drainage_assessment(drainage_need=need)
    )
    assert effective.drainage_required is required
    assert owner.build_reclamation_economics(effective).scenarios[-1].capex == full_capex
    assert evidence["execution_authorized"] is False
    assert evidence["local_compliance_evaluated"] is False


@pytest.mark.parametrize(
    "override",
    [
        {"tenant_id": "tenant-b"},
        {"field_id": "pivot-b"},
        {"product_id": "dap-b"},
        {"geometry_hash": ""},
        {"assessment_version": ""},
        {"drainage_need": "monitor"},
        {"drainage_need": "none", "limitations": ["ksat_unknown"]},
        {"drainage_need": "none", "prerequisites": ["surveyed_elevation_model"]},
        {"drainage_need": "none", "blocked_actions": ["subsurface_drainage_design"]},
        {"limitations": None},
        {"provenance": {}},
        {
            "provenance": {
                "method": "unreviewed",
                "engineering_design": False,
                "requires_field_verification": True,
            }
        },
        {
            "provenance": {
                "method": "governed_multi_evidence_screening",
                "engineering_design": True,
                "requires_field_verification": True,
            }
        },
        {
            "provenance": {
                "method": "governed_multi_evidence_screening",
                "engineering_design": False,
                "requires_field_verification": False,
            }
        },
    ],
)
def test_drainage_rejects_unusable_or_foreign_evidence(override):
    req = _request(expected_drainage_assessment_id="dap-a")
    with pytest.raises(ValueError):
        owner.bind_reclamation_drainage(req, _drainage_assessment(**override))


def test_drainage_rejects_manual_override_and_missing_assessment():
    req = _request(expected_drainage_assessment_id="dap-a")
    with pytest.raises(ValueError):
        owner.bind_reclamation_drainage(req, None)
    with pytest.raises(ValueError):
        owner.bind_reclamation_drainage(
            _request(expected_drainage_assessment_id="dap-a", drainage_required=False),
            _drainage_assessment(),
        )


def _linked_assessment(drainage=None):
    from routers import p3_products as routes

    drainage = _drainage_assessment() if drainage is None else drainage
    reclamation = _assessment()
    reclamation["provenance"]["drainage_need_source"] = "stored_drainage_assessment"
    reclamation["provenance"]["drainage_assessment_product_id"] = drainage["product_id"]
    reclamation["provenance"]["drainage_assessment_snapshot_digest"] = routes._identity(
        {key: value for key, value in drainage.items() if key != "generated_at"}
    )
    return reclamation


def test_combined_owner_route_prices_both_sources_and_rejects_geometry_mismatch(monkeypatch):
    from fastapi import HTTPException
    from routers import p3_products as routes

    monkeypatch.setattr(routes.main, "_pool", object())
    monkeypatch.setattr(routes, "_scope", AsyncMock(return_value="tenant-a"))
    latest = AsyncMock(side_effect=[_linked_assessment(), _drainage_assessment()])
    save = AsyncMock()
    monkeypatch.setattr(routes.p3_store, "latest", latest)
    monkeypatch.setattr(routes.p3_store, "save", save)
    req = _request(expected_drainage_assessment_id="dap-a")
    asyncio.run(routes.economics("pivot-a", req, "token"))
    kwargs = save.await_args.kwargs
    assert kwargs["version"] == "reclamation-economics-owner-gypsum-drainage-v1"
    assert kwargs["payload"]["scenarios"][-1]["capex"] == 65000
    assert (
        kwargs["payload"]["provenance"]["gypsum_quantity_source"]["drainage_assessment_product_id"]
        == "dap-a"
    )
    assert kwargs["payload"]["provenance"]["drainage_quantity_source"][
        "assessment_content_digest"
    ] == routes._identity(_drainage_assessment())
    assert [call.kwargs["table"] for call in latest.await_args_list] == [
        "soil_reclamation_assessments",
        "soil_drainage_assessments",
    ]
    assert all(
        call.kwargs["tenant_id"] == "tenant-a" and call.kwargs["field_id"] == "pivot-a"
        for call in latest.await_args_list
    )
    save.reset_mock()
    # Keep the linked snapshot identical: only the geometry mismatch may reject it.
    other_geometry = _drainage_assessment(geometry_hash="geometry-b")
    latest.side_effect = [_linked_assessment(other_geometry), other_geometry]
    with pytest.raises(HTTPException) as exc:
        asyncio.run(routes.economics("pivot-a", req, "token"))
    assert exc.value.status_code == 409
    assert exc.value.detail == "reclamation and drainage assessment geometry mismatch"
    save.assert_not_awaited()


@pytest.mark.parametrize(
    "source,reference",
    [
        ("stored_drainage_assessment", "dap-old"),
        ("caller_asserted", "dap-a"),
        ("stored_drainage_assessment", None),
        (None, None),
    ],
)
def test_combined_owner_route_requires_same_assessment_chain(monkeypatch, source, reference):
    from unittest.mock import Mock

    from fastapi import HTTPException
    from routers import p3_products as routes

    reclamation = _linked_assessment()
    for key, value in (
        ("drainage_need_source", source),
        ("drainage_assessment_product_id", reference),
    ):
        if value is None:
            reclamation["provenance"].pop(key)
        else:
            reclamation["provenance"][key] = value
    monkeypatch.setattr(routes.main, "_pool", object())
    monkeypatch.setattr(routes, "_scope", AsyncMock(return_value="tenant-a"))
    latest = AsyncMock(side_effect=[reclamation, _drainage_assessment()])
    save = AsyncMock()
    calculate = Mock()
    monkeypatch.setattr(routes.p3_store, "latest", latest)
    monkeypatch.setattr(routes.p3_store, "save", save)
    monkeypatch.setattr(routes, "build_reclamation_economics", calculate)
    req = _request(expected_drainage_assessment_id="dap-a")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(routes.economics("pivot-a", req, "token"))
    assert exc.value.status_code == 409
    assert "re-run reclamation assessment" in exc.value.detail
    calculate.assert_not_called()
    save.assert_not_awaited()


@pytest.mark.parametrize("kind", ["changed", "missing", "wrong"])
def test_combined_owner_route_rejects_changed_or_unproven_snapshot(monkeypatch, kind):
    from unittest.mock import Mock

    from fastapi import HTTPException
    from routers import p3_products as routes

    drainage = _drainage_assessment()
    reclamation = _linked_assessment(drainage)
    if kind == "changed":
        drainage["limitations"] = ["new_evidence"]
    elif kind == "missing":
        reclamation["provenance"].pop("drainage_assessment_snapshot_digest")
    else:
        reclamation["provenance"]["drainage_assessment_snapshot_digest"] = "wrong"
    monkeypatch.setattr(routes.main, "_pool", object())
    monkeypatch.setattr(routes, "_scope", AsyncMock(return_value="tenant-a"))
    latest = AsyncMock(side_effect=[reclamation, drainage])
    save = AsyncMock()
    calculate = Mock()
    monkeypatch.setattr(routes.p3_store, "latest", latest)
    monkeypatch.setattr(routes.p3_store, "save", save)
    monkeypatch.setattr(routes, "build_reclamation_economics", calculate)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            routes.economics("pivot-a", _request(expected_drainage_assessment_id="dap-a"), "token")
        )
    assert exc.value.status_code == 409
    calculate.assert_not_called()
    save.assert_not_awaited()


def test_combined_owner_route_accepts_timestamp_only_replay(monkeypatch):
    from routers import p3_products as routes

    drainage = _drainage_assessment(generated_at="2026-12-08T00:00:00Z")
    reclamation = _linked_assessment(drainage)
    drainage["generated_at"] = "2026-12-09T00:00:00Z"
    monkeypatch.setattr(routes.main, "_pool", object())
    monkeypatch.setattr(routes, "_scope", AsyncMock(return_value="tenant-a"))
    monkeypatch.setattr(routes.p3_store, "latest", AsyncMock(side_effect=[reclamation, drainage]))
    save = AsyncMock()
    monkeypatch.setattr(routes.p3_store, "save", save)
    asyncio.run(
        routes.economics("pivot-a", _request(expected_drainage_assessment_id="dap-a"), "token")
    )
    saved = save.await_args.kwargs
    assert saved["payload"]["scenarios"][-1]["capex"] == 65000
    assert (
        saved["payload"]["provenance"]["gypsum_quantity_source"][
            "drainage_assessment_snapshot_digest"
        ]
        == reclamation["provenance"]["drainage_assessment_snapshot_digest"]
    )


@pytest.mark.parametrize(
    "kind",
    [
        "automatic",
        "stale",
        "changed",
        "missing",
        "missing_with_assumption",
        "manual_override",
        "other_tenant",
        "unresolved",
    ],
)
def test_gypsum_route_follows_owner_drainage_dependency(monkeypatch, kind):
    from unittest.mock import Mock

    from fastapi import HTTPException
    from routers import p3_products as routes

    drainage = _drainage_assessment()
    reclamation = _linked_assessment(drainage)
    req = _request()
    if kind == "stale":
        drainage["product_id"] = "dap-old"
    elif kind == "changed":
        drainage["drainage_need"] = "combined"
    elif kind == "missing":
        reclamation["provenance"].pop("drainage_assessment_product_id")
    elif kind == "missing_with_assumption":
        # Lab 1795-v3 R06: an explicit planning assumption does not replace the stored
        # drainage dependency the gypsum estimate names.
        reclamation["provenance"].pop("drainage_assessment_product_id")
        req = _request(drainage_required=False)
    elif kind == "manual_override":
        req = _request(drainage_required=False)
    elif kind == "other_tenant":
        drainage["tenant_id"] = "tenant-b"
    elif kind == "unresolved":
        drainage["drainage_need"] = "monitor"
    monkeypatch.setattr(routes.main, "_pool", object())
    monkeypatch.setattr(routes, "_scope", AsyncMock(return_value="tenant-a"))
    latest = AsyncMock(side_effect=[reclamation, drainage])
    save = AsyncMock()
    calculate = Mock(wraps=owner.build_reclamation_economics)
    monkeypatch.setattr(routes.p3_store, "latest", latest)
    monkeypatch.setattr(routes.p3_store, "save", save)
    monkeypatch.setattr(routes, "build_reclamation_economics", calculate)
    if kind != "automatic":
        with pytest.raises(HTTPException) as exc:
            asyncio.run(routes.economics("pivot-a", req, "token"))
        assert exc.value.status_code == 409
        calculate.assert_not_called()
        save.assert_not_awaited()
        return
    asyncio.run(routes.economics("pivot-a", req, "token"))
    assert latest.await_count == 2
    assert all(
        call.kwargs["tenant_id"] == "tenant-a" and call.kwargs["field_id"] == "pivot-a"
        for call in latest.await_args_list
    )
    assert calculate.call_args.args[0].drainage_required is True
    saved = save.await_args.kwargs
    assert saved["version"] == "reclamation-economics-owner-gypsum-drainage-v1"
    assert saved["payload"]["scenarios"][-1]["capex"] == 65000
    assert saved["payload"]["provenance"]["drainage_quantity_source"]["product_id"] == "dap-a"


@pytest.mark.parametrize(
    "kind,expected",
    [
        ("match", "matched_at_read"),
        ("drainage_stored_since", "changed"),
        ("changed", "changed"),
        ("other_id", "changed"),
        ("missing", "missing"),
        ("foreign", "unproven"),
        ("other_field", "unproven"),
        ("no_digest", "unproven"),
    ],
)
def test_economics_readback_reports_owner_snapshot_status(monkeypatch, kind, expected):
    from copy import deepcopy

    from routers import p3_products as routes

    current = _assessment()
    source = {
        "product_id": current["product_id"],
        "assessment_content_digest": routes._identity(current),
    }
    out = {"product_id": "eco-a", "provenance": {"gypsum_quantity_source": source}}
    if kind == "changed":
        current["provenance"]["gypsum_scenario"]["estimate"]["gypsum_t_per_ha"] = 3
    elif kind == "other_id":
        current["product_id"] = "rap-b"
    elif kind == "missing":
        current = None
    elif kind == "foreign":
        current["tenant_id"] = "tenant-b"
    elif kind == "other_field":
        current["field_id"] = "pivot-b"
    elif kind == "no_digest":
        source.pop("assessment_content_digest")
    original = deepcopy(out)
    monkeypatch.setattr(routes, "_current", AsyncMock(return_value=out))
    monkeypatch.setattr(routes, "_tenant", lambda: "tenant-a")
    pool = object()
    monkeypatch.setattr(routes.main, "_pool", pool)
    drainage = _drainage_assessment() if kind == "drainage_stored_since" else None
    latest = _stored(soil_reclamation_assessments=current, soil_drainage_assessments=drainage)
    monkeypatch.setattr(routes.p3_store, "latest", latest)
    save = AsyncMock()
    monkeypatch.setattr(routes.p3_store, "save", save)
    result = asyncio.run(routes.get_economics("pivot-a", "token"))
    assert result["provenance"]["owner_source_readback"] == {"gypsum_quantity_source": expected}
    assert (
        result["provenance"]["gypsum_quantity_source"]
        == original["provenance"]["gypsum_quantity_source"]
    )
    assert out == original
    save.assert_not_awaited()
    asked = ["soil_reclamation_assessments"] if kind != "no_digest" else []
    if kind in ("match", "drainage_stored_since"):  # only a source that still matches is asked on
        asked.append("soil_drainage_assessments")
    assert latest.await_args_list == [
        call(pool, table=table, tenant_id="tenant-a", field_id="pivot-a") for table in asked
    ]


def test_economics_readback_combined_sources_and_manual_compatibility(monkeypatch):
    from routers import p3_products as routes

    gypsum = _assessment()
    drainage = _drainage_assessment()
    out = {
        "provenance": {
            "gypsum_quantity_source": {
                "product_id": gypsum["product_id"],
                "assessment_content_digest": routes._identity(gypsum),
            },
            "drainage_quantity_source": {
                "product_id": drainage["product_id"],
                "assessment_content_digest": routes._identity(drainage),
            },
        },
    }
    drainage["drainage_need"] = "combined"
    current = AsyncMock(return_value=out)
    monkeypatch.setattr(routes, "_current", current)
    monkeypatch.setattr(routes, "_tenant", lambda: "tenant-a")
    monkeypatch.setattr(routes.main, "_pool", object())
    latest = AsyncMock(side_effect=[gypsum, drainage])
    monkeypatch.setattr(routes.p3_store, "latest", latest)
    result = asyncio.run(routes.get_economics("pivot-a", "token"))
    assert result["provenance"]["owner_source_readback"] == {
        "gypsum_quantity_source": "matched_at_read",
        "drainage_quantity_source": "changed",
    }
    for key, source in out["provenance"].items():
        assert result["provenance"][key] == source
    assert [call.kwargs["table"] for call in latest.await_args_list] == [
        "soil_reclamation_assessments",
        "soil_drainage_assessments",
    ]
    latest.reset_mock()
    manual = {"provenance": {"not_a_financial_guarantee": True}}
    current.return_value = manual
    assert asyncio.run(routes.get_economics("pivot-a", "token")) == manual
    latest.assert_not_awaited()


@pytest.mark.parametrize("kind", ["gypsum", "drainage", "combined"])
def test_owner_economics_timestamp_refresh_preserves_identity_and_readback(monkeypatch, kind):
    from copy import deepcopy

    from routers import p3_products as routes

    gypsum = _assessment()
    drainage = _drainage_assessment()
    for assessment in (gypsum, drainage):
        assessment["generated_at"] = "2026-12-08T00:00:00Z"
    if kind == "combined":
        gypsum = _linked_assessment(drainage)
        gypsum["generated_at"] = "2026-12-08T00:00:00Z"
    req = _request(
        expected_reclamation_assessment_id=None if kind == "drainage" else "rap-a",
        expected_drainage_assessment_id=None if kind == "gypsum" else "dap-a",
        **({"drainage_required": False} if kind == "gypsum" else {}),
    )
    assessments = {
        "soil_reclamation_assessments": gypsum,
        "soil_drainage_assessments": None if kind == "gypsum" else drainage,
    }

    async def latest(_pool, *, table, tenant_id, field_id):
        assert (tenant_id, field_id) == ("tenant-a", "pivot-a")
        return deepcopy(assessments[table])

    monkeypatch.setattr(routes.main, "_pool", object())
    monkeypatch.setattr(routes, "_scope", AsyncMock(return_value="tenant-a"))
    monkeypatch.setattr(routes, "_tenant", lambda: "tenant-a")
    monkeypatch.setattr(routes.p3_store, "latest", latest)
    save = AsyncMock(return_value={"saved": True})
    monkeypatch.setattr(routes.p3_store, "save", save)
    asyncio.run(routes.economics("pivot-a", req, "token"))
    first = deepcopy(save.await_args.kwargs)
    for assessment in (gypsum, drainage):
        assessment["generated_at"] = "2026-12-09T00:00:00Z"
    asyncio.run(routes.economics("pivot-a", req, "token"))
    second = save.await_args.kwargs
    assert second["identity_hash"] == first["identity_hash"]
    provenance = first["payload"]["provenance"]
    keys = [
        key for key in ("gypsum_quantity_source", "drainage_quantity_source") if key in provenance
    ]
    assert len(keys) == (2 if kind == "combined" else 1)
    for key in keys:
        assert provenance[key]["assessment_content_digest_scheme"] == "assessment-snapshot-v1"
        assert second["payload"]["provenance"][key] == provenance[key]
    monkeypatch.setattr(routes, "_current", AsyncMock(return_value=first["payload"]))
    result = asyncio.run(routes.get_economics("pivot-a", "token"))
    assert result["provenance"]["owner_source_readback"] == dict.fromkeys(keys, "matched_at_read")
    changed_key = "gypsum_quantity_source" if kind != "drainage" else "drainage_quantity_source"
    if kind != "drainage":
        gypsum["provenance"]["gypsum_scenario"]["estimate"]["gypsum_t_per_ha"] = 3
    else:
        drainage["drainage_need"] = "combined"
    result = asyncio.run(routes.get_economics("pivot-a", "token"))
    assert result["provenance"]["owner_source_readback"][changed_key] == "changed"


def test_readback_legacy_digest_is_strict_and_unknown_scheme_is_unproven(monkeypatch):
    from routers import p3_products as routes

    current = {**_assessment(), "generated_at": "2026-12-08T00:00:00Z"}
    source = {
        "product_id": current["product_id"],
        "assessment_content_digest": routes._identity(current),
    }
    out = {"provenance": {"gypsum_quantity_source": source}}
    monkeypatch.setattr(routes, "_current", AsyncMock(return_value=out))
    monkeypatch.setattr(routes, "_tenant", lambda: "tenant-a")
    monkeypatch.setattr(routes.main, "_pool", object())
    latest = _stored(soil_reclamation_assessments=current)
    monkeypatch.setattr(routes.p3_store, "latest", latest)
    assert asyncio.run(routes.get_economics("pivot-a", "token"))["provenance"][
        "owner_source_readback"
    ] == {"gypsum_quantity_source": "matched_at_read"}
    current["generated_at"] = "2026-12-09T00:00:00Z"
    assert asyncio.run(routes.get_economics("pivot-a", "token"))["provenance"][
        "owner_source_readback"
    ] == {"gypsum_quantity_source": "changed"}
    latest.reset_mock()
    source["assessment_content_digest_scheme"] = "unsupported"
    assert asyncio.run(routes.get_economics("pivot-a", "token"))["provenance"][
        "owner_source_readback"
    ] == {"gypsum_quantity_source": "unproven"}
    latest.assert_not_awaited()


@pytest.mark.parametrize("required", [None, False, True])
def test_owner_gypsum_requires_explicit_unverified_drainage_assumption(monkeypatch, required):
    from unittest.mock import Mock

    from fastapi import HTTPException
    from routers import p3_products as routes

    monkeypatch.setattr(routes.main, "_pool", object())
    monkeypatch.setattr(routes, "_scope", AsyncMock(return_value="tenant-a"))
    latest = _stored(soil_reclamation_assessments=_assessment())
    save = AsyncMock()
    calculate = Mock(wraps=owner.build_reclamation_economics)
    monkeypatch.setattr(routes.p3_store, "latest", latest)
    monkeypatch.setattr(routes.p3_store, "save", save)
    monkeypatch.setattr(routes, "build_reclamation_economics", calculate)
    if required is None:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(routes.economics("pivot-a", _request(), "token"))
        assert exc.value.status_code == 409
        assert "explicit planning assumption" in exc.value.detail
        calculate.assert_not_called()
        save.assert_not_awaited()
        return
    asyncio.run(routes.economics("pivot-a", _request(drainage_required=required), "token"))
    assert calculate.call_args.args[0].drainage_required is required
    product = save.await_args.kwargs["payload"]
    assert product["scenarios"][-1]["capex"] == (65000 if required else 15000)
    assert product["provenance"]["drainage_cost_basis"] == {
        "source": "caller_asserted",
        "drainage_required": required,
        "input_quality": "caller_supplied_unverified",
        "execution_authorized": False,
        "local_compliance_evaluated": False,
    }
    assert "drainage_quantity_source" not in product["provenance"]


@pytest.mark.parametrize("required", [None, False, True])
def test_the_callers_word_does_not_price_past_a_stored_drainage_assessment(monkeypatch, required):
    """The reclamation assessment was made on the caller's word, before the field had a drainage
    assessment. One is stored now, so the assessment is made again before it is priced."""
    from fastapi import HTTPException
    from routers import p3_products as routes

    monkeypatch.setattr(routes.main, "_pool", object())
    monkeypatch.setattr(routes, "_scope", AsyncMock(return_value="tenant-a"))
    save = AsyncMock()
    monkeypatch.setattr(routes.p3_store, "save", save)
    monkeypatch.setattr(
        routes.p3_store,
        "latest",
        _stored(
            soil_reclamation_assessments=_assessment(),
            soil_drainage_assessments=_drainage_assessment(),
        ),
    )
    said = {} if required is None else {"drainage_required": required}
    with pytest.raises(HTTPException) as exc:
        asyncio.run(routes.economics("pivot-a", _request(**said), "token"))
    assert exc.value.status_code == 409  # and not a request for an assumption it would refuse
    assert "re-run reclamation assessment" in exc.value.detail
    save.assert_not_awaited()
