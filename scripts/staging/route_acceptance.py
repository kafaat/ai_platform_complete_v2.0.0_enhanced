"""Combine one source inventory and isolated V8 evidence without treating denials as happy paths.

Uses the defining file as well as service, method and path. Several separate MCP
applications implement the same route. Lines are for navigation and shift after edits.
"""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
COLUMNS = ("service", "file", "method", "path")
KINDS = {
    "success": "استجابة ناجحة محليًا",
    "denied": "رفض صلاحية أو طلب غير مصادق",
    "validation": "رفض المدخلات أو شرط عمل",
    "not_found": "لم يوجد المورد لدى المعالج",
    "dependency": "خدمة تابعة أو تهيئة غير متاحة",
    "error": "خطأ غير محسوم",
    "prior": "سبق اختباره في V7",
}
ACTION = {
    "success": "تحقق من الأثر على البوابة المرحلية واعزل بيانات كل مستأجر",
    "denied": "أضف حالة قبول مخوّلة بنفس البيانات إن كان التنفيذ مسموحًا",
    "validation": "أكمل متطلبات الطلب وراجع التحقق من النتيجة",
    "not_found": "أنشئ موردًا صالحًا وتحقق من مسار قراءته ونطاقه",
    "dependency": "أعد التحقق مع اتصال مصدر البيانات أو الخدمة أو هوية الإصدار",
    "error": "عالج العطل أو اختلاف المعالج قبل التوسع",
    "prior": "مرجع سابق خارج دفعة V8",
}


def key(row):
    return tuple(row[c] for c in COLUMNS)


def previous(path):
    with path.open(encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))[1:]
    seen = {(r[0], r[4], r[1], r[2]) for r in rows if int(r[7]) > 0}
    if len(rows) != 1213 or len(seen) != 18:
        raise ValueError("unexpected V7 baseline")
    return seen


def read_events(files):
    matrix = {}
    for file in files:
        within = set()
        for row in json.loads(file.read_text(encoding="utf-8")):
            k = key(row)
            if k in within:
                raise ValueError("ambiguous probe identity")
            within.add(k)
            if "events" in row:
                events = row["events"]
            else:
                events = {"asgi": {c: row[c] for c in ("kind", "status", "note")}}
            if not events:
                raise ValueError("empty observation")
            for name, event in events.items():
                value = event.copy()
                if value["kind"] == "contract" and value["status"] == 404:
                    value["kind"] = "not_found"
                if value["kind"] not in KINDS or value["kind"] == "prior":
                    raise ValueError("unrecognized probe result")
                if value["kind"] == "success" and not (
                    value["status"] == 101 or 200 <= value["status"] < 300
                ):
                    raise ValueError("unexpected success code")
                if value.get("handler") and value["handler"] != row.get("function"):
                    raise ValueError("handler mismatch")
                if name in matrix.setdefault(k, {}):
                    raise ValueError("duplicate evidence for one scenario")
                matrix[k][name] = value
    return matrix


def primary(events):
    # Prefer the signed business case to the anonymous request, including when
    # the latter happened to return 200. Do not mask an unexpected failure.
    for event in events.values():
        if event["kind"] == "error":
            return event
    for scenario in (
        "asgi",
        "socket",
        "post",
        "owner",
        "manager",
        "viewer",
        "worker",
        "agronomist",
        "anonymous",
    ):
        if scenario in events:
            return events[scenario]
    raise ValueError("unknown scenario")


def combine(inventory, prior, matrix):
    expected = {key(row) for row in inventory}
    if len(expected) != len(inventory) or not prior <= expected:
        raise ValueError("inventory discrepancy")
    if expected - prior != matrix.keys():
        raise ValueError("incomplete or overlapping route evidence")
    rows = []
    counts = Counter()
    for row in inventory:
        k = key(row)
        if k in prior:
            rows.append({**row, "kind": "prior", "events": {}, "transport": "V7"})
            continue
        events = matrix[k]
        for scenario, event in events.items():
            if scenario not in ("socket", "asgi") and event.get("handler") != row["function"]:
                raise ValueError("wrong handler for current inventory")
        top = primary(events)
        counts[top["kind"]] += 1
        channel = "ASGI" if "asgi" in events else "loopback"
        rows.append(
            {
                **row,
                "kind": top["kind"],
                "status": top["status"],
                "events": events,
                "transport": channel,
            }
        )
    summary = dict(
        inventory=len(rows),
        baseline=len(prior),
        observed=len(matrix),
        cases=sum(map(len, matrix.values())),
        services=len({k[0] for k in matrix}),
        methods=dict(Counter(k[2] for k in matrix)),
        transport=dict(Counter(r["transport"] for r in rows if r["kind"] != "prior")),
        outcomes=dict(counts),
        production_authorized=False,
        external_gateway=False,
        physical_device=False,
    )
    return rows, summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("evidence", nargs="+", type=Path)
    args = parser.parse_args()
    with (ROOT / "route_inventory.csv").open(encoding="utf-8-sig") as f:
        inventory = list(csv.DictReader(f))
    rows, summary = combine(inventory, previous(args.previous), read_events(args.evidence))
    args.output.mkdir(exist_ok=True, parents=True)
    (args.output / "sahool-api-v8.json").write_text(
        json.dumps({"summary": summary, "routes": rows}, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    with (args.output / "sahool-route-coverage-v8-ar.csv").open(
        "w", encoding="utf-8-sig", newline=""
    ) as f:
        wr = csv.writer(f)
        wr.writerow(
            [
                "الخدمة",
                "الطريقة",
                "المسار",
                "المعالج",
                "الملف",
                "السطر",
                "القناة",
                "النتيجة الأساسية",
                "رمزها",
                "السيناريوهات وحالاتها",
                "المطلوب تاليًا",
            ]
        )
        for r in rows:
            summary_text = " | ".join(
                f"{name} {v['status'] or v['note']}" for name, v in r["events"].items()
            )
            wr.writerow(
                [
                    r[c]
                    for c in ("service", "method", "path", "function", "file", "line", "transport")
                ]
                + [KINDS[r["kind"]], r.get("status", ""), summary_text, ACTION[r["kind"]]]
            )
    print(json.dumps(summary))
    if summary["outcomes"].get("error"):
        raise SystemExit(2)


if __name__ == "__main__":
    main()
