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


def test_a_directory_is_listed_once_in_a_run_and_again_in_the_next(tmp_path, monkeypatch):
    import json

    from scripts.ci import service_feature_ui_contract_gate as gate

    folder = tmp_path / "client"
    folder.mkdir()
    (folder / "one.py").write_text("first_witness\n", encoding="utf-8")
    evidence = [
        {"kind": kind, "roots": ["client"], "patterns": [pattern]}
        for kind, pattern in (("client", "first_witness"), ("test", "second_witness"))
    ]
    service = {"service": "fixture", "classification": "backend", "source": ["client"]}
    manifest = tmp_path / "fixture.json"
    manifest.write_text(
        json.dumps({"services": [{**service, "evidence": evidence}]}), encoding="utf-8"
    )
    original, listed = gate._iter_files, []
    monkeypatch.setattr(gate, "_iter_files", lambda root: listed.append(root) or original(root))
    assert gate.run_gate(tmp_path, manifest)[0] is False
    assert listed == [folder]
    (folder / "two.py").write_text("second_witness\n", encoding="utf-8")
    assert gate.run_gate(tmp_path, manifest)[0] is True  # the file added since is seen
    assert listed == [folder, folder]


def test_check_measures_and_writes_nothing(tmp_path, monkeypatch, capsys):
    import json

    from scripts.ci import service_feature_ui_contract_gate as gate

    (tmp_path / "one.py").write_text("witness\n", encoding="utf-8")
    evidence = [{"kind": "client", "roots": ["one.py"], "patterns": ["witness"]}]
    service = {"service": "fixture", "classification": "backend", "source": ["one.py"]}
    manifest = tmp_path / "fixture.json"
    argv = ["gate", "--repo", str(tmp_path), "--manifest", "fixture.json", "--report", "out/r.md"]
    argv += ["--json-report", "out/r.json"]

    def run(patterns, *flags):
        rows = [{**service, "evidence": [{**evidence[0], "patterns": patterns}]}]
        manifest.write_text(json.dumps({"services": rows}), encoding="utf-8")
        monkeypatch.setattr("sys.argv", [*argv, *flags])
        return gate.main()

    assert run(["witness"], "--check") == 0 and "PASS (1/1)" in capsys.readouterr().out
    assert run(["absent"], "--check") == 1 and "FAIL" in capsys.readouterr().out
    assert not (tmp_path / "out").exists()
    assert run(["witness"]) == 0
    assert json.loads((tmp_path / "out/r.json").read_text(encoding="utf-8"))["passed"] == 1
    ci = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    assert "service_feature_ui_contract_gate.py --check\n" in ci


def test_ui_route_witness_survives_a_full_page_of_test_matches(tmp_path):
    import json

    for name in ("frontend/src", "mobile/lib"):
        (tmp_path / name).mkdir(parents=True)
    for index in range(14):
        (tmp_path / f"frontend/src/a{index}.test.ts").write_text(
            "'/api/v1/fields'", encoding="utf-8"
        )
    for name in ("frontend/src/client.ts", "frontend/src/other.ts", "mobile/lib/client.dart"):
        (tmp_path / name).write_text("get('/api/v1/fields')", encoding="utf-8")
    manifest = tmp_path / "contracts.json"
    manifest.write_text(
        json.dumps(
            {
                "services": [
                    {
                        "service": "sample",
                        "source": ["frontend/src/client.ts"],
                        "evidence": [
                            {
                                "kind": "ui",
                                "roots": ["frontend", "mobile"],
                                "patterns": ["/api/v1/fields"],
                            }
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    ok, result = run_gate(tmp_path, manifest)
    assert ok
    group = result["services"][0]["evidence"][0]
    assert len(group["matches"]) == 12 and group["match_count"] == 17
    assert [m["path"] for m in group["ui_routes"]] == [
        "frontend/src/client.ts",
        "mobile/lib/client.dart",
    ]


def test_ui_route_excludes_imports_and_looks_past_comments(tmp_path):
    import json

    source = tmp_path / "mobile/lib/auth.dart"
    source.parent.mkdir(parents=True)
    source.write_text(
        "import 'package:features/auth/view.dart';\n"
        "// '/api/agent/'\n// '/auth/login'\nclient.post('/auth/login');",
        encoding="utf-8",
    )
    manifest = tmp_path / "contracts.json"
    manifest.write_text(
        json.dumps(
            {
                "services": [
                    {
                        "service": "auth",
                        "source": ["mobile/lib/auth.dart"],
                        "evidence": [
                            {
                                "kind": "ui",
                                "roots": ["mobile"],
                                "patterns": ["/auth/", "/api/agent/"],
                            }
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    _, result = run_gate(tmp_path, manifest)
    routes = result["services"][0]["evidence"][0]["ui_routes"]
    assert [(m["pattern"], m["line"]) for m in routes] == [("/auth/", 4)]
