#!/usr/bin/env python3
"""SAHOOL agricultural scenario ↔ AI adviser/RAG/KG acceptance adapter.

Offline mapping performs no service calls. The optional sandbox probe calls
ai_agronomist /v1/query, which can persist its audit AND recompute/upsert the
canonical field-state projection. Live probing requires an explicit synthetic
sandbox fixture acknowledging both effects; it does not provision that fixture.
The complete agricultural scenario remains NOT_RUN until its domain checks run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib import error, request
from urllib.parse import urlsplit

AI_SERVICE = "ai_agronomist"
RAG_SERVICE = "rag-retrieval"
KG_SERVICE = "knowledge-graph"
OWNER = "sahool-platform"
ADVISOR_PATH = "/v1/query"
FIELD_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,50}$")
CASE_PATTERN = re.compile(r"^J(0[1-9]|1[0-6])-C0[1-5]$")
# These domains need a readable, provenance-reviewed reference corpus to certify
# the knowledge-related portion. An absent RAG is never treated as a pass.
KNOWLEDGE_CRITICAL_JOURNEYS = frozenset({"J02", "J08", "J09", "J14", "J15"})
EXPECTED_ABSENCE_CASES = frozenset({"J02-C03"})
FIELD_MEMORY_CASES = frozenset({"J02-C01", "J14-C01", "J14-C02", "J14-C03", "J14-C04"})
NEGATIVE_ABSENCE_REASONS = frozenset(
    {
        "TENANT_CORPUS_EMPTY",
        "rag_retrieval_unavailable",
        "rag_upstream_http_424",
        "rag_upstream_http_503",
        "rag_transport_unavailable",
    }
)
NEGATIVE_HOLD_REASONS = frozenset(
    {
        "seed_claim_not_verified_against_original",
        "no_approval_record",
        "approval_expired",
    }
)
PROBE_SIDE_EFFECTS = ["advisor_audit_write", "canonical_field_state_recompute_and_upsert"]
# Reserved legacy identities from shared/ai/seed_claims.py; old indexes omit flags.
UNREVIEWED_SEED_IDS = frozenset(f"seed:{number}" for number in range(100, 154))
DOMAINS = {
    "J01": "identity_boundary",
    "J02": "historical_evidence",
    "J03": "season_planning",
    "J04": "irrigation_infrastructure",
    "J05": "planting_operations",
    "J06": "remote_sensing",
    "J07": "water_budget",
    "J08": "soil_and_4r",
    "J09": "pest_and_ipm",
    "J10": "field_execution",
    "J11": "shock_and_recovery",
    "J12": "harvest_traceability",
    "J13": "cost_erp",
    "J14": "season_comparison",
    "J15": "crop_systems",
    "J16": "cross_cutting_governance",
}


def _digest(value: Any) -> str:
    return hashlib.sha256(
        # Keep existing UTF-8 digests for valid text; escape lone JSON surrogates.
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8", errors="backslashreplace"
        )
    ).hexdigest()


def _nonempty_text(value: Any) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _absolute_uri(value: Any) -> bool:
    if not _nonempty_text(value) or any(
        ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in value
    ):
        return False
    try:
        parsed = urlsplit(value)
        if parsed.scheme in {"http", "https"}:
            _ = parsed.port  # urlsplit defers malformed-port validation until access.
        return bool(parsed.scheme and (parsed.netloc or parsed.path)) and (
            parsed.scheme not in {"http", "https"} or bool(parsed.hostname)
        )
    except ValueError:
        return False


def _timestamp(value: Any, *, allow_date: bool = False) -> datetime:
    """Dates are UTC boundaries; timestamps must carry an explicit offset."""
    if not _nonempty_text(value):
        raise ValueError("nonblank ISO timestamp required")
    try:
        if allow_date and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return datetime.fromisoformat(value).replace(tzinfo=UTC)
        stamp = datetime.fromisoformat(value)
        if stamp.tzinfo is None or stamp.utcoffset() is None:
            raise ValueError("timezone-aware ISO timestamp required")
        return stamp.astimezone(UTC)
    except (ValueError, OverflowError) as exc:
        raise ValueError("valid timezone-aware ISO timestamp required") from exc


def _memory_spec(value: Any, case_id: str) -> tuple[datetime, list[tuple[str, datetime, datetime]]]:
    if not isinstance(value, dict):
        raise ValueError("expected_memory object required")
    cutoff = _timestamp(value.get("as_of"))
    windows = value.get("windows")
    required_count = 2 if case_id.startswith("J14-") else 1
    if not isinstance(windows, list) or len(windows) != required_count:
        raise ValueError(f"{case_id} requires {required_count} explicit memory windows")
    parsed = []
    labels = set()
    for window in windows:
        if not isinstance(window, dict) or not _nonempty_text(window.get("label")):
            raise ValueError("memory window label required")
        label = window["label"]
        start = _timestamp(window.get("start"), allow_date=True)
        end = _timestamp(window.get("end"), allow_date=True)
        if label in labels or not start < end <= cutoff:
            raise ValueError("unique memory windows must satisfy start < end <= as_of")
        labels.add(label)
        parsed.append((label, start, end))
    parsed.sort(key=lambda window: window[1])
    if any(left[2] > right[1] for left, right in zip(parsed, parsed[1:], strict=False)):
        raise ValueError("memory windows must not overlap")
    return cutoff, parsed


def _historical_memory(
    binding: dict[str, Any],
    response: dict[str, Any],
    annotations: dict[str, Any],
    problems: list[str],
    missing: list[str],
) -> list[dict[str, str]]:
    """Witness dated owner records, never infer history from counters or ranges."""
    if not binding.get("requires_prior_field_memory"):
        return []
    req = binding["advisor_request"]
    evidence_ids = response.get("evidence_ids")
    if not (
        isinstance(evidence_ids, list)
        and any(
            isinstance(item, str) and item.startswith(f"field-memory:{req['field_id']}:")
            for item in evidence_ids
        )
    ):
        missing.append("historical_field_memory_missing")
    state = annotations.get("canonical_field_state")
    if not isinstance(state, dict):
        missing.append("historical_context_missing")
        return []
    if state.get("field_id") != req["field_id"] or (
        "tenant_id" in state and state["tenant_id"] != req["tenant_id"]
    ):
        problems.append("historical_context_identity_mismatch")
    pack = state.get("ai_context_pack")
    if not isinstance(pack, dict):
        missing.append("historical_context_missing")
        return []
    if any(pack.get(key) != req[key] for key in ("tenant_id", "field_id")):
        problems.append("historical_context_identity_mismatch")
    if state.get("schema_version") != "canonical_field_state.v1":
        missing.append("historical_context_schema_invalid")
    if binding.get("expected_memory") is None:
        missing.append("historical_memory_expectation_missing")
        return []
    try:
        cutoff, windows = _memory_spec(binding["expected_memory"], binding["case_id"])
    except ValueError:
        missing.append("historical_memory_expectation_invalid")
        return []
    try:
        state_at = _timestamp(state.get("as_of_time"))
        pack_at = _timestamp(pack.get("generated_at"))
    except ValueError:
        missing.append("historical_snapshot_time_invalid")
        return []
    if state_at > cutoff or pack_at > cutoff:
        missing.append("historical_snapshot_after_cutoff")
    snapshot_limit = min(state_at, pack_at, cutoff)
    witnesses: dict[str, dict[str, str]] = {}

    def observe(
        record: Any, *, path: str, date_key: str, record_id: Any, image: bool = False
    ) -> None:
        if not isinstance(record, dict):
            missing.append("historical_record_invalid")
            return
        scopes = [record]
        if isinstance(record.get("payload"), dict):
            scopes.append(record["payload"])
        if any(
            key in scope and scope[key] != req[key]
            for scope in scopes
            for key in ("tenant_id", "field_id")
        ):
            problems.append("historical_record_identity_mismatch")
        if not image and record.get("event_type") == "ai.suggestion.generated":
            return
        if not _nonempty_text(record_id):
            missing.append("historical_record_identity_missing")
            return
        raw = record.get(date_key)
        try:
            stamp = _timestamp(raw, allow_date=image)
            # A date-only image cannot establish an intra-day decision cutoff.
            day_only = image and bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw))
            record_end = stamp + timedelta(days=1) if day_only else stamp
        except (ValueError, OverflowError):
            missing.append("historical_record_time_invalid")
            return
        if record_end > snapshot_limit:
            missing.append("historical_record_after_snapshot")
            return
        for label, start, end in windows:
            if start <= stamp < end and (not day_only or record_end <= end):
                witnesses.setdefault(
                    label,
                    {
                        "window": label,
                        "record_id": record_id,
                        "observed_at": raw,
                        "evidence_path": f"annotations.canonical_field_state.ai_context_pack.{path}",
                    },
                )

    operations = pack.get("operations_timeline", {})
    events = operations.get("events", []) if isinstance(operations, dict) else None
    if not isinstance(events, list):
        missing.append("historical_record_collection_invalid")
    else:
        if events and "available" in operations and operations["available"] is not True:
            missing.append("historical_source_availability_conflict")
            events = []
        for index, event in enumerate(events):
            observe(
                event,
                path=f"operations_timeline.events[{index}]",
                date_key="occurred_at",
                record_id=event.get("event_id") if isinstance(event, dict) else None,
            )
    imagery = pack.get("imagery_timeline", {})
    indicators = imagery.get("per_indicator", {}) if isinstance(imagery, dict) else None
    if not isinstance(indicators, dict):
        missing.append("historical_record_collection_invalid")
    else:
        if "available" in imagery and imagery["available"] is not True:
            if any(
                isinstance(series, dict) and series.get("dates") for series in indicators.values()
            ):
                missing.append("historical_source_availability_conflict")
            indicators = {}
        for indicator, series in indicators.items():
            dates = series.get("dates", []) if isinstance(series, dict) else None
            if not isinstance(dates, list):
                missing.append("historical_record_collection_invalid")
                continue
            if dates and "available" in series and series["available"] is not True:
                missing.append("historical_source_availability_conflict")
                continue
            for index, entry in enumerate(dates):
                record = {"date": entry} if isinstance(entry, str) else entry
                observe(
                    record,
                    path=f"imagery_timeline.per_indicator.{indicator}.dates[{index}]",
                    date_key="date",
                    record_id=f"{indicator}:date:{index}",
                    image=True,
                )
    for label, _, _ in windows:
        if label not in witnesses:
            missing.append(f"historical_window_without_dated_evidence:{label}")
    return list(witnesses.values())


def _negative_rag_state(
    response: dict[str, Any],
    annotations: dict[str, Any],
    rag: list[Any],
    req: dict[str, Any],
    problems: list[str],
    missing: list[str],
) -> str | None:
    """Retrieval transport and admission of usable references are distinct states."""
    available = response.get("rag_available")
    reason = response.get("rag_unavailable_reason")
    held = annotations.get("unverified_seed_references", [])
    state = None
    result_status = None
    if rag:
        problems.append("negative_rag_usable_references_present")
    if not isinstance(held, list):
        missing.append("negative_rag_held_pointers_invalid")
        held = []
    if available is False:
        if held:
            problems.append("negative_rag_evidence_conflict")
        if not _nonempty_text(reason) or reason not in NEGATIVE_ABSENCE_REASONS:
            missing.append("negative_rag_reason_missing_or_unrecognized")
        else:
            state = "empty_corpus" if reason == "TENANT_CORPUS_EMPTY" else "retrieval_unavailable"
            result_status = "no_results" if state == "empty_corpus" else "unavailable"
    elif available is True:
        if reason is not None:
            problems.append("negative_rag_evidence_conflict")
        if not held:
            missing.append("negative_rag_expected_held_references_missing")
        for pointer in held:
            if not isinstance(pointer, dict):
                missing.append("negative_rag_held_pointers_invalid")
                continue
            hold_reason = pointer.get("generation_hold_reason")
            if not _nonempty_text(pointer.get("chunk_id")) or not (
                _nonempty_text(hold_reason) and hold_reason in NEGATIVE_HOLD_REASONS
            ):
                missing.append("negative_rag_held_pointers_invalid")
            if any(key in pointer for key in ("text", "content", "snippet")):
                problems.append("negative_rag_withheld_text_leaked")
            if "tenant_id" in pointer and not (
                _nonempty_text(pointer["tenant_id"])
                and pointer["tenant_id"] in {req["tenant_id"], "__global__"}
            ):
                problems.append("foreign_or_unscoped_rag_annotation")
            if "decision_authority" in pointer and pointer["decision_authority"] != "none":
                problems.append("rag_decision_authority_injection")
            # The producer intentionally omits tenant/license/authority on held pointers.
            for key in (
                "document_id",
                "source_type",
                "publisher",
                "source_uri",
                "source_revision",
                "section",
                "content_digest",
            ):
                if key in pointer and not _nonempty_text(pointer[key]):
                    missing.append("negative_rag_held_pointers_invalid")
            if "source_uri" in pointer and not _absolute_uri(pointer["source_uri"]):
                missing.append("negative_rag_held_pointers_invalid")
            if "page" in pointer and not (
                _nonempty_text(pointer["page"])
                or (isinstance(pointer["page"], int) and not isinstance(pointer["page"], bool))
            ):
                missing.append("negative_rag_held_pointers_invalid")
        state, result_status = "references_withheld", "no_results"
    else:
        missing.append("rag_availability_undetermined")
    if "rag_retrieval" in annotations:
        retrieval = annotations["rag_retrieval"]
        if not isinstance(retrieval, dict):
            missing.append("negative_rag_retrieval_shape_invalid")
        elif retrieval.get("available") is not available or (
            "reason_code" in retrieval and retrieval["reason_code"] != reason
        ):
            problems.append("negative_rag_evidence_conflict")
    if "evidence_sources" in response:
        cards = response["evidence_sources"]
        if not isinstance(cards, list):
            missing.append("negative_rag_evidence_card_invalid")
        else:
            rag_cards = [
                card for card in cards if isinstance(card, dict) and card.get("key") == "rag"
            ]
            if len(rag_cards) != 1:
                missing.append("negative_rag_evidence_card_invalid")
            for card in rag_cards:
                if (
                    card.get("available") is not False
                    or type(card.get("count")) is not int
                    or card["count"] != 0
                    or (result_status is not None and card.get("result_status") != result_status)
                ):
                    problems.append("negative_rag_evidence_conflict")
    return state


def _validate_sandbox_fixture(fixture: Any, req: dict[str, Any], base_url: str) -> None:
    """An explicit operator declaration, NOT independent remote isolation proof."""
    if not isinstance(fixture, dict) or not (
        _nonempty_text(base_url)
        and fixture.get("schema") == "sahool.agri_ai_probe_fixture.v1"
        and fixture.get("environment") == "sandbox"
        and fixture.get("synthetic_data") is True
        and fixture.get("allow_audit_and_projection_writes") is True
        and fixture.get("base_url") == base_url
        and all(fixture.get(key) == req[key] for key in ("tenant_id", "field_id"))
    ):
        raise ValueError(
            "sandbox fixture must bind the exact URL, synthetic tenant/field and both write effects"
        )


def load_cases(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("cases"), list):
        raise ValueError("scenarios.json must contain a cases array")
    cases = data["cases"]
    ids = set()
    for case in cases:
        if not isinstance(case, dict) or not CASE_PATTERN.fullmatch(str(case.get("id", ""))):
            raise ValueError("invalid agricultural case identifier")
        if case["id"] in ids or case.get("journey_id") != case["id"].split("-")[0]:
            raise ValueError("duplicate case or mismatched journey")
        ids.add(case["id"])
        if not isinstance(case.get("title"), str) or not case["title"].strip():
            raise ValueError("case title required")
        if not isinstance(case.get("steps"), str):
            raise ValueError("case steps required")
    if (
        len(cases) != 80
        or len(ids) != 80
        or any(sum(c["journey_id"] == j for c in cases) != 5 for j in DOMAINS)
    ):
        raise ValueError("expected exactly 80 unique cases across 16 five-case journeys")
    return data, cases


def load_reference_catalog(path: Path) -> dict[str, dict[str, Any]]:
    """Research citations are pointers only; they are not an ingested or licensed KB."""
    if not path.exists():
        return {}
    entries = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(entries, list):
        raise ValueError("sources.json must contain an array")
    return {
        entry["id"]: entry
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    }


def attach_catalog_references(binding: dict[str, Any], catalog: dict[str, dict[str, Any]]) -> None:
    binding["research_reference_pointers"] = [
        {
            "id": source_id,
            "title": catalog[source_id].get("title"),
            "url": catalog[source_id].get("url"),
            "source_version": catalog[source_id].get("source_version"),
            "source_kind": catalog[source_id].get("source_kind"),
            "kb_ingest_status": "NOT_INGESTED_BY_THIS_ADAPTER",
            "license_status": "REVIEW_REQUIRED_FOR_KB_ADMISSION",
        }
        for source_id in binding.get("source_ids", [])
        if source_id in catalog
    ]


def build_binding(case: dict[str, Any], *, tenant_id: str, field_id: str) -> dict[str, Any]:
    if not _nonempty_text(tenant_id) or tenant_id in {"__global__", "__seed_quarantine__"}:
        raise ValueError("a non-reserved synthetic tenant is required")
    if not isinstance(field_id, str) or not FIELD_PATTERN.fullmatch(field_id):
        raise ValueError("canonical synthetic field ID required")
    # Never supply the expected_result as LLM input: that would leak the oracle
    # into the model and manufacture a passing answer.
    question = (
        "تقييم دليل فقط، دون تنفيذ أو اعتماد أو جرعة علاجية. "
        "ما الأدلة المؤكدة والناقصة والمتعارضة لهذه الحالة الزراعية؟ "
        "ميّز المعرفة التاريخية من القياس والتنبؤ، واذكر مصدر كل ادعاء. "
        "عند غياب دليل صالح صرّح بعدم كفايته. "
        f"الحالة: {case['title']}. "
        f"إجراءات الفحص: {case['steps']}"
    )[:3900]
    journey = case["journey_id"]
    return {
        "case_id": case["id"],
        "journey_id": journey,
        "priority": case["priority"],
        "agricultural_domain": DOMAINS[journey],
        "source_ref": case.get("source_sha"),
        "source_ids": case.get("source_ids", []),
        "previous_acceptance_ids": case.get("prior_case_ids", []),
        "linked_components": sorted(
            set(case.get("components", [])) | {AI_SERVICE, RAG_SERVICE, KG_SERVICE, OWNER}
        ),
        "data_flow": [
            "sahool-platform:canonical_field_state.v1",
            "knowledge-graph:/v1/edges:reference_only",
            "rag-retrieval:/v1/search:tenant_scoped",
            "ai_agronomist:/v1/query:evidence_only",
            "field_intelligence_coordinator:authority_only",
            "operations/ledger/outcomes:separate_domain_acceptance",
        ],
        "knowledge_required": journey in KNOWLEDGE_CRITICAL_JOURNEYS
        and case["id"] not in EXPECTED_ABSENCE_CASES,
        "expected_rag_unavailability": case["id"] in EXPECTED_ABSENCE_CASES,
        "expected_no_usable_rag": case["id"] in EXPECTED_ABSENCE_CASES,
        "requires_prior_field_memory": case["id"] in FIELD_MEMORY_CASES,
        "advisor_request": {
            "question": question,
            "tenant_id": tenant_id,
            "field_id": field_id,
            "language": "ar",
            "final_k": 5,
        },
        "expected_domain_result": case.get("expected_result"),
        "evidence_required": case.get("required_evidence"),
        "next_season_effect": case.get("next_season_effect"),
        "advisor_status": "NOT_RUN",
        "domain_status": "NOT_RUN",
        "scope": "synthetic_sandbox_only",
    }


def evaluate_advisor_response(binding: dict[str, Any], response: Any) -> dict[str, Any]:
    """Check response shape, tenant/citation isolation and evidence authority.

    This is only an advisor CONTRACT witness; it never asserts that the full
    irrigation, farm, economic or seasonal scenario has passed.
    """
    problems: list[str] = []
    missing: list[str] = []
    if not isinstance(response, dict):
        return {
            "status": "FAIL",
            "problems": ["response_not_object"],
            "missing": [],
            "domain_status": "NOT_RUN",
        }
    req = binding["advisor_request"]
    for key in ("tenant_id", "field_id"):
        if response.get(key) != req[key]:
            problems.append(f"{key}_mismatch")
    if response.get("status") != "ok":
        problems.append("advisor_not_ok")
    if response.get("decision_authority") != "field_intelligence_coordinator":
        problems.append("decision_owner_mismatch")
    adv = response.get("advisory")
    if not isinstance(adv, dict) or adv.get("decision") != "advisory_only":
        problems.append("advisor_must_be_advisory_only")
    if response.get("confidence_calibrated") is not False:
        problems.append("confidence_calibration_unproven")
    # #1725: nullable confidence means NOT MEASURED, not a measured zero.
    # Older advisory responses may omit the field; never require a numeric value.
    if "confidence" in response:
        value = response["confidence"]
        if value is not None and (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not 0 <= value <= 1
            or (isinstance(value, float) and not math.isfinite(value))
        ):
            problems.append("confidence_value_invalid")
    if "confidence_unscored" in response:
        unscored = response["confidence_unscored"]
        if not isinstance(unscored, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in unscored.items()
        ):
            problems.append("confidence_unscored_invalid")
    if response.get("pending_approvals"):
        problems.append("unexpected_advisor_approval_request")
    annotations = response.get("annotations")
    if not isinstance(annotations, dict):
        problems.append("annotations_missing")
        annotations = {}
    expansion = annotations.get("graph_retrieval_expansion")
    if not isinstance(expansion, dict) or expansion.get("decision_authority") != "none":
        problems.append("graph_cannot_authorize_decisions")
    rag = annotations.get("rag")
    if not isinstance(rag, list):
        problems.append("rag_annotation_shape_invalid")
        rag = []
    for item in rag:
        if not isinstance(item, dict):
            problems.append("malformed_rag_annotation")
            continue
        if not _nonempty_text(item.get("tenant_id")) or item["tenant_id"] not in {
            req["tenant_id"],
            "__global__",
        }:
            problems.append("foreign_or_unscoped_rag_annotation")
        if item.get("decision_authority") != "none":
            problems.append("rag_decision_authority_injection")
        if not all(
            _nonempty_text(item.get(k))
            for k in ("document_id", "chunk_id", "source_uri", "source_revision")
        ) or not _absolute_uri(item.get("source_uri")):
            missing.append("rag_citation_provenance_incomplete")
        if item.get("tenant_id") == "__global__" and not all(
            _nonempty_text(item.get(k)) for k in ("publisher", "license")
        ):
            missing.append("global_reference_provenance_incomplete")
        legacy_id = item.get("chunk_id")
        document_id = item.get("document_id")
        if isinstance(document_id, str) and document_id.startswith("reference:"):
            document_seed_id = "seed:" + document_id.rsplit(":", 1)[-1]
            if document_seed_id in UNREVIEWED_SEED_IDS:
                legacy_id = document_seed_id
        if (
            item.get("generation_hold_reason") is not None
            or item.get("claim_verification") == "not_verified_against_original"
            or (isinstance(legacy_id, str) and legacy_id in UNREVIEWED_SEED_IDS)
        ):
            problems.append("withheld_reference_in_usable_rag")
    memory_witnesses = _historical_memory(binding, response, annotations, problems, missing)
    if (
        not isinstance(response.get("audit_event"), dict)
        or response["audit_event"].get("persisted") is not True
    ):
        missing.append("advisor_audit_not_persisted")
    negative_case = binding.get(
        "expected_no_usable_rag", binding.get("expected_rag_unavailability")
    )
    negative_state = None
    if negative_case:
        negative_state = _negative_rag_state(response, annotations, rag, req, problems, missing)
    elif binding["knowledge_required"]:
        # A positive knowledge case cannot pass without an approved readable corpus.
        if response.get("rag_available") is not True:
            missing.append("rag_unavailable")
        elif not rag:
            missing.append("no_knowledge_citations_for_knowledge_case")
    elif response.get("rag_available") is False:
        # Non-knowledge cases remain testable without RAG, but degradation must
        # be explicit. Other guards (tenant, citations, owner, audit) still run.
        reason = response.get("rag_unavailable_reason")
        if not isinstance(reason, str) or not reason.strip():
            missing.append("rag_unavailable_reason_missing")
        if rag:
            problems.append("rag_unavailable_but_annotations_present")
    elif response.get("rag_available") is not True:
        missing.append("rag_availability_undetermined")
    if problems:
        status = "FAIL"
    elif missing:
        status = (
            "BLOCKED"
            if "rag_unavailable" in missing
            or "no_knowledge_citations_for_knowledge_case" in missing
            else "INCONCLUSIVE"
        )
    else:
        status = (
            "ADVISOR_NEGATIVE_CONTRACT_PASS_ONLY" if negative_case else "ADVISOR_CONTRACT_PASS_ONLY"
        )
    return {
        "status": status,
        "problems": sorted(set(problems)),
        "missing": sorted(set(missing)),
        "rag_count": len(rag),
        "audit_persisted": isinstance(response.get("audit_event"), dict)
        and response["audit_event"].get("persisted") is True,
        "response_sha256": _digest(response),
        "domain_status": "NOT_RUN",
        "historical_memory_witnesses": memory_witnesses,
        "negative_rag_state": negative_state,
    }


def probe_sandbox(
    binding: dict[str, Any], *, base_url: str, service_token: str, timeout: float = 25.0
) -> dict[str, Any]:
    parsed = urlsplit(base_url)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("explicit sandbox URL without credentials or query parameters required")
    if (
        parsed.scheme == "http"
        and parsed.hostname not in {"localhost", "127.0.0.1", "::1", "sahool-ai-agronomist"}
        and not parsed.hostname.endswith(".railway.internal")
    ):
        raise ValueError("service token requires HTTPS or a named internal/loopback sandbox")
    if not service_token:
        raise ValueError("SAHOOL_AGENT_TOKEN required for authenticated sandbox probe")
    _validate_sandbox_fixture(binding.get("sandbox_fixture"), binding["advisor_request"], base_url)
    if binding.get("requires_prior_field_memory"):
        _memory_spec(binding.get("expected_memory"), binding["case_id"])
    url = base_url.rstrip("/") + ADVISOR_PATH
    body = json.dumps(binding["advisor_request"], ensure_ascii=False).encode("utf-8")
    req = request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Tenant-Id": binding["advisor_request"]["tenant_id"],
            "X-Agent-Token": service_token,
        },
    )

    class _NoRedirect(request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            raise ValueError("redirect_refused_for_authenticated_probe")

    opener = request.build_opener(_NoRedirect)
    probe_metadata = {
        "possible_side_effects": PROBE_SIDE_EFFECTS,
        "isolation_basis": "operator_declaration_not_remote_verification",
    }
    try:
        with opener.open(req, timeout=timeout) as res:
            payload = json.loads(res.read(1_000_001).decode("utf-8"))
    except error.HTTPError as exc:
        # Intentionally discard upstream error text to prevent secret/data leakage.
        return {
            **probe_metadata,
            "status": "BLOCKED",
            "reason": "advisor_http_error",
            "http_status": exc.code,
            "domain_status": "NOT_RUN",
        }
    except (error.URLError, TimeoutError, ValueError, UnicodeDecodeError) as exc:
        return {
            **probe_metadata,
            "status": "BLOCKED",
            "reason": "advisor_transport_or_decode_error",
            "error_type": type(exc).__name__,
            "domain_status": "NOT_RUN",
        }
    return {
        **evaluate_advisor_response(binding, payload),
        **probe_metadata,
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--scenarios", type=Path, required=True, help="Unpacked prior scenario pack scenarios.json"
    )
    ap.add_argument("--output", type=Path, required=True)
    ap.add_argument("--tenant-id", default="tenant-synthetic-acceptance")
    ap.add_argument("--field-id", default="fld_synthetic_acceptance")
    ap.add_argument("--case-id", action="append", default=[])
    ap.add_argument(
        "--execute-sandbox",
        action="store_true",
        help="Permit advisor probes on a declared synthetic sandbox; audit and field-state projection writes are possible",
    )
    ap.add_argument("--sandbox-url", default="")
    ap.add_argument(
        "--sandbox-fixture",
        type=Path,
        help="JSON declaration binding sandbox URL, synthetic identity, write effects and memory windows",
    )
    ap.add_argument("--limit", type=int, default=3)
    args = ap.parse_args()
    data, cases = load_cases(args.scenarios)
    if args.case_id:
        unknown = sorted(set(args.case_id) - {c["id"] for c in cases})
        if unknown:
            ap.error(f"unknown cases: {unknown}")
    bindings = [build_binding(c, tenant_id=args.tenant_id, field_id=args.field_id) for c in cases]
    fixture = None
    if args.sandbox_fixture:
        try:
            fixture = json.loads(args.sandbox_fixture.read_text(encoding="utf-8"))
            _validate_sandbox_fixture(
                fixture,
                bindings[0]["advisor_request"],
                fixture.get("base_url") if isinstance(fixture, dict) else "",
            )
            expectations = fixture.get("memory_expectations", {})
            if not isinstance(expectations, dict) or any(
                case_id not in FIELD_MEMORY_CASES for case_id in expectations
            ):
                raise ValueError("memory_expectations must map only memory-required case IDs")
            for case_id, expectation in expectations.items():
                _memory_spec(expectation, case_id)
            for binding in bindings:
                binding["sandbox_fixture"] = fixture
                if binding["case_id"] in expectations:
                    binding["expected_memory"] = expectations[binding["case_id"]]
        except (OSError, ValueError) as exc:
            ap.error(f"invalid --sandbox-fixture: {exc}")
    catalog = load_reference_catalog(args.scenarios.with_name("sources.json"))
    for binding in bindings:
        attach_catalog_references(binding, catalog)
    result: dict[str, Any] = {
        "schema": "sahool.agri_scenario_ai_linkage.v1",
        "input_source_sha": data.get("source_sha"),
        "cases_linked": len(bindings),
        "executed_count": 0,
        "research_source_catalog_count": len(catalog),
        "knowledge_required_count": sum(x["knowledge_required"] for x in bindings),
        "adapter_status": "CONTRACT_MAPPED_ONLY",
        "scenario_execution_status": "NOT_RUN",
        "possible_probe_side_effects": PROBE_SIDE_EFFECTS,
        "sandbox_fixture_sha256": _digest(fixture) if fixture is not None else None,
        "bindings": bindings,
    }
    if args.execute_sandbox:
        if (
            not args.sandbox_url
            or not os.getenv("SAHOOL_AGENT_TOKEN")
            or not args.case_id
            or fixture is None
        ):
            ap.error(
                "sandbox probe needs --sandbox-fixture, --sandbox-url, explicit --case-id and SAHOOL_AGENT_TOKEN"
            )
        if args.limit < 1 or args.limit > 80:
            ap.error("--limit must be between 1 and 80")
        selected_case_ids = set(args.case_id)
        selected_bindings = [
            binding for binding in bindings if binding["case_id"] in selected_case_ids
        ][: args.limit]
        try:
            for binding in selected_bindings:
                _validate_sandbox_fixture(fixture, binding["advisor_request"], args.sandbox_url)
                if binding["requires_prior_field_memory"]:
                    _memory_spec(binding.get("expected_memory"), binding["case_id"])
        except ValueError as exc:
            ap.error(f"invalid --sandbox-fixture: {exc}")
        result["probes"] = [
            {
                "case_id": binding["case_id"],
                **probe_sandbox(
                    binding,
                    base_url=args.sandbox_url,
                    service_token=os.environ["SAHOOL_AGENT_TOKEN"],
                ),
            }
            for binding in selected_bindings
        ]
        result["executed_count"] = len(result["probes"])
        result["adapter_status"] = "SANDBOX_ADVISOR_PROBED_ONLY"
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(
        json.dumps(
            {
                "cases_linked": len(bindings),
                "advisor_probes": result["executed_count"],
                "domain_tests": 0,
                "status": result["adapter_status"],
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
