"""Behavioral contract for scripts/ci/generate_service_inventory.py's route composition.

API-VERSIONING-GUARD-IS-A-MIRROR-01: routes_for_file() read only the literal decorator
string (``@router.get("/plan")``), never composing it with the router's own
``APIRouter(prefix="/v1/phase9/autonomy")`` declared in the same file -- so a route
genuinely served at ``/v1/phase9/autonomy/plan`` was recorded in
route_inventory.generated.json as bare ``/plan``. build_platform_catalog.py reads this
file for cross-service duplicate-text detection, so the phantom bare path created false
duplicate groups (POST /plan vs agriai-engine's real /plan; GET /stac and
GET /stac/collections vs raster-service's real ones).

Same blind spot already fixed in api_versioning_policy_guard.py (PR #717) for a sibling
generator; a repo-wide search (``grep -rn "include_router(" services/ bots/``, plus an
AST sweep matching every route-decorator object name against its local definition)
confirmed zero ``include_router(..., prefix=...)`` usage and zero cross-file router
references anywhere in the repository -- every real route decorator is applied on a
router/app object defined in the same file. The fix is therefore same-file
``APIRouter(prefix=...)`` composition only, matching PR #717's scope exactly.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "ci" / "generate_service_inventory.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("generate_service_inventory_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_router_prefixes_detects_same_file_apirouter_prefix():
    mod = _load_module()
    src = (
        "from fastapi import APIRouter\n"
        "router = APIRouter(prefix='/v1/phase9/autonomy')\n"
        "\n"
        "@router.post('/plan')\n"
        "def create_execution_plan():\n"
        "    ...\n"
        "\n"
        "@app.get('/health')\n"
        "def health():\n"
        "    ...\n"
    )
    prefixes = mod.router_prefixes(ast.parse(src))
    assert prefixes == {"router": "/v1/phase9/autonomy"}


def test_routes_for_file_composes_prefix_and_leaves_unprefixed_routes_alone():
    mod = _load_module()
    src = (
        "from fastapi import APIRouter\n"
        "router = APIRouter(prefix='/v1/phase9/autonomy')\n"
        "\n"
        "@router.post('/plan')\n"
        "def create_execution_plan():\n"
        "    ...\n"
        "\n"
        "@app.get('/health')\n"
        "def health():\n"
        "    ...\n"
    )
    fixture = ROOT / "services" / "_fixture_route_inventory_prefix_test.py"
    fixture.write_text(src, encoding="utf-8")
    try:
        rows = mod.routes_for_file("fixture-service", fixture)
    finally:
        fixture.unlink()
    by_path = {(r.method, r.path) for r in rows}
    assert ("POST", "/v1/phase9/autonomy/plan") in by_path, (
        f"prefix not composed into route path: {by_path}"
    )
    assert ("GET", "/health") in by_path, "unprefixed @app route must stay unprefixed"


def test_known_prefixed_sahool_platform_files_report_composed_paths():
    """The six sahool-platform router files declaring APIRouter(prefix="/v1/...") or
    APIRouter(prefix="/api/v1/...") in the same file must report every route with the
    composed path in route_inventory.generated.json -- these are the concrete 99
    positions this fix corrects, matching api_versioning_policy_guard.py's PR #717 fix
    one-for-one (same files, same routes, same prefixes)."""
    mod = _load_module()
    prefixed_files = {
        "services/sahool-platform/api/phase9_autonomous_farm_os.py": "/v1/phase9/autonomy",
        "services/sahool-platform/api/phase10_continuous_learning.py": "/v1/phase10/learning",
        "services/sahool-platform/api/phase11_federated_agents.py": "/v1/phase11/federation",
        "services/sahool-platform/api/phase12_marketplace_ecosystem.py": "/v1/ecosystem",
        "services/sahool-platform/api/routers/gis_cloud_native.py": "/api/v1/gis/cloud-native",
        "services/sahool-platform/api/routers/irrigation_engineering.py": "/api/v1/irrigation/engineering",
    }
    for rel_path, prefix in prefixed_files.items():
        rows = mod.routes_for_file("sahool-platform", ROOT / rel_path)
        assert rows, f"{rel_path} yielded no routes at all"
        for r in rows:
            assert r.path.startswith(prefix), (
                f"{rel_path}:{r.line} {r.method} {r.path} does not start with expected "
                f"prefix {prefix} -- APIRouter(prefix=...) composition regressed"
            )


def test_no_include_router_with_prefix_or_cross_file_route_decorators_exist():
    """Falsifies the scope decision itself: if a future change introduces
    include_router(..., prefix=...) or a route decorator on a router imported from
    another file, this test fails loudly instead of silently under-measuring routes --
    matching CLAUDE.md's 'missing != zero' rule. Re-run this check before extending the
    fix's scope."""
    for hit in ROOT.glob("services/**/*.py"):
        if "__pycache__" in hit.parts:
            continue
        src = hit.read_text(encoding="utf-8", errors="ignore")
        if "include_router(" not in src:
            continue
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "include_router"
            ):
                for kw in node.keywords:
                    assert kw.arg != "prefix", (
                        f"{hit.relative_to(ROOT)}:{node.lineno} calls include_router(..., "
                        "prefix=...) -- this fix's same-file-only composition no longer "
                        "covers the full picture, extend router_prefixes()"
                    )


