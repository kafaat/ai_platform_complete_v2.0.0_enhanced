#!/usr/bin/env python3
"""Generate a conservative static execution/dead-code audit.

Repository evidence only: candidates are not automatically deleted and do not prove runtime reachability.
"""

from __future__ import annotations

import argparse
import ast
import csv
import hashlib
import json
import subprocess
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "execution-audit" / "generated"
SCAN = [ROOT / "services", ROOT / "sahool-platform", ROOT / "shared"]
SKIP = {".git", ".venv", "venv", "node_modules", "dist", "build", "__pycache__", ".pytest_cache"}
ROUTE_METHODS = {
    "get",
    "post",
    "put",
    "patch",
    "delete",
    "options",
    "head",
    "websocket",
    "api_route",
}
EXEMPT_NAMES = {
    "main",
    "app",
    "create_app",
    "health",
    "healthz",
    "ready",
    "readyz",
    "startup",
    "shutdown",
}


def rel(p: Path) -> str:
    return str(p.relative_to(ROOT))


def _release_manifest_entries() -> dict[str, str]:
    """Strict offline repository membership for extracted release ZIPs.

    Execution-audit used to require ``git ls-files`` unconditionally, so the same
    delivered ZIP whose release/capability/static-governance gates were auditable
    could not audit execution dependencies without manufacturing a fake .git index.
    The fallback is fail-closed: only canonical paths in the release checksum
    manifest are eligible, and scanned Python files are digest-verified before use.
    """
    manifest = ROOT / "release" / "FILE_CHECKSUMS.sha256"
    if not manifest.exists():
        return {}
    if manifest.is_symlink() or not manifest.is_file():
        raise RuntimeError("release checksum manifest must be a regular non-symlink file")
    try:
        manifest.resolve().relative_to(ROOT.resolve())
    except ValueError as exc:
        raise RuntimeError("release checksum manifest escapes repository root") from exc

    entries: dict[str, str] = {}
    for lineno, raw in enumerate(manifest.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw:
            continue
        if "  " not in raw:
            raise RuntimeError(f"malformed release checksum manifest line {lineno}")
        digest, relpath = raw.split("  ", 1)
        path = Path(relpath)
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise RuntimeError(f"malformed SHA-256 on release checksum manifest line {lineno}")
        if not relpath or path.is_absolute() or ".." in path.parts or path.as_posix() != relpath:
            raise RuntimeError(
                f"unsafe path on release checksum manifest line {lineno}: {relpath!r}"
            )
        if relpath in entries:
            raise RuntimeError(
                f"duplicate path on release checksum manifest line {lineno}: {relpath}"
            )
        entries[relpath] = digest
    return entries


def _tracked_inventory() -> tuple[set[str], dict[str, str] | None]:
    """Repository membership plus trust source: Git, or verified release manifest."""
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        tracked = {r for r in out.split("\0") if r}
        if tracked:
            return tracked, None
    except (OSError, subprocess.CalledProcessError):
        pass

    entries = _release_manifest_entries()
    if entries:
        return set(entries), entries
    raise RuntimeError(
        "no git worktree and no release checksum manifest; refusing to scan the raw filesystem (fail-closed)"
    )


def _tracked_files() -> set[str]:
    """Compatibility wrapper returning repository membership only."""
    return _tracked_inventory()[0]


def _verify_manifest_member(path: Path, relpath: str, digest: str) -> None:
    if path.is_symlink() or not path.is_file():
        raise RuntimeError(f"manifest member is not a regular file: {relpath}")
    try:
        path.resolve().relative_to(ROOT.resolve())
    except ValueError as exc:
        raise RuntimeError(f"manifest member escapes repository root: {relpath}") from exc
    got = hashlib.sha256(path.read_bytes()).hexdigest()
    if got != digest:
        raise RuntimeError(f"release checksum mismatch for execution-audit input: {relpath}")


def files():
    # sorted(): rglob order is filesystem-dependent; sort for deterministic output.
    tracked, manifest_entries = _tracked_inventory()
    for base in SCAN:
        if not base.exists():
            continue
        for p in sorted(base.rglob("*.py")):
            if any(part in SKIP for part in p.parts):
                continue
            relpath = p.relative_to(ROOT).as_posix()
            if relpath not in tracked:
                continue
            if manifest_entries is not None:
                _verify_manifest_member(p, relpath, manifest_entries[relpath])
            yield p


def parse(p):
    try:
        return ast.parse(p.read_text(encoding="utf-8", errors="ignore"))
    except (SyntaxError, OSError):
        return None


def owner(p: Path) -> str:
    parts = p.relative_to(ROOT).parts
    if parts[0] == "services" and len(parts) > 1:
        return parts[1].replace("_", "-")
    if parts[0] == "sahool-platform":
        return "platform"
    return "shared"


def decorator_route(node):
    for d in getattr(node, "decorator_list", []):
        call = d if isinstance(d, ast.Call) else None
        fn = call.func if call else d
        if isinstance(fn, ast.Attribute) and fn.attr in ROUTE_METHODS:
            path = None
            if (
                call
                and call.args
                and isinstance(call.args[0], ast.Constant)
                and isinstance(call.args[0].value, str)
            ):
                path = call.args[0].value
            return fn.attr.upper(), path or "<dynamic>"
    return None


def _qualified(node, bindings):
    """Resolve direct imported names and dotted references in a module."""
    if isinstance(node, ast.Name):
        return bindings.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return f"{_qualified(node.value, bindings)}.{node.attr}"
    return ""


def _bindings(tree):
    names = {}
    routers = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom):
            module = "." * stmt.level + (stmt.module or "")
            for alias in stmt.names:
                names[alias.asname or alias.name] = f"{module}.{alias.name}"
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                names[alias.asname or alias.name.split(".")[0]] = (
                    alias.name if alias.asname else alias.name.split(".")[0]
                )
        elif isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call):
            if _qualified(stmt.value.func, names) in {"fastapi.APIRouter", "fastapi.FastAPI"}:
                routers.update(t.id for t in stmt.targets if isinstance(t, ast.Name))
    return names, routers


