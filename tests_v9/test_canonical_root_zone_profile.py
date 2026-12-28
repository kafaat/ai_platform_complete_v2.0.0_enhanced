from datetime import UTC, datetime, timedelta

import pytest

pytestmark = pytest.mark.unit


def _hv(value, origin="measured", confidence=0.95):
    return {"value": value, "unit": "m3/m3", "origin": origin, "confidence": confidence}


def _soil(*, origin="measured", include_infiltration=True, depth_to=100):
    return {
        "profile_id": "shp-1",
        "tenant_id": "tenant-1",
        "field_id": "fld-1",
        "generated_at": datetime.now(UTC).isoformat(),
        "executable": True,
        "source_soil_profile_hash": "soil-hash-1",
        "layers": [
            {
                "depth_from_cm": 0,
                "depth_to_cm": depth_to,
                "field_capacity": _hv(0.30, origin),
                "wilting_point": _hv(0.12, origin),
                "coarse_fragments": {
                    "value": 10,
                    "unit": "%",
                    "origin": "measured",
                    "confidence": 0.9,
                },
                "infiltration": {
                    "value": 12,
                    "unit": "mm/h",
                    "origin": "measured",
                    "confidence": 0.9,
                }
                if include_infiltration
                else None,
                "ksat": {"value": 20, "unit": "mm/h", "origin": "measured", "confidence": 0.9},
            }
        ],
    }


def _policy():
    return {
        "policy_id": "11111111-1111-1111-1111-111111111111",
        "initial_depth_m": 0.2,
        "maximum_depth_m": 1.0,
        "effective_fraction": 0.8,
        "policy_version": "maize-roots.v1",
        "evidence_ids": ["evidence-1"],
    }


def test_build_profile_integrates_layers_to_current_root_depth():
    from api.canonical_root_zone_profile import build_canonical_root_zone_profile

    out = build_canonical_root_zone_profile(
        tenant_id="tenant-1",
        field_id="fld-1",
        season_id="sea-1",
        crop="maize",
        phenology_progress=0.5,
        raw_fraction=0.5,
        root_policy=_policy(),
        soil_profile=_soil(),
    )
    # Root depth = 0.2 + (1.0-0.2)*0.5 = 0.6 m.
    assert out.root_depth_m == 0.6
    # AWC = (0.30-0.12)*(1-0.10)=0.162; TAW=1000*0.162*0.6=97.2 mm.
    assert out.taw_mm == pytest.approx(97.2)
    assert out.raw_mm == pytest.approx(48.6)
    assert out.root_zone_refill_cap_mm == pytest.approx(48.6)
    assert out.root_zone_refill_cap_mm == pytest.approx(out.raw_mm)
    assert out.evidence["root_zone_refill_cap_semantics"] == ("readily_available_water_refill_cap")
    assert out.operational_eligible is True
    assert out.quality_status == "verified"
    assert len(out.profile_digest) == 64