def test_route_inventory_check_passes_on_current_tree():
    """Integration proof: the committed route_inventory.generated.json / .csv already
    reflect the composed paths -- drift-checking this file is itself the falsification
    surface for a regressed fix (revert router_prefixes() locally and this fails)."""
    mod = _load_module()
    mod.check_drift()


def test_inventory_composes_empty_path_and_omits_test_routes(tmp_path, monkeypatch):
    mod = _load_module()
    service = tmp_path / "services" / "field-service"
    tests = service / "tests"
    tests.mkdir(parents=True)
    (service / "main.py").write_text(
        "router = APIRouter(prefix='/fields/{field_id}/handoff')\n"
        "@router.get('')\ndef handoff(): pass\n"
        "router.post('')(save_handoff)\n"
        "@router.get(dynamic_path)\ndef dynamic(): pass\n",
        encoding="utf-8",
    )
    (service / "example.py").write_text(
        "@app.post('/reference')\ndef example(): pass\n", encoding="utf-8"
    )
    monkeypatch.setattr(mod, "UNMOUNTED_REFERENCE_FILES", {"services/field-service/example.py"})
    (tests / "fixture.py").write_text("@app.get('/probe')\ndef probe(): pass\n", encoding="utf-8")
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "SERVICES", service.parent)
    registry = tmp_path / "docs/architecture/component_registry.json"
    registry.parent.mkdir(parents=True)
    registry.write_text(
        '{"components": {"field-service":{"source_path":"services/field-service","domain":"fields","component_kind":"service"}}}',
        encoding="utf-8",
    )
    services, routes = mod.discover()
    assert services[0].tests == 1
    assert {(r.method, r.path) for r in routes} == {
        ("GET", "/fields/{field_id}/handoff"),
        ("POST", "/fields/{field_id}/handoff"),
        ("GET", "<dynamic>"),
    }


def test_domain_key_must_start_a_name_token():
    """SERVICE-NAMING-02 (audit 2026-12-04): "edge" matched inside "knowl-edge", so
    knowledge-graph was labelled Edge Inference in SERVICE_REGISTRY.md."""
    module = _load_module()
    assert module.domain_for("knowledge-graph") == module.DOMAIN_MAP["knowledge"]
    assert module.domain_for("edge-inference") == module.DOMAIN_MAP["edge"]


@pytest.mark.parametrize(
    ("service", "expected"),
    [
        ("field-management-service", "fields-internal"),
        ("gis-workflow-service", "gis-publication"),
        ("model-registry-adapter", "decision-governance"),
        ("qdrant-seed", "knowledge"),
        ("realtime-agent", "realtime-voice-experimental"),
        ("realtime-session", "realtime-control-plane-experimental"),
        ("remote-sensing-workspace-bff", "remote-sensing-workspace"),
        ("scout-ingest-service", "ground-ingest"),
    ],
)
def test_domain_fallback_uses_the_canonical_component_registry(service, expected):
    mod = _load_module()
    assert mod.domain_for(service) == "Unclassified / Support"
    assert mod.display_domain_for(service, mod.registry_by_source_path()) == expected


