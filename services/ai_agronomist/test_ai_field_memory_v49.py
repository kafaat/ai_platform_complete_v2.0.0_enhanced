import pytest

from services.ai_agronomist.main import (
    _evidence_sources,
    _field_memory_evidence_ids,
    _grounding_context_text,
)

pytestmark = pytest.mark.unit


def _pack():
    return {
        "field_id": "field-1",
        "days": 730,
        "ai_context_summary_ar": "سياق الحقل خلال سنتين مع صور وطقس.",
        "imagery_timeline": {
            "total_dates": 8,
            "per_indicator": {"ndvi": {"total": 4}, "truecolor": {"total": 4}},
        },
        "weather_history": {
            "available": True,
            "summary": {
                "days": 730,
                "total_precipitation_mm": 122.5,
                "total_et0_mm": 1140.0,
                "avg_temp_c": 25.2,
            },
        },
        "operations_timeline": {"total": 3},
        "drawing_context": {"total": 2},
        "alerts_context": {"total": 1},
        "recommendations_context": {"total": 1},
        "readiness": {"warnings": ["warning-a"], "imagery_history_absent": False},
    }


def test_grounding_context_includes_two_year_field_memory():
    txt = _grounding_context_text(
        {"rag": [], "knowledge_graph": [], "canonical_field_state": {"ai_context_pack": _pack()}}
    )
    assert "ذاكرة الحقل لسنتين" in txt
    assert "المشاهد/المؤشرات التاريخية: غير معروف تاريخ التقاط فريد و8 سجل مؤشر" in txt
    assert "الطقس التاريخي: 730 يوم" in txt
    assert "warning-a" in txt


def test_field_memory_evidence_ids_are_explicit_and_bounded():
    ids = _field_memory_evidence_ids(_pack())
    assert "field-memory:field-1:imagery:8" in ids
    assert "field-memory:field-1:weather:730" in ids
    assert "field-memory:field-1:drawings:2" in ids


def test_evidence_sources_expose_user_facing_source_cards():
    sources = _evidence_sources(
        {"annotations": [{"id": "r1"}]},
        {"edges": [{"edge_id": "e1"}]},
        {"ai_context_pack": _pack()},
    )
    keys = {s["key"] for s in sources}
    assert {
        "rag",
        "knowledge_graph",
        "field_state",
        "imagery_timeline",
        "weather_history",
        "drawing_context",
    }.issubset(keys)
    imagery = next(s for s in sources if s["key"] == "imagery_timeline")
    assert imagery["count"] is None
    assert imagery["index_record_count"] == 8
    assert imagery["available"] is True


def test_rag_corpus_empty_is_not_reported_as_transport_outage():
    sources = _evidence_sources(
        {"annotations": []},
        {"edges": []},
        None,
        rag_retrieval={"available": False, "reason_code": "TENANT_CORPUS_EMPTY"},
        knowledge_graph_available=True,
        knowledge_graph_queried=True,
    )
    by_key = {source["key"]: source for source in sources}
    assert by_key["rag"]["result_status"] == "no_results"
    assert by_key["rag"]["available"] is False
    assert by_key["knowledge_graph"]["result_status"] == "no_results"
    assert by_key["knowledge_graph"]["available"] is False


def test_unavailable_dependencies_stay_unavailable_and_not_queried_is_explicit():
    sources = _evidence_sources(
        {"annotations": []},
        {"edges": []},
        None,
        rag_retrieval={"available": False, "reason_code": "rag_transport_unavailable"},
        knowledge_graph_available=False,
        knowledge_graph_queried=True,
    )
    assert [s["result_status"] for s in sources[:2]] == ["unavailable", "unavailable"]
    not_queried = _evidence_sources(
        {"annotations": []}, {"edges": []}, None, knowledge_graph_queried=False
    )
    assert not_queried[1]["result_status"] == "not_queried"


def test_only_usable_refs_are_counted_as_available():
    sources = _evidence_sources(
        {"annotations": [{"chunk_id": "approved"}]},
        {"edges": [{"edge_id": "governed"}]},
        None,
        rag_retrieval={"available": True},
        knowledge_graph_available=True,
        knowledge_graph_queried=True,
    )
    assert [s["result_status"] for s in sources[:2]] == ["has_results", "has_results"]
    assert all(s["available"] is True for s in sources[:2])


def test_legacy_pack_reports_unknown_not_zero_unique_scene_dates():
    pack = _pack()
    pack["imagery_timeline"]["total_dates"] = 12
    txt = _grounding_context_text({"canonical_field_state": {"ai_context_pack": pack}})
    assert "غير معروف تاريخ التقاط فريد و12 سجل مؤشر" in txt
    assert "0 تاريخ التقاط فريد" not in txt


def test_new_pack_preserves_explicit_unique_scene_count_including_zero():
    pack = _pack()
    pack["imagery_timeline"]["unique_scene_dates"] = 4
    txt = _grounding_context_text({"canonical_field_state": {"ai_context_pack": pack}})
    assert "4 تاريخ التقاط فريد و8 سجل مؤشر" in txt
    pack["imagery_timeline"]["unique_scene_dates"] = 0
    txt = _grounding_context_text({"canonical_field_state": {"ai_context_pack": pack}})
    assert "0 تاريخ التقاط فريد و8 سجل مؤشر" in txt
