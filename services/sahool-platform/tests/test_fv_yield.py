"""Offline, synthetic evidence only."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from subprocess import run
from sys import executable

import pytest
from core.yield_map_processing import process_yield_records

from scripts.ops.fv_yield_preview import LoadManifest, Scope, Snapshot, main, preview, source_digest

pytestmark = pytest.mark.unit
SCOPE = dict(
    tenant_id="t",
    farm_id="farm",
    field_id="f",
    season_id="s",
    crop="wheat",
    boundary_revision="r1",
    currency="YER",
)
EXPECTED = Scope(**SCOPE)


def _data():
    obj = dict(
        scope=SCOPE,
        standard_moisture_pct=10,
        price_per_tonne=300,
        price_ref="market",
        passes=[],
        tickets=[],
    )
    for i, (machine, zone, treatment, area) in enumerate(
        [("A", "north", "control", 1), ("B", "south", "T", 2), ("A", "north", "control", 1)]
    ):
        p = dict(
            scope=SCOPE.copy(),
            combine_id=machine,
            zone_id=zone,
            pass_id=f"P{i}",
            cultivar="wheat1",
            treatment=treatment,
            application_ref=f"receipt{i}",
            area_ha=area,
            water_m3=2000 * area,
            meter_allocation_ref=f"meter{i}",
            variable_cost=100 * area,
            cost_allocation_ref=f"ledger{i}",
            source_format="csv",
            payload=f"longitude,latitude,yield_kg_ha,moisture_pct\n{44 + i / 100},15,4500,20\n",
        )
        obj["passes"].append(p)
    digest = source_digest(Snapshot.model_validate(obj))
    for machine, weight in (("A", 7200), ("B", 9000)):
        obj["tickets"].append(
            dict(
                scope=SCOPE.copy(),
                ticket_id=machine,
                scale_id="weighbridge",
                scale_calibration_ref="cert",
                combine_id=machine,
                gross_kg=weight + 1000,
                tare_kg=1000,
                moisture_pct=10,
                source_digest=digest,
            )
        )
    return obj


def _report(obj, **kwargs):
    return preview(Snapshot.model_validate(obj), expected_scope=EXPECTED, **kwargs)


def _reconcile(obj):
    for ticket in obj["tickets"]:
        ticket["source_digest"] = source_digest(Snapshot.model_validate(obj))


def test_two_combines_and_exact_conservation():
    data = _data()
    original = deepcopy(data)
    report = _report(data)
    assert original == data
    assert report["combine_factors"] == pytest.approx({"A": 0.9, "B": 1.125})
    assert report["field"]["adjusted_kg"] == pytest.approx(16200)
    assert report["field"]["yield_kg_ha"] == pytest.approx(4050)
    assert report["field"]["kg_per_m3"] == pytest.approx(2.025)
    for group in report["groups"].values():
        assert sum(row["adjusted_kg"] for row in group.values()) == pytest.approx(16200)
    assert report["groups"]["treatment"]["T"]["margin_delta_vs_control_per_ha"] == pytest.approx(
        270
    )
    assert report["groups"]["zone_id"]["north"]["pass_ids"] == ["P0", "P2"]
    assert report["passes"]["P1"]["application_ref"] == "receipt1"


def test_ticket_and_source_changes():
    data = _data()
    previous = _report(data)["report_digest"]
    assert _report(data, previous_report_digest=previous)["previous_invalidated"] is False
    data["tickets"][0]["gross_kg"] += 250
    assert _report(data, previous_report_digest=previous)["previous_invalidated"] is True
    data["passes"][1]["payload"] = data["passes"][1]["payload"].replace("4500", "3900")
    with pytest.raises(ValueError, match="stale"):
        _report(data)
    _reconcile(data)
    assert _report(data, previous_report_digest=previous)["previous_invalidated"] is True


def test_geojson_missing_coverage():
    data = _data()
    data["passes"][0].update(
        source_format="geojson",
        payload={
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [44, 15]},
                    "properties": {"moisture_pct": 20, "yield_kg_ha": 4500},
                }
            ],
        },
        variable_cost=None,
        cost_allocation_ref=None,
        water_m3=None,
        meter_allocation_ref=None,
    )
    _reconcile(data)
    result = _report(data)
    assert result["field"]["estimated_margin_per_ha"] is None
    assert result["field"]["kg_per_m3"] is None
    assert result["groups"]["treatment"]["T"]["margin_delta_vs_control_per_ha"] is None
    assert result["groups"]["zone_id"]["south"]["kg_per_m3"] == pytest.approx(2.25)


@pytest.mark.parametrize("key", list(SCOPE))
@pytest.mark.parametrize("table", ["passes", "tickets"])
def test_scoped_records(key, table):
    data = _data()
    data[table][0]["scope"][key] = "USD"
    with pytest.raises(ValueError, match="scope mismatch"):
        _report(data)


@pytest.mark.parametrize(
    "key", ["pass_id", "meter_allocation_ref", "cost_allocation_ref", "ticket_id"]
)
def test_no_double_count(key):
    data = _data()
    rows = data["tickets"] if key == "ticket_id" else data["passes"]
    rows[1][key] = rows[0][key]
    with pytest.raises(ValueError, match="duplicate"):
        _report(data)


@pytest.mark.parametrize(
    "patch",
    [
        {"tare_kg": 9000},
        {"gross_kg": True},
        {"moisture_pct": 100},
        {"moisture_pct": float("nan")},
        {"combine_id": "C"},
    ],
)
def test_bad_tickets(patch):
    data = _data()
    data["tickets"][0].update(patch)
    with pytest.raises(ValueError):
        _report(data)


def test_missing_ticket_and_duplicate_points():
    data = _data()
    data["tickets"].pop()
    with pytest.raises(ValueError, match="coverage"):
        _report(data)
    data = _data()
    data["passes"][1]["payload"] = data["passes"][0]["payload"]
    _reconcile(data)
    with pytest.raises(ValueError, match="overlapping"):
        _report(data)


def test_zero_is_visible_in_qc():
    raw = [dict(yield_kg_ha=i, longitude=44, latitude=15, moisture_pct=14) for i in [0, None, 4000]]
    result = process_yield_records(source_sha256="b" * 64, rows=raw, standard_moisture_pct=14)
    assert result.accepted_record_count == 1
    assert "zero_yield_excluded_requires_review:1" in result.limitations
    assert "invalid_yield_or_location_excluded:1" in result.limitations


def test_cli(tmp_path):
    cli = Path(__file__).resolve().parents[3] / "scripts/ops/fv_yield_preview.py"
    snap = tmp_path / "snapshot.json"
    auth = tmp_path / "scope.json"
    data = _data()
    snap.write_text(json.dumps(data))
    auth.write_text(json.dumps(SCOPE))
    cmd = [executable, "-B", str(cli), str(snap), "--scope", str(auth)]
    digest = run([*cmd, "--fingerprint"], capture_output=True, check=True)
    assert json.loads(digest.stdout)["source_digest"] == data["tickets"][0]["source_digest"]
    assert json.loads(run(cmd, capture_output=True, check=True).stdout) == _report(data)
    auth.write_text(json.dumps(dict(SCOPE, tenant_id="another")))
    refusal = run(cmd, capture_output=True, check=False)
    assert refusal.returncode == 2 and not refusal.stdout


@pytest.mark.parametrize(
    "column", ["field_id", "combine_id", "tenant_id", "zone_id", "yield_kg_ha"]
)
def test_conflicting_input_column(column):
    data = _data()
    data["passes"][0]["payload"] = (
        f"longitude,latitude,yield_kg_ha,moisture_pct,{column}\n44,15,4500,20,other\n"
    )
    _reconcile(data)
    with pytest.raises(ValueError, match="contradicts|duplicate"):
        _report(data)


def _register(data):
    return dict(
        scope=deepcopy(SCOPE),
        source_digest=data["tickets"][0]["source_digest"],
        revision="dispatch-1",
        field_variable_cost=400,
        loads=[
            dict(
                load_id="cart-" + machine,
                ticket_id=machine,
                combine_id=machine,
                scale_id="weighbridge",
                scale_calibration_ref="cert",
                net_kg=weight,
                moisture_pct=10,
            )
            for machine, weight in (("A", 7200), ("B", 9000))
        ],
    )


def test_load_receipt_and_invalidation():
    data = _data()
    obj = _register(data)
    report = _report(data, manifest=LoadManifest.model_validate(obj))
    assert report["load_reconciliation"]["load_tickets"] == {"cart-A": "A", "cart-B": "B"}
    assert report["field"]["estimated_margin_per_ha"] == pytest.approx(1115)
    previous = report["report_digest"]
    obj["revision"] = "dispatch-2"
    assert _report(
        data, manifest=LoadManifest.model_validate(obj), previous_report_digest=previous
    )["previous_invalidated"]
    assert _report(data, previous_report_digest=previous)["previous_invalidated"]


@pytest.mark.parametrize(
    "key,value",
    [
        ("combine_id", "B"),
        ("scale_id", "other"),
        ("scale_calibration_ref", "expired"),
        ("moisture_pct", 11),
        ("net_kg", 7201),
        ("ticket_id", "unlisted"),
        ("ticket_id", "B"),
        ("load_id", "cart-B"),
    ],
)
def test_load_register_mismatch(key, value):
    data = _data()
    obj = _register(data)
    obj["loads"][0][key] = value
    with pytest.raises(ValueError, match="manifest"):
        _report(data, manifest=LoadManifest.model_validate(obj))


def test_register_coverage_at_load_level_even_when_combines_are_complete():
    data = _data()
    obj = _register(data)
    extra = dict(obj["loads"][0], ticket_id="A2", load_id="cart-A2")
    obj["loads"].append(extra)
    with pytest.raises(ValueError, match="manifest coverage"):
        _report(data, manifest=LoadManifest.model_validate(obj))
    data["tickets"].append(dict(data["tickets"][0], ticket_id="A2"))
    assert _report(data, manifest=LoadManifest.model_validate(obj))["field"][
        "adjusted_kg"
    ] == pytest.approx(23400)
    obj["loads"].pop()
    with pytest.raises(ValueError, match="manifest coverage"):
        _report(data, manifest=LoadManifest.model_validate(obj))


def test_register_scope_source_and_field_cost():
    data = _data()
    obj = _register(data)
    for patch in (
        dict(scope=dict(SCOPE, tenant_id="other")),
        dict(source_digest="0" * 64),
        dict(field_variable_cost=500),
    ):
        with pytest.raises(ValueError, match="manifest"):
            _report(data, manifest=LoadManifest.model_validate({**obj, **patch}))
    data["passes"][1].update(variable_cost=None, cost_allocation_ref=None)
    _reconcile(data)
    obj = _register(data)
    with pytest.raises(ValueError, match="field cost"):
        _report(data, manifest=LoadManifest.model_validate(obj))


def test_manifest_cli_withholds_all_margins_without_total(tmp_path, capsys):
    data = _data()
    obj = _register(data)
    obj.pop("field_variable_cost")
    files = [tmp_path / p for p in ("snapshot", "scope", "manifest")]
    for item, path in zip((data, SCOPE, obj), files, strict=True):
        path.write_text(json.dumps(item))
    argv = [str(files[0]), "--scope", str(files[1]), "--manifest", str(files[2])]
    main(argv)
    report = json.loads(capsys.readouterr().out)
    assert report["field"]["adjusted_kg"] == pytest.approx(16200)
    assert report["field"]["estimated_margin_per_ha"] is None
    assert all(r["estimated_margin_per_ha"] is None for r in report["passes"].values())
    assert all(
        r["estimated_margin_per_ha"] is None
        for group in report["groups"].values()
        for r in group.values()
    )
    assert report["groups"]["treatment"]["T"]["margin_delta_vs_control_per_ha"] is None
    files[2].write_text(json.dumps(dict(obj, field_variable_cost=1)))
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2 and not capsys.readouterr().out


def test_post_validation_replays_cannot_inflate_mass():
    data = _data()
    manifest = LoadManifest.model_validate(_register(data))
    snapshot = Snapshot.model_validate(data)
    snapshot.tickets.append(snapshot.tickets[0])
    with pytest.raises(ValueError, match="duplicate ticket_id"):
        preview(snapshot, expected_scope=EXPECTED, manifest=manifest)
    snapshot.tickets.pop()
    manifest.loads.append(manifest.loads[0])
    with pytest.raises(ValueError, match="duplicate manifest"):
        preview(snapshot, expected_scope=EXPECTED, manifest=manifest)
