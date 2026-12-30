#!/usr/bin/env python3
"""Legacy salinity-only comparison of suitability policies vs the Maas–Hoffman reference, on identical inputs.

CROP-SUITABILITY-IMPLEMENTATIONS-DIVERGE-01. Runs the **real** service functions (no
re-implementation) for every crop that appears in two or more sources of the salinity contract
(``shared/agronomy/crop_salinity.py``) and the reference policy
``EXPECTED_RELATIVE_YIELD_MAAS_HOFFMAN`` on the same soil-ECe inputs, then writes
``docs/farmland/SUITABILITY_POLICY_IMPACT.md`` so the owner can approve a known-impact transition
or a local calibration. It changes no number and switches no service to the reference policy.

    python scripts/farmland/suitability_policy_impact.py            # rewrite the document
    python scripts/farmland/suitability_policy_impact.py --stdout   # print it instead

``tests_v9/test_crop_suitability_contract.py`` fails when the committed document differs from
what this script renders.
"""

from __future__ import annotations

import argparse
import importlib.util
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PLATFORM = ROOT / "services" / "sahool-platform"
OUT = ROOT / "docs" / "farmland" / "SUITABILITY_POLICY_IMPACT.md"
for _p in (ROOT, PLATFORM):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from shared.agronomy.crop_salinity import (  # noqa: E402
    DOCUMENTED_DIVERGENCES,
    DOCUMENTED_MEANING_COINCIDENCES,
    POLICY_SPECS,
    ContractRecord,
    Quantity,
    SalinityReading,
    YieldDeclineCurve,
    ZeroScoreLimit,
    audit_divergences,
    audit_meaning_coincidences,
    expected_relative_yield_maas_hoffman,
    maas_hoffman_ece_at_relative_yield,
    policy_input_value,
    records_from_crop_card,
)

_UNSUITABLE_LF = "غير ملائم"  # soil_science rating at score 0
_UNSUITABLE_W = "غير مناسب"  # api.crop_suitability rating under the 0.35 cap


def _legacy_weighted_rating(score):
    if score >= 0.85:
        return "ممتاز"
    if score >= 0.65:
        return "جيّد"
    return "حدّي" if score >= 0.4 else _UNSUITABLE_W


def _load_soil_science():
    name = "soil_science_policy_impact"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        name, ROOT / "services" / "soil-service" / "soil_science.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


@dataclass(frozen=True)
class Sources:
    soil: object  # soil_science module
    platform: object  # api.crop_suitability module
    intro: object  # api.crop_introduction module
    cards: dict  # crop_id -> card dict


def load_sources() -> Sources:
    from api import crop_introduction, crop_suitability
    from core.crop_cards.loader import list_crop_cards, load_crop_card

    cards = {cid: load_crop_card(cid) for cid in list_crop_cards()}
    return Sources(_load_soil_science(), crop_suitability, crop_introduction, cards)


def card_artifact(crop_id: str) -> str:
    return f"services/sahool-platform/core/crop_cards/{crop_id}.yaml"


def all_contract_records(src: Sources | None = None) -> list[ContractRecord]:
    """Every source's numbers, unchanged, tagged with meaning, quantity and provenance."""
    src = src or load_sources()
    out: list[ContractRecord] = []
    out += src.soil.contract_records()
    out += src.platform.contract_records()
    out += src.intro.intro_tolerance_contract_records()
    for cid, card in sorted(src.cards.items()):
        out += records_from_crop_card(card, card_artifact(cid))
    return out


# ── the comparison ─────────────────────────────────────────────────────────────

SOURCE_LABELS = (
    ("soil", "soil-service · LIMITING_FACTOR"),
    ("platform", "platform crop-suitability · WEIGHTED"),
    ("intro", "platform crop-introduction · WEIGHTED"),
)


@dataclass(frozen=True)
class Cell:
    score: float
    rating: str
    unsuitable: bool

    def text(self) -> str:
        return f"{self.score:.3f} {self.rating}"