def _decorator_kind(decorator, names, routers):
    fn = decorator.func if isinstance(decorator, ast.Call) else decorator
    if (
        isinstance(decorator, ast.Call)
        and isinstance(fn, ast.Attribute)
        and isinstance(fn.value, ast.Name)
        and fn.value.id in routers
        and fn.attr in ROUTE_METHODS | {"middleware", "on_event", "exception_handler"}
    ):
        return "registration"
    if _qualified(fn, names) in {
        "dataclasses.dataclass",
        "functools.cache",
        "functools.lru_cache",
        "functools.cached_property",
        "classmethod",
        "staticmethod",
        "property",
    }:
        return "transform"
    return "unresolved_decorator"


def symbol_index(parsed):
    defs, refs, routes, imports, call_edges = [], Counter(), [], [], []
    for p, tree in parsed.items():
        module = rel(p)
        module_owner = owner(p)
        nodes = list(ast.walk(tree))
        names, routers = _bindings(tree)
        decorator_calls = set()
        for n in nodes:
            if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            kinds = set()
            for decorator in n.decorator_list:
                kind = _decorator_kind(decorator, names, routers)
                kinds.add(kind)
                decorator_calls.update(
                    id(c) for c in ast.walk(decorator) if isinstance(c, ast.Call)
                )
                fn = decorator.func if isinstance(decorator, ast.Call) else decorator
                if kind != "transform":
                    call_edges.append(
                        {
                            "owner": module_owner,
                            "file": module,
                            "source": n.name,
                            "target": _qualified(fn, {}).split(".")[-1] or "<expression>",
                            "line": decorator.lineno,
                            "edge_kind": kind,
                        }
                    )
            if n in tree.body:
                r = decorator_route(n)
                defs.append(
                    {
                        "symbol": n.name,
                        "kind": "class" if isinstance(n, ast.ClassDef) else "function",
                        "file": module,
                        "line": n.lineno,
                        "owner": module_owner,
                        "decorated_route": bool(r),
                        "has_registration_decorator": "registration" in kinds,
                        "has_unresolved_decorator": "unresolved_decorator" in kinds,
                    }
                )
                if r:
                    routes.append(
                        {
                            "owner": module_owner,
                            "file": module,
                            "line": n.lineno,
                            "handler": n.name,
                            "method": r[0],
                            "path": r[1],
                        }
                    )
        # These plugins install descriptors at import time. The descriptor's
        # callback is a reference; only a caller of the registered tool invokes it.
        if p.parent == ROOT / "services/sahool-platform/core/agri_tools/tools":
            for stmt in tree.body:
                if not isinstance(stmt, ast.Expr) or not isinstance(stmt.value, ast.Call):
                    continue
                call = stmt.value
                if _qualified(call.func, names) != "..registry.register" or len(call.args) != 1:
                    continue
                descriptor = call.args[0]
                if (
                    not isinstance(descriptor, ast.Call)
                    or _qualified(descriptor.func, names) != "..registry.Tool"
                ):
                    continue
                callback = next(
                    (kw.value for kw in descriptor.keywords if kw.arg == "compute"), None
                )
                call_edges.append(
                    {
                        "owner": module_owner,
                        "file": module,
                        "source": "<module>",
                        "target": "register",
                        "line": call.lineno,
                        "edge_kind": "registration",
                        "callback": _qualified(callback, {}) or "<expression>",
                    }
                )
        for n in nodes:
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load):
                refs[n.id] += 1
            elif isinstance(n, ast.Attribute) and isinstance(n.ctx, ast.Load):
                refs[n.attr] += 1
            elif isinstance(n, ast.Import):
                imports.extend((module, a.name) for a in n.names)
            elif isinstance(n, ast.ImportFrom) and n.module:
                imports.append((module, n.module))
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)):
                src = n.name
                for c in ast.walk(n):
                    if isinstance(c, ast.Call) and id(c) not in decorator_calls:
                        if isinstance(c.func, ast.Name):
                            dst = c.func.id
                        elif isinstance(c.func, ast.Attribute):
                            dst = c.func.attr
                        else:
                            continue
                        if dst != src:
                            evidence = {}
                            if dst in {"import_module", "__import__"}:
                                evidence["edge_kind"] = "dynamic_import"
                            call_edges.append(
                                {
                                    "owner": module_owner,
                                    "file": module,
                                    "source": src,
                                    "target": dst,
                                    "line": c.lineno,
                                    **evidence,
                                }
                            )
    return defs, refs, routes, imports, call_edges


