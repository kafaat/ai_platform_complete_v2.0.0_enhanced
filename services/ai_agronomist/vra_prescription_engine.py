"""VRA Prescription Engine (V62) — proposal-only variable-rate prescription planner.

This module converts approved/proposed productivity zones and soil-sampling/lab evidence
into a confirmable VRA prescription proposal. It deliberately does **not** persist maps,
export machine files, or schedule operations. The write/export step remains a separate
high-risk approval action through ``create_prescription_map``.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any

from shared.soil_sampling_guidance import (
    OLSEN_P_DEFICIENT_BELOW_MG_KG,
    OLSEN_P_METHOD_CODES,
    sample_currency_limitation,
)

try:
    from .evidence_contract import evaluate_machine_readiness
    from .field_boundary_ai import area_ha_for_bbox, normalize_bbox
    from .productivity_zones import bbox_from_polygon
    from .soil_sampling_planner import _FULL_PANEL_ANALYTES, polygon_area_ha
except ImportError:  # direct spec import used by legacy unit guards
    from services.ai_agronomist.evidence_contract import (  # type: ignore
        evaluate_machine_readiness,
    )
    from services.ai_agronomist.field_boundary_ai import (  # type: ignore
        area_ha_for_bbox,
        normalize_bbox,
    )
    from services.ai_agronomist.productivity_zones import bbox_from_polygon  # type: ignore
    from services.ai_agronomist.soil_sampling_planner import (  # type: ignore
        _FULL_PANEL_ANALYTES,
        polygon_area_ha,
    )

_ALLOWED_PRODUCTS = {"fertilizer", "lime", "seed", "irrigation"}
# The one canonical rate unit per product. The caller's base rate is read in this unit; a
# caller unit that differs is rejected, never relabelled. No product has a default rate.
_DEFAULT_UNITS = {
    "fertilizer": "kg_ha",
    "lime": "t_ha",
    "seed": "seeds_m2",
    "irrigation": "mm",
}
_CLASS_RATE_FACTOR = {"high": 1.0, "medium": 0.82, "low": 1.16}
# A fertilizer rate means nothing without its basis: 120 "kg/ha" of urea (46 % N)
# and of ammonium nitrate (34 % N) differ by 35 % in nitrogen. Fertilizer VRA
# therefore takes one explicit basis and never a default rate:
#   - nutrient basis: ``nutrient`` (oxide convention N / P2O5 / K2O),
#     ``nutrient_rate`` (kg nutrient/ha) and ``product_grade_pct`` (% of that
#     nutrient in the product); product kg/ha = nutrient / (grade / 100), once;
#   - product basis: ``rate_basis="product"``, ``base_rate`` (kg product/ha) and
#     ``product_ref`` naming the product.
# Every fertilizer zone carries ``rate_basis="product"`` (what ``rate`` means)
# plus the product reference/grade and, when known, the nutrient rate.
_FERTILIZER_NUTRIENTS = {"n": "N", "p2o5": "P2O5", "k2o": "K2O"}
# Analyte names a soil lab record must carry (numerically) to count as lab evidence.
_LAB_ANALYTES = {a.lower() for a in _FULL_PANEL_ANALYTES}
# G9 — the lab owner stores numeric analytes under these names (sahool-platform
# ``lab_store.soil_result_analytes``); its approved results arrive with them unchanged.
_LAB_ANALYTES |= {
    "ec_dsm",
    "organic_matter_pct",
    "nitrogen_mg_kg",
    "phosphorus_mg_kg",
    "potassium_mg_kg",
    "cec_cmol_kg",
    "calcium_carbonate_pct",
    "sand_pct",
    "silt_pct",
    "clay_pct",
}
# F-SN-01 — approval of a measurement is not approval of its suitability for an action.
# An approved owner result supports a product only when its analyte is evidence *for that
# product*, in the owner's canonical unit (``lab_store.soil_result_analytes``) and, where
# the platform's thresholds are method-calibrated, by that method. ``None`` = any method.
# Nitrogen and potassium have no method policy here (total N/K cannot be told apart from
# mineral/exchangeable forms), so they do not support a fertilizer rate. No soil-lab
# analyte determines a seeding rate.
_PRODUCT_LAB_EVIDENCE: dict[str, dict[str, tuple[str, frozenset[str] | None]]] = {
    "fertilizer": {"phosphorus_mg_kg": ("mg/kg", OLSEN_P_METHOD_CODES)},
    "lime": {"ph": ("1", None)},
    "irrigation": {
        "sand_pct": ("%", None),
        "silt_pct": ("%", None),
        "clay_pct": ("%", None),
        "organic_matter_pct": ("%", None),
    },
    "seed": {},
}
# A result can also be evidence *against* the dose, so the value itself is read, not only its
# presence. Values outside the physical range are never evidence. An Olsen-P at or above the
# platform's deficiency threshold does not support a phosphorus dose, and a soil whose pH is
# not acid (>= 7, by definition) is never limed.
_PHYSICAL_RANGE = {"phosphorus_mg_kg": (0.0, math.inf), "ph": (0.0, 14.0)}
_PERCENT_RANGE = (0.0, 100.0)
_NEUTRAL_PH = 7.0
_P_NOT_DEFICIENT = "phosphorus_not_deficient"
_PH_NOT_ACID = "ph_not_acid"
_AGAINST_DOSE = {_P_NOT_DEFICIENT, _PH_NOT_ACID}
# Products whose eligible result shows a need (P deficiency, acid soil). Only a shown need
# lifts the low-zone cap: a texture result says nothing about how much more water to give.
_LAB_SHOWS_NEED = {"fertilizer", "lime"}
# W0-12 — the only source of lab support: an evidence-context block built by the server
# from the lab owner's approved results. ``soil_lab_results`` is written by
# sahool-platform only (docs/architecture/db_ownership.yml).
_OWNER_LAB_BLOCK = "approved_soil_lab"
_LAB_RESULT_OWNER = "sahool-platform"
# Tool parameters the model may send that used to grant lab support; now ignored.
_MODEL_LAB_PARAMS = ("lab_results", "soil_lab_results")
_NO_LIME_AR = {
    "no_lime_ph_not_acid": "لا يُضاف الجير هنا: تحليل الحموضة المعتمد يبيّن أن التربة غير حامضية (pH ≥ 7).",
    "no_lime_without_ph_result": "لا يُضاف الجير هنا: لا نتيجة pH معتمدة ومؤهّلة لهذه المنطقة.",
}
_BLOCK_MESSAGE_AR = {
    "phosphorus_analysis_shows_no_deficiency": (
        "نتيجة تحليل الفوسفور المعتمدة تبيّن أن الفوسفور غير ناقص، فهي لا تدعم هذه الجرعة. "
        "لا تُعرض جرعة إلا تقديرية بموافقة صريحة وبمراجعة مهندس زراعي."
    ),
    "soil_ph_not_acid": (
        "تحليل الحموضة المعتمد يبيّن أن التربة غير حامضية (pH ≥ 7)؛ لا تُقترح إضافة الجير، "
        "ولا تغيّر الموافقة على التقدير ذلك."
    ),
    "missing_acid_soil_ph_result": (
        "لا تُقترح إضافة الجير دون نتيجة pH معتمدة ومؤهّلة تثبت أن التربة حامضية؛ "
        "الموافقة على التقدير لا تكفي."
    ),
    "base_rate_required": (
        "المعدل الأساسي غير محدد. لا يفترض النظام معدلاً من عنده؛ يحدده مهندس زراعي."
    ),
}
_CLASS_RATIONALE_AR = {
    "high": "منطقة إنتاجية مرتفعة؛ تُحافظ الوصفة على المعدّل الأساسي مع مراقبة عدم الإفراط.",
    "medium": "منطقة إنتاجية متوسطة؛ تُستخدم جرعة محافظة حتى تظهر نتائج مختبر أدق.",
    "low": "منطقة إنتاجية منخفضة؛ تُرفع الجرعة نسبياً فقط إذا كان الهدف علاج نقص مثبت أو تقديري مقبول.",
}


def _available_export_formats() -> list[str]:
    """Advertised machine-export formats (V62.1 adapters); export stays approval-gated."""
    try:
        from .prescription_export_adapters import available_formats

        return available_formats()
    except Exception:  # noqa: BLE001 — تعذّر استيراد المحوّلات ⇒ الحدّ الأدنى الآمن
        return ["geojson"]


def _as_float(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _normalize_product_type(value: Any) -> str:
    product = str(value or "fertilizer").strip().lower()
    return product if product in _ALLOWED_PRODUCTS else "fertilizer"


def _zones_from_params(params: dict[str, Any]) -> list[dict[str, Any]]:
    raw = params.get("zones") or params.get("productivity_zones")
    if isinstance(raw, list):
        return [z for z in raw if isinstance(z, dict)]
    return []


def _normalize_unit(value: Any) -> str | None:
    """Spelling-normalised unit (``"t/ha"`` -> ``"t_ha"``), or ``None`` when absent."""
    text = str(value or "").strip().lower().replace(" ", "").replace("/", "_")
    return text or None


def _zone_class(zone: dict[str, Any]) -> str | None:
    """The zone's stated productivity class, or ``None`` — never an invented one."""
    raw = str(zone.get("productivity_class") or zone.get("class") or "").strip().lower()
    return raw if raw in {"high", "medium", "low"} else None


