#!/usr/bin/env python3
"""SAHOOL agricultural scenario ↔ AI adviser/RAG/KG acceptance adapter.

No farm, knowledge base or decision-service writes. The optional sandbox probe
calls only ai_agronomist /v1/query (the advisor may persist its normal audit).
The complete agricultural scenario remains NOT_RUN until its domain checks run.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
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
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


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
    if not tenant_id or tenant_id in {"__global__", "__seed_quarantine__"}:
        raise ValueError("a non-reserved synthetic tenant is required")
    if not FIELD_PATTERN.fullmatch(field_id):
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
        return {"status": "FAIL", "problems": ["response_not_object"], "missing": []}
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
        if item.get("tenant_id") not in {req["tenant_id"], "__global__"}:
            problems.append("foreign_or_unscoped_rag_annotation")
        if item.get("decision_authority") != "none":
            problems.append("rag_decision_authority_injection")
        if not all(
            item.get(k) for k in ("document_id", "chunk_id", "source_uri", "source_revision")
        ):
            missing.append("rag_citation_provenance_incomplete")
        if item.get("tenant_id") == "__global__" and not all(
            item.get(k) for k in ("publisher", "license")
        ):
            missing.append("global_reference_provenance_incomplete")
    evidence_ids = response.get("evidence_ids")
    if binding.get("requires_prior_field_memory") and not (
        isinstance(evidence_ids, list)
        and any(
            isinstance(item, str) and item.startswith(f"field-memory:{req['field_id']}:")
            for item in evidence_ids
        )
    ):
        missing.append("historical_field_memory_missing")
    if (
        not isinstance(response.get("audit_event"), dict)
        or response["audit_event"].get("persisted") is not True
    ):
        missing.append("advisor_audit_not_persisted")
    if binding.get("expected_rag_unavailability"):
        if response.get("rag_available") is not False or rag:
            problems.append("negative_rag_case_not_degraded")
        elif not response.get("rag_unavailable_reason"):
            missing.append("negative_rag_reason_missing")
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
            "ADVISOR_NEGATIVE_CONTRACT_PASS_ONLY"
            if binding.get("expected_rag_unavailability")
            else "ADVISOR_CONTRACT_PASS_ONLY"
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
    try:
        with opener.open(req, timeout=timeout) as res:
            payload = json.loads(res.read(1_000_001).decode("utf-8"))
    except error.HTTPError as exc:
        # Intentionally discard upstream error text to prevent secret/data leakage.
        return {
            "status": "BLOCKED",
            "reason": "advisor_http_error",
            "http_status": exc.code,
            "domain_status": "NOT_RUN",
        }
    except (error.URLError, TimeoutError, ValueError, UnicodeDecodeError) as exc:
        return {
            "status": "BLOCKED",
            "reason": "advisor_transport_or_decode_error",
            "error_type": type(exc).__name__,
            "domain_status": "NOT_RUN",
        }
    return evaluate_advisor_response(binding, payload)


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
        help="Explicitly permit authenticated advisor probes; no farm writes",
    )
    ap.add_argument("--sandbox-url", default="")
    ap.add_argument("--limit", type=int, default=3)
    args = ap.parse_args()
    data, cases = load_cases(args.scenarios)
    if args.case_id:
        unknown = sorted(set(args.case_id) - {c["id"] for c in cases})
        if unknown:
            ap.error(f"unknown cases: {unknown}")
    bindings = [build_binding(c, tenant_id=args.tenant_id, field_id=args.field_id) for c in cases]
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
        "bindings": bindings,
    }
    if args.execute_sandbox:
        if not args.sandbox_url or not os.getenv("SAHOOL_AGENT_TOKEN") or not args.case_id:
            ap.error("sandbox probe needs --sandbox-url, explicit --case-id and SAHOOL_AGENT_TOKEN")
        if args.limit < 1 or args.limit > 80:
            ap.error("--limit must be between 1 and 80")
        selected_case_ids = set(args.case_id)
        selected_bindings = [
            binding for binding in bindings if binding["case_id"] in selected_case_ids
        ]
        result["probes"] = [
            {
                "case_id": binding["case_id"],
                **probe_sandbox(
                    binding,
                    base_url=args.sandbox_url,
                    service_token=os.environ["SAHOOL_AGENT_TOKEN"],
                ),
            }
            for binding in selected_bindings[: args.limit]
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