# Fields that exist only on some Python minor/patch versions (e.g. type_params was
# added to FunctionDef in 3.12) or that ast.dump renders differently across patch
# releases. Excluding them keeps the fingerprint identical across interpreters so the
# --check drift gate is deterministic regardless of the runner's Python version.
_VOLATILE_AST_FIELDS = {"type_params", "type_comment"}


def _canonical(node) -> str:
    """Interpreter-independent structural serialization of an AST fragment.

    Uses only grammar-defined field names (via ast.iter_fields) and repr of scalars;
    it never calls ast.dump, so its output does not depend on the Python version.
    Positional attributes (lineno/col) are excluded by construction.
    """
    if isinstance(node, ast.AST):
        fields = [
            f"{name}={_canonical(value)}"
            for name, value in ast.iter_fields(node)
            if name not in _VOLATILE_AST_FIELDS
        ]
        return f"{type(node).__name__}({','.join(fields)})"
    if isinstance(node, list):
        return "[" + ",".join(_canonical(item) for item in node) + "]"
    return repr(node)


def _collect_duplicate_blocks(p, tree, buckets):
    module = rel(p)
    module_owner = owner(p)
    for n in ast.walk(tree):
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and len(n.body) >= 3:
            signature = _canonical([n.args, n.returns, n.body])
            if len(signature) >= 300:
                h = hashlib.sha256(signature.encode()).hexdigest()[:16]
                buckets[h].append(
                    {"file": module, "symbol": n.name, "line": n.lineno, "owner": module_owner}
                )


