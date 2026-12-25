"""Small, non-executable projection of the soil owner's P3 assessment.

The caller supplies the current server field boundary. Only an authenticated
owner read establishes provenance. The digest detects changes, not authorship.
Never pass a user's source reference or the raw assessment to generation.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from datetime import UTC, datetime

from shared.contracts.soil.p3 import LandCapabilityScenarioInput
from shared.knowledge.georag_evidence import geometry_digest

_FACTORS = ("slope_pct", "effective_depth_cm", "ece_ds_m", "esp_pct", "drainage_class")
_CLASSES = ("I", "II", "III", "IV", "V", "VI", "VII", "VIII")


def _digest(obj: object) -> str:
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def _basis(scenario: dict, inputs: dict) -> dict:
    if (
        scenario["execution_authorized"] is not False
        or scenario["local_compliance_evaluated"] is not False
        or scenario["input_quality"] != "caller_supplied_unverified"
        or inputs["input_basis"] not in ("synthetic", "operator_supplied")
        or not isinstance(inputs["source_ref"], str)
        or not inputs["source_ref"].strip()
    ):
        raise ValueError("unverified scenario contract")
    return {
        "input_basis": inputs["input_basis"],
        "source_ref_digest": _digest(inputs["source_ref"]),
    }


def _gypsum(scenario: dict, provenance: dict, blocked: list) -> dict:
    basis = _basis(scenario, scenario)
    rate = None
    if scenario["status"] == "estimated":
        rate = scenario["estimate"]["gypsum_t_per_ha"]
        if (
            provenance.get("lab_verified") is not True
            or "gypsum_rate" not in blocked
            or type(rate) not in (float, int)
            or not math.isfinite(rate)
            or rate < 0
        ):
            raise ValueError("invalid planning estimate")
    elif scenario["status"] != "not_evaluated" or scenario["estimate"] is not None:
        raise ValueError("invalid gypsum status")
    return {**basis, "status": scenario["status"], "gypsum_t_per_ha": rate}


def _capability(scenario: dict) -> dict:
    inputs = LandCapabilityScenarioInput.model_validate(scenario["inputs"]).model_dump()
    basis = _basis(scenario, inputs)
    result = scenario["result"]
    factors = result["factors"]
    if (
        result["standard"] != "USDA-AH210-INDICATIVE@v1"
        or result["calibrated_for_region"] is not False
        or not isinstance(factors, list)
        or sorted(f["factor"] for f in factors) != sorted(_FACTORS)
    ):
        raise ValueError("unrecognised land capability evidence")
    missing, evaluated, sources = [], {}, {}
    for factor in factors:
        name, label, status = factor["factor"], factor["class"], factor["status"]
        source = factor["source"]
        clause = {"slope_pct": "slope", "ece_ds_m": "ece", "esp_pct": "esp"}.get(name)
        reference = result["standard"] + ("#" + clause if clause else "")
        prefix = (reference + ": " if clause else "") + "USDA Agriculture Handbook 210"
        if not isinstance(source, str) or not source.startswith(prefix):
            raise ValueError("missing factor source")
        sources[name] = reference
        # P3 ignores EC readings for which the extraction method was not supplied.
        expected = inputs[name]
        if name == "ece_ds_m" and inputs["ec_method"] != "saturation_extract_25c":
            expected = None
        value = factor["value"]
        if isinstance(value, bool) or value != expected or (status == "missing") != (value is None):
            raise ValueError("factor differs from its declared input")
        if status == "evaluated" and label in _CLASSES and factor["value"] is not None:
            evaluated[name] = label
        elif status in ("invalid", "missing") and label is None:
            missing.append(name)
        else:
            raise ValueError("inconsistent factor")
    worst = max(evaluated.values(), key=_CLASSES.index, default=None)
    if (
        result["complete"] is not (not missing)
        or scenario["status"] != ("incomplete" if missing else "estimated")
        or result["capability_class"] != (None if missing else worst)
        or result["best_possible_class"] != worst
    ):
        raise ValueError("inconsistent capability class")
    return {
        **basis,
        "standard": result["standard"],
        "calibrated_for_region": False,
        "status": scenario["status"],
        "capability_class": result["capability_class"],
        "missing_factors": missing,
        "limiting_factors": [k for k, v in evaluated.items() if v == worst and v != "I"],
        "factor_sources": sources,
    }


def project_reclamation(
    product: dict | None, *, tenant_id: str, field_id: str, field_geometry: dict
) -> dict | None:
    """Withhold unverifiable or superseded evidence. Missing measurements stay missing."""
    try:
        geometry = geometry_digest(field_geometry)
        if (
            not product
            or not tenant_id
            or not field_id
            or not geometry
            or product["tenant_id"] != tenant_id
            or product["field_id"] != field_id
            or product["geometry_hash"] != geometry
            or not re.fullmatch(r"rap_[a-f0-9]{32}", product["product_id"])
            or not re.fullmatch(r"[a-zA-Z0-9_.+:-]{1,512}", product["assessment_version"])
        ):
            return None
        timestamp = datetime.fromisoformat(product["generated_at"])
        if timestamp.utcoffset() is None or timestamp > datetime.now(UTC):
            return None
        prov = product["provenance"]
        drainage = prov["drainage_need_source"]
        if drainage == "stored_drainage_assessment":
            if (
                prov["owner_source_readback"]["drainage_assessment_source"] != "matched_at_read"
                or not prov["drainage_assessment_product_id"].strip()
                or not re.fullmatch("[a-f0-9]{64}", prov["drainage_assessment_snapshot_digest"])
            ):
                return None
        elif (
            drainage != "caller_asserted"
            or "drainage_assessment_product_id" in prov
            or prov["owner_source_readback"]["drainage_assessment_source"] != "missing"
        ):
            return None
        gypsum, land = prov.get("gypsum_scenario"), prov.get("land_capability_scenario")
        blocked = product["blocked_actions"]
        if (
            (gypsum is None and land is None)
            or not isinstance(blocked, list)
            or not isinstance(product["allowed_actions"], list)
            or not set(blocked).isdisjoint(product["allowed_actions"])
            or "reclamation_execution" not in blocked
            or any(not re.fullmatch("[a-z_]{1,80}", action) for action in blocked)
        ):
            return None
        body = {
            "source": "soil-service",
            "tenant_id": tenant_id,
            "field_id": field_id,
            "geometry_hash": geometry,
            "product_id": product["product_id"],
            "assessment_version": product["assessment_version"],
            "generated_at": timestamp.isoformat(),
            "drainage_need_source": drainage,
            "input_quality": "caller_supplied_unverified",
            "execution_authorized": False,
            "local_compliance_evaluated": False,
            "blocked_actions": sorted(set(blocked)),
            "gypsum": _gypsum(gypsum, prov, blocked) if gypsum is not None else None,
            "land_capability": _capability(land) if land is not None else None,
            "assessment_digest": _digest(product),
        }
        return {**body, "evidence_digest": _digest(body)}
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return None


def verified_reclamation(block: object, *, tenant_id: str, field_id: str) -> bool:
    """Recheck identity and integrity in transit, after the trusted server projection."""
    if not isinstance(block, dict) or not tenant_id or not field_id:
        return False
    try:
        return (
            block["source"] == "soil-service"
            and block["tenant_id"] == tenant_id
            and block["field_id"] == field_id
            and re.fullmatch("[a-f0-9]{64}", block["geometry_hash"]) is not None
            and block["execution_authorized"] is False
            and block["local_compliance_evaluated"] is False
            and block["input_quality"] == "caller_supplied_unverified"
            and block["evidence_digest"]
            == _digest({k: v for k, v in block.items() if k != "evidence_digest"})
        )
    except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return False
