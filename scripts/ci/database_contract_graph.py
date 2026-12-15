#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
MIG = ROOT / "migrations"
OUT = ROOT / "database-audit" / "generated"
SKIP = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "dist",
    "build",
    "generated",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}
CREATE_RE = re.compile(
    r'CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:(?:public|core)\.)?"?([a-zA-Z_][\w$]*)"?(?=\s|\(|$)',
    re.I,
)
ALTER_TABLE_RE = re.compile(
    r'ALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?:ONLY\s+)?(?:(?:public|core)\.)?"?([\w$]+)"?\s+([^;]*)(?:;|$)',
    re.I | re.S,
)
POLICY_RE = re.compile(
    r'CREATE\s+POLICY\s+"?([\w$]+)"?\s+ON\s+(?:(?:public|core)\.)?"?([\w$]+)"?(.*?)(?=;)',
    re.I | re.S,
)
DROP_POLICY_RE = re.compile(
    r'DROP\s+POLICY\s+(?:IF\s+EXISTS\s+)?"?([\w$]+)"?\s+ON\s+(?:(?:public|core)\.)?"?([\w$]+)"?(?=\s|;|$)',
    re.I,
)
TABLE_REF_RE = re.compile(
    r'\b(?:FROM|JOIN|INTO|UPDATE|TABLE)\s+(?:(?:public|core)\.)?"?([a-zA-Z_][\w$]*)"?', re.I
)


def walk_files(roots, suffixes):
    for root in roots:
        if not root.exists():
            continue
        for dp, dns, fns in os.walk(root):
            dns[:] = [d for d in dns if d not in SKIP]
            for fn in fns:
                p = Path(dp) / fn
                if p.suffix.lower() in suffixes:
                    yield p


# A PostgreSQL dollar-quote delimiter: $$ or $tag$ (tag: identifier, no leading digit).
_DOLLAR_TAG_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")


def strip_sql_comments(text: str) -> str:
    """Blank out SQL comments so the DDL regexes only see statements.

    ``-- ...`` runs to the end of the line; ``/* ... */`` nests as in PostgreSQL. Both are
    recognised only outside single-quoted strings (``''`` escapes, and backslash escapes in
    ``E'...'``) and double-quoted identifiers. Dollar-quoted bodies are *not* skipped: a DO
    block or function body holds real DDL (v57 creates indexes inside one), so it is scanned
    like any other code and its comments are stripped too. Comment characters become spaces
    and newlines are kept, so offsets and line numbers do not move.

    Inside a dollar-quoted body a single-quoted string cannot run past that body's closing
    tag: a lone apostrophe in dollar-quoted *text* (``COMMENT ON TABLE t IS $$it's$$``)
    is then an ordinary character, instead of opening a string that swallows every later
    comment and statement in the file.

    Without this, the comment "CREATE TABLE IF NOT EXISTS لا يُغيّر" in v36_alerts.sql was
    read as a table named ``if``: the Arabic word after ``IF NOT EXISTS`` cannot be a name,
    so the regex backtracked and took ``IF`` itself.
    """
    out = list(text)
    i, n = 0, len(text)

    def blank(a: int, b: int) -> None:
        for k in range(a, b):
            if out[k] != "\n":
                out[k] = " "

    dollar_tags: list[str] = []  # open dollar-quote delimiters, innermost last

    while i < n:
        c = text[i]
        if c == "$":
            m = _DOLLAR_TAG_RE.match(text, i)
            if m:
                tag = m.group(0)
                if dollar_tags and dollar_tags[-1] == tag:
                    dollar_tags.pop()
                else:
                    dollar_tags.append(tag)
                i = m.end()
                continue
            i += 1
        elif c == "-" and text.startswith("--", i):
            j = text.find("\n", i)
            j = n if j == -1 else j
            blank(i, j)
            i = j
        elif c == "/" and text.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if text.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif text.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            blank(i, j)
            i = j
        elif c == "'":
            escapes = i > 0 and text[i - 1] in "eE" and (i < 2 or not text[i - 2].isalnum())
            # Inside a dollar-quoted body the string must close before the body does.
            limit = n
            if dollar_tags:
                closer = text.find(dollar_tags[-1], i + 1)
                limit = n if closer == -1 else closer
            j = i + 1
            while j < limit:
                if escapes and text[j] == "\\":
                    j += 2
                    continue
                if text[j] == "'":
                    if text.startswith("''", j):
                        j += 2
                        continue
                    break
                j += 1
            # No closing quote before the body's closing tag: a literal apostrophe.
            i = i + 1 if j >= limit and dollar_tags else j + 1
        elif c == '"':
            j = text.find('"', i + 1)
            i = n if j == -1 else j + 1
        else:
            i += 1
    return "".join(out)