def _duplicate_groups(buckets):
    return [
        {
            "fingerprint": h,
            "occurrences": sorted(v, key=lambda o: (o["file"], o["line"], o["symbol"])),
        }
        for h, v in sorted(buckets.items())
        if len(v) > 1
    ]


def duplicate_blocks(parsed):
    buckets = defaultdict(list)
    for p, tree in parsed.items():
        _collect_duplicate_blocks(p, tree, buckets)
    return _duplicate_groups(buckets)


def _scan():
    """Aggregate the same repository-wide evidence without retaining all its ASTs.

    Retain only the facts required for cross-file reference counts and duplicate
    groups. The AST of a parsed file is released before the next file is parsed.
    """
    defs, refs, routes, calls = [], Counter(), [], []
    buckets = defaultdict(list)
    parsed_count = 0
    for p in files():
        tree = parse(p)
        if tree is None:
            continue
        parsed_count += 1
        local_defs, local_refs, local_routes, _, local_calls = symbol_index({p: tree})
        defs.extend(local_defs)
        refs.update(local_refs)
        routes.extend(local_routes)
        calls.extend(local_calls)
        _collect_duplicate_blocks(p, tree, buckets)
        del tree
    return parsed_count, defs, refs, routes, calls, _duplicate_groups(buckets)


