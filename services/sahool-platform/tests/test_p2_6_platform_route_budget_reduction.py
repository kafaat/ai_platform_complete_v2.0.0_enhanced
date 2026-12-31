import ast
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parents[1]
ARCH = REPO / "docs/architecture"
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from scripts.ci.platform_route_classification import (  # noqa: E402
    INFRASTRUCTURE_ROUTES,
    RouteDeclaration,
    assert_infrastructure_allowlist_is_used,
    collect_platform_routes,
    extract_routes,
    is_infrastructure_route,
    normalize_route_path,
    partition_routes,
)


def _inventory():
    raw = collect_platform_routes(ROOT)
    assert_infrastructure_allowlist_is_used(raw)
    infrastructure, domain = partition_routes(raw)
    return raw, infrastructure, domain


def test_platform_domain_route_budget_remains_unchanged_after_infra_exclusion():
    data = json.loads((ARCH / "platform_extraction_map.json").read_text(encoding="utf-8"))
    policy = data["p2_6_route_budget_reduction"]
    budget = policy["domain_route_budget"]
    raw, infrastructure, domain = _inventory()

    assert budget == policy["new_max_platform_routes"] == 626, (
        "the ceiling is 626 (ADR-0068); only the owner raises it, for named routes"
    )
    # 632/628 → 633/629: مسارُ M4 الواحد (`indicator-observations/{view}`) استهلك آخرَ هامش.
    # 633/629 → 627/623 (W4-09): ستّةُ مساراتٍ ميتة أُقعِدت وخُفِّض السقفُ بالعدد نفسه.
    # 627/623 → 621/617 (W4-09 تتمّة، قرار المالك 2026-11-16): ستّةٌ أخرى أُقعِدت والسقفُ باقٍ
    # 623، فالهامشُ ٦. المسارُ الجديد يستهلك الهامش أو يُسكَن في خدمته؛ السقفُ لا يُرفَع.
    # 621/617 → 623/619 (G14، الموجة الثالثة #1587): مسارا مراجعة مقترحات التعلّم المحكومة
    # استهلكا اثنين من الهامش، والسقفُ باقٍ 623 فالهامشُ ٤.
    # Field-scoped RAW activation and stress evidence review consume two domain routes.
    # 625/621 → 623/619 (#1766, option a): POST {region}/evidence and POST {region}/adapt
    # retired (request-payload proposals that persisted nothing); the ceiling stays 623.
    # Owner-bound irrigation graph publication adds one domain route within the ceiling.
    # WAT-11: the authorized writer of observed water quality samples.
    # DW-01/DW-02 (#1999): the platform becomes the only writer of notification_delivery and
    # market_sales_listings; the agent and the MCP server call one internal route each.
    # One for one (owner's decision 2026-12-24): GET /api/v1/harvest-lots/{id} had no caller and its
    # data is in /traceability; its place goes to POST .../seasons/{id}/harvest-reconciliation.
    # 623 -> 626 (owner's decision 2026-12-31, ADR-0068): the zone of a farm, and the list and the
    # edit of its valve rules. The ADR shows for each that no existing route could hold it.
    assert len(raw) == 630, f"raw platform routes: {len(raw)}"
    assert len(infrastructure) == 4, f"infrastructure routes: {len(infrastructure)}"
    assert len(domain) == 626, f"domain routes: {len(domain)}"
    assert len(raw) == len(infrastructure) + len(domain)
    assert len(domain) <= budget, (
        "Platform domain-route budget exceeded:\n"
        f"  raw routes:            {len(raw)}\n"
        f"  infrastructure routes: {len(infrastructure)}\n"
        f"  domain routes:         {len(domain)}\n"
        f"  domain maximum:        {budget}\n"
    )
    assert any(r.key == ("GET", "/runtime-identity") for r in raw)
    assert any(r.key == ("GET", "/runtime-identity") for r in infrastructure)


def test_canonical_infrastructure_allowlist_matches_documented_policy():
    data = json.loads((ARCH / "platform_extraction_map.json").read_text(encoding="utf-8"))
    documented = {
        (item["method"], item["path"])
        for item in data["p2_6_route_budget_reduction"]["infrastructure_route_allowlist"]
    }
    assert documented == set(INFRASTRUCTURE_ROUTES)