@dataclass(frozen=True)
class Row:
    crop: str
    ece: float
    ph: float
    cells: dict  # source key -> Cell
    yr: float | None
    flips: tuple[str, ...]


def _fmt(x: float) -> str:
    return f"{x:.3f}".rstrip("0").rstrip(".")


def _crop_inputs(src: Sources) -> dict[str, dict]:
    """crop -> {source key: zero-score limit | curve, 'ph_opt': (lo, hi)} for crops in >= 2 sources."""
    per: dict[str, dict] = {}
    for crop, p in src.soil.CROP_PROFILES.items():
        per.setdefault(crop, {})["soil"] = float(p["ec_max"])
        per[crop].setdefault("ph_opt", tuple(p["ph_opt"]))
    for t in src.platform.CROP_TOLERANCES:
        per.setdefault(t.crop, {})["platform"] = float(t.ec_max_dsm)
        per[t.crop]["ph_opt"] = tuple(t.ph_optimal)
    for crop, t in src.intro._INTRO_TOLERANCE.items():
        per.setdefault(crop, {})["intro"] = float(t["ec_max"])
        per[crop].setdefault("ph_opt", tuple(t["ph_opt"]))
    for rec in all_contract_records(src):
        if isinstance(rec, YieldDeclineCurve):
            per.setdefault(rec.crop, {})["curve"] = rec
    keys = ("soil", "platform", "intro", "curve")
    return {c: v for c, v in sorted(per.items()) if sum(k in v for k in keys) >= 2}


def _ece_grid(inputs: dict) -> list[float]:
    pts = {0.0}
    for key in ("soil", "platform", "intro"):
        if key in inputs:
            pts |= {inputs[key] * 0.5, inputs[key]}
    curve = inputs.get("curve")
    if curve is not None:
        pts |= {
            curve.threshold_ds_m,
            maas_hoffman_ece_at_relative_yield(curve, 50.0),
            maas_hoffman_ece_at_relative_yield(curve, 0.0),
        }
    return sorted({round(p, 3) for p in pts})


def _evaluate(src: Sources, crop: str, inputs: dict, ece: float, ph: float) -> Row:
    reading = SalinityReading(ece, Quantity.SOIL_ECE)
    cells: dict[str, Cell] = {}
    if "soil" in inputs:
        v = policy_input_value(src.soil.SUITABILITY_POLICY, reading)
        r = src.soil.crop_suitability(crop=crop, ph=ph, ec=v)
        rating = _UNSUITABLE_LF if r["score"] == 0 else r["rating_ar"]
        cells["soil"] = Cell(r["score"], rating, rating == _UNSUITABLE_LF)
    if "platform" in inputs:
        v = policy_input_value(src.platform.SUITABILITY_POLICY, reading)
        tol = next(t for t in src.platform.CROP_TOLERANCES if t.crop == crop)
        r = src.platform.score_crop(
            src.platform.FieldConditions(
                ph=ph, ec_dsm=v, irrigated=True, temp_mean_c=sum(tol.temp_range_c) / 2
            ),
            tol,
        ).to_dict()
        # Reconstruct the frozen pre-change rating, never the live disposition.
        rating = _legacy_weighted_rating(r["score"])
        cells["platform"] = Cell(r["score"], rating, rating == _UNSUITABLE_W)
    if "intro" in inputs:
        v = policy_input_value(src.intro.INTRO_SUITABILITY_POLICY, reading)
        temp = sum(src.intro._INTRO_TOLERANCE[crop]["temp"]) / 2
        r = src.intro.check_field_fit(crop, ph, v, irrigated=True, temp_mean_c=temp)
        # Reconstruct the frozen pre-change rating, never the live disposition.
        rating = _legacy_weighted_rating(r["score"])
        cells["intro"] = Cell(r["score"], rating, rating == _UNSUITABLE_W)
    yr = None
    flips: list[str] = []
    curve = inputs.get("curve")
    if curve is not None:
        yr = expected_relative_yield_maas_hoffman(reading, curve)
        below_half = round(yr, 6) < 50.0
        for key, cell in cells.items():
            if cell.unsuitable != below_half:
                flips.append(f"{key}≠ref")
    verdicts = {k: c.unsuitable for k, c in cells.items()}
    if len(set(verdicts.values())) > 1:
        flips.insert(0, "current≠current")
    return Row(crop, ece, ph, cells, yr, tuple(flips))