def manifest_entries():
    p = MIG / "MANIFEST.txt"
    entries = []
    for raw in p.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = raw.strip()
        if s and not s.startswith("#"):
            entries.append(s)
    return entries


def literal_ddl_text(text: str) -> str:
    """Blank SQL strings without shifting evidence positions; retain literal DO code.

    Function bodies and EXECUTE strings are not schema effects at definition time.
    DO bodies are scanned as declarations only: their branches are not evaluated.
    """
    out = list(text)
    i = 0

    def blank(start, end):
        out[start:end] = ["\n" if c == "\n" else " " for c in text[start:end]]

    while i < len(text):
        if text[i] == "'":
            escapes = i > 0 and text[i - 1] in "eE" and (i < 2 or not text[i - 2].isalnum())
            end = i + 1
            while end < len(text):
                if escapes and text[end] == "\\":
                    end += 2
                elif text.startswith("''", end):
                    end += 2
                elif text[end] == "'":
                    end += 1
                    break
                else:
                    end += 1
            blank(i, min(end, len(text)))
            i = end
        elif text[i] == '"':
            # Quoted identifiers are code, not string literals.
            i += 1
            while i < len(text):
                if text.startswith('""', i):
                    i += 2
                elif text[i] == '"':
                    i += 1
                    break
                else:
                    i += 1
        elif text[i] == "$" and (tag := _DOLLAR_TAG_RE.match(text, i)):
            closing = text.find(tag.group(), tag.end())
            end = len(text) if closing == -1 else closing + len(tag.group())
            if closing != -1 and re.search(r"\bDO(?:\s+LANGUAGE\s+\w+)?\s*$", text[:i], re.I):
                blank(i, tag.end())
                out[tag.end() : closing] = literal_ddl_text(text[tag.end() : closing])
                blank(closing, end)
            else:
                blank(i, end)
            i = end
        else:
            i += 1
    return "".join(out)


def top_level_clauses(text: str) -> list[str]:
    """Split comma-separated columns/actions, preserving nested expression commas."""
    depth = 0
    start = 0
    clauses = []
    for i, char in enumerate(text):
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        elif char == "," and depth == 0:
            clauses.append(text[start:i].strip())
            start = i + 1
    return clauses + [text[start:].strip()]


def tenant_at_creation(body: str) -> bool | None:
    body = body.lstrip()
    if not body.startswith("("):
        return None  # CREATE TABLE AS/LIKE is not resolved by this bounded parser.
    depth = 0
    for i, char in enumerate(body):
        depth += (char == "(") - (char == ")")
        if depth == 0:
            return any(
                re.match(r'^"?tenant_id"?\s+\w', clause, re.I)
                for clause in top_level_clauses(body[1:i])
            )
    return None


