import ast
import re
import sqlite3
from contextlib import closing
from datetime import date
from pathlib import Path

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
ROUTER = ROOT / "services" / "sahool-platform" / "api" / "routers" / "field_ai_context.py"
MIGRATION = ROOT / "migrations" / "v127_evidence_context_hardening.sql"


def _src() -> str:
    return ROUTER.read_text(encoding="utf-8")


def test_v49_5_events_query_is_explicitly_tenant_scoped():
    src = _src()
    assert "async def _optional_events(" in src
    assert "tenant_id: str" in src
    assert "await context_reads.read_ai_context_events(" in src
    assert "WHERE tenant_id = $2::uuid" in _events_query()
    assert (
        "operations, warn = await _optional_events(conn, field_id, str(user.tenant_id), 300)" in src
    )


def _events_query() -> str:
    reads = (ROOT / "services/sahool-platform/api/field_context.py").read_text(encoding="utf-8")
    reader = next(
        node
        for node in ast.parse(reads).body
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "read_ai_context_events"
    )
    return next(
        node.value
        for node in ast.walk(reader)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "FROM events" in node.value
    )


def test_v49_5_ai_context_has_redaction_and_budget_controls():
    src = _src()
    compaction = (ROUTER.parent.parent / "field_context.py").read_text(encoding="utf-8")
    assert "apply_final_context_budget(" in src
    assert "redact_context" in src
    for control in (
        "_REDACT_KEYS",
        "_CONTEXT_MAX_BYTES",
        "CONTEXT_MAX_ITEMS",
        "context_budget",
        "omitted_by_budget",
    ):
        assert control in compaction


def test_v49_5_ai_context_has_freshness_and_provenance_cards():
    src = _src()
    assert "_freshness_score" in src
    assert "_source_provenance" in src
    assert "evidence_freshness_score" in src
    assert "evidence_provenance" in src
    # The record the blocks share moved out of the router (router size ceiling).
    shared = (ROUTER.parents[1] / "field_context.py").read_text(encoding="utf-8")
    assert '"source": source' in shared and '"confidence": confidence' in shared


def test_v49_5_recommendation_outcome_rls_migration_contract():
    sql = MIGRATION.read_text(encoding="utf-8")
    assert "recommendation_outcomes" in sql
    assert "WITH CHECK" in sql
    assert "tenant_id IS NOT NULL" in sql
    assert "predicted_yield_t_ha IS NULL OR predicted_yield_t_ha >= 0" in sql
    assert "actual_yield_t_ha IS NULL OR actual_yield_t_ha >= 0" in sql


def test_advisor_context_keeps_real_events_before_applying_the_limit():
    # Adapt placeholders and the UUID cast so SQLite can execute the actual SELECT.
    query = re.sub(r"\$(\d+)(?:::uuid)?", r"?\1", _events_query())
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute(
            "CREATE TABLE events (event_id TEXT, event_type TEXT, payload TEXT, actor_id TEXT,"
            " occurred_at INTEGER, tenant_id TEXT, entity_id TEXT)"
        )
        events = [
            ("create", "FIELD_CREATED", "{}", None, 1, "tenant", "field"),
            (
                "boundary",
                "FIELD_GEOMETRY_CHANGED",
                '{"field_id":"field"}',
                None,
                2,
                "tenant",
                "boundary",
            ),
            ("other", "FIELD_CREATED", "{}", None, 3, "other-tenant", "field"),
            ("anomaly", "ai.anomaly.detected", "{}", None, 4, "tenant", "field"),
            ("review", "ai.suggestion.reviewed", "{}", None, 5, "tenant", "field"),
            *(
                (f"answer-{i}", "ai.suggestion.generated", "{}", None, i + 6, "tenant", "field")
                for i in range(125)
            ),
        ]
        db.executemany("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?)", events)
        rows = db.execute(query, ("field", "tenant", 120)).fetchall()
        assert [row[0] for row in rows] == ["review", "anomaly", "boundary", "create"]
        assert db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == len(events)


