from pathlib import Path

import pytest

from scripts.ci.service_feature_ui_contract_gate import run_gate

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]


def test_service_feature_ui_contract_gate_passes_current_inventory():
    ok, result = run_gate(ROOT, ROOT / "config/service_feature_ui_contracts.json")
    assert ok, result["failures"]
    inventory = __import__("json").loads(
        (ROOT / "service_inventory.generated.json").read_text(encoding="utf-8")
    )
    inventory_services = (
        inventory.get("services", inventory) if isinstance(inventory, dict) else inventory
    )
    assert result["service_count"] == len(inventory_services)
    assert result["failed"] == 0
    assert result["inventory_totality"] == "pass"


def test_service_feature_ui_contract_gate_tracks_backend_only_services():
    ok, result = run_gate(ROOT, ROOT / "config/service_feature_ui_contracts.json")
    assert ok
    by_name = {row["service"]: row for row in result["services"]}
    for name in [
        "sam2-inference",
        "rag-retrieval",
        "knowledge-graph",
        "weather-signal-engine",
        "raster-tiler-service",
        "erp-bridge",
    ]:
        row = by_name[name]
        assert row["status"] == "pass"
        assert any(evidence["match_count"] > 0 for evidence in row["evidence"])


def test_evidence_cache_scoped_to_single_run(tmp_path, monkeypatch):
    import json

    from scripts.ci import service_feature_ui_contract_gate as gate

    source = tmp_path / "source.py"
    source.write_text("first_witness\nsecond_witness\n", encoding="utf-8")
    manifest = tmp_path / "fixture.json"
    manifest.write_text(
        json.dumps(
            {
                "services": [
                    {
                        "service": "fixture",
                        "classification": "backend",
                        "source": ["source.py"],
                        "evidence": [
                            {
                                "kind": "client",
                                "roots": ["source.py"],
                                "patterns": ["first_witness"],
                            },
                            {
                                "kind": "test",
                                "roots": ["source.py"],
                                "patterns": ["second_witness"],
                            },
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    original = gate._read_text
    calls = []

    def measured(path):
        calls.append(path)
        return original(path)

    monkeypatch.setattr(gate, "_read_text", measured)
    ok, result = gate.run_gate(tmp_path, manifest)
    assert ok
    assert calls == [source]
    assert [row["matches"][0]["line"] for row in result["services"][0]["evidence"]] == [1, 2]

    source.write_text("first_witness\n", encoding="utf-8")
    ok, result = gate.run_gate(tmp_path, manifest)
    assert not ok
    assert calls == [source, source]
    assert result["services"][0]["evidence"][1]["missing_patterns"] == ["second_witness"]