def generate(out_dir: Path = OUT):
    parsed_count, defs, refs, routes, calls, duplicates = _scan()
    registration = [
        edge for edge in calls if edge.get("edge_kind") in {"registration", "dynamic_import"}
    ]
    unresolved = [edge for edge in calls if edge.get("edge_kind") == "unresolved_decorator"]
    calls = [edge for edge in calls if "edge_kind" not in edge]
    dead = []
    for d in defs:
        name = d["symbol"]
        if (
            d["decorated_route"]
            or name in EXEMPT_NAMES
            or name.startswith("test_")
            or name.startswith("__")
        ):
            continue
        # Definition itself is not counted as a Load, so zero refs is a conservative candidate.
        if refs[name] == 0:
            confidence = (
                "low"
                if d["has_registration_decorator"] or d["has_unresolved_decorator"]
                else "high"
                if name.startswith("_")
                else "medium"
            )
            dead.append(
                {
                    **d,
                    "reference_count": 0,
                    "confidence": confidence,
                    "action": "review_before_delete",
                }
            )
    owners = sorted({r["owner"] for r in routes})
    summary = {
        "schema_version": 1,
        "evidence_scope": "static_repository_only",
        "runtime_verified": False,
        "python_files_parsed": parsed_count,
        "route_handlers": len(routes),
        "call_edges": len(calls),
        "registration_or_dynamic_import_edges": len(registration),
        "unresolved_decorator_edges": len(unresolved),
        "dead_code_candidates": len(dead),
        "duplicate_function_groups": len(duplicates),
        "route_owners": len(owners),
        "automatic_deletions": 0,
    }
    payload = {
        "summary": summary,
        "routes": sorted(routes, key=lambda x: (x["owner"], x["file"], x["line"])),
        "call_edges": sorted(calls, key=lambda x: (x["file"], x["line"], x["source"], x["target"])),
        "unresolved_decorator_edges": sorted(
            unresolved, key=lambda x: (x["file"], x["line"], x["source"], x["target"])
        ),
        "registration_edges": sorted(
            registration, key=lambda x: (x["file"], x["line"], x["source"], x["target"])
        ),
        "dead_code_candidates": sorted(dead, key=lambda x: (x["confidence"], x["file"], x["line"])),
        "duplicate_function_groups": duplicates,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    with (out_dir / "execution_dependency_audit.json").open("w", encoding="utf-8") as f:
        # Keep the byte-identical compact, line-delimited format without constructing
        # a second full copy in RAM of the large JSON document.
        json.dump(payload, f, indent=0, ensure_ascii=False, separators=(",", ":"))
        f.write("\n")
    (out_dir / "execution_audit_summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    with (out_dir / "route_handlers.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(
            f,
            fieldnames=["owner", "method", "path", "handler", "file", "line"],
            lineterminator="\n",
        )
        w.writeheader()
        w.writerows(payload["routes"])
    with (out_dir / "dead_code_candidates.csv").open("w", newline="", encoding="utf-8") as f:
        fields = [
            "confidence",
            "owner",
            "kind",
            "symbol",
            "file",
            "line",
            "reference_count",
            "action",
            "decorated_route",
            "has_registration_decorator",
            "has_unresolved_decorator",
        ]
        w = csv.DictWriter(f, fieldnames=fields, lineterminator="\n")
        w.writeheader()
        w.writerows([{k: x[k] for k in fields} for x in payload["dead_code_candidates"]])
    md = [
        "# Static Execution Dependency and Dead-Code Audit",
        "",
        "> Repository evidence only. This report does not prove runtime reachability and performs no automatic deletion.",
        "",
        "## Summary",
        "",
        f"- Python files parsed: **{summary['python_files_parsed']}**",
        f"- FastAPI-style route handlers: **{summary['route_handlers']}**",
        f"- Static function-call edges: **{summary['call_edges']}**",
        f"- Registration/dynamic-import edges (not tool executions): **{len(registration)}**",
        f"- Unresolved decorator applications for review: **{len(unresolved)}**",
        f"- Dead-code candidates: **{summary['dead_code_candidates']}**",
        f"- Duplicate function groups: **{summary['duplicate_function_groups']}**",
        "- Automatic deletions: **0**",
        "",
        "## Highest-confidence dead-code candidates",
        "",
        "| Owner | Symbol | Kind | File | Line |",
        "|---|---|---|---|---:|",
    ]
    for x in [d for d in payload["dead_code_candidates"] if d["confidence"] == "high"][:50]:
        md.append(
            f"| `{x['owner']}` | `{x['symbol']}` | {x['kind']} | `{x['file']}` | {x['line']} |"
        )
    md += [
        "",
        "## Duplicate implementation groups",
        "",
        "| Fingerprint | Occurrences |",
        "|---|---:|",
    ]
    for g in duplicates[:50]:
        md.append(f"| `{g['fingerprint']}` | {len(g['occurrences'])} |")
    md += [
        "",
        "## Interpretation",
        "",
        "A candidate can be invoked dynamically through dependency injection, framework registration, reflection, plugins, task queues, or external entrypoints. Review and focused tests are mandatory before deletion.",
    ]
    (out_dir / "EXECUTION_DEPENDENCY_AUDIT_REPORT.md").write_text(
        "\n".join(md) + "\n", encoding="utf-8"
    )
    return payload


def digest(out_dir: Path = OUT):
    h = hashlib.sha256()
    for p in sorted(out_dir.glob("*")):
        if p.name == ".audit.sha256":
            continue
        h.update(p.name.encode())
        h.update(p.read_bytes())
    return h.hexdigest()


def check(out_dir: Path = OUT):
    import shutil
    import tempfile

    before = (
        (out_dir / ".audit.sha256").read_text(encoding="utf-8").strip()
        if (out_dir / ".audit.sha256").exists()
        else ""
    )
    committed = digest(out_dir)
    with tempfile.TemporaryDirectory(prefix="sahool-execution-audit-check-") as tmp:
        candidate = Path(tmp)
        for existing in out_dir.iterdir():
            if existing.name == ".audit.sha256":
                continue
            target = candidate / existing.name
            if existing.is_dir():
                shutil.copytree(existing, target)
            else:
                shutil.copy2(existing, target)
        generate(candidate)
        generated = digest(candidate)
    if committed != before or before != generated:
        raise SystemExit("execution dependency audit drift detected; run --generate")
    print("execution dependency audit: PASS")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--generate", action="store_true")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    if a.check:
        check()
    else:
        generate()
        (OUT / ".audit.sha256").write_text(digest() + "\n", encoding="utf-8")
        print("execution dependency audit generated")


if __name__ == "__main__":
    main()