def comparison_rows(src: Sources | None = None) -> list[Row]:
    src = src or load_sources()
    rows = []
    for crop, inputs in _crop_inputs(src).items():
        lo, hi = inputs["ph_opt"]
        ph = round((lo + hi) / 2, 3)
        for ece in _ece_grid(inputs):
            rows.append(_evaluate(src, crop, inputs, ece, ph))
    return rows


# ── rendering ──────────────────────────────────────────────────────────────────


def _contract_table(records: list[ContractRecord], crops: list[str]) -> list[str]:
    lines = [
        "| crop | source | meaning | quantity · method | values | reference (version) |",
        "|---|---|---|---|---|---|",
    ]
    for rec in sorted(
        (r for r in records if r.crop in crops and r.quantity is not Quantity.SOIL_PH),
        key=lambda r: (r.crop, r.meaning.value, r.source.source_id),
    ):
        if isinstance(rec, YieldDeclineCurve):
            vals = f"a={_fmt(rec.threshold_ds_m)} dS/m, b={_fmt(rec.slope_pct_per_ds_m)} %/(dS/m)"
        elif isinstance(rec, ZeroScoreLimit):
            vals = (
                f"limit={_fmt(rec.limit_ds_m)} dS/m (full score ≤ "
                f"{_fmt(rec.full_score_fraction * rec.limit_ds_m)})"
            )
        else:
            vals = " – ".join(_fmt(v) for v in rec.values()) + f" {rec.unit}"
        note = f" — {rec.note}" if rec.note else ""
        lines.append(
            f"| {rec.crop} | `{rec.source.source_id}` | {rec.meaning.value} | "
            f"{rec.quantity.value} · {rec.method.value} | {vals}{note} | "
            f"{rec.source.reference} ({rec.source.reference_version}) |"
        )
    return lines


def _coincidence_section(src: Sources, records: list[ContractRecord], rows: list[Row]) -> list[str]:
    """Zero-score limits numerically equal to the same crop's yield-decline onset a."""
    audit = audit_meaning_coincidences(records)
    source_key = {
        src.soil.SALINITY_SOURCE.source_id: "soil",
        src.platform.SALINITY_SOURCE.source_id: "platform",
        src.intro.INTRO_SALINITY_SOURCE.source_id: "intro",
    }
    by_point = {(r.crop, r.ece): r for r in rows}
    out = [
        "## Zero-score limits equal to the yield-decline onset: probable meaning conflation",
        "",
        "The divergence audit above compares numbers only within one meaning, so it cannot see "
        "this case. Each row below is a current **zero-score limit** (the salinity component "
        "reaches 0 there) "
        "that is numerically identical to the same crop's **yield-decline threshold a** (yield "
        "only *starts* to fall there) for the same quantity. It was very likely copied from the "
        "threshold into a zero-at-limit formula — the conflation this gap warns about for "
        "sorghum's 6.8. At ECe = a the current policy already reports its lowest class "
        "(soil-service score 0; platform capped at 0.35) while "
        "the reference expects 100 % relative yield. Numbers are unchanged; each entry is "
        "pinned with its reason in `DOCUMENTED_MEANING_COINCIDENCES`, and a new or changed "
        "coincidence fails `tests_v9/test_crop_suitability_contract.py`.",
        "",
        "| crop | zero-score source | limit = a (dS/m) | curve source (reference version) "
        "| current output at ECe = a | reference Yr % at a | status |",
        "|---|---|---|---|---|---|---|",
    ]
    status = {c: "documented" for c in audit.documented}
    status |= {c: "UNDOCUMENTED" for c in audit.undocumented}
    for c in sorted(status, key=lambda c: (c.crop, c.zero_score_source)):
        row = by_point.get((c.crop, round(c.threshold_ds_m, 3)))
        key = source_key.get(c.zero_score_source)
        cell = row.cells.get(key) if row is not None and key else None
        current = cell.text() if cell is not None else "—"
        yr = "—" if row is None or row.yr is None else f"{row.yr:.1f}"
        out.append(
            f"| {c.crop} | `{c.zero_score_source}` | {_fmt(c.limit_ds_m)} | "
            f"`{c.curve_source}` ({c.curve_reference_version}) | {current} | {yr} | "
            f"{status[c]} |"
        )
    for k in audit.stale:
        out.append(f"| {k[0]} | `{k[1]}` | — | — | — | — | STALE (no longer equal) |")
    reasons = {DOCUMENTED_MEANING_COINCIDENCES[c.key].reason for c in audit.documented}
    if reasons:
        out += ["", "Reason (every documented entry): " + "; ".join(sorted(reasons))]
    return out