def scan():
    entries = manifest_entries()
    pos = {n: i for i, n in enumerate(entries)}
    # DB-NAME-01 (audit 2026-12-04): a name sort put v104_* before v53_*, so `created_in`
    # recorded a later redefinition (field_state → v104) instead of the first CREATE in the
    # order migrations actually apply (MANIFEST). Unlisted files keep a stable tail order.
    sql_files = sorted(MIG.glob("*.sql"), key=lambda p: (pos.get(p.name, len(pos)), p.name))
    manifest_missing = [n for n in entries if not (MIG / n).exists()]
    unlisted = [p.name for p in sql_files if p.name not in pos and not p.name.endswith(".down.sql")]
    tables = {}
    enables = {}
    forces = {}
    policies = {}
    policy_declarations = []
    policy_history = []
    procedural_sources = []
    dynamic_sql_sources = []
    for p in sql_files:
        raw = strip_sql_comments(p.read_text(encoding="utf-8", errors="ignore"))
        text = literal_ddl_text(raw)
        projected = p.name in pos and not p.name.endswith(".down.sql")
        if re.search(r"\bDO\s+(?:LANGUAGE\s+\w+\s+)?\$", raw, re.I):
            procedural_sources.append(p.name)
        if re.search(r"\bEXECUTE\b", raw, re.I):
            dynamic_sql_sources.append(p.name)
        events = sorted(
            (m.start(), kind, m)
            for kind, pattern in (
                ("create_table", CREATE_RE),
                ("alter_table", ALTER_TABLE_RE),
                ("create_policy", POLICY_RE),
                ("drop_policy", DROP_POLICY_RE),
            )
            for m in pattern.finditer(text)
        )
        for offset, kind, m in events:
            evidence = {
                "source": p.name,
                "line": text.count("\n", 0, offset) + 1,
                "in_manifest_projection": projected,
            }
            if kind == "create_table":
                t = m.group(1).lower()
                end = text.find(";", m.end())
                tenant = tenant_at_creation(text[m.end() : end if end != -1 else None])
                tables.setdefault(
                    t,
                    {
                        "table": t,
                        "created_in": p.name,
                        "manifest_position": pos.get(p.name),
                        "has_tenant_id_at_creation": tenant,
                        "has_tenant_id": tenant if projected else None,
                        "tenant_column_history": [
                            {**evidence, "action": "create", "has_tenant_id": tenant}
                        ],
                        "code_readers": set(),
                        "code_writers": set(),
                    },
                )
            elif kind == "alter_table":
                t = m.group(1).lower()
                for action in top_level_clauses(m.group(2)):
                    tenant = re.match(
                        r'^(ADD|DROP)\s+(?:COLUMN\s+)?(?:IF\s+(?:NOT\s+)?EXISTS\s+)?"?tenant_id"?(?=\s|$)',
                        action,
                        re.I,
                    )
                    if tenant and t in tables:
                        present = tenant.group(1).upper() == "ADD"
                        tables[t]["tenant_column_history"].append(
                            {
                                **evidence,
                                "action": tenant.group(1).lower(),
                                "has_tenant_id": present,
                            }
                        )
                        if projected:
                            tables[t]["has_tenant_id"] = present
                    rls = re.fullmatch(
                        r"(ENABLE|DISABLE|FORCE|NO\s+FORCE)\s+ROW\s+LEVEL\s+SECURITY", action, re.I
                    )
                    if rls and projected:
                        command = " ".join(rls.group(1).upper().split())
                        if command in {"ENABLE", "DISABLE"}:
                            enables[t] = command == "ENABLE"
                        else:
                            forces[t] = command == "FORCE"
            else:
                policy = {**evidence, "name": m.group(1).lower(), "table": m.group(2).lower()}
                key = (policy["table"], policy["name"])
                if kind == "create_policy":
                    body = m.group(3)
                    policy.update(
                        {
                            "has_using": bool(re.search(r"\bUSING\s*\(", body, re.I)),
                            "has_with_check": bool(re.search(r"\bWITH\s+CHECK\s*\(", body, re.I)),
                        }
                    )
                    policy_declarations.append(policy)
                    if projected:
                        policies[key] = policy
                elif projected:
                    policies.pop(key, None)
                policy_history.append({**policy, "action": kind.removesuffix("_policy")})
    roots = [ROOT / "services", ROOT / "shared", ROOT / "sahool-platform"]
    for p in walk_files(roots, {".py", ".sql", ".ts", ".tsx", ".js"}):
        text = p.read_text(encoding="utf-8", errors="ignore")
        rel = str(p.relative_to(ROOT))
        for t in set(x.lower() for x in TABLE_REF_RE.findall(text)):
            if t not in tables:
                continue
            if re.search(
                rf'\b(?:INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(?:(?:public|core)\.)?"?{re.escape(t)}"?',
                text,
                re.I,
            ):
                tables[t]["code_writers"].add(rel)
            if re.search(
                rf'\b(?:FROM|JOIN)\s+(?:(?:public|core)\.)?"?{re.escape(t)}"?', text, re.I
            ):
                tables[t]["code_readers"].add(rel)
    policy_by = {}
    for p in policies.values():
        policy_by.setdefault(p["table"], []).append(p)
    declaration_counts = {}
    for p in policy_declarations:
        declaration_counts[p["table"]] = declaration_counts.get(p["table"], 0) + 1
    rows = []
    for t, d in sorted(tables.items()):
        ps = policy_by.get(t, [])
        tenant = d["has_tenant_id"]
        rows.append(
            {
                **d,
                "code_readers": sorted(d["code_readers"]),
                "code_writers": sorted(d["code_writers"]),
                "rls_enabled": enables.get(t, False),
                "rls_forced": forces.get(t, False),
                "policy_count": declaration_counts.get(t, 0),
                "surviving_policy_count": len(ps),
                "has_tenant_id_at_initial_create": d["has_tenant_id_at_creation"],
                "tenant_id_add_declarations": list(
                    dict.fromkeys(
                        e["source"]
                        for e in d["tenant_column_history"]
                        if e["action"] == "add" and e["in_manifest_projection"]
                    )
                ),
                "policy_declaration_count": declaration_counts.get(t, 0),
                "write_policy_with_check": any(x["has_with_check"] for x in ps),
                "tenant_rls_gap": bool(tenant and (not enables.get(t) or not forces.get(t))),
            }
        )
    summary = {
        "manifest_entries": len(entries),
        "sql_files": len(sql_files),
        "manifest_missing_count": len(manifest_missing),
        "unlisted_sql_count": len(unlisted),
        "tables": len(rows),
        "tenant_tables": sum(r["has_tenant_id"] is True for r in rows),
        "tenant_column_unknown": sum(r["has_tenant_id"] is None for r in rows),
        "rls_enabled": sum(r["rls_enabled"] for r in rows),
        "rls_forced": sum(r["rls_forced"] for r in rows),
        "tenant_rls_gaps": sum(r["tenant_rls_gap"] for r in rows),
        "policies": len(policy_declarations),
        "surviving_policies": len(policies),
        "policy_declarations": len(policy_declarations),
        "runtime_verified": False,
        "production_certified": False,
    }
    return {
        "schema_version": 2,
        "summary": summary,
        "projection": {
            "mode": "manifest_order_literal_named_ddl",
            "ordered_sources": [
                n for n in entries if not n.endswith(".down.sql") and (MIG / n).exists()
            ],
            "excluded_sources": sorted(
                p.name for p in sql_files if p.name not in pos or p.name.endswith(".down.sql")
            ),
            "complete_schema_replay": False,
            "procedural_sources": procedural_sources,
            "dynamic_sql_sources": dynamic_sql_sources,
            "limitations": [
                "Static literal declarations only; PostgreSQL and migration success were not verified.",
                "DO branches are not evaluated; EXECUTE strings and function bodies are not projected.",
                "Only named CREATE TABLE, tenant ADD/DROP COLUMN, RLS toggles and CREATE/DROP POLICY are modeled.",
                "Table/policy renames, DROP TABLE, ALTER POLICY, dynamic identifiers and other schemas require live catalog reconciliation.",
                "Unlisted and down SQL is declaration census only, never appended to the manifest projection.",
            ],
        },
        "diagnostic_errata": "database-audit/diagnostic_errata.json",
        "manifest": {"entries": entries, "missing": manifest_missing, "unlisted_sql": unlisted},
        "tables": rows,
        "metric_semantics": {
            "policy_count": "historical_create_policy_declaration_count",
            "surviving_policy_count": "literal_manifest_create_drop_projection",
            "has_tenant_id": "static_manifest_create_add_drop_projection",
        },
        "policies": policy_declarations,
        "surviving_policies": sorted(policies.values(), key=lambda x: (x["table"], x["name"])),
        "policy_declarations": policy_declarations,
        "policy_history": policy_history,
    }