def _zone_id(zone: dict[str, Any], idx: int) -> str:
    return str(zone.get("zone_id") or f"zone-{idx + 1}")


def _zone_area(zone: dict[str, Any]) -> float:
    area = _as_float(zone.get("area_ha"))
    if area is not None and area > 0:
        return area
    geom = zone.get("geometry")
    poly_area = polygon_area_ha(geom)
    if poly_area is not None:
        return poly_area
    bbox = bbox_from_polygon(geom) if isinstance(geom, dict) else None
    if bbox is None:
        bbox = normalize_bbox(zone.get("bbox"))
    return area_ha_for_bbox(bbox) if bbox else 0.0


def _zone_source_lineage(
    zone: dict[str, Any],
    evidence_context: dict[str, Any],
    lab_result_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Preserve evidence identity; never turn it into an execution authorization.

    ``lab_result_ids`` come only from the owner's lab block; a ``lab_result_ids`` key the
    model wrote into a zone's lineage is dropped, never repeated as lab provenance.
    """
    lineage = zone.get("source_lineage") if isinstance(zone.get("source_lineage"), dict) else {}
    out = dict(lineage)
    out.pop("lab_result_ids", None)
    if lab_result_ids:
        out["lab_result_ids"] = sorted(set(lab_result_ids))
    for key in (
        "management_zone_id",
        "yield_processing_digest",
        "canonical_yield_state_digest",
        "spectral_state_digest",
        "soil_profile_hash",
    ):
        value = zone.get(key)
        if value is None:
            value = evidence_context.get(key)
        if value is not None:
            out[key] = value
    evidence_ids = zone.get("evidence_ids") or evidence_context.get("evidence_ids") or []
    if isinstance(evidence_ids, list):
        out["evidence_ids"] = [str(v) for v in evidence_ids if str(v)]
    return out


def _base_rate(params: dict[str, Any]) -> float | None:
    """The requested base rate, or ``None``: the engine never supplies one of its own."""
    explicit = _as_float(params.get("base_rate"))
    return explicit if explicit is not None and explicit > 0 else None


def _base_rate_basis(
    base_rate: float, unit: str, fertilizer_basis: dict[str, Any] | None
) -> dict[str, Any]:
    """Where the base rate came from: always the request, never the laboratory value."""
    origin, source = "", "request_base_rate"
    if fertilizer_basis is not None and fertilizer_basis["input_basis"] == "nutrient":
        source = "request_nutrient_rate_and_grade"
        origin = (
            f" بتحويل {fertilizer_basis['nutrient_base_rate']:.10g} كغ "
            f"{fertilizer_basis['nutrient']}/هكتار بنسبة العنصر في المنتج "
            f"({fertilizer_basis['product_grade_pct']:.10g}٪)"
        )
    return {
        "source": source,
        "calculated_from_laboratory": False,
        "statement_ar": (
            f"المعدل الأساسي {base_rate:.10g} {unit} مأخوذ من الطلب{origin}. "
            "لم تحسبه نتيجة المختبر ولم تتحقق منه المنصة."
        ),
    }


def _declared_nutrient(params: dict[str, Any]) -> str | None:
    return _FERTILIZER_NUTRIENTS.get(str(params.get("nutrient") or "").strip().lower())


def _fertilizer_basis(params: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    """The declared fertilizer rate basis, or ``(None, blocked_reason)``."""
    declared = str(params.get("rate_basis") or "").strip().lower() or None
    product_ref = str(params.get("product_ref") or params.get("product_name") or "").strip()
    grade = _as_float(params.get("product_grade_pct"))
    nutrient_raw = str(params.get("nutrient") or "").strip()
    nutrient_rate = _as_float(params.get("nutrient_rate"))
    base_rate = _as_float(params.get("base_rate"))
    if grade is not None and not 0 < grade <= 100:
        return None, "invalid_product_grade_pct"
    if declared == "product":
        if nutrient_rate is not None:
            return None, "conflicting_rate_basis"
        if base_rate is None or base_rate <= 0 or not product_ref:
            return None, "product_basis_incomplete"
        nutrient = _FERTILIZER_NUTRIENTS.get(nutrient_raw.lower()) if nutrient_raw else None
        if nutrient_raw and nutrient is None:
            return None, "unsupported_nutrient_basis"
        return {
            "input_basis": "product",
            "product_base_rate": base_rate,
            "product_ref": product_ref,
            "product_grade_pct": grade,
            "nutrient": nutrient,
            "nutrient_base_rate": None,
        }, None
    if declared not in {None, "nutrient"}:
        return None, "unsupported_rate_basis"
    if declared is None and not (nutrient_raw or nutrient_rate is not None):
        return None, "fertilizer_rate_basis_required"
    if base_rate is not None:
        # base_rate is a product rate; next to a nutrient rate it is ambiguous.
        return None, "conflicting_rate_basis"
    nutrient = _FERTILIZER_NUTRIENTS.get(nutrient_raw.lower())
    if nutrient is None:
        return None, "unsupported_nutrient_basis" if nutrient_raw else "nutrient_basis_incomplete"
    if nutrient_rate is None or nutrient_rate <= 0 or grade is None:
        return None, "nutrient_basis_incomplete"
    return {
        "input_basis": "nutrient",
        "product_base_rate": nutrient_rate / (grade / 100.0),
        "product_ref": product_ref or None,
        "product_grade_pct": grade,
        "nutrient": nutrient,
        "nutrient_base_rate": nutrient_rate,
    }, None


def _fertilizer_zone_fields(basis: dict[str, Any], factor: float, rate: float) -> dict[str, Any]:
    nutrient_rate = None
    if basis["nutrient_base_rate"] is not None:
        nutrient_rate = round(basis["nutrient_base_rate"] * factor, 2)
    elif basis["nutrient"] is not None and basis["product_grade_pct"] is not None:
        nutrient_rate = round(rate * basis["product_grade_pct"] / 100.0, 2)
    return {
        "rate_basis": "product",
        "product_ref": basis["product_ref"],
        "product_grade_pct": basis["product_grade_pct"],
        "nutrient": basis["nutrient"],
        "nutrient_rate_kg_ha": nutrient_rate,
    }


_FERTILIZER_BASIS_REQUIRED = [
    "nutrient (N|P2O5|K2O) + nutrient_rate (kg/ha) + product_grade_pct",
    "or rate_basis='product' + base_rate (kg product/ha) + product_ref",
]


def _is_analyte_record(record: Any) -> bool:
    """A lab record is one that carries a value for a known soil analyte.

    Accepted shapes: ``{"p": 12, "k": 20, ...}`` or ``{"analyte": "P", "value": 12}``.
    Strings, flags such as ``lab_results_available`` and records without an analyte value
    are not lab records. A stated value that is not a possible measurement is kept here so
    that ``_lab_ineligibility`` can refuse it by name.
    """
    if not isinstance(record, dict):
        return False
    if str(record.get("analyte") or "").strip().lower() in _LAB_ANALYTES:
        if record.get("value") is not None:
            return True
    return any(
        str(key).strip().lower() in _LAB_ANALYTES and _as_float(value) is not None
        for key, value in record.items()
    )


def _owner_lab_records(
    evidence_context: dict[str, Any], field_id: str | None
) -> list[dict[str, Any]]:
    """Approved lab records the lab owner issued, read only from ``evidence_context``.

    W0-12: lab support is never taken from tool parameters. The model writes the
    parameters, so ``params["lab_results"]`` (or ``soil_lab_results``) is ignored. The
    only accepted source is the server-built context block
    ``evidence_context["approved_soil_lab"]``::

        {"owner": "sahool-platform", "field_id": "<field>",
         "results": [{"result_id": "...", "analyte": "p", "value": 12,
                      "quality_status": "approved", "zone_id": "<optional>"}]}

    ``owner`` must name the writer of ``soil_lab_results`` (docs/architecture/
    db_ownership.yml). A record counts only with a non-empty ``result_id``,
    ``quality_status == "approved"`` and a value for a known analyte. A
    block for another field is ignored, and so is a block naming a tenant other than the
    context's ``tenant_id``. Anything else is no lab evidence (fail closed).
    """
    block = evidence_context.get(_OWNER_LAB_BLOCK)
    if not isinstance(block, dict) or block.get("owner") != _LAB_RESULT_OWNER:
        return []
    block_field = block.get("field_id")
    if block_field is not None and (field_id is None or str(block_field) != str(field_id)):
        return []
    block_tenant = block.get("tenant_id")
    context_tenant = evidence_context.get("tenant_id")
    if block_tenant is not None and (
        context_tenant is None or str(block_tenant) != str(context_tenant)
    ):
        return []
    results = block.get("results")
    if not isinstance(results, list):
        return []
    accepted: list[dict[str, Any]] = []
    for record in results:
        if not isinstance(record, dict):
            continue
        result_id = record.get("result_id")
        if not isinstance(result_id, str) or not result_id.strip():
            continue
        if record.get("quality_status") != "approved":
            continue
        if not _is_analyte_record(record):
            continue
        accepted.append(record)
    return accepted


def _depth_declared(record: dict[str, Any]) -> bool:
    top, bottom = _as_float(record.get("depth_cm_from")), _as_float(record.get("depth_cm_to"))
    return top is not None and bottom is not None and 0 <= top < bottom


def _lab_value(record: dict[str, Any], analyte: str) -> float | None:
    """The measured value, or ``None`` when no such measurement is physically possible."""
    raw = record.get("value")
    value = None if isinstance(raw, bool) else _as_float(raw)
    low, high = _PHYSICAL_RANGE.get(analyte, _PERCENT_RANGE)
    return value if value is not None and low <= value <= high else None


def _lab_ineligibility(
    record: dict[str, Any], product_type: str, nutrient: str | None, as_of
) -> str | None:
    """``None`` when ``record`` is lab evidence for ``product_type``; else why it is not.

    F-SN-01: the analyte must be relevant to the product, in its canonical unit, by a
    calibrated method where one is required, from a sample with a declared depth interval
    that is current under the shared policy (``shared.soil_sampling_guidance``).

    The value must also be possible and must point towards the dose. Phosphorus supports
    only a declared P2O5 dose, and only below the platform's Olsen-P threshold. A pH of 7 or
    more is reported as such whatever its age, unit or depth, because it forbids lime. Below
    7 this engine sets no threshold: at which acid pH to lime is an agronomist's decision.
    """
    analyte = str(record.get("analyte") or "").strip().lower()
    policy = _PRODUCT_LAB_EVIDENCE.get(product_type, {}).get(analyte)
    if policy is None:
        return "analyte_not_relevant_to_product"
    value = _lab_value(record, analyte)
    if value is None:
        return "impossible_value"
    if analyte == "ph" and value >= _NEUTRAL_PH:
        return _PH_NOT_ACID
    if analyte == "phosphorus_mg_kg" and nutrient != "P2O5":
        return "declared_nutrient_is_not_p2o5"
    unit, methods = policy
    if str(record.get("unit") or "").strip() != unit:
        return "unit_not_comparable"
    if methods is not None and str(record.get("method_code") or "").strip().lower() not in methods:
        return "method_not_calibrated"
    if not _depth_declared(record):
        return "sample_depth_unknown"
    limitation = sample_currency_limitation(record.get("sampled_on"), as_of)
    if limitation is None and analyte == "phosphorus_mg_kg":
        return _P_NOT_DEFICIENT if value >= OLSEN_P_DEFICIENT_BELOW_MG_KG else None
    return limitation


def _lab_zone_ids(
    records: list[dict[str, Any]],
) -> tuple[dict[str, list[str]], list[str]]:
    """Return ({zone_id: result ids}, field-level composite result ids).

    A record with a ``zone_id`` supports only that zone; a record without one is a
    field-level composite and supports every zone.
    """
    zone_ids: dict[str, list[str]] = {}
    field_level: list[str] = []
    for record in records:
        result_id = str(record["result_id"]).strip()
        zid = str(record.get("zone_id") or "").strip()
        if zid:
            zone_ids.setdefault(zid, []).append(result_id)
        else:
            field_level.append(result_id)
    return zone_ids, field_level


def _zone_lab_evidence(
    records: list[dict[str, Any]],
    zone_ids: list[str],
    product_type: str,
    nutrient: str | None,
) -> tuple[list[list[str]], list[bool], list[tuple[dict[str, Any], str]]]:
    """Per zone: the supporting result ids and whether a result speaks against the dose.

    Conflicting results in one zone (a composite and a zone sample, or two depths): the one
    against the dose wins and the zone has no lab support. The overruled result is listed
    as not eligible with that reason. The third value lists every result not used and why.
    """
    as_of = datetime.now(UTC).date()
    eligible: list[dict[str, Any]] = []
    ineligible: list[tuple[dict[str, Any], str]] = []
    for record in records:
        reason = _lab_ineligibility(record, product_type, nutrient, as_of)
        if reason is None:
            eligible.append(record)
        else:
            ineligible.append((record, reason))
    by_zone, field_level = _lab_zone_ids(eligible)
    against_by_zone, against_field = _lab_zone_ids(
        [record for record, reason in ineligible if reason in _AGAINST_DOSE]
    )
    against = [bool(against_field or against_by_zone.get(zid)) for zid in zone_ids]
    support = [
        [] if vetoed else field_level + by_zone.get(zid, [])
        for zid, vetoed in zip(zone_ids, against, strict=True)
    ]
    used = {rid for ids in support for rid in ids}
    for record in eligible:
        zid = str(record.get("zone_id") or "").strip()
        if str(record["result_id"]).strip() not in used and (not zid or zid in zone_ids):
            ineligible.append((record, "overruled_by_conflicting_result"))
    return support, against, ineligible


_LAB_BASIS_FIELDS = (
    "result_id",
    "analyte",
    "value",
    "unit",
    "method_code",
    "sample_id",
    "sampled_on",
    "approved_at",
    "approval_ref",
    "zone_id",
    "depth_cm_from",
    "depth_cm_to",
)


def _basis_record(record: dict[str, Any], reason: str | None = None) -> dict[str, Any]:
    """The record as reported. One about another analyte is shortened: a full lab panel of
    those would push the whole result over the tool-result budget and hide the card."""
    fields = _LAB_BASIS_FIELDS
    if reason == "analyte_not_relevant_to_product":
        fields = ("result_id", "analyte", "value", "unit", "method_code", "zone_id")
    out = {key: record.get(key) for key in fields if record.get(key) is not None}
    if reason is not None:
        out["reason"] = reason
    value = out.get("value")
    if isinstance(value, float) and not math.isfinite(value):
        out["value"] = str(value)  # JSON has no NaN or infinity
    return out


def _laboratory_basis(
    records: list[dict[str, Any]],
    used_ids: set[str],
    ineligible: list[tuple[dict[str, Any], str]] | None = None,
) -> dict[str, Any]:
    """The approved lab results the prescription used, as the owner issued them.

    Each used record keeps its method, unit, sampling date, depth and approval reference.
    No used record ⇒ the prescription says it was computed without laboratory data.
    Approved results that were not evidence for this product are listed in
    ``not_eligible`` with their reason (F-SN-01), never silently dropped.
    """
    used = [
        _basis_record(record) for record in records if str(record["result_id"]).strip() in used_ids
    ]
    not_eligible = [_basis_record(record, reason) for record, reason in (ineligible or [])]
    if used:
        return {
            "status": "approved_laboratory_results",
            "owner": _LAB_RESULT_OWNER,
            "results": used,
            "not_eligible": not_eligible,
        }
    statement = "حُسبت هذه الوصفة دون بيانات مختبر تربة معتمدة لهذا الحقل."
    if any(record["reason"] == _P_NOT_DEFICIENT for record in not_eligible):
        statement = (
            "نتيجة المختبر المعتمدة تبيّن أن الفوسفور غير ناقص؛ الجرعة تقديرية لا يدعمها التحليل."
        )
    elif not_eligible:
        statement = (
            "حُسبت هذه الوصفة دون بيانات مختبر مؤهّلة لهذا المنتج: النتائج المعتمدة المتاحة لا "
            "تدعمه (التحليل أو القيمة أو العنصر أو الوحدة أو الطريقة أو العمق أو عمر العينة)."
        )
    return {
        "status": "computed_without_laboratory_data",
        "statement_ar": statement,
        "results": [],
        "not_eligible": not_eligible,
    }


def _confidence(completeness_score: float, lab_supported: bool) -> float:
    """Module confidence rule: lab-supported output vs estimated output."""
    confidence = 0.62 + (0.18 if lab_supported else 0.0)
    confidence += min(max(completeness_score, 0), 1) * 0.12
    if not lab_supported:
        confidence -= 0.12
    return round(max(0.38, min(confidence, 0.88)), 2)


def _blocked(
    field_id: str | None,
    completeness: dict[str, Any],
    reason: str,
    required: list[str],
    **gate_extra: Any,
) -> dict[str, Any]:
    if reason in _BLOCK_MESSAGE_AR:
        gate_extra["message_ar"] = _BLOCK_MESSAGE_AR[reason]
    return {
        "field_id": field_id,
        "vra_prescription": None,
        "prescription_zones": [],
        "requires_user_confirmation": True,
        "ready_for_machine_export": False,
        "readiness_gate": {
            "status": "blocked",
            "reason": reason,
            "required_before_vra": required,
            **gate_extra,
        },
        "data_completeness": completeness,
        "method": "vra_prescription_readiness_gate",
    }


def _data_completeness(
    params: dict[str, Any], zones: list[dict[str, Any]], has_lab: bool
) -> dict[str, Any]:
    has_sampling_plan = isinstance(
        params.get("soil_sampling_plan") or params.get("sampling_plan"), dict
    )
    has_crop = bool(str(params.get("crop") or params.get("crop_hint") or "").strip())
    return {
        "zones": bool(zones),
        "soil_sampling_plan": has_sampling_plan,
        "lab_results": has_lab,
        "crop_target": has_crop,
        "score": round(
            (0.35 if zones else 0.0)
            + (0.2 if has_sampling_plan else 0.0)
            + (0.3 if has_lab else 0.0)
            + (0.15 if has_crop else 0.0),
            2,
        ),
    }


def generate_vra_prescription(
    params: dict[str, Any],
    *,
    field_id: str | None = None,
    evidence_context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a confirmable VRA prescription proposal.

    Readiness gate:
    - zones are required;
    - lab data is preferred;
    - estimated prescriptions require ``allow_estimated=true`` and are clearly marked;
    - an analysis showing that phosphorus is not deficient needs the same consent;
    - every product needs an explicit base rate; the engine has no default;
    - lime goes only to zones with an eligible acid pH result, whatever the consent; the
      other zones get rate 0, so an exported map says "none" there instead of nothing.
    """
    params = params if isinstance(params, dict) else {}
    zones = _zones_from_params(params)
    product_type = _normalize_product_type(params.get("product_type"))
    allow_estimated = bool(params.get("allow_estimated"))
    used_zones = zones[:12]
    ctx = evidence_context if isinstance(evidence_context, dict) else {}
    owner_lab = _owner_lab_records(ctx, field_id)
    zone_lab_ids, zone_against, ineligible_lab = _zone_lab_evidence(
        owner_lab,
        [_zone_id(zone, idx) for idx, zone in enumerate(used_zones)],
        product_type,
        _declared_nutrient(params),
    )
    not_eligible_reasons = {str(record["result_id"]): reason for record, reason in ineligible_lab}
    zone_has_lab = [bool(ids) for ids in zone_lab_ids]
    has_lab = any(zone_has_lab)
    model_lab_ignored = any(params.get(key) for key in _MODEL_LAB_PARAMS)
    completeness = _data_completeness(params, zones, has_lab)

    if not zones:
        return _blocked(
            field_id, completeness, "missing_productivity_zones", ["approved_productivity_zones"]
        )

    unit = _DEFAULT_UNITS[product_type]
    requested_unit = _normalize_unit(params.get("unit"))
    if requested_unit is not None and requested_unit != unit:
        return _blocked(
            field_id,
            completeness,
            "unit_mismatch_for_product",
            ["unit_matching_product_type"],
            requested_unit=requested_unit,
            expected_unit=unit,
        )

    zone_classes = [_zone_class(zone) for zone in used_zones]
    unclassified = [
        _zone_id(zone, idx) for idx, zone in enumerate(used_zones) if zone_classes[idx] is None
    ]
    if unclassified:
        return _blocked(
            field_id,
            completeness,
            "unclassified_productivity_zones",
            ["productivity_class_per_zone"],
            unclassified_zone_ids=unclassified,
        )

    if product_type == "lime" and not has_lab:
        return _blocked(
            field_id,
            completeness,
            "soil_ph_not_acid" if any(zone_against) else "missing_acid_soil_ph_result",
            ["approved_soil_ph_result_below_7"],
            lab_results_not_eligible=not_eligible_reasons,
        )
    if product_type == "fertilizer" and any(zone_against) and not allow_estimated:
        return _blocked(
            field_id,
            completeness,
            "phosphorus_analysis_shows_no_deficiency",
            ["agronomist_review_of_phosphorus_analysis", "or_explicit_allow_estimated"],
            lab_results_not_eligible=not_eligible_reasons,
        )
    if not has_lab and not allow_estimated:
        return _blocked(
            field_id,
            completeness,
            "missing_lab_results_or_estimation_consent",
            ["soil_lab_results", "or_explicit_allow_estimated"],
            model_lab_results_ignored=model_lab_ignored,
            lab_results_not_eligible=not_eligible_reasons,
        )

    fertilizer_basis: dict[str, Any] | None = None
    if product_type == "fertilizer":
        fertilizer_basis, basis_problem = _fertilizer_basis(params)
        if fertilizer_basis is None:
            return _blocked(
                field_id,
                completeness,
                basis_problem or "fertilizer_rate_basis_required",
                list(_FERTILIZER_BASIS_REQUIRED),
            )
        base_rate = round(fertilizer_basis["product_base_rate"], 2)
    else:
        requested = _base_rate(params)
        if requested is None:
            return _blocked(
                field_id, completeness, "base_rate_required", [f"explicit base_rate ({unit})"]
            )
        base_rate = requested
    crop = str(params.get("crop") or params.get("crop_hint") or "unspecified")
    target_yield = _as_float(params.get("target_yield"))
    lab_confidence = _confidence(completeness["score"], True)
    estimated_confidence = _confidence(_data_completeness(params, zones, False)["score"], False)

    classes = [c for c in zone_classes if c is not None]  # all classified past the gate
    prescription_zones: list[dict[str, Any]] = []
    total_area = 0.0
    weighted_total = 0.0
    weighted_confidence = 0.0
    for idx, zone in enumerate(used_zones):
        zclass = classes[idx]
        zone_lab = zone_has_lab[idx]
        zone_confidence = lab_confidence if zone_lab else estimated_confidence
        area = round(_zone_area(zone), 3)
        factor = _CLASS_RATE_FACTOR[zclass]
        # Low zones are capped to avoid unsafe over-application without lab proof of need.
        if zclass == "low" and not (zone_lab and product_type in _LAB_SHOWS_NEED):
            factor = min(factor, 1.08)
        rate = round(base_rate * factor, 2)
        evidence_level = "lab_supported" if zone_lab else "estimated_requires_agronomist_review"
        rationale = _CLASS_RATIONALE_AR[zclass]
        if product_type == "lime" and not zone_lab:
            rate = 0.0
            evidence_level = (
                "no_lime_ph_not_acid" if zone_against[idx] else "no_lime_without_ph_result"
            )
            rationale = _NO_LIME_AR[evidence_level]
        total_area += max(area, 0.0)
        weighted_total += max(area, 0.0) * rate
        weighted_confidence += max(area, 0.0) * zone_confidence
        prescription_zones.append(
            {
                "zone_id": _zone_id(zone, idx),
                "productivity_class": zclass,
                "area_ha": area,
                "rate": rate,
                "unit": unit,
                "product_type": product_type,
                "geometry": zone.get("geometry"),
                "confidence": zone_confidence,
                "rationale_ar": rationale,
                "evidence_level": evidence_level,
                "source_lineage": _zone_source_lineage(zone, ctx),
            }
        )
        if fertilizer_basis is not None:
            prescription_zones[-1].update(_fertilizer_zone_fields(fertilizer_basis, factor, rate))
        if zone_lab_ids[idx]:
            prescription_zones[-1]["source_lineage"]["lab_result_ids"] = sorted(
                set(zone_lab_ids[idx])
            )

    all_lab = all(zone_has_lab)
    if total_area > 0:
        avg_rate = round(weighted_total / total_area, 2)
    else:  # unknown areas: no average when some zones get no lime
        avg_rate = base_rate if product_type != "lime" or all_lab else None
    # Prescription confidence is the area-weighted mean of the zone confidences, so a
    # lab record for one zone does not lift the whole map to lab-supported confidence.
    if total_area > 0:
        confidence = round(weighted_confidence / total_area, 2)
    else:
        confidence = round(
            sum(z["confidence"] for z in prescription_zones) / len(prescription_zones), 2
        )
    laboratory_basis = _laboratory_basis(
        owner_lab, {rid for ids in zone_lab_ids for rid in ids}, ineligible_lab
    )
    # V62.2 — gate: zones derived from geometry only (no NDVI/index evidence) are too weak
    # to anchor a VRA prescription; flag and require stronger zoning before execution.
    _GEOM_SEEDED = {"geometry_seeded_zoning_fallback", "geometry_seeded_sampling_fallback"}
    zoning_evidence_backed = any(
        str(z.get("zoning_method") or "").strip() not in _GEOM_SEEDED for z in zones
    )
    readiness_status = "proposal_only" if not has_lab else "review_required_before_export"
    warnings: list[str] = []
    against_zones = ", ".join(
        z["zone_id"] for z, vetoed in zip(prescription_zones, zone_against, strict=True) if vetoed
    )
    if product_type == "fertilizer" and against_zones:
        readings = ", ".join(
            f"{_as_float(record['value']):.10g}"
            for record, why in ineligible_lab
            if why == _P_NOT_DEFICIENT
        )
        warnings.append(
            f"التحليل المعتمد يبيّن أن الفوسفور غير ناقص (Olsen-P = {readings} mg/kg، وحدّ النقص في "
            f"المنصة أقل من {OLSEN_P_DEFICIENT_BELOW_MG_KG:g}) في المناطق ({against_zones})؛ لا يدعم "
            "التحليل هذه الجرعة. المعروض تقدير بموافقتك، ولا يُعتمد ولا يُصدّر للآلة إلا إن أقرّه "
            "مهندس زراعي جرعة صيانة."
        )
    if product_type == "lime":
        skipped = ", ".join(
            z["zone_id"] for z in prescription_zones if z["evidence_level"] in _NO_LIME_AR
        )
        if skipped:
            warnings.append(
                f"لا يُضاف الجير في المناطق ({skipped}): التربة غير حامضية فيها أو لا نتيجة pH مؤهّلة لها."
            )
        warnings.append(
            "نتيجة pH دون 7 تعني تربة حامضية فقط؛ الحاجة إلى الجير وحدّها وكميتها قرار مهندس زراعي."
        )
    if not zoning_evidence_backed:
        warnings.append(
            "المناطق مشتقّة من الهندسة فقط (بلا NDVI/مؤشّرات)؛ الوصفة ضعيفة زراعياً — "
            "زوّد شبكة NDVI أو مناطق مؤكّدة قبل أي اعتماد أو تصدير."
        )
    missing = ", ".join(
        z["zone_id"]
        for z, lab, vetoed in zip(prescription_zones, zone_has_lab, zone_against, strict=True)
        if not lab and not vetoed
    )
    if not has_lab and not against_zones:
        warnings.append(
            "الوصفة تقديرية لأن نتائج المختبر غير مرفقة؛ لا تُصدّر للآلة قبل مراجعة مهندس زراعي أو نتائج تربة."
        )
    elif missing and product_type != "lime":
        warnings.append(
            f"بعض المناطق بلا نتائج مختبر مطابقة ({missing})؛ معدّلاتها تقديرية وتحتاج مراجعة مهندس زراعي."
        )
    if set(not_eligible_reasons.values()) - _AGAINST_DOSE:
        warnings.append(
            "نتائج مختبر معتمدة لم تُعدّ دليلاً لهذا المنتج (تحليل غير ذي صلة أو قيمة مستحيلة أو "
            "نتيجة تعارضها أخرى أو سماد لم يُعلَن أنه فوسفوري أو وحدة أو طريقة غير مطابقة أو عمق "
            "غير مُعلن أو عينة قديمة)؛ راجع laboratory_basis.not_eligible."
        )
    if model_lab_ignored:
        warnings.append(
            "نتائج المختبر المرسلة في معاملات الأداة لا تُعتمد دليلاً؛ دعم المختبر يُقرأ فقط من "
            "النتائج المعتمدة الصادرة عن مالك بيانات المختبر."
        )
    if crop == "unspecified":
        warnings.append(
            "المحصول غير محدد؛ استخدم هدفاً عاماً ولا تعتمد الوصفة للتنفيذ قبل تحديد المحصول والمرحلة."
        )

    # V62.3 — raster-quality machine-readiness gate. When an NDVI-grid evidence object is
    # supplied (v62.3 contract), evaluate valid-pixel/coverage/cloud/staleness and surface a
    # structured verdict. Fail-closed: missing/low quality ⇒ machine_ready=False. This never
    # relaxes the existing (always-False) export gate — it only makes the raster-quality
    # dimension explicit and adds an Arabic warning when the imagery is too weak/stale.
    ndvi_evidence = ctx.get("ndvi_grid_evidence")
    raster_quality: dict[str, Any] | None = None
    if isinstance(ndvi_evidence, dict):
        zm = (
            "ndvi_kmeans_clustering"
            if zoning_evidence_backed
            else "geometry_seeded_zoning_fallback"
        )
        raster_quality = evaluate_machine_readiness(ndvi_evidence, zoning_method=zm)
        if not raster_quality["machine_ready"]:
            warnings.append(
                "جودة الصور دون عتبة التنفيذ الآليّ (بكسلات صالحة/تغطية غير كافية أو مناطق "
                "هندسية فقط)؛ لا تُصدَّر الوصفة للآلة قبل مشهد أعلى جودة."
            )
        elif "stale_scene" in raster_quality["warnings"]:
            warnings.append(
                "المشهد المستخدم قديم (تجاوز عتبة الحداثة)؛ راجع صورة أحدث قبل اعتماد الوصفة."
            )

    basis_meta: dict[str, Any] = {}
    if fertilizer_basis is not None:
        basis_meta = {
            "rate_basis": "product",
            "input_basis": fertilizer_basis["input_basis"],
            "product_ref": fertilizer_basis["product_ref"],
            "product_grade_pct": fertilizer_basis["product_grade_pct"],
            "nutrient": fertilizer_basis["nutrient"],
            "nutrient_base_rate_kg_ha": fertilizer_basis["nutrient_base_rate"],
        }
    return {
        "field_id": field_id,
        "method": "map_based_vra_zone_prescription_v62",
        "vra_prescription": {
            "prescription_id": "vra-proposal-1",
            "product_type": product_type,
            "crop": crop,
            "target_yield": target_yield,
            "base_rate": base_rate,
            "base_rate_basis": _base_rate_basis(base_rate, unit, fertilizer_basis),
            "average_rate": avg_rate,
            "unit": unit,
            "total_area_ha": round(total_area, 3),
            "confidence": confidence,
            "readiness_status": readiness_status,
            "machine_export_formats": _available_export_formats(),
            "requires_agronomist_review": True,
            "source_lineage": _zone_source_lineage(
                {}, ctx, [rid for ids in zone_lab_ids for rid in ids]
            ),
            "laboratory_basis": laboratory_basis,
            **basis_meta,
        },
        "prescription_zones": prescription_zones,
        "data_completeness": completeness,
        "readiness_gate": {
            "status": readiness_status,
            "reason": "lab_supported"
            if all_lab
            else ("partial_lab_support" if has_lab else "estimated_with_user_consent"),
            "zoning_evidence_backed": zoning_evidence_backed,
            "lab_evidence_source": _OWNER_LAB_BLOCK if has_lab else None,
            "laboratory_basis": laboratory_basis["status"],
            "model_lab_results_ignored": model_lab_ignored,
            "ready_for_machine_export": False,
            "raster_quality": raster_quality,  # v62.3 verdict (None if no NDVI evidence)
            "required_before_export": [
                "human_approval",
                "agronomist_review",
                "equipment_adapter_selection",
            ],
        },
        "warnings": warnings,
        "requires_user_confirmation": True,
        "ready_for_machine_export": False,
        "persistence": "proposal_only_until_user_confirms",
        "next_step": "approve_create_prescription_map_or_refine_with_lab_results",
    }