def test_profile_blocks_when_layers_do_not_cover_root_depth():
    from api.canonical_root_zone_profile import build_canonical_root_zone_profile

    out = build_canonical_root_zone_profile(
        tenant_id="tenant-1",
        field_id="fld-1",
        season_id="sea-1",
        crop="maize",
        phenology_progress=1.0,
        raw_fraction=0.5,
        root_policy=_policy(),
        soil_profile=_soil(depth_to=50),
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "soil_profile_does_not_cover_root_depth"


def test_profile_degrades_pedotransfer_or_missing_infiltration():
    from api.canonical_root_zone_profile import build_canonical_root_zone_profile

    out = build_canonical_root_zone_profile(
        tenant_id="tenant-1",
        field_id="fld-1",
        season_id="sea-1",
        crop="maize",
        phenology_progress=0.5,
        raw_fraction=0.5,
        root_policy=_policy(),
        soil_profile=_soil(origin="pedotransfer", include_infiltration=False),
    )
    assert out.operational_eligible is False
    assert out.quality_status == "degraded"
    assert "field infiltration measurement missing" in out.limitations
    assert "field capacity or wilting point includes pedotransfer evidence" in out.limitations


def test_profile_blocks_without_validated_root_policy():
    from api.canonical_root_zone_profile import build_canonical_root_zone_profile

    policy = _policy()
    policy["policy_version"] = None
    out = build_canonical_root_zone_profile(
        tenant_id="tenant-1",
        field_id="fld-1",
        season_id="sea-1",
        crop="maize",
        phenology_progress=0.5,
        raw_fraction=0.5,
        root_policy=policy,
        soil_profile=_soil(),
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "validated_root_policy_and_phenology_required"


def test_profile_degrades_when_stale():
    from api.canonical_root_zone_profile import build_canonical_root_zone_profile

    soil = _soil()
    soil["generated_at"] = (datetime.now(UTC) - timedelta(days=800)).isoformat()
    out = build_canonical_root_zone_profile(
        tenant_id="tenant-1",
        field_id="fld-1",
        season_id="sea-1",
        crop="maize",
        phenology_progress=0.5,
        raw_fraction=0.5,
        root_policy=_policy(),
        soil_profile=soil,
    )
    assert out.operational_eligible is False
    assert "soil hydraulic profile is stale" in out.limitations


@pytest.mark.parametrize("ahead_s, in_future", [(240, False), (900, True)])
def test_a_clock_a_little_ahead_is_not_a_profile_from_the_future(ahead_s, in_future):
    soil = _soil()
    soil["generated_at"] = (datetime.now(UTC) + timedelta(seconds=ahead_s)).isoformat()
    out = _build(soil)
    assert ("soil hydraulic profile timestamp in future" in out.limitations) is in_future
    assert out.operational_eligible is not in_future


def test_persist_uses_digest_idempotency():
    import asyncio

    from api.canonical_root_zone_profile import (
        build_canonical_root_zone_profile,
        persist_canonical_root_zone_profile,
    )

    out = build_canonical_root_zone_profile(
        tenant_id="11111111-1111-1111-1111-111111111111",
        field_id="fld-1",
        season_id="sea-1",
        crop="maize",
        phenology_progress=0.5,
        raw_fraction=0.5,
        root_policy=_policy(),
        soil_profile=_soil(),
    )

    class Conn:
        def __init__(self):
            self.calls = []

        async def execute(self, sql, *args):
            self.calls.append((sql, args))

    conn = Conn()
    asyncio.run(persist_canonical_root_zone_profile(conn, out))
    assert len(conn.calls) == 1
    sql, args = conn.calls[0]
    assert "ON CONFLICT(tenant_id,field_id,season_id,profile_digest) DO NOTHING" in sql
    assert args[0].startswith("rzp_")
    assert args[-2] == out.profile_digest
    persisted_payload = __import__("json").loads(args[-1])
    assert persisted_payload["root_zone_refill_cap_mm"] == pytest.approx(48.6)


# --- W-WATER-01: the root zone must be tiled by layers exactly once ----------
#
# Root depth at phenology 0.5 with _policy() is 0.6 m. With FC 0.30, WP 0.12 and
# 10 % coarse fragments every layer has AWC 0.162, so the only correct TAW for a
# fully covered 60 cm root zone is 97.2 mm, however the layers are split.


def _layered_soil(bounds):
    soil = _soil()
    template = soil["layers"][0]
    soil["layers"] = [
        {**template, "depth_from_cm": top, "depth_to_cm": bottom} for top, bottom in bounds
    ]
    return soil


def _build(soil, phenology_progress=0.5):
    from api.canonical_root_zone_profile import build_canonical_root_zone_profile

    return build_canonical_root_zone_profile(
        tenant_id="tenant-1",
        field_id="fld-1",
        season_id="sea-1",
        crop="maize",
        phenology_progress=phenology_progress,
        raw_fraction=0.5,
        root_policy=_policy(),
        soil_profile=soil,
    )


@pytest.mark.parametrize(
    "bounds",
    [
        [(0, 60)],
        [(0, 30), (30, 60)],
        [(0, 10), (10, 25), (25, 60)],
        [(30, 60), (0, 30)],  # input order must not matter
        [(0, 30), (30, 100)],  # deepest layer extends below the root zone
        [(0, 60), (50, 100)],  # overlap entirely below the current root zone
    ],
)
def test_resplitting_a_contiguous_profile_does_not_change_taw(bounds):
    out = _build(_layered_soil(bounds))
    assert out.taw_mm == pytest.approx(97.2)
    assert out.raw_mm == pytest.approx(48.6)
    assert out.operational_eligible is True
    assert sum(c["included_depth_cm"] for c in out.layer_contributions) == pytest.approx(60.0)


@pytest.mark.parametrize(
    "bounds",
    [
        [(0, 50), (20, 60)],  # was TAW 145.8 mm (+50 %), operational/verified
        [(0, 30), (20, 50)],  # overlap masked the uncovered 50-60 cm; was 97.2 mm
        [(0, 30), (0, 60)],
        [(0, 30), (0, 30), (30, 60)],
    ],
)
def test_overlapping_layers_in_root_zone_block_instead_of_double_counting(bounds):
    out = _build(_layered_soil(bounds))
    assert isinstance(out, dict), f"overlapping layers {bounds} produced a profile"
    assert out == {"status": "blocked", "reason": "soil_layers_overlap_in_root_zone"}


def test_float_noise_in_root_depth_does_not_turn_a_deeper_overlap_into_a_block():
    # 0.2 + 0.8 * 0.4375 = 0.55 m, and 0.55 * 100.0 == 55.00000000000001 cm: the
    # 0-55 layer leaves ~1e-14 cm "remaining", which must not pull the deeper
    # (already irrelevant) 50-100 layer into the tiling check.
    out = _build(_layered_soil([(0, 55), (50, 100)]), phenology_progress=0.4375)
    assert out.root_depth_m == 0.55
    assert out.taw_mm == pytest.approx(10 * 55 * 0.162)
    assert out.operational_eligible is True


@pytest.mark.parametrize(
    "bounds",
    [
        [(0, 20), (30, 100)],
        [(10, 100)],  # profile does not start at the surface
    ],
)
def test_depth_gap_in_root_zone_blocks(bounds):
    out = _build(_layered_soil(bounds))
    assert out == {"status": "blocked", "reason": "soil_profile_depth_gap_in_root_zone"}


def test_overlap_through_real_soil_producer_chain_blocks():
    """compose_snapshot -> build_hydraulic_profile -> root zone, as the served path does."""
    import importlib.util
    from pathlib import Path

    soil_dir = Path(__file__).resolve().parents[1] / "services" / "soil-service"

    def _load(name):
        spec = importlib.util.spec_from_file_location(f"_wwater01_{name}", soil_dir / f"{name}.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    composer = _load("profile_composer")
    products = _load("p1_products")
    now = datetime.now(UTC)

    def chain(bounds):
        rows = []
        for i, (top, bottom) in enumerate(bounds):
            for prop, value, unit in (
                ("field_capacity", 0.30, "m3/m3"),
                ("wilting_point", 0.12, "m3/m3"),
                ("coarse_fragments", 10, "%"),
                ("infiltration", 12, "mm/h"),
                ("ksat", 20, "mm/h"),
            ):
                rows.append(
                    {
                        "observation_id": f"obs-{i}-{prop}",
                        "tenant_id": "tenant-1",
                        "field_id": "fld-1",
                        "property": prop,
                        "value_json": value,
                        "unit": unit,
                        "depth_from_cm": top,
                        "depth_to_cm": bottom,
                        "source_type": "laboratory",
                        "source_id": f"lab-{i}-{prop}",
                        "quality_status": "accepted",
                        "confidence": 0.95,
                        "observed_at": now,
                        "received_at": now,
                        "provenance": {},
                        "quality_flags": [],
                    }
                )
        snapshot = composer.compose_snapshot(
            tenant_id="tenant-1", field_id="fld-1", observations=rows, now=now
        )
        hydraulic = products.build_hydraulic_profile(snapshot)
        return _build(hydraulic.model_dump(mode="json"))

    contiguous = chain([(0, 30), (30, 60)])
    assert contiguous.taw_mm == pytest.approx(97.2)
    assert contiguous.operational_eligible is True
    assert chain([(0, 50), (20, 60)]) == {
        "status": "blocked",
        "reason": "soil_layers_overlap_in_root_zone",
    }
