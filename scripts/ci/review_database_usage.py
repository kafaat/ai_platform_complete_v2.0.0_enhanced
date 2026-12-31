"""Verify V7 reviewed reader edges and dynamic SQL sites. No writes to a database.

Run from the project root as python -m scripts.ci.review_database_usage.
A separate pg_catalog inspection is opt-in and never selects business rows.
The review supplements the ownership guard, which intentionally excludes SQLite,
database routines and interpolated table identifiers.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import csv
import hashlib
import json
import os
import re
from collections import Counter, defaultdict
from pathlib import Path

from scripts.ci import db_writer_ownership_guard as guard

ROOT = guard.ROOT
CONTRACT = ROOT / "docs/architecture/db_read_review.json"
BASE = "6b093ef"
CI_MENTION = "fields::scripts"
RETIRED = "services/sahool-platform/api/routers/decision_confidence.py"


def _shape(node):
    return hashlib.sha256(ast.dump(node, include_attributes=False).encode("utf-8")).hexdigest()


def queries(tree):
    """Same statement semantics as the guard plus location and containing callable."""
    parents = {child: n for n in ast.walk(tree) for child in ast.iter_child_nodes(n)}
    nested = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.JoinedStr):
            nested.update(id(child) for v in n.values for child in ast.walk(v))
    for n in ast.walk(tree):
        if id(n) in nested:
            continue
        if isinstance(n, ast.JoinedStr):
            text = "".join(
                item.value if isinstance(item, ast.Constant) else guard._HOLE for item in n.values
            )
        elif isinstance(n, ast.Constant) and isinstance(n.value, str):
            text = n.value
        else:
            continue
        if len(text) < guard._MIN_SQL_LEN:
            continue
        tables = set(guard._read_tables(text))
        dynamic = (
            list(guard._DYNAMIC_TABLE.finditer(text)) if guard._DYNAMIC_HEAD.search(text) else []
        )
        if not tables and not dynamic:
            continue
        fn = n
        while fn in parents and not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            fn = parents[fn]
        yield n, text, tables, dynamic, getattr(fn, "name", "<module>")


def inventory(edges, sources):
    reads = {key: [] for key in edges}
    locations = defaultdict(list)
    dynamic = []
    for rel, tree in sources:
        if guard._db_backend(tree) == "sqlite":
            continue
        service = guard._service_of(rel)
        for node, text, tables, hits, fn in queries(tree):
            for table in tables:
                key = table + "::" + service
                if key in reads:
                    reads[key].append([rel.as_posix(), fn, _shape(node)])
                    locations[key].append(f"{rel.as_posix()}:{node.lineno} ({fn})")
            for i, hit in enumerate(hits):
                position = hit.start()
                command = hit.group().split()[0]
                if command == "FROM" and re.search(r"\bDELETE\s+$", text[:position]):
                    command = "DELETE"
                if text.lstrip().startswith("REVOKE"):
                    command = "REVOKE"
                row = {
                    "file": rel.as_posix(),
                    "function": fn,
                    "slot": i,
                    "verb": command,
                    "sha256": _shape(node),
                    "line": node.lineno,
                }
                dynamic.append(row)
    return (
        {k: sorted(v) for k, v in reads.items()},
        locations,
        sorted(dynamic, key=lambda r: (r["file"], r["line"], r["slot"])),
    )


def verify(review, contract, measured):
    """Never auto-authorize a new query just because the same service is a reader."""
    if review.get("base") != BASE or review.get("grants") is not False:
        raise ValueError("unexpected review scope")
    edges, locations, sites = measured
    if (
        len(review["reads"]) != 41
        or not {"harvest_lots::mcp_servers", "custody_chain_events::mcp_servers"}.issubset(
            review["reads"]
        )
        or len(review["dynamic"]) != 43
        or len(set(review["tables"])) != 114
        or len(review["tables"]) != 114
        or len(review["additional"]) != 1
        or any(not re.fullmatch(r"[a-z_][a-z0-9_]*", table) for table in review["tables"])
    ):
        raise ValueError("lost original review coverage")
    for key, decl in review["reads"].items():
        t, service = key.split("::")
        if (
            not decl["purpose"]
            or contract[t]["owner"] != decl["owner"]
            or (service in contract[t]["readers"]) != (key != CI_MENTION)
            or edges[key] != decl["queries"]
            or bool(edges[key]) != (key != CI_MENTION)
        ):
            raise ValueError(f"unreviewed reader or query change: {key}")
    if any(t not in contract for t in review["tables"]):
        raise ValueError("retention decision required before removing a table")
    expected = []
    reviewed = review["dynamic"] + review["additional"]
    if [r["id"] for r in reviewed] != list(range(1, 45)):
        raise ValueError("wrong review site identity")
    for row in reviewed:
        if row["status"] == "replaced":
            if row["file"] != RETIRED or row["function"] != "_scalar":
                raise ValueError("unexpectedly retired SQL site")
            continue
        if not row["boundary"] or not row["targets"]:
            raise ValueError("unclassified SQL site")
        expected.append(row)

    def identity(r):
        return tuple(r[k] for k in ("file", "function", "slot", "sha256", "verb"))

    if len(expected) != 43 or Counter(map(identity, expected)) != Counter(map(identity, sites)):
        raise ValueError("dynamic SQL inventory changed; review targets and bindings")
    # A line number is only a locator. Do not invalidate review on unrelated line moves.
    lines = defaultdict(list)
    for row in sites:
        lines[identity(row)].append(row["line"])
    return locations, [
        {**r, "line": lines[identity(r)].pop()} if r["status"] != "replaced" else r
        for r in reviewed
    ]


async def catalog(names, dsn):
    """Read metadata only, in a single bounded snapshot. Local activity is not production usage."""
    import asyncpg

    conn = await asyncpg.connect(dsn, timeout=5, command_timeout=15)
    try:
        async with conn.transaction(readonly=True, isolation="repeatable_read"):
            if not await conn.fetchval(
                "SELECT NOT (rolsuper OR rolbypassrls) FROM pg_roles WHERE rolname=current_user"
            ):
                raise ValueError("metadata review requires a restricted login")
            rows = await conn.fetch(
                """
                SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity,
                    CASE WHEN current_setting('track_counts')='on'
                           THEN s.seq_scan + coalesce(s.idx_scan,0) END AS scans,
                    CASE WHEN current_setting('track_counts')='on'
                           THEN s.n_tup_ins + s.n_tup_upd + s.n_tup_del END AS changes,
                    array(SELECT DISTINCT child.relname FROM pg_constraint k
                          JOIN pg_class child ON child.oid=k.conrelid
                          WHERE k.contype='f' AND k.confrelid=c.oid ORDER BY child.relname) AS inbound_fk,
                    array(SELECT DISTINCT v.relname FROM pg_depend d JOIN pg_rewrite rw
                          ON rw.oid=d.objid AND d.classid='pg_rewrite'::regclass
                          JOIN pg_class v ON v.oid=rw.ev_class
                          WHERE d.refclassid='pg_class'::regclass AND d.refobjid=c.oid
                          AND v.oid<>c.oid AND v.relkind IN ('v','m') ORDER BY v.relname) AS consumers,
                    array(SELECT tgname FROM pg_trigger WHERE tgrelid=c.oid AND NOT tgisinternal ORDER BY tgname) AS hooks
                FROM pg_class c LEFT JOIN pg_stat_all_tables s ON s.relid=c.oid
                WHERE c.relnamespace='public'::regnamespace
                AND c.relkind IN ('r','p','m','v') AND c.relname=ANY($1::text[])""",
                names,
            )
            # Names only. Never emit bodies, data, DSNs, row counts or session identifiers.
            routines = await conn.fetch(
                r"""
                SELECT DISTINCT t.name, p.proname FROM unnest($1::text[]) AS t(name)
                JOIN pg_proc p ON p.pronamespace='public'::regnamespace
                  AND p.prosrc ~* ('\m' || t.name || '\M')
                WHERE NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid='pg_proc'::regclass
                                  AND d.objid=p.oid AND d.deptype='e') ORDER BY t.name,p.proname""",
                names,
            )
            result = {r["relname"]: {**dict(r), "routines": []} for r in rows}
            for r in routines:
                if r["name"] in result:
                    result[r["name"]]["routines"].append(r["proname"])
            return result
    finally:
        await conn.close()


def literal_sites(rel, tree, names, result):
    """Collect additional evidence without treating identifier strings as executed SQL."""
    if rel.parts[0] not in ("services", "shared", "agents", "bots"):
        return
    backend = guard._db_backend(tree)
    for n in ast.walk(tree):
        if not isinstance(n, ast.Constant) or not isinstance(n.value, str):
            continue
        s = n.value
        if s in names:
            result[s]["name"].add(f"{rel.as_posix()}:{n.lineno}")
        if backend == "sqlite" and (guard._SELECT_HEAD.search(s) or guard._WRITE.search(s)):
            related = set(guard._read_tables(s)) | {
                guard._matched_table(m) for m in guard._WRITE.finditer(s)
            }
            for name in related.intersection(names):
                result[name]["sqlite"].add(f"{rel.as_posix()}:{n.lineno}")


def collect(review):
    names = set(review["tables"])
    evidence = defaultdict(lambda: defaultdict(set))

    def sources():
        for rel, tree in guard._python_sources(ROOT):
            literal_sites(rel, tree, names, evidence)
            yield rel, tree

    measured = inventory(review["reads"], sources())
    return measured, evidence


def describe_read(key):
    table, reader = key.split("::")
    if key == CI_MENTION:
        return "قرينة نصية فقط", "تحقق الفاحص من وسيطي الحقل والمستأجر دون قراءة من قاعدة البيانات"
    if reader == "scripts":
        if table.startswith("decision_model_"):
            return "تأهيل", "حصر قراءة مراحل ونتائج التفعيل في مستأجر واحد عبر إيصال C12"
        if table in {
            "canonical_projection_requests",
            "canonical_salinity_states",
            "event_outbox",
            "events",
        }:
            return "اختبار", "تتبّع إرسال الحدث واستلامه وإعادة الإسقاط داخل بيئة JetStream المعزولة"
        if table == "soil_profile_projection_jobs":
            return "تأهيل", "عدّ مهام إسقاط ملف التربة في اختبار الشهادة"
        return (
            "تشخيص",
            "جرد الصور القديمة وتعطل دفعات الاستيراد. يحتاج حساب تشخيص مخصصًا للقراءة فقط",
        )
    if reader == "raster-service":
        if table in {"fields", "field_geometry_history"}:
            return "خدمة", "مطابقة نطاق الحقل وإصدار الهندسة بملف الصورة أو المسيّرة"
        if table == "stac_item_registry":
            return "خدمة", "مطابقة تواريخ المشاهد المتاحة مع سجل STAC"
        return "خدمة", "تتبّع الدفعة وحالات مشاهدها ومنع تكرار الجدولة ضمن هوية المستأجر"
    if table.startswith("season_"):
        return (
            "خدمة",
            "استعادة بيانات الموسم التاريخي المرتبط بالحقل وإعادة عرض أحداثه ضمن صلاحيات المزرعة",
        )
    return "خدمة", {
        "users": "حسابات المصادقة والجلسات والتحقق الثنائي وإدارة فريق المستأجر",
        "invitations": "التحقق من مستلم الدعوة وصلاحيتها وحالة القبول أو عرض دعوات المستأجر",
        "field_weather_overlay": "تحقق عامل الطقس المجدول من الختم الزمني ومدخلات الحقول",
        "actuation_killswitch": "فحص إيقاف التشغيل للمستأجر والحقل والصمام قبل الإرسال",
        "automation_rules": "قراءة حدّ الاستجابة وجهاز الإجراء للقاعدة المفعلة",
        "notification_preferences": "تفضيلات التسليم للمستخدم ضمن المستأجر",
        "market_sales_listings": "بحث القوائم وإحصاءات لوحة مبيعات المستأجر",
        "inventory_batches": "إثبات رؤية الدفعة باستخدام عزل الصفوف قبل البيع",
    }[table]


def reader_report(review, contract, locations, dynamic):
    yield [
        "نوع",
        "المعرّف",
        "الجدول أو الأهداف",
        "المالك في العقد",
        "القارئ أو المنفذ",
        "المواضع",
        "النطاق والقرار",
        "إجراء التحقق",
    ]
    for key, decl in review["reads"].items():
        table, service = key.split("::")
        kind, reason = describe_read(key)
        yield [
            kind,
            key,
            table,
            decl["owner"],
            service,
            " | ".join(sorted(locations[key])) or decl["prior_check"][0][0] + " (6b093ef)",
            reason,
            "لا منحة جديدة. راجع أي تغيير في المسار أو الاستعلام"
            if key != CI_MENTION
            else "أزيل الإنذار الكاذب من CI",
        ]
    status = {
        "service": "خدمة",
        "diagnostic": "تشخيص",
        "configured": "يتبع إعداد البيئة",
        "migration": "ترحيل",
        "fixture": "اختبار",
        "role": "دور لا جدول",
        "replaced": "استعلام ثابت",
        "readiness": "جاهزية",
    }
    for row in dynamic:
        targets = row["targets"]
        owners = {contract.get(t, {}).get("owner", "خارج عقد جداول المنصة") for t in targets}
        action = (
            "طابق الخريطة والدور في البيئة المستهدفة"
            if row["status"] == "configured"
            else "راقب تغيّر البصمة وتحقق من نطاق الدور"
        )
        loc = "{}:{} ({} / {}{})".format(
            row["file"],
            row["line"],
            row["function"],
            row["slot"] + 1,
            " عند 6b093ef" if row["status"] == "replaced" else "",
        )
        yield [
            "SQL · " + status[row["status"]],
            f"D{row['id']:02} {row['verb']}",
            " | ".join(targets),
            " | ".join(sorted(owners)),
            guard._service_of(Path(row["file"])),
            loc,
            row["boundary"],
            action,
        ]


def disposition(meta, db, runtime, sqlite, hints):
    if sqlite:
        return (
            "مسار SQLite مستقل",
            "تتبّع تشغيل مخزن المنصة المحلي وسياسة مزامنة نسخه مع المالك",
        )
    if runtime:
        return "مسار ديناميكي محدود", "طابق تشغيل المستدعين في كل قاعدة خدمة قبل أي تغيير للعقد"
    if db and db["routines"]:
        return (
            "ذكر في روتين مثبّت",
            "راجع جسم الدالة وامتيازاتها وسجّل استدعاءها الفعلي دون محتوى المستأجر",
        )
    if db and (db["hooks"] or db["consumers"] or db["inbound_fk"]):
        return "تبعية قاعدة بيانات", "تحقق من العروض والمشغلات والمفاتيح الخارجية في نسخة معزولة"
    if meta["source"].startswith("services/decision-service/"):
        return "مخطط خدمة القرار", "تتبع قاعدة خدمة القرار وإصدار ترحيلها المستقل"
    if hints:
        return (
            "قرينة اسم أو أداة فقط",
            "افحص دلالة الاسم لدى مواضع الاستدعاء ولا تستنتج استخدامًا إنتاجيًا",
        )
    return (
        "لا دليل تشغيل كافٍ",
        "راجع الوظائف الموسمية والاتصالات الخارجية وسياسة الاحتفاظ ثم خذ موافقة المالك",
    )


def table_report(review, contract, dynamic, evidence, pg):
    yield [
        "الجدول",
        "المالك",
        "المصدر",
        "الحالة",
        "نوع القرينة",
        "مسار ديناميكي",
        "تشخيص أو اختبار",
        "قراءات أو كتابة SQLite",
        "اسم حرفي فقط",
        "public محليًا",
        "RLS مفعّل",
        "RLS مفروض",
        "روتين يتضمن الاسم",
        "مشغّل",
        "عرض تابع",
        "مراجع من جداول أخرى",
        "عمليات المسح التراكمية في المختبر",
        "تغييرات الصفوف التراكمية في المختبر",
        "الخطوة التالية",
    ]
    for table in review["tables"]:
        meta = contract[table]
        db = pg.get(table) if pg is not None else None
        status = "لم يُفحص" if pg is None else ("موجود" if db else "غائب عن public المحلي")
        ev = evidence.get(table, {})
        fixed, tools = [], []
        for r in dynamic:
            if table in r["targets"]:
                (fixed if r["status"] == "service" else tools).append(f"D{r['id']:02} {r['verb']}")
        local = sorted(ev.get("sqlite", set()))
        hints = sorted(ev.get("name", set()))
        classification, action = disposition(meta, db, fixed, local, hints or tools)
        yield [
            table,
            meta["owner"],
            meta["source"],
            "احتفاظ",
            classification,
            *(" | ".join(a) for a in (fixed, tools, local, hints)),
            status,
            *((db or {}).get(k, "") for k in ("relrowsecurity", "relforcerowsecurity")),
            *(
                " | ".join((db or {}).get(k, ()))
                for k in ("routines", "hooks", "consumers", "inbound_fk")
            ),
            *((db or {}).get(k, "") for k in ("scans", "changes")),
            action,
        ]


def write(path, rows):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        csv.writer(stream).writerows(rows)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--output", type=Path, help="Write both Arabic CSVs here after verification")
    cli.add_argument(
        "--catalog", action="store_true", help="Inspect pg_catalog on restricted TEST_DATABASE_URL"
    )
    args = cli.parse_args()
    review = json.loads(CONTRACT.read_text(encoding="utf-8"))
    contract = guard.load_contract()
    measured, evidence = collect(review)
    locations, dynamic = verify(review, contract, measured)
    pg = None
    if args.catalog:
        try:
            pg = asyncio.run(catalog(review["tables"], os.environ["TEST_DATABASE_URL"]))
        except Exception as error:
            raise SystemExit("catalog unavailable: " + type(error).__name__) from None
    rows = list(table_report(review, contract, dynamic, evidence, pg))
    print(
        json.dumps(
            {
                "reviewed_edges": len(review["reads"]),
                "effective_reader_edges": len(locations),
                "observed_statements_per_edge": sum(map(len, locations.values())),
                "dynamic": dict(Counter(r["status"] for r in dynamic)),
                "retained": len(rows) - 1,
                "evidence": dict(Counter(r[4] for r in rows[1:])),
                "catalog_matches": len(pg) if pg is not None else None,
            },
            ensure_ascii=False,
        )
    )
    if args.output:
        args.output.mkdir(parents=True, exist_ok=True)
        write(
            args.output / "sahool-read-review-v7-ar.csv",
            reader_report(review, contract, locations, dynamic),
        )
        write(args.output / "sahool-tables-v7-ar.csv", rows)


if __name__ == "__main__":
    main()