def test_only_exact_runtime_identity_get_is_infrastructure():
    assert ("GET", "/runtime-identity") in INFRASTRUCTURE_ROUTES
    assert ("POST", "/runtime-identity") not in INFRASTRUCTURE_ROUTES
    assert ("GET", "/fields/runtime-identity") not in INFRASTRUCTURE_ROUTES
    assert ("GET", "/runtime-identity/export") not in INFRASTRUCTURE_ROUTES
    assert ("GET", "/runtime-identity-v2") not in INFRASTRUCTURE_ROUTES
    assert is_infrastructure_route("get", "//runtime-identity/")


def test_similarly_named_routes_remain_in_domain_partition():
    routes = [
        RouteDeclaration("GET", "/runtime-identity", "x.py", 1, "infra"),
        RouteDeclaration("GET", "/fields/runtime-identity", "x.py", 2, "field"),
        RouteDeclaration("GET", "/runtime-identity/export", "x.py", 3, "export"),
        RouteDeclaration("POST", "/runtime-identity", "x.py", 4, "post"),
    ]
    infrastructure, domain = partition_routes(routes)
    assert [r.function for r in infrastructure] == ["infra"]
    assert {r.function for r in domain} == {"field", "export", "post"}


def test_route_path_normalization_is_conservative():
    assert normalize_route_path("runtime-identity") == "/runtime-identity"
    assert normalize_route_path("/runtime-identity/") == "/runtime-identity"
    assert normalize_route_path("//runtime-identity") == "/runtime-identity"
    assert normalize_route_path("/Runtime-Identity") == "/Runtime-Identity"
    assert normalize_route_path("/runtime%2Didentity") == "/runtime%2Didentity"


def test_non_literal_route_path_fails_closed(tmp_path: Path):
    source = tmp_path / "routes.py"
    source.write_text(
        'PATH = "/runtime-identity"\n@app.get(PATH)\ndef route():\n    pass\n',
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="Non-literal route path"):
        extract_routes(source)


def test_route_declaration_retains_source_and_line(tmp_path: Path):
    source = tmp_path / "routes.py"
    source.write_text('@app.get("/x")\ndef route():\n    pass\n', encoding="utf-8")
    [route] = extract_routes(source)
    assert route.method == "GET"
    assert route.path == "/x"
    assert route.line == 1
    assert route.source.endswith("routes.py")


def test_unused_infrastructure_allowlist_entries_fail():
    raw, _, _ = _inventory()
    declared = {route.key for route in raw}
    assert INFRASTRUCTURE_ROUTES <= declared
    assert_infrastructure_allowlist_is_used(raw)


def test_unused_allowlist_guard_rejects_incomplete_inventory():
    with pytest.raises(AssertionError, match="not declared"):
        assert_infrastructure_allowlist_is_used(
            [RouteDeclaration("GET", "/runtime-identity", "x.py", 1, "identity")]
        )


def test_route_growth_requires_ownership_map_update():
    data = json.loads((ARCH / "platform_extraction_map.json").read_text(encoding="utf-8"))
    policy = data["p2_6_route_budget_reduction"]
    assert "No platform domain-route growth" in policy["policy"]
    assert "explicit method-and-normalized-path allowlist" in policy["infrastructure_budget_policy"]


def test_p0_fleet_health_cannot_be_excluded_from_domain_inventory(tmp_path):
    from scripts.ci import platform_route_budget_guard as budget

    policy = json.loads(budget.POLICY_PATH.read_text(encoding="utf-8"))
    path = "/api/v1/devices/fleet-health"
    assert not is_infrastructure_route("GET", path)
    policy["p2_6_route_budget_reduction"]["infrastructure_route_allowlist"].append(
        {"method": "GET", "path": path}
    )
    changed = tmp_path / "changed-policy.json"
    changed.write_text(json.dumps(policy), encoding="utf-8")
    with pytest.raises(AssertionError, match="allowlist differs"):
        budget.build_inventory(policy_path=changed)
    budget.check_generated(budget.build_inventory())
