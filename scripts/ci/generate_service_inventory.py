#!/usr/bin/env python3
"""Generate Sahool service and route inventory from source code.

Outputs:
- service_inventory.generated.json
- service_inventory.csv
- route_inventory.generated.json
- route_inventory.csv
- SERVICE_REGISTRY.md (when --write-registry is passed)

This script is intentionally static and dependency-light. It parses Python AST
for FastAPI decorators and walks service folders, so CI can detect drift without
starting the whole platform.
"""

from __future__ import annotations

import argparse
import ast
import csv
import json
import re
import sys
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from pathlib import Path, PurePath

sys.path.insert(0, str(Path(__file__).resolve().parent))
from api_versioning_policy_guard import UNMOUNTED_REFERENCE_FILES  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SERVICES = ROOT / "services"
HTTP_METHODS = {
    "get",
    "post",
    "put",
    "patch",
    "delete",
    "options",
    "head",
    "api_route",
    "websocket",
}
DOMAIN_MAP = {
    "weather": "Weather Intelligence",
    "raster": "Imagery & Raster",
    "vegetation": "Vegetation Analytics",
    "indicator": "Vegetation Analytics",
    "soil": "Soil Intelligence",
    "edge": "Edge Inference",
    "sam2": "Field Boundary AI",
    "segmentation": "Field Boundary AI",
    "auth": "Identity & Access",
    "rag": "Knowledge Retrieval",
    "knowledge": "Knowledge Retrieval",
    "mcp": "Agent Tools",
    "ai_agronomist": "AI Advisor",
    "agriai": "AI Advisor",
    "guardrails": "AI Safety & Governance",
    "supervisor": "Agent Orchestration",
    "decision": "Decision SoR",
    "odoo": "ERP Integration",
    "actuator": "IoT Actuation",
    "tts": "Voice & Notifications",
    "video": "Video Processing",
    "platform": "Core Field Platform",
}


@dataclass
class RouteRow:
    service: str
    file: str
    line: int
    method: str
    path: str
    function: str


@dataclass
class ServiceRow:
    service: str
    domain: str
    component_id: str
    architecture_domain: str
    component_kind: str
    python_files: int
    python_loc: int
    tests: int
    routes: int
    main: str
    dockerfile: str
    requirements: str
    risk: str


def rel(path: Path) -> str:
    # as_posix() normalizes to forward slashes on every OS — otherwise a Windows
    # regen emits backslash paths that drift against the Linux CI check every time.
    return path.relative_to(ROOT).as_posix()


def python_loc(files: Iterable[Path]) -> int:
    total = 0
    for p in files:
        try:
            total += sum(
                1
                for line in p.read_text(encoding="utf-8", errors="ignore").splitlines()
                if line.strip() and not line.strip().startswith("#")
            )
        except Exception:
            pass
    return total


# APIRouter(prefix=...) العمى: هذا المولِّد مصدر route_inventory.generated.json الذي
# يقرأه build_platform_catalog.py لكشف التكرار عبر الخدمات — كان يقرأ نصّ الديكوريتر
# وحده (@router.get("/plan")) بلا تركيب بادئة الراوتر (`router = APIRouter(prefix=
# "/v1/phase9/autonomy")`) المُصرَّحة في نفس الملفّ، فمسار مُصدَّر فعلاً
# (/v1/phase9/autonomy/plan) يُسجَّل زوراً كمسار خام (/plan) في الجرد. نفس العمى
# المُصلَح في api_versioning_policy_guard.py (PR #717) — هذا مولِّد شقيق منفصل، لم
# يُصلَح هناك. تحقّق قبل الإصلاح: صفر استخدام لـ`include_router(..., prefix=...)` أو
# راوتر مُستورَد عبر ملفّات (`grep -rn "include_router(" services/ bots/`، ومطابقة
# استخدام أسماء ديكوريتر المسارات بتعريفاتها المحليّة) — فالتركيب محليّ الملفّ بحت.
# (API-VERSIONING-GUARD-IS-A-MIRROR-01)
def router_prefixes(tree: ast.AST) -> dict[str, str]:
    prefixes: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        call = node.value
        if not (
            isinstance(call, ast.Call)
            and isinstance(call.func, ast.Name)
            and call.func.id == "APIRouter"
        ):
            continue
        prefix = None
        for kw in call.keywords:
            if (
                kw.arg == "prefix"
                and isinstance(kw.value, ast.Constant)
                and isinstance(kw.value.value, str)
            ):
                prefix = kw.value.value
        if prefix is None:
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                prefixes[target.id] = prefix
    return prefixes