@pytest.mark.asyncio
@pytest.mark.parametrize("unread", ["all", "one", "none"])
async def test_images_that_could_not_be_read_are_not_told_as_no_images(monkeypatch, unread):
    """The raster service is down, answers for some indices only, or answers that there are none."""
    monkeypatch.syspath_prepend(str(ROOT / "services/sahool-platform"))
    from api import field_context
    from api.routers import field_ai_context

    from services.ai_agronomist import ai_evidence_runtime as advisor

    failing = {"all": {"truecolor", "ndvi", "ndmi", "ndre", "msavi", "reci"}, "one": {"ndmi"}}
    failing = failing.get(unread, set())

    async def dates(_field_id, *, tenant_id, index, limit):
        if index in failing:
            raise ConnectionError("X-Agent-Token CANARY")
        return {"dates": []}

    async def grid(*_args, **_kw):
        if failing:
            raise ConnectionError("X-Agent-Token CANARY")
        raise HTTPException(424, "X-Agent-Token CANARY")

    monkeypatch.setattr(field_ai_context, "get_available_dates", dates)
    monkeypatch.setattr(field_ai_context, "get_indicator_grid", grid)
    timeline, warning = await field_ai_context._optional_imagery_timeline("field", "tenant", 730)
    count = None if unread == "all" else 0
    assert (timeline["total_dates"], timeline["unique_scene_dates"]) == (count, count)
    assert timeline["available"] is False
    assert timeline["unread_indicators"] == sorted(failing)
    (source,) = timeline["provenance"]
    assert source["status"] == ("unavailable" if failing else "empty")
    assert source["total"] == count
    assert "CANARY" not in warning
    assert ("ndvi_grid: no_image_or_unread" in warning) is not bool(failing)

    absent = field_ai_context._no_scene_in_window(timeline)
    assert absent is (None if failing else True)
    assert field_ai_context._no_scene_in_window(timeline | {"total_dates": 1}) is False

    slim = field_context._context_slim_block("imagery_timeline", dict(timeline))
    assert slim["unread_indicators"] == timeline["unread_indicators"]
    pack = {"field_id": "field", "days": 730, "imagery_timeline": timeline}
    summary = field_context.summarize_field_context_ar(pack)
    readiness = {"imagery_history_absent": absent}
    told = "\n".join(
        advisor._ai_context_memory_lines({"imagery_timeline": timeline, "readiness": readiness})
    )
    assert ("شغّل backfill" in told) is (unread == "none")
    for text in (summary, told):
        assert ("تعذّرت قراء" in text) is bool(failing)
        assert ("بلا صور" in text) is (unread == "all")
        assert "None" not in text
    assert ("0 تاريخ التقاط فريد" in told) is (unread != "all")
    assert ("ndmi=0" in told) is (unread == "none")


@pytest.mark.asyncio
async def test_imagery_card_counts_unique_scenes_from_the_context_producer(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "services/sahool-platform"))
    from api.routers import field_ai_context

    from services.ai_agronomist.ai_evidence_runtime import _evidence_sources

    async def dates(_field_id, *, tenant_id, index, limit):
        return {
            "dates": [{"date": date.today().isoformat()}]
            if index in {"ndvi", "ndre", "ndmi"}
            else []
        }

    async def grid(_field_id, _tenant_id):
        return None, None, None

    monkeypatch.setattr(field_ai_context, "get_available_dates", dates)
    monkeypatch.setattr(field_ai_context, "_optional_ndvi_grid", grid)
    timeline, _ = await field_ai_context._optional_imagery_timeline("field", "tenant", 730)
    assert (timeline["unique_scene_dates"], timeline["total_dates"]) == (1, 3)

    def card_for(imagery):
        cards = _evidence_sources({}, {}, {"ai_context_pack": {"imagery_timeline": imagery}})
        return next(card for card in cards if card["key"] == "imagery_timeline")

    assert card_for(timeline)["count"] == 1
    assert card_for(timeline)["index_record_count"] == 3
    for invalid in (None, True, -1, 1.5, "1"):
        legacy = card_for(dict(timeline, unique_scene_dates=invalid))
        assert legacy.get("count") is None
        assert legacy["available"] is True
    assert card_for(dict(timeline, unique_scene_dates=0))["count"] == 0


