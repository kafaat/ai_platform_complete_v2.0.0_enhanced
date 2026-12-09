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
        cls.binding["expected_memory"] = {
            "as_of": "2026-12-04T10:00:00Z",
            "windows": [{"label": "S1", "start": "2025-01-01", "end": "2026-01-01"}],
        }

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
                "canonical_field_state": {
                    "schema_version": "canonical_field_state.v1",
                    "field_id": "fld_test123",
                    "as_of_time": "2026-12-04T09:00:00Z",
                    "ai_context_pack": {
                        "tenant_id": "tenant-A",
                        "field_id": "fld_test123",
                        "generated_at": "2026-12-04T09:00:01Z",
                        "operations_timeline": {
                            "available": True,
                            "events": [
                                {"event_id": "old-event", "occurred_at": "2025-06-01T12:00:00Z"}
                            ],
                        },
                        "imagery_timeline": {"available": True, "per_indicator": {}},
                    },
                },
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
            fixture = Path(output_dir) / "sandbox.json"
            fixture.write_text(json.dumps(self.sandbox_fixture()), encoding="utf-8")
            args = [
                "ai_scenario_linker.py",
                "--scenarios",
                str(source),
                "--output",
                str(output),
                "--execute-sandbox",
                "--sandbox-url",
                "http://127.0.0.1:8000",
                "--sandbox-fixture",
                str(fixture),
                "--tenant-id",
                "tenant-A",
                "--field-id",
                "fld_test123",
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

    def negative_binding(self):
        return build_binding(
            next(c for c in self.cases if c["id"] == "J02-C03"),
            tenant_id="tenant-A",
            field_id="fld_test123",
        )

    def held_response(self, reason="approval_expired"):
        response = self.response()
        response["annotations"]["rag"] = []
        response["annotations"]["unverified_seed_references"] = [
            {"chunk_id": "held-1", "generation_hold_reason": reason}
        ]
        response["annotations"]["rag_retrieval"] = {"available": True}
        response["rag_unavailable_reason"] = None
        response["evidence_sources"] = [
            {"key": "rag", "available": False, "count": 0, "result_status": "no_results"}
        ]
        return response

    def sandbox_fixture(self):
        return {
            "schema": "sahool.agri_ai_probe_fixture.v1",
            "environment": "sandbox",
            "synthetic_data": True,
            "base_url": "http://127.0.0.1:8000",
            "tenant_id": "tenant-A",
            "field_id": "fld_test123",
            "allow_audit_and_projection_writes": True,
        }

    def test_citation_scope_containers_fail_without_crashing(self):
        for tenant in ([], ["tenant-A"], {"id": "tenant-A"}, True, 1):
            with self.subTest(tenant=tenant):
                response = self.response()
                response["annotations"]["rag"][0]["tenant_id"] = tenant
                try:
                    result = evaluate_advisor_response(self.binding, response)
                except TypeError as exc:
                    self.fail(f"malformed citation scope must produce a verdict, not {exc}")
                self.assertEqual(result["status"], "FAIL")
                self.assertIn("foreign_or_unscoped_rag_annotation", result["problems"])

    def test_citation_provenance_requires_nonblank_strings(self):
        for field in (
            "document_id",
            "chunk_id",
            "source_uri",
            "source_revision",
            "publisher",
            "license",
        ):
            for value in (" ", True, 1, ["value"], {"value": "present"}):
                with self.subTest(field=field, value=value):
                    response = self.response()
                    item = response["annotations"]["rag"][0]
                    item.update(tenant_id="__global__", publisher="fixture", license="fixture-only")
                    item[field] = value
                    result = evaluate_advisor_response(self.binding, response)
                    self.assertEqual(result["status"], "INCONCLUSIVE")
                    self.assertEqual(result["domain_status"], "NOT_RUN")

    def test_citation_uri_must_be_absolute_and_well_formed(self):
        for uri in (
            "relative/path",
            "https://",
            "https://[broken",
            "https://has space.test/doc",
            "https://example.test:invalid/doc",
            "\u0000https://example.test/doc",
        ):
            with self.subTest(uri=uri):
                response = self.response()
                response["annotations"]["rag"][0]["source_uri"] = uri
                self.assertEqual(
                    evaluate_advisor_response(self.binding, response)["status"], "INCONCLUSIVE"
                )

    def test_held_reference_cannot_be_used_as_positive_citation(self):
        response = self.response()
        response["annotations"]["rag"][0]["generation_hold_reason"] = "approval_expired"
        self.assertEqual(evaluate_advisor_response(self.binding, response)["status"], "FAIL")

    def test_reachable_rag_with_expected_held_references_passes_negative_contract(self):
        for reason in (
            "approval_expired",
            "no_approval_record",
            "seed_claim_not_verified_against_original",
        ):
            with self.subTest(reason=reason):
                result = evaluate_advisor_response(
                    self.negative_binding(), self.held_response(reason)
                )
                self.assertEqual(result["status"], "ADVISOR_NEGATIVE_CONTRACT_PASS_ONLY")
                self.assertEqual(result["negative_rag_state"], "references_withheld")
                self.assertEqual(result["domain_status"], "NOT_RUN")

    def test_negative_absence_reason_must_be_recognized_scalar(self):
        for reason in (
            " ",
            "unknown_reason",
            {"code": "TENANT_CORPUS_EMPTY"},
            ["TENANT_CORPUS_EMPTY"],
        ):
            with self.subTest(reason=reason):
                response = self.response()
                response.update(rag_available=False, rag_unavailable_reason=reason)
                response["annotations"]["rag"] = []
                self.assertEqual(
                    evaluate_advisor_response(self.negative_binding(), response)["status"],
                    "INCONCLUSIVE",
                )

    def test_negative_transport_codes_remain_distinct_from_empty_corpus(self):
        for reason in (
            "TENANT_CORPUS_EMPTY",
            "rag_retrieval_unavailable",
            "rag_upstream_http_424",
            "rag_upstream_http_503",
            "rag_transport_unavailable",
        ):
            with self.subTest(reason=reason):
                response = self.response()
                response.update(rag_available=False, rag_unavailable_reason=reason)
                response["annotations"]["rag"] = []
                result = evaluate_advisor_response(self.negative_binding(), response)
                self.assertEqual(result["status"], "ADVISOR_NEGATIVE_CONTRACT_PASS_ONLY")
                self.assertEqual(
                    result["negative_rag_state"],
                    "empty_corpus" if reason == "TENANT_CORPUS_EMPTY" else "retrieval_unavailable",
                )

    def test_negative_held_pointer_needs_identified_expected_reason(self):
        for pointer in (
            {},
            {"chunk_id": "x"},
            {"chunk_id": [], "generation_hold_reason": "approval_expired"},
            {"chunk_id": "x", "generation_hold_reason": "question_crop_unknown"},
            {"chunk_id": "x", "generation_hold_reason": ["approval_expired"]},
            "not-object",
        ):
            with self.subTest(pointer=pointer):
                response = self.held_response()
                response["annotations"]["unverified_seed_references"].append(pointer)
                self.assertEqual(
                    evaluate_advisor_response(self.negative_binding(), response)["status"],
                    "INCONCLUSIVE",
                )

    def test_negative_held_pointer_cannot_leak_text_or_scope(self):
        for field, value in (
            ("text", "held excerpt"),
            ("content", "held excerpt"),
            ("snippet", "held excerpt"),
            ("tenant_id", "tenant-B"),
            ("decision_authority", "final"),
        ):
            with self.subTest(field=field):
                response = self.held_response()
                response["annotations"]["unverified_seed_references"][0][field] = value
                self.assertEqual(
                    evaluate_advisor_response(self.negative_binding(), response)["status"], "FAIL"
                )

    def test_negative_contract_rejects_contradictory_retrieval_cards(self):
        for container, key, value in (
            ("retrieval", "available", False),
            ("card", "count", 1),
            ("card", "available", True),
            ("card", "result_status", "has_results"),
        ):
            with self.subTest(container=container, key=key):
                response = self.held_response()
                target = (
                    response["annotations"]["rag_retrieval"]
                    if container == "retrieval"
                    else response["evidence_sources"][0]
                )
                target[key] = value
                result = evaluate_advisor_response(self.negative_binding(), response)
                self.assertEqual(result["status"], "FAIL")
                self.assertIn("negative_rag_evidence_conflict", result["problems"])

    def test_negative_held_pointer_does_not_satisfy_positive_knowledge_case(self):
        result = evaluate_advisor_response(self.binding, self.held_response())
        self.assertEqual(result["status"], "BLOCKED")

    def test_negative_usable_reference_always_fails_even_when_other_references_held(self):
        response = self.held_response()
        response["annotations"]["rag"] = self.response()["annotations"]["rag"]
        self.assertEqual(
            evaluate_advisor_response(self.negative_binding(), response)["status"], "FAIL"
        )

    def test_memory_prefix_without_dated_records_cannot_pass(self):
        response = self.response()
        del response["annotations"]["canonical_field_state"]
        result = evaluate_advisor_response(self.binding, response)
        self.assertEqual(result["status"], "INCONCLUSIVE")
        self.assertIn("historical_context_missing", result["missing"])

    def test_memory_dates_without_declared_season_window_cannot_pass(self):
        binding = copy.deepcopy(self.binding)
        del binding["expected_memory"]
        result = evaluate_advisor_response(binding, self.response())
        self.assertEqual(result["status"], "INCONCLUSIVE")
        self.assertIn("historical_memory_expectation_missing", result["missing"])

    def test_current_scene_and_requested_weather_range_do_not_prove_previous_season(self):
        response = self.response()
        pack = response["annotations"]["canonical_field_state"]["ai_context_pack"]
        pack["operations_timeline"]["events"] = []
        pack["imagery_timeline"] = {
            "unique_scene_dates": 1,
            "per_indicator": {"NDVI": {"dates": ["2026-12-04"]}},
        }
        pack["weather_history"] = {"days": 730, "since": "2024-12-04", "until": "2026-12-04"}
        response["evidence_ids"] = ["field-memory:fld_test123:imagery:1"]
        self.assertEqual(
            evaluate_advisor_response(self.binding, response)["status"], "INCONCLUSIVE"
        )

    def test_valid_dated_history_returns_witness_without_domain_pass(self):
        result = evaluate_advisor_response(self.binding, self.response())
        self.assertEqual(result["status"], "ADVISOR_CONTRACT_PASS_ONLY")
        self.assertEqual(result["domain_status"], "NOT_RUN")
        witness = result["historical_memory_witnesses"][0]
        self.assertEqual(witness["window"], "S1")
        self.assertEqual(witness["record_id"], "old-event")
        self.assertEqual(witness["observed_at"], "2025-06-01T12:00:00Z")

    def test_two_season_memory_requires_records_in_both_windows(self):
        for case in (
            c for c in self.cases if c["id"] in {"J14-C01", "J14-C02", "J14-C03", "J14-C04"}
        ):
            with self.subTest(case=case["id"]):
                binding = build_binding(case, tenant_id="tenant-A", field_id="fld_test123")
                binding["expected_memory"] = copy.deepcopy(self.binding["expected_memory"])
                binding["expected_memory"]["windows"].insert(
                    0, {"label": "S0", "start": "2024-01-01", "end": "2025-01-01"}
                )
                response = self.response()
                self.assertEqual(
                    evaluate_advisor_response(binding, response)["status"], "INCONCLUSIVE"
                )
                pack = response["annotations"]["canonical_field_state"]["ai_context_pack"]
                pack["imagery_timeline"] = {
                    "per_indicator": {"NDVI": {"dates": [{"date": "2024-06-01"}]}}
                }
                result = evaluate_advisor_response(binding, response)
                self.assertEqual(result["status"], "ADVISOR_CONTRACT_PASS_ONLY")
                self.assertEqual(
                    {w["window"] for w in result["historical_memory_witnesses"]}, {"S0", "S1"}
                )

    def test_future_or_malformed_record_cannot_be_hidden_by_valid_older_record(self):
        for observed_at in ("2026-12-05T00:00:00Z", "not-a-date", "2025-06-01T12:00:00"):
            with self.subTest(observed_at=observed_at):
                response = self.response()
                response["annotations"]["canonical_field_state"]["ai_context_pack"][
                    "operations_timeline"
                ]["events"].append({"event_id": "contradiction", "occurred_at": observed_at})
                self.assertEqual(
                    evaluate_advisor_response(self.binding, response)["status"], "INCONCLUSIVE"
                )

    def test_new_snapshot_cannot_certify_earlier_decision_cutoff(self):
        for container, key in (("state", "as_of_time"), ("pack", "generated_at")):
            with self.subTest(container=container):
                response = self.response()
                state = response["annotations"]["canonical_field_state"]
                target = state if container == "state" else state["ai_context_pack"]
                target[key] = "2026-12-04T10:00:01Z"
                self.assertEqual(
                    evaluate_advisor_response(self.binding, response)["status"], "INCONCLUSIVE"
                )

    def test_history_pack_and_record_identity_mismatch_fails(self):
        for location, key, value in (
            ("state", "field_id", "fld_other"),
            ("pack", "tenant_id", "tenant-B"),
            ("pack", "field_id", "fld_other"),
            ("event", "tenant_id", ["tenant-A"]),
            ("event", "field_id", "fld_other"),
        ):
            with self.subTest(location=location, key=key):
                response = self.response()
                state = response["annotations"]["canonical_field_state"]
                pack = state["ai_context_pack"]
                target = (
                    state
                    if location == "state"
                    else pack
                    if location == "pack"
                    else pack["operations_timeline"]["events"][0]
                )
                target[key] = value
                self.assertEqual(
                    evaluate_advisor_response(self.binding, response)["status"], "FAIL"
                )

    def test_probe_requires_declared_synthetic_sandbox_and_known_write_effects(self):
        invalid = [None]
        for key, value in (
            ("environment", "production"),
            ("synthetic_data", False),
            ("allow_audit_and_projection_writes", False),
            ("tenant_id", "tenant-B"),
            ("field_id", "fld_other"),
            ("base_url", "https://other.example.test"),
        ):
            fixture = self.sandbox_fixture()
            fixture[key] = value
            invalid.append(fixture)
        for fixture in invalid:
            with self.subTest(fixture=fixture):
                binding = copy.deepcopy(self.binding)
                binding["sandbox_fixture"] = fixture
                with patch.object(ai_scenario_linker.request, "build_opener") as opener:
                    opener.return_value.open.return_value.__enter__.return_value.read.return_value = json.dumps(
                        self.response()
                    ).encode()
                    with self.assertRaisesRegex(ValueError, "sandbox fixture"):
                        probe_sandbox(
                            binding, base_url="http://127.0.0.1:8000", service_token="fixture"
                        )
                    opener.assert_not_called()

    def test_advisor_audit_rows_cannot_witness_past_farm_memory(self):
        response = self.response()
        pack = response["annotations"]["canonical_field_state"]["ai_context_pack"]
        pack["operations_timeline"]["events"][0]["event_type"] = "ai.suggestion.generated"
        self.assertEqual(
            evaluate_advisor_response(self.binding, response)["status"], "INCONCLUSIVE"
        )

    def test_memory_windows_are_half_open_and_timezone_aware(self):
        for observed_at, expected in (
            ("2025-01-01T00:00:00Z", "ADVISOR_CONTRACT_PASS_ONLY"),
            ("2025-01-01T03:00:00+03:00", "ADVISOR_CONTRACT_PASS_ONLY"),
            ("2024-12-31T23:59:59Z", "INCONCLUSIVE"),
            ("2026-01-01T00:00:00Z", "INCONCLUSIVE"),
        ):
            with self.subTest(observed_at=observed_at):
                response = self.response()
                response["annotations"]["canonical_field_state"]["ai_context_pack"][
                    "operations_timeline"
                ]["events"][0]["occurred_at"] = observed_at
                self.assertEqual(
                    evaluate_advisor_response(self.binding, response)["status"], expected
                )

    def test_invalid_memory_configuration_never_passes(self):
        invalid = []
        for as_of in ("2026-12-04", "2026-12-04T10:00:00", {"time": "2026-12-04T10:00:00Z"}):
            expectation = copy.deepcopy(self.binding["expected_memory"])
            expectation["as_of"] = as_of
            invalid.append(expectation)
        for start, end in (
            ("2026-01-01", "2025-01-01"),
            ("2025-01-01", "2025-01-01"),
            ("2025-01-01", "2027-01-01"),
        ):
            expectation = copy.deepcopy(self.binding["expected_memory"])
            expectation["windows"][0].update(start=start, end=end)
            invalid.append(expectation)
        for expectation in invalid:
            with self.subTest(expectation=expectation):
                binding = copy.deepcopy(self.binding)
                binding["expected_memory"] = expectation
                result = evaluate_advisor_response(binding, self.response())
                self.assertEqual(result["status"], "INCONCLUSIVE")
                self.assertIn("historical_memory_expectation_invalid", result["missing"])

    def test_valid_probe_records_possible_writes_and_operator_only_isolation(self):
        binding = copy.deepcopy(self.binding)
        binding["sandbox_fixture"] = self.sandbox_fixture()
        with patch.object(ai_scenario_linker.request, "build_opener") as opener:
            opener.return_value.open.return_value.__enter__.return_value.read.return_value = (
                json.dumps(self.response()).encode()
            )
            result = probe_sandbox(
                binding, base_url="http://127.0.0.1:8000", service_token="fixture"
            )
            sent_request = opener.return_value.open.call_args.args[0]
        self.assertEqual(result["status"], "ADVISOR_CONTRACT_PASS_ONLY")
        self.assertEqual(result["isolation_basis"], "operator_declaration_not_remote_verification")
        self.assertIn("canonical_field_state_recompute_and_upsert", result["possible_side_effects"])
        self.assertEqual(json.loads(sent_request.data), binding["advisor_request"])
        self.assertNotIn("expected_memory", json.loads(sent_request.data))

    def test_failed_probe_still_declares_possible_projection_writes(self):
        binding = copy.deepcopy(self.binding)
        binding["sandbox_fixture"] = self.sandbox_fixture()
        with patch.object(ai_scenario_linker.request, "build_opener") as opener:
            opener.return_value.open.side_effect = TimeoutError("fixture-timeout")
            result = probe_sandbox(
                binding, base_url="http://127.0.0.1:8000", service_token="fixture"
            )
        self.assertEqual(result["status"], "BLOCKED")
        self.assertIn("canonical_field_state_recompute_and_upsert", result["possible_side_effects"])

    def test_legacy_quarantined_seed_identity_is_not_a_usable_reference(self):
        for key, value in (
            ("chunk_id", "seed:100"),
            ("chunk_id", "seed:153"),
            ("document_id", "reference:FAO:100"),
        ):
            with self.subTest(key=key, value=value):
                response = self.response()
                response["annotations"]["rag"][0][key] = value
                result = evaluate_advisor_response(self.binding, response)
                self.assertEqual(result["status"], "FAIL")
                self.assertIn("withheld_reference_in_usable_rag", result["problems"])

    def test_surrogate_text_in_json_citation_returns_verdict_without_digest_crash(self):
        for held in (False, True):
            with self.subTest(held=held):
                response = self.held_response() if held else self.response()
                collection = "unverified_seed_references" if held else "rag"
                response["annotations"][collection][0]["chunk_id"] = "\ud800"
                # JSON permits the escaped code unit, but it is not valid UTF-8 text.
                response = json.loads(json.dumps(response))
                try:
                    result = evaluate_advisor_response(
                        self.negative_binding() if held else self.binding, response
                    )
                except UnicodeEncodeError as exc:
                    self.fail(f"JSON text must yield a verdict, not a digest crash: {exc}")
                self.assertEqual(result["status"], "INCONCLUSIVE")
                self.assertEqual(len(result["response_sha256"]), 64)

    def test_unavailable_history_sources_cannot_supply_memory_witnesses(self):
        for source in ("operations", "imagery", "indicator"):
            for availability in (False, "true", 1):
                with self.subTest(source=source, availability=availability):
                    response = self.response()
                    pack = response["annotations"]["canonical_field_state"]["ai_context_pack"]
                    if source == "operations":
                        pack["operations_timeline"]["available"] = availability
                    else:
                        pack["operations_timeline"]["events"] = []
                        pack["imagery_timeline"] = {
                            "available": True,
                            "per_indicator": {"NDVI": {"available": True, "dates": ["2025-06-01"]}},
                        }
                        target = (
                            pack["imagery_timeline"]
                            if source == "imagery"
                            else pack["imagery_timeline"]["per_indicator"]["NDVI"]
                        )
                        target["available"] = availability
                    self.assertEqual(
                        evaluate_advisor_response(self.binding, response)["status"], "INCONCLUSIVE"
                    )


if __name__ == "__main__":
    unittest.main()