def _decorator_object_name(dec: ast.AST) -> str | None:
    if (
        isinstance(dec, ast.Call)
        and isinstance(dec.func, ast.Attribute)
        and isinstance(dec.func.value, ast.Name)
    ):
        return dec.func.value.id
    return None


def _compose(prefixes: dict[str, str], object_name: str | None, path: str) -> str:
    if object_name is None or path == "<dynamic>":
        return path
    prefix = prefixes.get(object_name)
    if not prefix:
        return path
    return prefix.rstrip("/") + path


def decorator_route(dec: ast.AST) -> tuple[str, str] | None:
    if not isinstance(dec, ast.Call):
        return None
    func = dec.func
    method = None
    if isinstance(func, ast.Attribute) and func.attr in HTTP_METHODS:
        method = func.attr.upper().replace("API_ROUTE", "ANY")
    if method is None:
        return None
    path = None
    if dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
        path = dec.args[0].value
    for kw in dec.keywords:
        if (
            kw.arg == "path"
            and isinstance(kw.value, ast.Constant)
            and isinstance(kw.value.value, str)
        ):
            path = kw.value.value
    if path is None:
        path = "<dynamic>"
    return method, path


def registration_call_route(node: ast.AST) -> tuple[str, str, str] | None:
    """Return (method, path, handler_name) for app.get("/x")(handler) registrations."""
    if not isinstance(node, ast.Call):
        return None
    inner = node.func
    if not (isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute)):
        return None
    if inner.func.attr not in HTTP_METHODS:
        return None
    path = None
    if (
        inner.args
        and isinstance(inner.args[0], ast.Constant)
        and isinstance(inner.args[0].value, str)
    ):
        path = inner.args[0].value
    for kw in inner.keywords:
        if (
            kw.arg == "path"
            and isinstance(kw.value, ast.Constant)
            and isinstance(kw.value.value, str)
        ):
            path = kw.value.value
    if path is None:
        return None
    handler = "<registered>"
    if node.args:
        arg = node.args[0]
        if isinstance(arg, ast.Attribute):
            handler = arg.attr
        elif isinstance(arg, ast.Name):
            handler = arg.id
    return inner.func.attr.upper().replace("API_ROUTE", "ANY"), path, handler


def routes_for_file(service: str, path: Path) -> list[RouteRow]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="ignore"))
    except SyntaxError:
        return []
    prefixes = router_prefixes(tree)
    rows: list[RouteRow] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                route = decorator_route(dec)
                if route:
                    method, route_path = route
                    route_path = _compose(prefixes, _decorator_object_name(dec), route_path)
                    rows.append(
                        RouteRow(
                            service,
                            rel(path),
                            getattr(node, "lineno", 0),
                            method,
                            route_path,
                            node.name,
                        )
                    )
    for node in ast.walk(tree):
        route = registration_call_route(node)
        if route:
            method, route_path, handler = route
            inner = node.func if isinstance(node, ast.Call) else None
            object_name = (
                inner.func.value.id
                if isinstance(inner, ast.Call)
                and isinstance(inner.func, ast.Attribute)
                and isinstance(inner.func.value, ast.Name)
                else None
            )
            route_path = _compose(prefixes, object_name, route_path)
            rows.append(
                RouteRow(
                    service, rel(path), getattr(node, "lineno", 0), method, route_path, handler
                )
            )
    return rows


def domain_for(service: str) -> str:
    # SERVICE-NAMING-02 (audit 2026-12-04): a bare substring test matched "edge" inside
    # "knowl-edge-graph" before the "knowledge" key, so knowledge-graph was labelled Edge
    # Inference. A key now has to start a name token (start or after a non-alphanumeric).
    for key, domain in DOMAIN_MAP.items():
        if re.search(rf"(?<![a-z0-9]){re.escape(key)}", service):
            return domain
    return "Unclassified / Support"


def display_domain_for(service: str, registry) -> str:
    """Use the canonical domain only when the name has no display label."""
    label = domain_for(service)
    if label != "Unclassified / Support":
        return label
    entry = registry.get(f"services/{service}")
    return entry[1]["domain"] if entry else "Unclassified / Support"


def risk_for(service: str, routes: int, tests: int, loc: int) -> str:
    if service == "sahool-platform" or loc > 50000 or routes > 250:
        return "critical-core-concentration"
    if routes and tests == 0:
        return "high-zero-test-routes"
    if routes == 0:
        return "medium-runtime-contract-gap"
    return "normal"