def test_grounding_text_uses_canonical_spectral_indices_with_provenance(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "services/sahool-platform"))
    from core.canonical_field_state import compose_canonical_field_state
    from core.crop_intelligence.spectral import build_canonical_spectral_state

    from services.ai_agronomist.ai_evidence_runtime import _grounding_context_text

    spectral = build_canonical_spectral_state(
        ndvi=0.61,
        ndre=float("nan"),
        ndmi=-0.2,
        acquisition_date="2026-11-28",
        quality_status="validated",
    )
    state = compose_canonical_field_state(
        field_id="field", season_id=None, as_of_time="2026-12-02T00:00:00Z", spectral=spectral
    ).to_dict()
    text = _grounding_context_text({"canonical_field_state": state})
    assert "NDVI=0.61" in text
    assert "NDMI=-0.2" in text
    assert "2026-11-28" in text
    assert "validated" in text
    assert "NDRE=" not in text
    assert "MSI=" not in text
    assert "NDMI=-0.2 (تاريخ الالتقاط: غير معروف؛ الجودة: غير معروف)" in text


@pytest.mark.asyncio
async def test_grounding_text_uses_each_spectral_index_date_and_quality(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "services/sahool-platform"))
    from api import raster_service_client
    from api.canonical_spectral_state import resolve_canonical_spectral_state
    from core.canonical_field_state import compose_canonical_field_state

    from services.ai_agronomist.ai_evidence_runtime import _grounding_context_text

    observations = {
        "ndvi": (0.61, "2026-11-28", "validated"),
        "ndre": (0.4, "2026-11-18", "degraded"),
        "ndmi": (-0.2, "2026-11-08", "unknown"),
        "msi": (1.2, None, None),
    }

    async def get_indicator_grid(field_id, *, index, **kwargs):
        value, acquisition_date, quality = observations[index]
        return {
            "field_id": field_id,
            "real_data": True,
            "date": acquisition_date,
            "quality_status": quality,
            "stats": {"mean": value},
        }

    monkeypatch.setattr(raster_service_client, "get_indicator_grid", get_indicator_grid)
    spectral = await resolve_canonical_spectral_state(tenant_id="tenant", field_id="field")
    state = compose_canonical_field_state(
        field_id="field", season_id=None, as_of_time="2026-12-02T00:00:00Z", spectral=spectral
    ).to_dict()
    text = _grounding_context_text({"canonical_field_state": state})

    assert "NDVI=0.61 (تاريخ الالتقاط: 2026-11-28؛ الجودة: validated)" in text
    assert "NDRE=0.4 (تاريخ الالتقاط: 2026-11-18؛ الجودة: degraded)" in text
    assert "NDMI=-0.2 (تاريخ الالتقاط: 2026-11-08؛ الجودة: unknown)" in text
    assert "MSI=1.2 (تاريخ الالتقاط: غير معروف؛ الجودة: unknown)" in text


@pytest.mark.asyncio
async def test_the_pack_carries_no_scene_per_product(monkeypatch):
    """They double a row, and the pack drops weather and image days to stay within its size."""
    monkeypatch.syspath_prepend(str(ROOT / "services/sahool-platform"))
    from api.routers import field_ai_context

    day = {"date": date.today().isoformat(), "has_cog": True, "scene_id": "A", "cloud_pct": 4.0}
    scenes = {"scene_by_index": {"ndvi": {"scene_id": "A"}}, "provider_scene": {"scene_id": "P"}}

    async def dates(_field_id, *, tenant_id, index, limit):
        return {"dates": [day | scenes, day["date"]]}

    async def grid(_field_id, _tenant_id):
        return None, None, None

    monkeypatch.setattr(field_ai_context, "get_available_dates", dates)
    monkeypatch.setattr(field_ai_context, "_optional_ndvi_grid", grid)
    timeline, _ = await field_ai_context._optional_imagery_timeline("field", "tenant", 730)
    assert timeline["per_indicator"]["ndvi"]["dates"] == [day, day["date"]]
