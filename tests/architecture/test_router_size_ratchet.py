"""حجمُ ملفّات الراوترات — راتشِت يتقلّص ولا ينمو.

``ROUTER-SIZE-UNGUARDED-AFTER-MAIN-DECOMPOSITION-01`` (المراجعة البنيويّة 2026-09-13 §٢.٢).

**المقيس الذي أوجب هذا الحارس:** تفكيكُ ``main.py`` نجح شكلاً — ``p1_main_decomposition_guard``
يرفض أيَّ مُزخرِف مسارٍ فيه ويحدّ أسطرَه — **وانتقل الثقلُ إلى حيث لا قياس**:
``api/routers/`` صار ١٦٨ ملفّاً، وفيه ``fields.py`` **٤٬٢٤١** سطراً و``weather.py``
**٣٬٠٢٢**، وفي raster ``routers/fields.py`` ١٬٧١٢. حارسُ ``main.py`` يحدّ الملفَّ الذي
سُمّي له فقط، فالانحدارُ لم يتوقّف بل غيّر عنوانَه — وهو الصنفُ نفسُه المسجَّل في
``COVERAGE-MASKED-BY-A-NEIGHBOURING-GUARD-01``.

**القاعدة راتشِت لا حائط:** كلُّ راوترٍ فوق ``CEILING`` سطراً دَينٌ مُعلَن بعدد أسطره.
راوترٌ جديد يتجاوز السقف يسقط · نموُّ راوترٍ مُعلَن فوق أساسه يسقط · و**تقلُّصٌ لا يُخفَّض
معه الأساس يسقط أيضاً**. ولا يُقاس هنا «أيُّ تقسيمٍ صحيح» — الادّعاءُ أضيق: **لا ملفَّ
راوتر يكبر بعد اليوم.**

**حدُّ صدق:** الأسطرُ مقياسٌ خشن (تعليقٌ عربيٌّ مطوّل يُحتسَب كسطرِ منطق). اختير لأنّه ما
يفرضه حارسُ ``main.py`` نفسُه، فتتّسق القاعدةُ على الملفّين؛ والسقفُ ٨٠٠ يفصل الستّة
المُعلَنة عن ١٧٧ راوتراً تحته.

يُشغَّل في ``capability-governance.yml`` مع بقيّة حرّاس ``tests/architecture/``
(``ARCH-TESTS-UNLISTED-IN-CI-01``).
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
CEILING = 800

#: الأساسُ المُجمَّد — مقيسٌ على `9613db9a` بـ`wc -l`. **يُخفَّض عند التقسيم ولا يُرفَع.**
FROZEN_OVERSIZE: dict[str, int] = {
    # 4199 → 4191 (#1232): self-intersection explanation moved to gis_geometry_guard.
    # 4191 → 4187 (unified 2026-10-27): merge/split request models moved to api/field_models
    # while the area-conservation guard (G-AREA-1) landed in the router.
    # 4187 → 4176 (audit security batch) and → 4175 (audit remediation), both 2026-11-01: the
    # drift-risk and imagery refresh/process-date request models moved to api/field_models.
    # Merged: 4164. → 4163 (wave 2, 2026-11-09): activity event payload moved to
    # api.field_aggregate.activity_event_payload. → 4130 (2026-11-12): scouting-pin persistence
    # moved to api.scouting_pins (the route keeps a thin wrapper).
    # → 4075 (2026-11-12, satellite-field port): field-overlap lock/reject helpers moved to
    # api.field_models beside _significant_overlaps.
    # → 4051 (2026-11-13, v257 pin location source and photo): the pin route body moved to
    # api.scouting_pins.create_scouting_pin.
    # → 4047 (2026-11-13, v260): the pin photo moved out of the pin route (scout-ingest owns it).
    # → 4044 (2026-11-13, chain A merged with main 7ad892afa): main's own 3-line reduction
    # (4075 → 4072) applies on top of 4047.
    # → 4040 (2026-11-16, Wave 1 #1500): the yield path calls yield_heuristics (W1-08) and the
    # lifecycle features are built in one expression (Wave 0 #1498).
    # → 3886 (2026-11-16, W1-03): the legacy soil_lab_tests write bodies were frozen to a 410 Gone
    # pointing at /api/v1/lab/* (soil_lab_results is the single canonical store; routes kept).
    # → 3883 (PERF-03): the paged field list is read by api.field_models.read_field_list.
    # 3883 → 3874 (orphan remediation 2026-12-01): unconsumed private helpers removed.
    # 3872 → 3866: merge/split geometry validation moved to api.field_models.
    # 3864 → 3843 (farm scope): the event read of the field history, with its farm condition, moved
    # to api.field_context.read_field_history.
    # 3843 → 3842: verified harvest and scoped economics are projected by api.harvest_models.
    # 3842 → 3835: the season's sealed harvest is read by api.harvest_models.
    # 3835 → 3832: the newest ledger row is read by api.irrigation_state_guard.
    # 3832 → 3831: the season list asks about the farm once, in its own query.
    # 3831 → 3816: imagery backfill joins the other request schemas in api.field_models.
    "services/sahool-platform/api/routers/fields.py": 3816,
    # 3022 → 3013 (W1-22, 2026-11-16): the delegated-breaker state moved to weather_service_client
    # and the probe reuses _get_weather_sample_cached instead of a copy of it.
    # 3013 → 3004 (wave 3 #1587): G1 added its save gate here; the gate and the runtime smoke plan
    # (both pure) moved to api.weather_advice, more than offsetting it.
    # 3004 → 2994 (ARCH-02): the dynamic ``__import__("api.main")`` dependencies became plain
    # imports from api.platform_runtime.
    # 2994 → 2852 (orphan remediation 2026-12-01): the unused tile-interpolation helper removed.
    # 2852 → 2850: safe cache diagnostics and explicit cache ownership reuse compact blocks.
    # 2850 → 2822 (permissions carrier, 2026-12-23): the weather-plan task goes to its owner
    # through api.routers.tasks.
    # 2822 → 2783 (farm scope): the point-in-field check moved to api.weather_advice, beside the
    # other helpers of the two weather save routes.
    "services/sahool-platform/api/routers/weather.py": 2779,
    # 1712 → 1675 (#1135) → 1673: date/cloud aggregation moved to raster_available_dates.
    # 1673 → 1668 (unified 2026-10-27): pixel sampling moved to raster_field_runtime and
    # _authenticated_tenant to raster_security_context while the audit fixes landed here.
    # 1668 → 1662 (audit security batch 2026-11-01): T10 stored-geometry binding and the CDSE
    # job record moved to raster_field_runtime while the T10 ownership checks landed here.
    # 1662 → 1656 (R9 2026-11-02): blocking COG/DEM reads offloaded via raster_field_runtime.
    # → 1654 (2026-11-12, satellite-field port): tile asset revision/TileJSON version helpers
    # moved to raster_field_runtime.
    # 1654 → 1645 (2026-11-13, common valid mask): the time-series point builder moved to
    # raster_field_runtime._timeseries_point while the common_mask query flag landed here.
    # 1639 → 1711 → 1635 (2026-12-07): C2 (#1776, from #1747) grew the router past its ceiling
    # with the CDSE admission and NDVI revision checks; the optical index set, the backfill and
    # durable-CDSE admission, the timeline layer filter (raster_backfill_admission) and the tile
    # version decision (raster_field_runtime.tile_response_version) moved out.
    "services/raster-service/routers/fields.py": 1634,
    # 1029 → 1027 (audit security batch 2026-11-01): T6 request_digest consolidation.
    # 1027 → 996 (wave 2, 2026-11-08): budget/actual fetch moved to core.farm_operations_ledger
    # while the planned-vs-executed status filter landed here. 996 → 988 (2026-11-12): tenant-scope
    # lookups moved to core.farm_operations_ledger while the optional task link (v247) landed here.
    # → 986 (2026-11-16, Wave 1 #1500): the season summary query, the scope currency and the
    # per-currency budget totals moved to core.farm_operations_ledger.
    # 986 → 966 (wave 3 #1587): G6 added the flagged batch deduction here; the record request
    # models moved to api.api_models, more than offsetting it.
    # Budget and revenue totals are now resolved once at the request boundary.
    # 950 → 942 (DATA-03): ownership and scope-consistency checks moved to api.farm_ledger_amounts.
    # 942 → 930: validated revenue and posting arguments now live on their request models.
    # 930 → 929 (farm scope, ADR-0053): the two list filters share one rule in api.farm_scope.
    # 929 → 925: seasonal economic projection moved to api.farm_ledger_amounts.SeasonIncome.
    # 925 → 906: the summary's answer moved to core.farm_operations_ledger.summary_payload.
    # 906 → 900 (NUR): preview request models move beside InputRecordIn in api.api_models.
    "services/sahool-platform/api/routers/farm_operations_ledger.py": 900,
    # 920 → 917: shared authoritative-response validation lives with the decision client.
    # 917 → 912 (carrier of #1929): the dispatch-authorization proof, now bound to the caller's
    # tenant, uses that shared validation instead of an inline copy.
    # 907 → 901: tenant-bound verified-outcome and learning-attribution proof reuse.
    # 901 → 859 (permissions carrier, 2026-12-23): the signed approver and the specialist check
    # live beside the grants (api.routers.rbac); one helper maps "decision-service down" to 503.
    # 859 → 850 (water carrier, 2026-12-23): the execution request lives beside its water gate.
    # 850 → 829 (farm scope): storing the source of a manual irrigation plan, with its farm check,
    # moved to api.farm_scope.store_manual_source; (ADR-0058) the execute call beside the water it holds.
    # 829 → 788: model governance contracts moved to api.api_models, below the 800-line ceiling.
}


def _line_count(path: Path) -> int:
    # نفسُ دلالة `wc -l`: عددُ أسطر الملفّ كما يراه المراجِع.
    return path.read_bytes().count(b"\n")


def measure_oversize_routers(root: Path = ROOT, ceiling: int = CEILING) -> dict[str, int]:
    """كلُّ `services/**/routers/*.py` فوق السقف (نقيّة، قابلة للاختبار على شجرةٍ مصطنعة)."""
    found: dict[str, int] = {}
    base = root / "services"
    if not base.exists():
        return found
    for path in sorted(base.glob("*/**/routers/*.py")):
        if "__pycache__" in path.parts or path.name.startswith("test_"):
            continue
        n = _line_count(path)
        if n > ceiling:
            found[path.relative_to(root).as_posix()] = n
    return found


def test_no_router_grows_and_no_new_router_exceeds_the_ceiling():
    live = measure_oversize_routers()
    new_files = sorted(set(live) - set(FROZEN_OVERSIZE))
    grown = sorted(f for f in live if f in FROZEN_OVERSIZE and live[f] > FROZEN_OVERSIZE[f])
    assert not new_files, (
        f"ROUTER-SIZE-UNGUARDED-AFTER-MAIN-DECOMPOSITION-01: راوترٌ جديد فوق {CEILING} سطراً — "
        f"قسِّمه: {new_files}"
    )
    assert not grown, (
        "ROUTER-SIZE-UNGUARDED-AFTER-MAIN-DECOMPOSITION-01: راوترٌ مُعلَن كبر — "
        + ", ".join(f"{f}: {live[f]} > {FROZEN_OVERSIZE[f]}" for f in grown)
    )


def test_the_frozen_baseline_is_lowered_when_a_router_is_split():
    live = measure_oversize_routers()
    stale = sorted(f for f, cap in FROZEN_OVERSIZE.items() if live.get(f, 0) < cap)
    assert not stale, "الأساسُ يصف كوناً زال — خفِّضه: " + ", ".join(
        f"{f}: live={live.get(f, 0)} < frozen={FROZEN_OVERSIZE[f]}" for f in stale
    )


def test_the_detector_measures_only_routers_above_the_ceiling(tmp_path):
    """تكذيبٌ ذاتيّ على شجرةٍ مصطنعة."""
    r = tmp_path / "services" / "svc" / "api" / "routers"
    r.mkdir(parents=True)
    (r / "big.py").write_text("x = 1\n" * 12, encoding="utf-8")
    (r / "small.py").write_text("x = 1\n" * 3, encoding="utf-8")
    (tmp_path / "services" / "svc" / "api" / "not_a_router.py").write_text(
        "x = 1\n" * 50, encoding="utf-8"
    )
    assert measure_oversize_routers(tmp_path, ceiling=10) == {"services/svc/api/routers/big.py": 12}