def is_test_file(path: PurePath, service_dir: PurePath) -> bool:
    """A service file is a test if it is named ``test_*`` or lives under a ``tests/`` dir.

    Decided on path *components*, never on ``"/tests/" in str(path)``: on Windows
    ``str(path)`` uses backslashes, so the substring never matched there and a local
    ``--check`` counted fewer tests than Linux CI (measured: auth 1 vs 2) — the same
    tree gave two answers. Only directories *inside the service* are consulted
    (``relative_to(service_dir)``, filename excluded), so a checkout that happens to
    sit under a directory named ``tests`` no longer turns every file into a test.
    """
    if path.name.startswith("test_"):
        return True
    return "tests" in path.relative_to(service_dir).parts[:-1]


def registry_by_source_path() -> dict[str, tuple[str, dict]]:
    """Resolve canonical identity by source path, not display-name heuristics."""
    registry = json.loads(
        (ROOT / "docs/architecture/component_registry.json").read_text(encoding="utf-8")
    )
    by_path = {}
    identities = {name.casefold(): name for name in registry["components"]}
    for component_id, entry in registry["components"].items():
        for alias in (component_id, *entry.get("deployment_units", []), *entry.get("aliases", [])):
            if not isinstance(alias, str) or not alias.strip() or alias != alias.strip():
                raise ValueError(f"invalid component alias for {component_id}")
            owner = identities.setdefault(alias.casefold(), component_id)
            if owner != component_id:
                raise ValueError(f"duplicate component alias {alias}: {owner} and {component_id}")
        path = entry["source_path"]
        if path in by_path:
            raise ValueError(f"duplicate architecture component source path: {path}")
        by_path[path] = (component_id, entry)
    return by_path


def discover() -> tuple[list[ServiceRow], list[RouteRow]]:
    registry = registry_by_source_path()
    service_rows: list[ServiceRow] = []
    route_rows: list[RouteRow] = []
    for svc_dir in sorted(p for p in SERVICES.iterdir() if p.is_dir()):
        # فرز صريح: ترتيب rglob يعتمد نظام الملفّات/إصدار بايثون (اختلف فعليّاً بين
        # 3.11 محليّاً و3.12 في CI ⇒ انجراف كاذب في route_inventory) — الحتميّة إلزاميّة.
        py_files = sorted(p for p in svc_dir.rglob("*.py") if "__pycache__" not in p.parts)
        test_files = [p for p in py_files if is_test_file(p, svc_dir)]
        svc_routes: list[RouteRow] = []
        for py in py_files:
            if not is_test_file(py, svc_dir) and rel(py) not in UNMOUNTED_REFERENCE_FILES:
                svc_routes.extend(routes_for_file(svc_dir.name, py))
        route_rows.extend(svc_routes)
        main = "-"
        for candidate in [
            svc_dir / "main.py",
            svc_dir / "api" / "main.py",
            svc_dir / "src" / "main.py",
        ]:
            if candidate.exists():
                main = rel(candidate)
                break
        docker = "-"
        for candidate in [svc_dir / "Dockerfile", svc_dir / "Dockerfile.arm64"]:
            if candidate.exists():
                docker = rel(candidate)
                break
        req = "-"
        for candidate in [svc_dir / "requirements.txt", svc_dir / "pyproject.toml"]:
            if candidate.exists():
                req = rel(candidate)
                break
        loc_count = python_loc(py_files)
        try:
            component_id, component = registry[rel(svc_dir)]
        except KeyError:
            raise ValueError(
                f"{rel(svc_dir)} has no entry in docs/architecture/component_registry.json; "
                "add one with this exact source_path (no name-based fallback)"
            ) from None
        display_domain = display_domain_for(svc_dir.name, registry)
        service_rows.append(
            ServiceRow(
                service=svc_dir.name,
                domain=display_domain,
                component_id=component_id,
                architecture_domain=component["domain"],
                component_kind=component["component_kind"],
                python_files=len(py_files),
                python_loc=loc_count,
                tests=len(test_files),
                routes=len(svc_routes),
                main=main,
                dockerfile=docker,
                requirements=req,
                risk=risk_for(svc_dir.name, len(svc_routes), len(test_files), loc_count),
            )
        )
    return service_rows, route_rows