def render(data):
    OUT.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    (OUT / "database_contract_graph.json").write_text(payload, encoding="utf-8")
    (OUT / "database_contract_summary.json").write_text(
        json.dumps(data["summary"], indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    with (OUT / "database_tables.csv").open("w", newline="", encoding="utf-8") as f:
        fields = [
            "table",
            "created_in",
            "manifest_position",
            "has_tenant_id_at_creation",
            "has_tenant_id",
            "rls_enabled",
            "rls_forced",
            "has_tenant_id_at_initial_create",
            "tenant_id_add_declarations",
            "surviving_policy_count",
            "policy_count",
            "policy_declaration_count",
            "write_policy_with_check",
            "tenant_rls_gap",
            "code_reader_count",
            "code_writer_count",
        ]
        w = csv.DictWriter(f, fieldnames=fields, lineterminator="\n")
        w.writeheader()
        for r in data["tables"]:
            x = {k: r.get(k) for k in fields}
            x["tenant_id_add_declarations"] = ";".join(r["tenant_id_add_declarations"])
            x["code_reader_count"] = len(r["code_readers"])
            x["code_writer_count"] = len(r["code_writers"])
            w.writerow(x)
    s = data["summary"]
    gaps = [r for r in data["tables"] if r["tenant_rls_gap"]]
    md = (
        [
            "# Database Contract Graph",
            "",
            "> Static repository evidence only; PostgreSQL was not started.",
            "> `has_tenant_id` follows literal CREATE/ALTER declarations in MANIFEST order; creation-time evidence is separate.",
            "> `policy_count` counts historical CREATE declarations. `surviving_policy_count` counts surviving named policies after literal DROP/CREATE, not historical declarations or verified live policies.",
            "> Unlisted/down SQL does not change the projection. Dynamic SQL and procedural branches require live reconciliation.",
            "> [Field semantics and limits](../../docs/architecture/DATABASE_STATIC_METADATA.md) · [Historical diagnostic errata](../diagnostic_errata.json)",
            "",
            "## Summary",
            "",
        ]
        + [f"- **{k}**: {v}" for k, v in s.items()]
        + ["", "## Tenant RLS review candidates", ""]
    )
    md += [
        f"- `{r['table']}` — enabled={r['rls_enabled']}, forced={r['rls_forced']}, policies={r['policy_count']}"
        for r in gaps
    ] or ["- None detected by the static parser."]
    (OUT / "DATABASE_CONTRACT_REPORT.md").write_text("\n".join(md) + "\n", encoding="utf-8")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--generate", action="store_true")
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    data = scan()
    expected = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    target = OUT / "database_contract_graph.json"
    if a.generate:
        render(data)
        print(json.dumps(data["summary"], indent=2))
        return
    if a.check:
        if not target.exists() or target.read_text(encoding="utf-8") != expected:
            print("database contract drift: run --generate", file=sys.stderr)
            raise SystemExit(1)
        print("database contract graph: PASS")
        return
    ap.error("choose --generate or --check")


if __name__ == "__main__":
    main()