def render(src: Sources | None = None) -> str:
    src = src or load_sources()
    records = all_contract_records(src)
    rows = comparison_rows(src)
    crops = sorted({r.crop for r in rows})
    audit = audit_divergences(records)
    co_audit = audit_meaning_coincidences(records)
    n_flip_ref = sum(any(f.endswith("≠ref") for f in r.flips) for r in rows)
    n_flip_cur = sum("current≠current" in r.flips for r in rows)

    out = [
        "# Suitability policy impact — legacy comparison with the Maas–Hoffman reference",
        "",
        "**Legacy salinity-only benchmark.** The 146 comparison rows use explicit, ideal "
        "climate inputs for reproducibility. Live requests with missing climate have no "
        "weighted score. The live platform holds a zero salinity component for review unless a governing limit is exceeded. "
        "A PROVISIONAL rating is a screen for comparison only.",
        "",
        "<!-- Rendered by scripts/farmland/suitability_policy_impact.py; do not edit by hand. "
        "tests_v9/test_crop_suitability_contract.py fails when this file is stale. -->",
        "",
        "Gap: `CROP-SUITABILITY-IMPLEMENTATIONS-DIVERGE-01`. Contract: "
        "`shared/agronomy/crop_salinity.py`. This page **changes nothing**: every service keeps "
        "its declared current policy; the reference policy is documentation until the owner "
        "approves a known-impact transition or a local calibration.",
        "",
        "## Policies",
        "",
        "| policy | result | salinity value it consumes | aggregation | operational |",
        "|---|---|---|---|---|",
    ]
    for spec in POLICY_SPECS.values():
        out.append(
            f"| `{spec.policy.name}` | {spec.result_type.value} | {spec.salinity_meaning.value} "
            f"({spec.input_quantity.value}) | {spec.aggregation} | "
            f"{'yes' if spec.operational else 'no — reference only'} |"
        )
    declared = [
        ("services/soil-service/soil_science.py", src.soil.SUITABILITY_POLICY),
        ("services/sahool-platform/api/crop_suitability.py", src.platform.SUITABILITY_POLICY),
        (
            "services/sahool-platform/api/crop_introduction.py",
            src.intro.INTRO_SUITABILITY_POLICY,
        ),
    ]
    out += ["", "Declared current policy per service:", ""]
    out += [f"- `{path}` → `{pol.name}`" for path, pol in declared]
    out += [
        "",
        "## Why the numbers are not interchangeable",
        "",
        "A **zero-score limit** is where a current policy's salinity component reaches 0 "
        "(full score up to half of it). A **yield-decline curve** (FAO-56 Table 23 / Maas & "
        "Hoffman 1977) gives the soil ECe at which yield *starts* to fall (a) and the loss per "
        "dS/m above it (b): `Yr = 100 − b·(ECe − a)`, clamped to [0, 100]. Copying a into a "
        'zero-at-limit formula would turn "onset of decline" into "score is zero". The '
        "contract therefore compares numbers only within one meaning and one quantity "
        "(soil ECe never mixes with irrigation-water ECw).",
        "",
        "## Comparison convention",
        "",
        "- Inputs are identical for every policy: soil ECe (dS/m) from each crop's breakpoints "
        "(0, each zero-score limit and its half, a, ECe at Yr = 50 % and at Yr = 0 %); pH at the "
        "midpoint of the crop's optimum range (the same in every source that has the crop); no "
        "texture, irrigated, no rainfall input, temperature at the midpoint of the crop's "
        "declared range. These synthetic controls reproduce the original full climate points. "
        "pH is optimal, so the score "
        "differences come from salinity alone.",
        "- `unsuitable` verdicts: soil-service rating `غير ملائم` (score 0); platform rating "
        "`غير مناسب` (the 0.35 hard-fail cap). Reference verdict: expected relative yield "
        "below 50 % (the FAO-29 Table 4 50 % column). This pairing is a comparison convention "
        "for this page, not an approved class mapping.",
        "- `current≠current`: two current policies disagree on `unsuitable`. "
        "`<source>≠ref`: that current policy's `unsuitable` verdict differs from the "
        "reference's `Yr < 50 %`.",
        "- Crops shown: present in two or more of soil-service, platform crop-suitability, "
        "platform crop-introduction and a crop card with a yield-decline curve.",
        "",
        "## Summary",
        "",
        f"- crops compared: {len(crops)}; input rows: {len(rows)}",
        f"- rows where a current policy and the reference disagree: {n_flip_ref}",
        f"- rows where two current policies disagree: {n_flip_cur}",
        f"- divergences between sources with the same meaning: {len(audit.documented)} "
        f"documented, {len(audit.undocumented)} undocumented, {len(audit.stale)} stale",
        f"- zero-score limits equal to the same crop's yield-decline onset a (probable meaning "
        f"conflation, see below): {len(co_audit.documented) + len(co_audit.undocumented)} "
        f"({len(co_audit.documented)} documented, {len(co_audit.undocumented)} undocumented, "
        f"{len(co_audit.stale)} stale)",
        "",
        "## Documented divergences (same meaning, different numbers)",
        "",
    ]
    for d in audit.documented:
        vals = "; ".join(
            f"`{sid}` = {', '.join(_fmt(v) for v in vs)}" for sid, vs in d.values_by_source
        )
        out.append(f"- **{d.crop} · {d.meaning.value} ({d.quantity.value})**: {vals}.")
        out.append(f"  Reason: {DOCUMENTED_DIVERGENCES[d.key].reason}")
    for d in audit.undocumented:
        out.append(f"- UNDOCUMENTED **{d.crop} · {d.meaning.value}**: {d.values_by_source}")
    out += [""]
    out += _coincidence_section(src, records, rows)
    out += ["", "## Salinity values in the contract (compared crops)", ""]
    out += _contract_table(records, crops)
    out += ["", "## Outputs on identical inputs", ""]
    header = ["ECe (dS/m)"] + [label for _, label in SOURCE_LABELS] + ["reference Yr %", "flips"]
    for crop in crops:
        crop_rows = [r for r in rows if r.crop == crop]
        out += [f"### {crop} (pH {_fmt(crop_rows[0].ph)})", ""]
        out.append("| " + " | ".join(header) + " |")
        out.append("|" + "---|" * len(header))
        for r in crop_rows:
            cells = [r.cells[k].text() if k in r.cells else "—" for k, _ in SOURCE_LABELS]
            yr = "—" if r.yr is None else f"{r.yr:.1f}"
            flips = ", ".join(r.flips) if r.flips else ""
            out.append("| " + " | ".join([_fmt(r.ece), *cells, yr, flips]) + " |")
        out.append("")
    return "\n".join(out).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--stdout", action="store_true", help="print instead of writing the file")
    args = ap.parse_args(argv)
    text = render()
    if args.stdout:
        sys.stdout.write(text)
        return 0
    OUT.write_text(text, encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
