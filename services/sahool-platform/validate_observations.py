"""
validate_observations.py
========================
Reads the observation matrix and verified field observations. The directory-only
CLI reports missing evidence until a scoped reader supplies observations. It then:

  1. Classifies coverage by criticality (A/B/C).
  2. Enforces the no-fallback rule for strict governing observables.
  3. Computes a QUALITY GRADE (birth certificate) for the recommendation.
  4. Reports which fallbacks would activate.

This is the gate that makes the platform refuse unsafe/blind recommendations
and tell the user exactly how trustworthy the answer is.

Usage:
    python validate_observations.py <tenant_dir>
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml
from core.measurement_catalog import load_matrix
from core.observation_quality import CONTEXT_ONLY, OBSERVATION_READERS, FieldObservations

CORE = Path(__file__).parent / "core"
MATRIX = CORE / "observation_matrix.yaml"
FALLBACK = Path(__file__).parent / "fallback.yaml"


def load_fallback() -> dict:
    return yaml.safe_load(open(FALLBACK, encoding="utf-8"))


def available_observables(tenant_dir: Path | FieldObservations) -> set[str]:
    """File names cannot establish measured data, even in the offline CLI."""
    if isinstance(tenant_dir, FieldObservations):
        return {
            code
            for code, ref in tenant_dir.evidence
            if ref and code in OBSERVATION_READERS and code not in CONTEXT_ONLY
        }
    return set()


def validate(tenant_dir: Path | FieldObservations) -> dict:
    matrix = load_matrix()
    fb = load_fallback()
    avail = available_observables(tenant_dir)
    contextual = (
        CONTEXT_ONLY.intersection(tenant_dir.context_only)
        if isinstance(tenant_dir, FieldObservations)
        else set()
    )

    by_crit = {"A": [], "B": [], "C": []}
    for o in matrix:
        by_crit[o["criticality"]].append(o["id"])

    missing_A = [o for o in by_crit["A"] if o not in avail]
    missing_B = [o for o in by_crit["B"] if o not in avail]

    # enforce no-fallback governing observables
    no_fb = set(fb["no_fallback_allowed"])
    blocking = [o for o in missing_A if o in no_fb]

    # which fallbacks would activate
    activatable = {k: v for k, v in fb["fallbacks"].items() if k not in avail}

    # quality grade
    a_present = len(by_crit["A"]) - len(missing_A)
    if blocking:
        grade = "BLOCKED"
    elif missing_A:
        grade = "LOW"  # missing some A (but not blocking governing)
    elif len(missing_B) > 3:
        grade = "MEDIUM"
    else:
        grade = "HIGH"

    return {
        "tenant": tenant_dir.name,
        "available_count": len(avail),
        "unsupported_observables": sorted(
            {o["id"] for o in matrix} - OBSERVATION_READERS.keys() - avail
        ),
        "context_only": sorted(contextual),
        "missing_supported": sorted(OBSERVATION_READERS.keys() - avail - contextual),
        "A_present": f"{a_present}/{len(by_crit['A'])}",
        "missing_A": missing_A,
        "missing_B_count": len(missing_B),
        "blocking_observables": blocking,
        "activatable_fallbacks": list(activatable.keys()),
        "quality_grade": grade,
    }


def print_report(r: dict) -> None:
    print("═" * 60)
    print(f"  شهادة جودة التوصية — {r['tenant']}")
    print("═" * 60)
    print(f"  المراصد المتاحة:        {r['available_count']}")
    print(f"  الفئة A (العمود الفقري): {r['A_present']}")
    if r["missing_A"]:
        print(f"  ⚠️ ناقص من A:           {r['missing_A']}")
    print(f"  ناقص من B:              {r['missing_B_count']}")
    if r["blocking_observables"]:
        print(f"  🛑 حاكمات مانعة:        {r['blocking_observables']}")
        print("     → النظام لا يُصدر توصية (حاكم صارم غائب)")
    if r["activatable_fallbacks"]:
        print(f"  🔄 سيناريوهات سقوط:     {r['activatable_fallbacks']}")
    grade_ar = {
        "HIGH": "عالية ✅",
        "MEDIUM": "متوسطة 🟡",
        "LOW": "منخفضة 🟠",
        "BLOCKED": "محجوبة 🛑",
    }
    print(f"  درجة الجودة:            {grade_ar.get(r['quality_grade'])}")
    print("═" * 60)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        # default to tenant 001 for demo
        td = Path(__file__).parent / "tenants" / "001-aljawf-142ha"
    else:
        td = Path(sys.argv[1])
    print_report(validate(td))
