"""api/portfolio_allocation.py — توزيع ماء المزرعة متعدّد المصادر (#386)

يعمّق field_portfolio (الجشِع أحاديّ المورد) إلى مستوى المزرعة الحقيقيّ:
  • **آبار/مصادر متعدّدة**، لكلّ مصدر سعته، وكلّ حقل يُسحَب من مصادره المسموحة.
  • **أولويّة لكلّ حقل**: قد يكون أفضل قرار للمزرعة «إجهاد مقبول في الحقل 3 لحماية
    الحقل 1» — لا تحسين كلّ حقل منفرداً.
  • **أرضيّة دنيا** لكلّ حقل (min_water_fraction) لتجنّب فقد المحصول.

الخوارزميّة (مرحلتان، حتميّة شفّافة):
  ١) حماية: امنح كلّ حقل أرضيّته الدنيا بترتيب الأولويّة (يحمي الحرِجة أوّلاً).
  ٢) تعظيم: وزّع المتبقّي بالأولويّة ثمّ إنتاجيّة الماء (هامش/م³) حتى ملء الطلب.

ليست LP عامّة؛ التوزيع الجزئيّ خطّيّ تقريبيّ (موسوم). نقيّ حتميّ: الهوامش/الطلبات/
الأولويّات/السعات **تُمرَّر** (تُحسب من profit-aware لكلّ حقل) — لا تُلفَّق.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field


@dataclass
class WaterSource:
    """مصدر ماء (بئر/شبكة) بسعته الكلّيّة (م³)."""

    source_id: str
    capacity_m3: float


@dataclass
class PortfolioField:
    """حقل في المحفظة مع أولويّته وأرضيّته ومصادره المسموحة."""

    field_id: str
    expected_margin: float  # الهامش عند الريّ الكامل
    water_demand_m3: float  # الطلب الكلّيّ (م³)
    priority: int = 1  # أعلى = احمِ أكثر
    min_water_fraction: float = 0.0  # أرضيّة دنيا لتجنّب فقد المحصول
    source_ids: list[str] = field(default_factory=list)  # المصادر التي تخدمه (فارغ = الكلّ)


def _productivity(margin: float, demand: float) -> float:
    return margin / demand if demand > 0 else float("inf")


def allocate_portfolio(fields: list[PortfolioField], sources: list[WaterSource]) -> dict:
    """يوزّع ماء آبار متعدّدة عبر حقول ذات أولويّات لتعظيم القيمة المحميّة — نقيّ حتميّ.

    مرحلتان: حماية الأرضيّات بالأولويّة، ثمّ تعظيم بالأولويّة/الإنتاجيّة. يظهر صراحةً
    أيّ حقل أُجهِد (deficit) لحماية أعلى أولويّةً. صدق: التوزيع الجزئيّ خطّيّ تقريبيّ.
    """
    by_id = {f.field_id: f for f in fields}
    if len(by_id) != len(fields) or len({s.source_id for s in sources}) != len(sources):
        raise ValueError("duplicate_field_or_source")
    if any(
        isinstance(s.capacity_m3, bool) or not math.isfinite(s.capacity_m3) or s.capacity_m3 < 0
        for s in sources
    ):
        raise ValueError("invalid_capacity")
    for f in fields:
        values = (f.expected_margin, f.water_demand_m3, f.min_water_fraction, f.priority)
        if (
            not all(not isinstance(v, bool) and math.isfinite(v) for v in values)
            or f.water_demand_m3 < 0
            or not 0 <= f.min_water_fraction <= 1
        ):
            raise ValueError("invalid_field")
    remaining: dict[str, float] = {s.source_id: max(0.0, s.capacity_m3) for s in sources}
    all_source_ids = list(remaining.keys())
    allocated: dict[str, float] = {f.field_id: 0.0 for f in fields}
    sources_used: dict[str, dict[str, float]] = {f.field_id: {} for f in fields}

    def _eligible(f: PortfolioField) -> list[str]:
        ids = f.source_ids or all_source_ids
        return [s for s in ids if s in remaining]

    def _draw(f: PortfolioField, amount: float) -> None:
        """Find residual paths, preserving every previously awarded volume."""
        while amount > 1e-9 and any(left > 1e-9 for left in remaining.values()):
            queue = deque([f.field_id])
            # field -> source to release, source -> field requesting its water
            release: dict[str, str] = {}
            request: dict[str, str] = {}
            free = None
            # A source is asked for once: with every one of them asked, nothing is left to find.
            while queue and free is None and len(request) < len(remaining):
                fid = queue.popleft()
                for sid in _eligible(by_id[fid]):
                    if sid in request:
                        continue
                    request[sid] = fid
                    if remaining[sid] > 1e-9:
                        free = sid
                        break
                    for donor, used in sources_used.items():
                        if donor != f.field_id and donor not in release and used.get(sid, 0) > 1e-9:
                            release[donor] = sid
                            queue.append(donor)
            if free is None:
                return
            take = min(amount, remaining[free])
            node = free
            while (fid := request[node]) != f.field_id:
                node = release[fid]
                take = min(take, sources_used[fid][node])
            remaining[free] -= take
            node = free
            while True:
                fid = request[node]
                used = sources_used[fid]
                used[node] = used.get(node, 0.0) + take
                if fid == f.field_id:
                    break
                node = release[fid]
                used[node] -= take
                if used[node] == 0:
                    del used[node]
            allocated[f.field_id] += take
            amount -= take

    # ترتيب القرار: الأولويّة الأعلى أوّلاً، ثمّ إنتاجيّة الماء.
    order = sorted(
        fields,
        key=lambda f: (f.priority, _productivity(f.expected_margin, f.water_demand_m3), f.field_id),
        reverse=True,
    )

    # ١) حماية الأرضيّات الدنيا بالأولويّة.
    for f in order:
        floor = max(0.0, min(1.0, f.min_water_fraction)) * max(0.0, f.water_demand_m3)
        gap = floor - allocated[f.field_id]
        if gap > 0:
            _draw(f, gap)

    # ٢) تعظيم: ملء بقيّة الطلب بالأولويّة/الإنتاجيّة.
    for f in order:
        gap = max(0.0, f.water_demand_m3) - allocated[f.field_id]
        if gap > 0:
            _draw(f, gap)

    out_fields: list[dict] = []
    total_margin = 0.0
    total_alloc = 0.0
    protected, stressed, unmet = [], [], []
    for f in fields:
        demand = max(0.0, f.water_demand_m3)
        alloc = allocated[f.field_id]
        frac = alloc / demand if demand > 0 else 1.0
        captured = f.expected_margin * frac
        total_margin += captured
        total_alloc += alloc
        floor = max(0.0, min(1.0, f.min_water_fraction))
        if frac >= 0.999:
            status = "full"
        elif frac <= 0.0:
            status = "unmet"
            unmet.append(f.field_id)
        elif frac + 1e-9 >= floor and floor > 0:
            status = "protected_min" if frac < 0.999 else "full"
            protected.append(f.field_id)
            stressed.append(f.field_id)
        else:
            status = "partial"
            stressed.append(f.field_id)
        out_fields.append(
            {
                "field_id": f.field_id,
                "priority": f.priority,
                "water_demand_m3": round(demand, 2),
                "allocated_m3": round(alloc, 2),
                "fraction": round(frac, 3),
                "water_productivity": (
                    round(_productivity(f.expected_margin, demand), 4) if demand > 0 else None
                ),
                "expected_margin_captured": round(captured, 2),
                "stressed": frac < 0.999,
                "status": status,
                "sources_used": {k: round(v, 2) for k, v in sources_used[f.field_id].items()},
            }
        )

    out_sources = [
        {
            "source_id": s.source_id,
            "capacity_m3": round(s.capacity_m3, 2),
            "used_m3": round(s.capacity_m3 - remaining[s.source_id], 2),
            "remaining_m3": round(remaining[s.source_id], 2),
        }
        for s in sources
    ]

    warnings_ar = ["توزيع جشِع بالأولويّة/الإنتاجيّة؛ الجزئيّ خطّيّ تقريبيّ — غير معايَر"]
    if unmet:
        warnings_ar.append(f"حقول بلا ريّ لنقص المورد: {', '.join(unmet)}")
    if stressed:
        warnings_ar.append(f"حقول مُجهَدة لحماية الأعلى أولويّة: {', '.join(dict.fromkeys(stressed))}")

    return {
        "fields": out_fields,
        "sources": out_sources,
        "total_expected_margin": round(total_margin, 2),
        "total_allocated_m3": round(total_alloc, 2),
        "protected_fields": list(dict.fromkeys(protected)),
        "stressed_fields": list(dict.fromkeys(stressed)),
        "unmet_fields": unmet,
        "calibrated": False,
        "warnings_ar": warnings_ar,
    }
