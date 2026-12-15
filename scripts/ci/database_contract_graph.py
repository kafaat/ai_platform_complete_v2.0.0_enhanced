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
    r'CREATE\s+(?:UNLOGGED\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:(?:public|core)\.)?"?([a-zA-Z_][\w$]*)"?',
    re.I,
)
TENANT_RE = re.compile(r"\btenant_id\b", re.I)
# Deliberately bounded: direct ADD COLUMN declarations in manifest SQL.
# Not migration execution, conditional/dynamic SQL evaluation, or live schema truth.
TENANT_ADD_RE = re.compile(
    r'^\s*ALTER\s+TABLE\s+(?:ONLY\s+)?(?:(?:public|core)\.)?"?([\w$]+)"?'
    r'\s+ADD\s+(?:COLUMN\s+)?(?:IF\s+NOT\s+EXISTS\s+)?"?tenant_id"?(?=\s)',
    re.I | re.M,
)
ENABLE_RE = re.compile(
    r'ALTER\s+TABLE\s+(?:ONLY\s+)?(?:(?:public|core)\.)?"?([\w$]+)"?\s+ENABLE\s+ROW\s+LEVEL\s+SECURITY',
    re.I,
)
FORCE_RE = re.compile(
    r'ALTER\s+TABLE\s+(?:ONLY\s+)?(?:(?:public|core)\.)?"?([\w$]+)"?\s+FORCE\s+ROW\s+LEVEL\s+SECURITY',
    re.I,
)
POLICY_RE = re.compile(
    r'CREATE\s+POLICY\s+"?([\w$]+)"?\s+ON\s+(?:(?:public|core)\.)?"?([\w$]+)"?(.*?)(?=;)',
    re.I | re.S,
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
    enables = set()
    forces = set()
    policies = []
    tenant_add_declarations = {}
    for p in sql_files:
        text = strip_sql_comments(p.read_text(encoding="utf-8", errors="ignore"))
        for m in CREATE_RE.finditer(text):
            t = m.group(1).lower()
            segment = text[
                m.start() : text.find(";", m.start()) + 1
                if text.find(";", m.start()) != -1
                else m.start() + 4000
            ]
            tables.setdefault(
                t,
                {
                    "table": t,
                    "created_in": p.name,
                    "manifest_position": pos.get(p.name),
                    "has_tenant_id_at_initial_create": bool(TENANT_RE.search(segment)),
                    "code_readers": set(),
                    "code_writers": set(),
                },
            )
        if p.name in pos:
            for t in TENANT_ADD_RE.findall(text):
                tenant_add_declarations.setdefault(t.lower(), []).append(p.name)
        enables |= {x.lower() for x in ENABLE_RE.findall(text)}
        forces |= {x.lower() for x in FORCE_RE.findall(text)}
        for m in POLICY_RE.finditer(text):
            body = m.group(3)
            policies.append(
                {
                    "name": m.group(1),
                    "table": m.group(2).lower(),
                    "has_using": bool(re.search(r"\bUSING\s*\(", body, re.I)),
                    "has_with_check": bool(re.search(r"\bWITH\s+CHECK\s*\(", body, re.I)),
                    "source": p.name,
                }
            )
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
    for p in policies:
        policy_by.setdefault(p["table"], []).append(p)
    rows = []
    for t, d in sorted(tables.items()):
        ps = policy_by.get(t, [])
        add_sources = list(dict.fromkeys(tenant_add_declarations.get(t, [])))
        tenant = d["has_tenant_id_at_initial_create"] or bool(add_sources)
        rows.append(
            {
                **d,
                "has_tenant_id": tenant,
                "tenant_id_add_declarations": add_sources,
                "code_readers": sorted(d["code_readers"]),
                "code_writers": sorted(d["code_writers"]),
                "rls_enabled": t in enables,
                "rls_forced": t in forces,
                "policy_count": len(ps),
                "write_policy_with_check": any(x["has_with_check"] for x in ps),
                "tenant_rls_gap": bool(tenant and (t not in enables or t not in forces)),
            }
        )
    summary = {
        "manifest_entries": len(entries),
        "sql_files": len(sql_files),
        "manifest_missing_count": len(manifest_missing),
        "unlisted_sql_count": len(unlisted),
        "tables": len(rows),
        "tenant_tables": sum(r["has_tenant_id"] for r in rows),
        "rls_enabled": sum(r["rls_enabled"] for r in rows),
        "rls_forced": sum(r["rls_forced"] for r in rows),
        "tenant_rls_gaps": sum(r["tenant_rls_gap"] for r in rows),
        "policies": len(policies),
        "runtime_verified": False,
        "production_certified": False,
    }
    return {
        "schema_version": 1,
        "metric_semantics": {
            "has_tenant_id": "static_create_or_manifest_add_declaration_not_live_schema",
            "policy_count": "historical_create_policy_declaration_count",
        },
        "summary": summary,
        "manifest": {"entries": entries, "missing": manifest_missing, "unlisted_sql": unlisted},
        "tables": rows,
        "policies": sorted(policies, key=lambda x: (x["table"], x["name"], x["source"])),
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
            "has_tenant_id",
            "has_tenant_id_at_initial_create",
            "tenant_id_add_declarations",
            "rls_enabled",
            "rls_forced",
            "policy_count",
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
            "> has_tenant_id records initial CREATE or direct manifest ADD declarations, not the live schema.",
            "> policy_count counts historical CREATE POLICY declarations, not effective policies.",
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