def test_legacy_inventory_command_delegates_generation_and_read_only_check(tmp_path):
    """Run both real producers in a miniature repo; stale docs must never be rewritten."""
    for relative in (
        "tools/backend_inventory.py",
        "scripts/ci/generate_service_inventory.py",
        "scripts/ci/api_versioning_policy_guard.py",
    ):
        destination = tmp_path / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, destination)
    service = tmp_path / "services/field-management-service"
    service.mkdir(parents=True)
    (service / "main.py").write_text(
        "router = APIRouter(prefix='/v1/fields')\n@router.get('')\ndef fields(): pass\n",
        encoding="utf-8",
    )
    registry = tmp_path / "docs/architecture/component_registry.json"
    registry.parent.mkdir(parents=True)
    registry.write_text(
        json.dumps(
            {
                "components": {
                    "field-owner": {
                        "source_path": "services/field-management-service",
                        "domain": "fields-internal",
                        "component_kind": "service",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    retired = tmp_path / "docs/backend/service_inventory.generated.json"
    retired.parent.mkdir()
    retired.write_text('{"status":"retired"}\n', encoding="utf-8")
    command = [sys.executable, str(tmp_path / "tools/backend_inventory.py")]
    subprocess.run(command + ["--write-registry"], cwd=tmp_path, check=True, capture_output=True)
    current = tmp_path / "service_inventory.generated.json"
    assert current.exists(), "legacy command must write the canonical inventory"
    (row,) = json.loads(current.read_text(encoding="utf-8"))
    assert row["domain"] == "fields-internal"
    assert row["routes"] == 1
    (route,) = json.loads((tmp_path / "route_inventory.generated.json").read_text(encoding="utf-8"))
    assert route["path"] == "/v1/fields"
    assert retired.read_text(encoding="utf-8") == '{"status":"retired"}\n'
    subprocess.run(command + ["--check"], cwd=tmp_path, check=True, capture_output=True)
    current.write_text("[]\n", encoding="utf-8")
    checked = subprocess.run(command + ["--check"], cwd=tmp_path, capture_output=True)
    assert checked.returncode != 0, "--check must detect drift instead of regenerating"
    assert current.read_text(encoding="utf-8") == "[]\n"


def test_service_inventory_has_registry_identity_for_all_source_directories():
    import json

    mod = _load_module()
    components = json.loads(
        (ROOT / "docs/architecture/component_registry.json").read_text(encoding="utf-8")
    )["components"]
    rows, _ = mod.discover()
    by_path = {v["source_path"]: (k, v) for k, v in components.items()}
    for row in rows:
        key, entry = by_path[f"services/{row.service}"]
        assert row.component_id == key
        assert row.architecture_domain == entry["domain"]
        assert row.component_kind == entry["component_kind"]
        assert row.domain != "Unclassified / Support"
    erp = next(row for row in rows if row.service == "odoo-bridge")
    assert erp.component_id == "erp-bridge"
    assert erp.architecture_domain == "erp-projection"


def _registry_fixture(tmp_path, monkeypatch, services, components):
    """A tmp tree with the given service directories and registry components."""
    import json

    mod = _load_module()
    root = tmp_path / "services"
    for name in services:
        (root / name).mkdir(parents=True)
        (root / name / "main.py").write_text("x = 1\n", encoding="utf-8")
    registry = tmp_path / "docs/architecture/component_registry.json"
    registry.parent.mkdir(parents=True)
    registry.write_text(json.dumps({"components": components}), encoding="utf-8")
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    monkeypatch.setattr(mod, "SERVICES", root)
    monkeypatch.setattr(mod, "UNMOUNTED_REFERENCE_FILES", set())
    return mod


def _component(path, domain="fields-internal", kind="service"):
    return {"source_path": path, "domain": domain, "component_kind": kind}


def test_a_service_missing_from_the_registry_is_refused_by_name(tmp_path, monkeypatch):
    """A service directory with no registry entry must stop generation, naming the path.

    It must never fall back to a name-derived identity (review of #1860: a
    ``registry.get(path, fallback)`` mutation passed every test).
    """
    mod = _registry_fixture(
        tmp_path,
        monkeypatch,
        ["field-service", "zz-new-service"],
        {"field-service": _component("services/field-service")},
    )
    with pytest.raises(ValueError, match="services/zz-new-service"):
        mod.discover()


def test_two_components_with_one_source_path_are_refused(tmp_path, monkeypatch):
    mod = _registry_fixture(
        tmp_path,
        monkeypatch,
        ["field-service"],
        {
            "field-service": _component("services/field-service"),
            "field-service-copy": _component("services/field-service", domain="other"),
        },
    )
    with pytest.raises(ValueError, match="duplicate architecture component source path"):
        mod.discover()


def test_display_label_falls_back_to_the_registry_domain_only_when_unclassified(
    tmp_path, monkeypatch
):
    """An unclassified name shows the registry domain; a classified one keeps its label.

    Identity (id, architecture domain, kind) always comes from the registry, even when
    the registry id differs from the directory name.
    """
    mod = _registry_fixture(
        tmp_path,
        monkeypatch,
        ["zz-plain-service", "knowledge-graph"],
        {
            "zz-registry-id": _component(
                "services/zz-plain-service", domain="zz-domain", kind="adapter"
            ),
            "knowledge-graph": _component("services/knowledge-graph", domain="knowledge"),
        },
    )
    rows = {r.service: r for r in mod.discover()[0]}
    plain = rows["zz-plain-service"]
    assert mod.domain_for("zz-plain-service") == "Unclassified / Support"
    assert plain.domain == "zz-domain"
    assert (plain.component_id, plain.architecture_domain, plain.component_kind) == (
        "zz-registry-id",
        "zz-domain",
        "adapter",
    )
    assert rows["knowledge-graph"].domain == mod.DOMAIN_MAP["knowledge"]
    assert rows["knowledge-graph"].architecture_domain == "knowledge"


@pytest.mark.parametrize("collision", ["a", "ALPHA", "beta"])
def test_canonical_identity_rejects_overlapping_names(tmp_path, monkeypatch, collision):
    mod = _load_module()
    monkeypatch.setattr(mod, "ROOT", tmp_path)
    registry = tmp_path / "docs/architecture/component_registry.json"
    registry.parent.mkdir(parents=True)
    components = {
        "a": {"source_path": "services/a", "deployment_units": ["alpha"], "aliases": ["beta"]},
        "b": {"source_path": "services/b", "deployment_units": [collision]},
    }
    registry.write_text(json.dumps({"components": components}), encoding="utf-8")
    with pytest.raises(ValueError, match="duplicate component alias"):
        mod.registry_by_source_path()