def write_outputs(
    services: list[ServiceRow],
    routes: list[RouteRow],
    write_registry: bool,
    output_root: Path = ROOT,
) -> None:
    service_json = [asdict(r) for r in services]
    route_json = [asdict(r) for r in routes]
    (output_root / "service_inventory.generated.json").write_text(
        json.dumps(service_json, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    (output_root / "route_inventory.generated.json").write_text(
        json.dumps(route_json, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    with (output_root / "service_inventory.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(asdict(services[0]).keys()), lineterminator="\n")
        writer.writeheader()
        writer.writerows(service_json)
    with (output_root / "route_inventory.csv").open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=list(asdict(routes[0]).keys())
            if routes
            else ["service", "file", "line", "method", "path", "function"],
            lineterminator="\n",
        )
        writer.writeheader()
        writer.writerows(route_json)
    if write_registry:
        write_service_registry(services, routes, output_root)


def write_service_registry(
    services: list[ServiceRow], routes: list[RouteRow], output_root: Path = ROOT
) -> None:
    by_domain: dict[str, list[str]] = {}
    for svc in services:
        by_domain.setdefault(svc.architecture_domain, []).append(svc.service)
    total_loc = sum(s.python_loc for s in services)
    lines = [
        "# SAHOOL Backend Service Registry",
        "",
        "> Generated automatically from source code by `scripts/ci/generate_service_inventory.py`.",
        "> Do not hand-edit counts; run the generator and commit the generated inventory files.",
        "> Display labels are descriptive; architecture domains, IDs and kinds come from component_registry.json.",
        "",
        "## Inventory summary",
        "",
        f"- Services discovered: **{len(services)}**",
        f"- Python LOC discovered: **{total_loc:,}**",
        f"- Routes discovered: **{len(routes)}**",
        f"- Largest service concentration: **{max(services, key=lambda s: s.routes).service if services else '-'}**",
        "- Protected product decision: **MapHub default must be raw field satellite image / truecolor, not weather and not NDVI-only.**",
        "",
        "## Service registry",
        "",
        "| Service | Display domain | Component ID | Architecture domain | Kind | Python files | LOC | Tests | Routes | Main | Docker | Requirements | Risk |",
        "|---|---|---|---|---|---:|---:|---:|---:|---|---|---|---|",
    ]
    for s in services:
        lines.append(
            f"| `{s.service}` | {s.domain} | `{s.component_id}` | {s.architecture_domain} | {s.component_kind} | {s.python_files} | {s.python_loc} | {s.tests} | {s.routes} | `{s.main}` | `{s.dockerfile}` | `{s.requirements}` | `{s.risk}` |"
        )
    lines += [
        "",
        "## Architecture domain ownership matrix",
        "",
        "| Domain | Services | Recommended ownership rule |",
        "|---|---:|---|",
    ]
    for domain, names in sorted(by_domain.items()):
        lines.append(
            f"| {domain} | {', '.join(f'`{n}`' for n in sorted(names))} | One product owner, one API contract, explicit data-source ownership, CI smoke, and generated registry drift guard. |"
        )
    lines += [
        "",
        "## Governance rules",
        "",
        "1. `SERVICE_REGISTRY.md`, `service_inventory.generated.json`, and `route_inventory.generated.json` are generated from code.",
        "2. CI must fail when generated inventory differs from committed inventory.",
        "3. Services with routes and zero tests are `high-zero-test-routes` until a smoke/contract test exists.",
        "4. `docker-compose.v9.yml` is the only stack definition; the former alternates (`fixed`/`unified`/`light`) live in `docs/history/compose/`, and every other tracked compose file is a declared overlay/test stack/companion in `docs/architecture/compose_file_roster.json` (enforced by `scripts/ci/compose_roster_guard.py`).",
        "5. `sahool-platform` hosts the Field Intelligence Backbone (see `docs/backend/ADR_V50_BACKEND_OWNERSHIP_AND_RAW_IMAGERY_DEFAULT.md`).",
        "",
    ]
    (output_root / "SERVICE_REGISTRY.md").write_text("\n".join(lines), encoding="utf-8")


def check_drift() -> None:
    import tempfile

    names = [
        "service_inventory.generated.json",
        "route_inventory.generated.json",
        "service_inventory.csv",
        "route_inventory.csv",
        "SERVICE_REGISTRY.md",
    ]
    services, routes = discover()
    with tempfile.TemporaryDirectory(prefix="sahool-service-inventory-check-") as tmp:
        candidate_root = Path(tmp)
        write_outputs(services, routes, True, candidate_root)
        drifted = []
        for name in names:
            committed = ROOT / name
            candidate = candidate_root / name
            if not committed.exists() or committed.read_bytes() != candidate.read_bytes():
                drifted.append(name)
    if drifted:
        raise SystemExit(
            "Inventory drift detected: "
            + ", ".join(drifted)
            + "; run scripts/ci/generate_service_inventory.py --write-registry"
        )


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--write-registry", action="store_true")
    ap.add_argument("--check", action="store_true")
    args = ap.parse_args()
    if args.check:
        check_drift()
        return
    services, routes = discover()
    write_outputs(services, routes, args.write_registry)
    print(f"generated inventory: {len(services)} services, {len(routes)} routes")


if __name__ == "__main__":
    main()
