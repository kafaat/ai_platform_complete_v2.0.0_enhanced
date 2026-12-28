"""Deterministic identity and batching plan for observed indicator products."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, replace

# What a request says of its own pixels, and of the light on them. Two answers computed on
# different declarations are two products, though the scene and the index are the same.
DECLARED_INPUTS = (
    "reflectance_scale",
    "reflectance_offset",
    "pixel_values",
    "sun_azimuth_deg",
    "sun_altitude_deg",
)


def pixel_inputs_digest(req, calibration: dict | None = None) -> str | None:
    """Of what the request declares and, when ``calibration`` (``meta["optical_calibration"]``) is
    known, of the scale and offset really applied instead of the declared ones: the file's own tags
    say them too, and can change under the same scene. A calibration that changes nothing is one
    too: without it, a corrected product would take the key of the wrong one it replaces.

    ``None`` when nothing is declared and no calibration is known (precomputed inputs, radar).
    """
    said = {name: getattr(req, name, None) for name in DECLARED_INPUTS}
    said = {name: value for name, value in said.items() if value is not None}
    # 1 and 1.0 are one declaration.
    said = {n: float(v) if isinstance(v, int | float) else str(v) for n, v in said.items()}
    if calibration is not None:
        said.pop("reflectance_scale", None)
        said.pop("reflectance_offset", None)
        bands = calibration["bands"]
        by_role = {
            role: [bands[str(idx)]["scale"], bands[str(idx)]["offset"]]
            for role, idx in calibration["roles"].items()
        }
        pairs = {tuple(pair) for pair in by_role.values()}
        # One calibration for all is one product, whichever other bands were read beside it and
        # whatever their numbers in this file.
        said["applied"] = [*pairs.pop()] if len(pairs) == 1 else by_role
    if not said:
        return None
    raw = json.dumps(said, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True)
class ProductIdentity:
    tenant_id: str
    field_geometry_hash: str
    scene_id: str
    indicator: str
    algorithm_version: str
    qa_mask_version: str | None
    # PR1-b: مزوّد المشهد جزءٌ من الهويّة (لا يُدمَج منتجان من مزوّدَين مختلفَين تحت هويّة
    # واحدة). ``None`` يُعيد بصمة التوافق القديمة **حرفيّاً** (dual-read للسجلّات القائمة).
    provider: str | None = None

    input_digest: str | None = None
    # Scope persisted products to a field; None reconstructs pre-field keys only.
    field_id: str | None = None

    def key(self) -> str:
        payload = {
            "tenant_id": self.tenant_id,
            "field_geometry_hash": self.field_geometry_hash,
            "scene_id": self.scene_id,
            "indicator": self.indicator.lower(),
            "algorithm_version": self.algorithm_version,
            "qa_mask_version": self.qa_mask_version,
        }
        if self.field_id is not None:
            payload["field_id"] = self.field_id
        if self.input_digest is not None:
            payload["input_digest"] = self.input_digest
        if self.provider is not None:
            # التطبيع عبر المصدر الوحيد المشترك (imagery_product_identity.normalize_provider).
            from imagery_product_identity import normalize_provider

            payload["provider"] = normalize_provider(self.provider)
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return "rip_" + hashlib.sha256(raw.encode()).hexdigest()

    def previous_key(self) -> str:
        """Previous key with provider but without field_id (for owner-bound repair)."""
        return replace(self, field_id=None).key()

    def legacy_key(self) -> str:
        """بصمة التوافق القديمة (بلا provider) — للـdual-read/forward-repair فقط، لا تُكتَب."""
        return replace(self, provider=None, field_id=None).key()


def plan_multi_indicator_batch(
    *,
    tenant_id: str,
    field_geometry_hash: str,
    scene_id: str,
    indicators: Iterable[str],
    field_id: str | None = None,
    algorithm_version: str,
    qa_mask_version: str | None,
) -> list[ProductIdentity]:
    seen = set()
    out = []
    for indicator in indicators:
        key = str(indicator).strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(
            ProductIdentity(
                tenant_id,
                field_geometry_hash,
                scene_id,
                key,
                algorithm_version,
                qa_mask_version,
                field_id=field_id,
            )
        )
    return out
