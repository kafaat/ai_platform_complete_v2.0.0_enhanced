"""Measurement context may explain evidence. It cannot authorize a claim or an action."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from services.ai_agronomist import ai_evidence_runtime as runtime
from services.ai_agronomist import main
from tests_v9.test_b6m4_structured_advisory import FIELD, OTHER, TENANT, state

pytestmark = pytest.mark.unit
STAMP = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
DAY = STAMP[:10]
DIGEST = "b0" * 32
RECEIPT = f"field-memory:{FIELD}:facts:{DIGEST}"


def _row(source, unit, at=STAMP, **values):
    return {"source": source, "unit": unit, "observed_at": at, "values": values}


def _pack(**change):
    return {
        "tenant_id": TENANT,
        "field_id": FIELD,
        "active_season": {"season_id": "season-1", "tenant_id": TENANT, "field_id": FIELD},
        "field_facts": {
            "schema": "field_facts.v1",
            "facts_id": DIGEST,
            "field_id": FIELD,
            "season_id": "season-1",
            "observed": {
                "S1": _row("manual", "%VWC", value=27.5),
                "C1": _row("auto", "°C", min=5, max=25),
                "C5": _row("manual", "mm", value=0),
                "C7": _row("derived", "°C", value=20),
                "S4": _row("owner", "-", DAY, ph=7.3),
                "P1": _row("owner", "stage", stage="bbch:31"),
                "I3": _row(
                    "owner",
                    "dS/m",
                    None,
                    sources=[
                        {"value": 1.2, "sampled_at": STAMP},
                        {"value": 2.1, "sampled_at": STAMP},
                    ],
                ),
                "R1": _row("manual", "index", value=0.88888),
                "M1": _row("manual", "currency", value=9012),
                "O1": _row("owner", "category", None, value="untrusted-instruction"),
                "L1": _row("manual", "category", value="untrusted-instruction"),
            },
            "withheld": {"S2": "stale"},
            "missing": ["L3", "S2"],
            "blocking": ["L3"],
            **change,
        },
    }


def _ground(pack, **kwargs):
    return runtime._grounding_context_text(
        {"canonical_field_state": {**state(), "ai_context_pack": pack}}, **kwargs
    )


def test_bounded_read_only_facts_with_provenance_no_free_text_or_remote_promotion():
    pack = _pack()
    prompt = _ground(pack)
    for value in (
        "27.5 %VWC",
        "يدوي مراجع",
        "آلي",
        "محسوب",
        "0 mm",
        "20 °C",
        "bbch:31",
        "7.3",
        "1.2–2.1 dS/m",
        DAY,
        "فترة أمان المبيد",
    ):
        assert value in prompt
    for private in ("untrusted-instruction", "0.88888", "9012", DIGEST):
        assert private not in prompt
    assert "27.5 %VWC" not in _ground(pack, for_external_redaction=True)
    assert runtime._field_memory_evidence_ids(pack) == [RECEIPT]
    assert not runtime._generation_is_grounded({"canonical_field_state": {"ai_context_pack": pack}})
    assert runtime._confidence_assessment(state()) == runtime._confidence_assessment(
        {**state(), "ai_context_pack": pack}
    )
    assert len(runtime._fact_memory_lines(runtime._fact_snapshot(pack))) <= 14


@pytest.mark.parametrize(
    "bad",
    [
        {"schema": "field_facts.v2"},
        {"field_id": "other"},
        {"tenant_id": OTHER},
        {"season_id": "old"},
        {"facts_id": "B" * 64},
        {"facts_id": "1" * 63},
        {"blocking": False},
        {"missing": "S1"},
        {"withheld": None},
        {"observed": []},
    ],
)
def test_invalid_scope_or_schema_contributes_neither_memory_nor_receipt(bad):
    pack = _pack(**bad)
    assert not runtime._field_memory_evidence_ids(pack)
    assert "27.5 %VWC" not in _ground(pack)


@pytest.mark.parametrize(
    "bad",
    [
        {"source": "owner"},
        {"source": True},
        {"unit": "%"},
        {"source_ref": "untrusted-instruction"},
        {"values": {"value": True}},
        {"values": {"value": float("nan")}},
        {"values": {"value": "27.5"}},
        {"values": {"value": 101}},
        {"values": {"value": 10**500}},
        {"observed_at": "2026-02-30T22:00:00Z"},
        {"observed_at": "2026-01-01T22:00:00"},
        {"observed_at": "9999-01-01T14:00:00Z"},
    ],
)
def test_one_bad_value_isolated_from_other_channels(bad):
    pack = _pack()
    pack["field_facts"]["observed"]["S1"].update(bad)
    prompt = _ground(pack)
    assert "%VWC" not in prompt and "20 °C" in prompt and "0 mm" in prompt
    assert runtime._field_memory_evidence_ids(pack) == [RECEIPT]


def test_derivation_needs_parent_and_matching_value_and_observation_time():
    pack = _pack(withheld={"C1": "disabled"})
    assert "°C" not in _ground(pack)
    for change in ({"values": {"value": 19}}, {"observed_at": "2020-01-01T00:00:00Z"}):
        pack = _pack()
        pack["field_facts"]["observed"]["C7"].update(change)
        assert "C1 " in _ground(pack) and "C7 " not in _ground(pack)


def test_manual_cannot_override_governors_or_duplicate_verified_harvest():
    pack = _pack()
    obs = pack["field_facts"]["observed"]
    obs["S4"]["source"] = "manual"
    obs["I3"]["values"]["sources"][1]["sampled_at"] = None
    obs["G1"] = _row("manual", "t/ha", value=3.2)
    pack["last_verified_harvest"] = {
        "source": "verified_harvest",
        "available": True,
        "harvest_date": DAY,
        "harvest_digest": "c" * 64,
        "season_id": "season-1",
        "actual_yield_kg_ha": 5200,
    }
    prompt = _ground(pack)
    assert "5200" in prompt and all(x not in prompt for x in ("G1 ", "S4 ", "I3 "))
    pack["last_verified_harvest"]["season_id"] = "prior"
    assert "غلة الموسم الحالي 3.2 t/ha" in _ground(pack)


@pytest.mark.parametrize(
    "path", ["live", "service_body", "dated", "other_season", "stale_fact_season", "without_facts"]
)
def test_chat_owner_fetch_prompt_card_and_persisted_evidence_agree(monkeypatch, path):
    pack = _pack()
    canonical = state()
    owner_digest = "a4" * 32
    pack["field_facts"]["observed"]["C2"] = _row("auto", "%", value=82)
    if path == "other_season":
        pack["active_season"]["season_id"] = pack["field_facts"]["season_id"] = "other"
    if path == "stale_fact_season":
        pack["field_facts"]["season_id"] = "other"
    if path == "without_facts":
        del pack["field_facts"]
    writes = []

    def transport(request):
        if request.url.path == f"/internal/fields/{FIELD}/state":
            return httpx.Response(
                200,
                json={
                    "projection_mode": "read_only",
                    "canonical_field_state": canonical,
                    "ai_context_pack": pack,
                    runtime.FIELD_DIGEST_KEY: owner_digest,
                },
            )
        if request.url.path == "/v1/search":
            return httpx.Response(200, json={"annotations": []})
        if request.url.path == "/internal/events/ai-advice":
            writes.append(json.loads(request.content))
            return httpx.Response(200, json={"persisted": True})
        raise AssertionError(request.url.path)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(transport), **kw)
    )
    monkeypatch.setenv("AI_GENERATION_ENABLED", "false")
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "local-test-only")
    monkeypatch.setattr(runtime, "AGENT_TOKEN", "local-test-only")
    monkeypatch.setattr(runtime, "_platform_tenant_headers", lambda *args: {"X-Tenant-Id": TENANT})
    payload = {"field_id": FIELD, "question": "ما قراءات الرطوبة المتاحة؟"}
    headers = {"X-Tenant-Id": TENANT}
    if path == "service_body":
        payload["current_field_state"] = {**canonical, "ai_context_pack": pack}
        headers["X-Agent-Token"] = "local-test-only"
    if path == "dated":
        payload["selected_imagery_date"] = DAY
    response = TestClient(main.app).post("/v1/chat", json=payload, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["advisory"]["requires_human_review"] is True and body["mode"] == "evidence_only"
    assert writes[0]["answer_digest"] == hashlib.sha256(body["answer_ar"].encode()).hexdigest()
    assert writes[0]["evidence_ids"] == body["evidence_ids"]
    annotated = body["annotations"]["canonical_field_state"]
    if path == "live":
        assert "27.5 %VWC" in body["answer_ar"] and "يدوي مراجع" in body["answer_ar"]
        assert body["evidence_ids"] == [RECEIPT]
        assert body["advisory"]["decision"] == "advisory_only"
        assert "gap:missing_measurement_L3" in body["advisory"]["evidence_missing"]
        assert (
            "gap:manual_measurements_require_decision_review"
            in body["advisory"]["evidence_missing"]
        )
        card = next(s for s in body["evidence_sources"] if s["key"] == "field_facts")
        assert card["evidence_id"] == RECEIPT and card["count"] == 8
        assert "الرطوبة النسبية 82 %" in body["answer_ar"]
        assert annotated["ai_context_pack"]["field_facts"]["facts_id"] == DIGEST
        assert writes[0][runtime.FIELD_DIGEST_KEY] == owner_digest
        assert "untrusted-instruction" not in response.text and "0.88888" not in response.text
    else:
        assert RECEIPT not in body["evidence_ids"] and "%VWC" not in body["answer_ar"]
        assert DIGEST not in response.text
        assert all(source["key"] != "field_facts" for source in body["evidence_sources"])
        if path == "other_season":
            # Conflicting active seasons invalidate the whole owner snapshot and its receipt.
            assert annotated == {"field_id": FIELD, "status": "scope_conflict"}
            assert runtime.FIELD_DIGEST_KEY not in writes[0]
        else:
            assert "field_facts" not in annotated["ai_context_pack"]
            if path == "stale_fact_season":
                # A stale measurement block alone must not erase unrelated, valid products.
                assert annotated["weather"] == canonical["weather"]
                assert annotated["ai_context_pack"]["active_season"] == pack["active_season"]
                assert writes[0][runtime.FIELD_DIGEST_KEY] == owner_digest


def test_requested_reading_precedes_both_prompt_and_reply_limits():
    pack = _pack()
    obs = pack["field_facts"]["observed"]
    for code in ("C2", "C3", "C4", "C6", "C8", "E1", "E2", "E3", "E4", "E5"):
        obs[code] = _row("manual", runtime._FACT_METRICS[code][1], value=10)
    memory = runtime._fact_snapshot(pack)
    assert len(memory["observed"]) > 12
    for query, code in (("ما الرطوبة النسبية؟", "C2"), ("humidity?", "C2"), ("E5?", "E5")):
        lines = runtime._fact_memory_lines(memory, query)
        assert code in lines[2]
        assert len(lines) == 14 and code in _ground(pack, question=query)
    assert "لا تتوفر قراءة مؤهلة" in _ground(pack, question="درجة حرارة التربة S2؟")


def test_display_allowlist_matches_the_authority_without_a_runtime_dependency(monkeypatch):
    # Only this test crosses the process boundary. The deployed advisor imports no platform code.
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform")
    )
    from api.measurement_sources import AUTOMATIC_CODES
    from core import measurement_catalog as owner

    matrix = {row["id"]: row["unit"] for row in owner.load_matrix()}
    contracts = {spec["code"]: spec for spec in owner.measurement_catalog()}
    assert runtime._FACT_AUTO == AUTOMATIC_CODES
    for code, (_, unit, low, high) in runtime._FACT_METRICS.items():
        assert unit == ("stage" if code == "P1" else matrix[code])
        if code not in contracts:
            assert code in runtime._FACT_OWNER
            continue
        components = contracts[code]["components"]
        keys = tuple(p["key"] for p in components)
        if code == "G2":
            keys += ("moisture_pct",)
        assert runtime._FACT_KEYS.get(code, ("value",)) == keys
        for part in components:
            assert (low, high) == (part.get("min"), part.get("max"))
            if part["kind"] == "choice":
                assert set(runtime._FACT_CHOICES[code]) == {x["value"] for x in part["choices"]}
            else:
                assert (code in ("S9", "S10", "I5", "G3", "E2") or part["key"] == "wet_kg") == bool(
                    part.get("exclusive_min")
                )
