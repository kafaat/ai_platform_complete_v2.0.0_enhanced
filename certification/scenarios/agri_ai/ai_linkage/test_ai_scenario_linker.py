"""Regression tests for evidence-only SAHOOL scenario → advisor linkage."""

import copy
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ai_scenario_linker
from ai_scenario_linker import (
    attach_catalog_references,
    build_binding,
    evaluate_advisor_response,
    load_cases,
    load_reference_catalog,
    probe_sandbox,
)


class LinkageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data, cls.cases = load_cases(
            Path(__file__).resolve().parents[1]
            / "SAHOOL_Scenario_Pack_2026-11-30"
            / "scenarios.json"
        )
        cls.binding = build_binding(
            cls.cases[5], tenant_id="tenant-A", field_id="fld_test123"
        )  # J02-C01

    def response(self):
        return {
            "status": "ok",
            "tenant_id": "tenant-A",
            "field_id": "fld_test123",
            "decision_authority": "field_intelligence_coordinator",
            "confidence_calibrated": False,
            "pending_approvals": [],
            "advisory": {"decision": "advisory_only"},
            "annotations": {
                "graph_retrieval_expansion": {
                    "decision_authority": "none",
                    "mode": "reference_only",
                },
                "rag": [
                    {
                        "tenant_id": "tenant-A",
                        "decision_authority": "none",
                        "document_id": "doc1",
                        "chunk_id": "c1",
                        "source_uri": "synthetic://test",
                        "source_revision": "1",
                    }
                ],
            },
            "rag_available": True,
            "audit_event": {"persisted": True},
            "evidence_ids": ["field-memory:fld_test123:events:2"],
        }

    def test_reference_catalog_links_without_any_ingest(self):
        catalog = load_reference_catalog(
            Path(__file__).resolve().parents[1] / "SAHOOL_Scenario_Pack_2026-11-30" / "sources.json"
        )
        self.assertEqual(len(catalog), 53)
        binding = copy.deepcopy(self.binding)
        attach_catalog_references(binding, catalog)
        self.assertEqual(
            [r["id"] for r in binding["research_reference_pointers"]], self.cases[5]["source_ids"]
        )
        self.assertTrue(
            all(
                r["kb_ingest_status"] == "NOT_INGESTED_BY_THIS_ADAPTER"
                for r in binding["research_reference_pointers"]
            )
        )

    def test_all_80_cases_are_mapped_once(self):
        self.assertEqual(len(self.cases), 80)
        bindings = [
            build_binding(c, tenant_id="tenant-A", field_id="fld_test123") for c in self.cases
        ]
        self.assertEqual(len({x["case_id"] for x in bindings}), 80)
        self.assertEqual(len({x["journey_id"] for x in bindings}), 16)
        self.assertTrue(all(x["advisor_request"]["tenant_id"] == "tenant-A" for x in bindings))
        self.assertTrue(all(x["domain_status"] == "NOT_RUN" for x in bindings))

    def test_oracle_not_leaked_to_advisor_prompt(self):
        case = dict(self.cases[5])
        case["expected_result"] = "SECRET_EXPECTED_RESULT_NEVER_SEND"
        binding = build_binding(case, tenant_id="tenant-A", field_id="fld_test123")
        self.assertNotIn(
            "SECRET_EXPECTED_RESULT_NEVER_SEND", binding["advisor_request"]["question"]
        )

    def test_advisor_cannot_execute_or_decide(self):
        self.assertNotIn("tool_calls", self.binding["advisor_request"])
        self.assertNotIn("current_field_state", self.binding["advisor_request"])
        self.assertEqual(
            evaluate_advisor_response(self.binding, self.response())["status"],
            "ADVISOR_CONTRACT_PASS_ONLY",
        )

    def test_foreign_tenant_reference_fails(self):
        response = self.response()
        response["annotations"]["rag"][0]["tenant_id"] = "tenant-B"
        self.assertEqual(evaluate_advisor_response(self.binding, response)["status"], "FAIL")

    def test_missing_tenant_scope_fails(self):
        response = self.response()
        del response["annotations"]["rag"][0]["tenant_id"]
        self.assertEqual(evaluate_advisor_response(self.binding, response)["status"], "FAIL")

    def test_global_reference_without_provenance_inconclusive(self):
        response = self.response()
        response["annotations"]["rag"][0]["tenant_id"] = "__global__"
        self.assertEqual(
            evaluate_advisor_response(self.binding, response)["status"], "INCONCLUSIVE"
        )

    def test_empty_knowledge_corpus_is_blocked_not_pass(self):
        response = self.response()
        response["rag_available"] = False
        response["annotations"]["rag"] = []
        self.assertEqual(evaluate_advisor_response(self.binding, response)["status"], "BLOCKED")

    def test_rag_is_not_required_for_non_knowledge_journey(self):
        case = next(c for c in self.cases if c["id"] == "J07-C01")
        binding = build_binding(case, tenant_id="tenant-A", field_id="fld_test123")
        self.assertFalse(binding["knowledge_required"])
        response = self.response()
        response.update(
            {
                "rag_available": False,
                "rag_unavailable_reason": "TENANT_CORPUS_EMPTY",
                "confidence": None,
                "confidence_unscored": {"soil": "no_numeric_confidence"},
                "evidence_sources": [
                    {"key": "rag", "available": False, "count": 0, "result_status": "no_results"},
                    {
                        "key": "knowledge_graph",
                        "available": False,
                        "count": 0,
                        "result_status": "no_results",
                    },
                ],
            }
        )
        response["annotations"]["rag"] = []
        result = evaluate_advisor_response(binding, response)
        self.assertEqual(result["status"], "ADVISOR_CONTRACT_PASS_ONLY")
        self.assertEqual(result["domain_status"], "NOT_RUN")

    def test_rag_absent_still_requires_a_declared_reason(self):
        case = next(c for c in self.cases if c["id"] == "J07-C01")
        binding = build_binding(case, tenant_id="tenant-A", field_id="fld_test123")
        response = self.response()
        response["rag_available"] = False
        response["annotations"]["rag"] = []
        self.assertEqual(evaluate_advisor_response(binding, response)["status"], "INCONCLUSIVE")

    def test_rag_absence_never_masks_foreign_tenant_reference(self):
        case = next(c for c in self.cases if c["id"] == "J07-C01")
        binding = build_binding(case, tenant_id="tenant-A", field_id="fld_test123")
        response = self.response()
        response["rag_available"] = False
        response["rag_unavailable_reason"] = "TENANT_CORPUS_EMPTY"
        response["annotations"]["rag"][0]["tenant_id"] = "tenant-B"
        self.assertEqual(evaluate_advisor_response(binding, response)["status"], "FAIL")

    def test_1725_nullable_confidence_is_not_numeric_zero(self):
        response = self.response()
        response.update(
            {
                "confidence": None,
                "confidence_unscored": {
                    "soil": "product_absent",
                    "weather": "no_numeric_confidence",
                    "spectral": "quality_not_validated",
                },
                "evidence_sources": [
                    {"key": "rag", "available": True, "count": 1, "result_status": "has_results"},
                    {
                        "key": "knowledge_graph",
                        "available": False,
                        "count": 0,
                        "result_status": "no_results",
                    },
                ],
            }
        )
        self.assertEqual(
            evaluate_advisor_response(self.binding, response)["status"],
            "ADVISOR_CONTRACT_PASS_ONLY",
        )

    def test_invalid_claimed_confidence_type_or_non_finite_rejected(self):
        for value in (True, "0.7", float("nan"), float("inf"), -0.01, 1.01):
            with self.subTest(value=value):
                response = self.response()
                response["confidence"] = value
                self.assertEqual(
                    evaluate_advisor_response(self.binding, response)["status"], "FAIL"
                )

    def test_missing_rag_contract_verdicts_across_all_eighty(self):
        counts = {}
        for case in self.cases:
            binding = build_binding(case, tenant_id="tenant-A", field_id="fld_test123")
            response = self.response()
            response["rag_available"] = False
            response["rag_unavailable_reason"] = "TENANT_CORPUS_EMPTY"
            response["annotations"]["rag"] = []
            response["confidence"] = None
            response["confidence_unscored"] = {"soil": "no_numeric_confidence"}
            result = evaluate_advisor_response(binding, response)
            counts[result["status"]] = counts.get(result["status"], 0) + 1
            self.assertEqual(result["domain_status"], "NOT_RUN")
        self.assertEqual(
            counts,
            {
                "ADVISOR_CONTRACT_PASS_ONLY": 55,
                "BLOCKED": 24,
                "ADVISOR_NEGATIVE_CONTRACT_PASS_ONLY": 1,
            },
        )

    def test_empty_rag_hits_for_knowledge_case_blocked(self):
        response = self.response()
        response["annotations"]["rag"] = []
        self.assertEqual(evaluate_advisor_response(self.binding, response)["status"], "BLOCKED")

    def test_kg_reference_cannot_upgrade_to_decision(self):
        response = self.response()
        response["annotations"]["graph_retrieval_expansion"]["decision_authority"] = "final"
        self.assertEqual(evaluate_advisor_response(self.binding, response)["status"], "FAIL")

    def test_advisory_decision_never_go(self):
        response = self.response()
        response["advisory"]["decision"] = "go"
        self.assertEqual(evaluate_advisor_response(self.binding, response)["status"], "FAIL")

    def test_missing_advisor_audit_is_inconclusive(self):
        response = self.response()
        response["audit_event"] = {"persisted": False}
        self.assertEqual(
            evaluate_advisor_response(self.binding, response)["status"], "INCONCLUSIVE"
        )

    def test_broken_identity_rejected(self):
        response = self.response()
        response["tenant_id"] = "tenant-B"
        self.assertEqual(evaluate_advisor_response(self.binding, response)["status"], "FAIL")

    def test_model_cannot_claim_calibrated_confidence(self):
        response = self.response()
        response["confidence_calibrated"] = True
        self.assertEqual(evaluate_advisor_response(self.binding, response)["status"], "FAIL")

    def test_invalid_field_identifier_rejected(self):
        with self.assertRaises(ValueError):
            build_binding(self.cases[5], tenant_id="tenant-A", field_id="../unsafe")

    def test_reserved_tenant_rejected(self):
        with self.assertRaises(ValueError):
            build_binding(self.cases[5], tenant_id="__global__", field_id="fld_test123")

    def test_response_shape_refusal(self):
        self.assertEqual(
            evaluate_advisor_response(self.binding, ["not", "object"])["status"], "FAIL"
        )

    def test_historical_memory_missing_is_inconclusive(self):
        response = self.response()
        response["evidence_ids"] = []
        self.assertEqual(
            evaluate_advisor_response(self.binding, response)["status"], "INCONCLUSIVE"
        )

    def test_malformed_evidence_ids_do_not_count_as_field_memory(self):
        for evidence_ids in (123, {"field-memory:fld_test123:events:2": True}):
            with self.subTest(evidence_ids=evidence_ids):
                response = self.response()
                response["evidence_ids"] = evidence_ids
                verdict = evaluate_advisor_response(self.binding, response)
                self.assertEqual(verdict["status"], "INCONCLUSIVE")
                self.assertIn("historical_field_memory_missing", verdict["missing"])

    def test_probe_limit_caps_requests_before_sending(self):
        source = (
            Path(__file__).resolve().parents[1]
            / "SAHOOL_Scenario_Pack_2026-11-30"
            / "scenarios.json"
        )
        with tempfile.TemporaryDirectory() as output_dir:
            output = Path(output_dir) / "manifest.json"
            args = [
                "ai_scenario_linker.py",
                "--scenarios",
                str(source),
                "--output",
                str(output),
                "--execute-sandbox",
                "--sandbox-url",
                "http://127.0.0.1:8000",
                "--case-id",
                "J01-C01",
                "--case-id",
                "J01-C02",
                "--limit",
                "1",
            ]
            with (
                patch.object(sys, "argv", args),
                patch.dict(os.environ, {"SAHOOL_AGENT_TOKEN": "fixture"}),
                patch.object(
                    ai_scenario_linker, "probe_sandbox", return_value={"status": "BLOCKED"}
                ) as probe,
                patch("builtins.print"),
            ):
                ai_scenario_linker.main()
            probe.assert_called_once()
            self.assertEqual(probe.call_args.args[0]["case_id"], "J01-C01")
            manifest = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(manifest["executed_count"], 1)
            self.assertEqual([entry["case_id"] for entry in manifest["probes"]], ["J01-C01"])

    def test_empty_rag_is_valid_for_explicit_negative_case_only(self):
        case = next(c for c in self.cases if c["id"] == "J02-C03")
        binding = build_binding(case, tenant_id="tenant-A", field_id="fld_test123")
        response = self.response()
        response["rag_available"] = False
        response["rag_unavailable_reason"] = "TENANT_CORPUS_EMPTY"
        response["annotations"]["rag"] = []
        self.assertEqual(
            evaluate_advisor_response(binding, response)["status"],
            "ADVISOR_NEGATIVE_CONTRACT_PASS_ONLY",
        )

    def test_empty_rag_without_reason_cannot_pass_negative_case(self):
        case = next(c for c in self.cases if c["id"] == "J02-C03")
        binding = build_binding(case, tenant_id="tenant-A", field_id="fld_test123")
        response = self.response()
        response["rag_available"] = False
        response["annotations"]["rag"] = []
        self.assertEqual(evaluate_advisor_response(binding, response)["status"], "INCONCLUSIVE")

    def test_probe_refuses_public_insecure_http(self):
        with self.assertRaisesRegex(ValueError, "HTTPS"):
            probe_sandbox(self.binding, base_url="http://example.net", service_token="not-real")

    def test_probe_refuses_url_embedded_credentials(self):
        with self.assertRaises(ValueError):
            probe_sandbox(
                self.binding, base_url="https://user:secret@example.net", service_token="not-real"
            )

    def test_no_decision_authority_in_rag(self):
        response = self.response()
        response["annotations"]["rag"][0]["decision_authority"] = "platform"
        self.assertEqual(evaluate_advisor_response(self.binding, response)["status"], "FAIL")

    def test_missing_source_revision_inconclusive(self):
        response = self.response()
        response["annotations"]["rag"][0]["source_revision"] = None
        self.assertEqual(
            evaluate_advisor_response(self.binding, response)["status"], "INCONCLUSIVE"
        )


if __name__ == "__main__":
    unittest.main()
