"""Cloud/quality mask strategy contracts for raster sources.

Cloud QA is not a single boolean. Sentinel-2, Landsat, drone imagery, and
commercial imagery expose different QA bands.  This module standardizes the
strategy interface while keeping missing masks explicit and honest.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

CLP_ENCODING_SCALE = {"unit_interval": 1.0, "percent": 100.0, "uint8_255": 255.0}
CLP_THRESHOLD = 0.40


@dataclass(frozen=True)
class MaskResult:
    """Result of a source-specific cloud/quality masking strategy."""

    strategy: str
    mask: Any | None
    cloud_mask_applied: bool
    cloud_pct: float | None = None
    shadow_mask: Any | None = None
    shadow_pct: float | None = None
    snow_mask: Any | None = None
    snow_pct: float | None = None
    sources: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _pct(np, mask, valid_mask):
    """نسبة بكسلات القناع مئويّةً على مجموعة البكسلات **الصالحة داخل الحقل** فقط.

    صدق: عند القصّ على مضلّع الحقل تُملأ بكسلات خارج المضلّع (nodata) فتُصنَّف
    «غير غائمة»؛ حسابها ضمن المقام يُخفّف نسبة الغيوم ويُضخّم الجودة كذباً. لذا
    نقصر المقام على `valid_mask` (داخل الحقل + بيانات صالحة) حين يُمرَّر. غياب أيّ
    بكسل صالح ⇒ None (لا نختلق صفراً).
    """
    if mask is None:
        return None
    if valid_mask is not None:
        selected = mask[valid_mask]
        if getattr(selected, "size", 0) == 0:
            return None
        return float(np.mean(selected) * 100.0)
    return float(np.mean(mask) * 100.0)


# USGS Landsat Collection 2 QA_PIXEL (Landsat 4-9): bit0 Fill, bit1 Dilated Cloud,
# bit2 Cirrus (high confidence; Landsat 8/9 only, always 0 on 4-7), bit3 Cloud,
# bit4 Cloud Shadow, bit5 Snow. The one decoder for every Landsat QA consumer
# (generic optical strategy below and the catalogue LST path in ``landsat_st``).
LANDSAT_QA_FILL = 1 << 0
LANDSAT_QA_DILATED_CLOUD = 1 << 1
LANDSAT_QA_CIRRUS = 1 << 2
LANDSAT_QA_CLOUD = 1 << 3
LANDSAT_QA_CLOUD_SHADOW = 1 << 4
LANDSAT_QA_SNOW = 1 << 5
LANDSAT_QA_CLOUD_BITS = LANDSAT_QA_DILATED_CLOUD | LANDSAT_QA_CIRRUS | LANDSAT_QA_CLOUD
LANDSAT_QA_INVALID_OBSERVATION_BITS = (
    LANDSAT_QA_CLOUD_BITS | LANDSAT_QA_CLOUD_SHADOW | LANDSAT_QA_SNOW
)


@dataclass(frozen=True)
class LandsatQABits:
    """Boolean planes decoded from a Landsat C2 QA_PIXEL array."""

    fill: Any
    cloud: Any
    shadow: Any
    snow: Any
    invalid_observation: Any


def decode_landsat_qa_pixel(np, qa) -> LandsatQABits:
    """Decode QA_PIXEL bits 0-5; any set bit makes the pixel unusable."""

    bits = np.asarray(qa).astype("uint32")
    return LandsatQABits(
        fill=(bits & LANDSAT_QA_FILL) != 0,
        cloud=(bits & LANDSAT_QA_CLOUD_BITS) != 0,
        shadow=(bits & LANDSAT_QA_CLOUD_SHADOW) != 0,
        snow=(bits & LANDSAT_QA_SNOW) != 0,
        invalid_observation=(bits & LANDSAT_QA_INVALID_OBSERVATION_BITS) != 0,
    )


class CloudMaskStrategy(ABC):
    """Abstract strategy for source-native cloud/quality masks.

    A band reader hands over what the file says is missing as a masked array. A masked QA sample
    classifies nothing: its pixel is no observation, whatever number is stored under the mask.
    """

    name: str
    # Mask-semantics revision: published as ``qa_mask_version`` (``<name>/<version>``)
    # and part of downstream product identity, so a semantics change must bump it.
    version: int = 1

    @abstractmethod
    def apply(self, *, np, band_reader, band_mapping, target_shape, valid_mask=None) -> MaskResult:
        """Apply a source-specific mask using a band reader callback."""


class Sentinel2SCLStrategy(CloudMaskStrategy):
    """Sentinel-2 QA strategy using SCL plus optional CLM/CLP bands.

    SCL semantics: no-data=0, saturated/defective=1, shadow=3,
    cloud/cirrus=8/9/10, snow=11.  SCL 0/1 are never observations: they are
    masked out of the product and excluded from the percentage denominator, and so
    is a sample the file declares missing or that is no class at all
    (same class set as the CDSE native path, ``cdse_native_product``). CLP units
    must be declared; image values never select an encoding. Masked, nonfinite
    or out-of-range CLP values are not observations, including an all-NoData
    band. A numeric zero remains a valid clear probability unless the source
    raster mask or accompanying CLM=255 declares it NoData. CLM=255 is NoData
    on its own too (never cloud), with or without CLP.
    """

    name = "sentinel2_scl"
    # SCL 0 NO_DATA و1 SATURATED_OR_DEFECTIVE لا يصلحان أبداً (G12)، وما ليس صنفاً (255 مثلاً) كذلك.
    SCL_OBSERVED_CLASSES = tuple(range(2, 12))

    @staticmethod
    def _or_mask(np, left, right):
        if right is None:
            return left
        if left is None:
            return right
        return np.logical_or(left, right)

    def apply(self, *, np, band_reader, band_mapping, target_shape, valid_mask=None) -> MaskResult:
        warnings: list[str] = []
        sources: list[str] = []
        cloud = None
        shadow = None
        snow = None
        invalid = None
        clm = None
        clp_observed = None

        scl_idx = getattr(band_mapping, "scl", None)
        if scl_idx is not None:
            scl = band_reader(scl_idx)
            if scl is not None and getattr(scl, "shape", None) == target_shape:
                scl_missing = np.ma.getmaskarray(scl)
                scl = np.where(scl_missing, 0, np.ma.getdata(scl))  # 0 is SCL's own NO_DATA
                scl_cloud = np.isin(scl, [8, 9, 10])
                cloud = self._or_mask(np, cloud, scl_cloud)
                shadow = self._or_mask(np, shadow, np.isin(scl, [3]))
                snow = self._or_mask(np, snow, np.isin(scl, [11]))
                invalid = ~np.isin(scl, self.SCL_OBSERVED_CLASSES)
                sources.append("SCL")
            else:
                warnings.append("sentinel2_scl_shape_mismatch_or_unreadable")
        else:
            warnings.append("sentinel2_scl_band_unavailable")

        clm_idx = getattr(band_mapping, "clm", None)
        if clm_idx is not None:
            clm = band_reader(clm_idx)
            if clm is not None and getattr(clm, "shape", None) == target_shape:
                # CLM 255 is native NoData, not cloud: the pixel is not an
                # observation (masked, outside the percentage denominator),
                # matching the CLP path's NoData handling.
                clm_values = np.asarray(np.ma.getdata(clm), dtype="float32")
                # A dataset whose NoData is 0 masks CLM's clear class with it: 0 stays clear.
                clm_nodata = (
                    (clm_values == 255)
                    | ~np.isfinite(clm_values)
                    | (np.ma.getmaskarray(clm) & (clm_values != 0))
                )
                cloud = self._or_mask(np, cloud, (clm_values > 0) & ~clm_nodata)
                if bool(np.any(clm_nodata if valid_mask is None else clm_nodata & valid_mask)):
                    invalid = self._or_mask(np, invalid, clm_nodata)
                    if valid_mask is None:
                        valid_mask = np.ones(target_shape, dtype=bool)
                    warnings.append("sentinel2_clm_nodata")
                sources.append("CLM")
            else:
                warnings.append("sentinel2_clm_shape_mismatch_or_unreadable")

        clp_idx = getattr(band_mapping, "clp", None)
        if clp_idx is not None:
            encoding = getattr(band_mapping, "clp_encoding", None)
            if encoding not in CLP_ENCODING_SCALE:
                raise ValueError(
                    "clp_encoding must be unit_interval, percent, or uint8_255 when clp is provided"
                )
            clp = band_reader(clp_idx)
            if clp is not None and getattr(clp, "shape", None) == target_shape:
                scale = CLP_ENCODING_SCALE[encoding]
                values = np.asarray(np.ma.getdata(clp), dtype="float64")
                clp_observed = (
                    ~np.ma.getmaskarray(clp)
                    & np.isfinite(values)
                    & (values >= 0)
                    & (values <= scale)
                )
                if clm is not None and getattr(clm, "shape", None) == target_shape:
                    # Native Sentinel Hub CLP uses 0 both for a clear pixel and
                    # for missing data; CLM=255 distinguishes the latter.
                    clp_observed &= ~clm_nodata
                invalid = self._or_mask(np, invalid, ~clp_observed)
                cloud = self._or_mask(np, cloud, clp_observed & (values / scale >= CLP_THRESHOLD))
                sources.append("CLP")
                if valid_mask is None:
                    valid_mask = np.ones(target_shape, dtype=bool)
                if not bool(np.all(clp_observed)):
                    warnings.append("sentinel2_clp_invalid_or_nodata")
                if not bool(np.any(clp_observed)):
                    warnings.append("sentinel2_clp_no_valid_observations")
            else:
                warnings.append("sentinel2_clp_shape_mismatch_or_unreadable")

        if cloud is None and shadow is None and snow is None:
            return MaskResult(
                strategy=self.name,
                mask=None,
                cloud_mask_applied=False,
                warnings=warnings or ["sentinel2_qa_bands_unavailable"],
            )

        combined = None
        for part in (cloud, shadow, snow, invalid):
            combined = self._or_mask(np, combined, part)
        if invalid is not None and valid_mask is not None:
            # بكسل SCL 0/1 ليس رصداً: لا يُحسَب «صافياً» في مقام النِّسَب.
            valid_mask = np.logical_and(valid_mask, np.logical_not(invalid))

        return MaskResult(
            strategy=self.name,
            mask=combined,
            cloud_mask_applied=cloud is not None
            and (clp_observed is None or bool(np.any(valid_mask))),
            cloud_pct=_pct(np, cloud, valid_mask),
            shadow_mask=shadow,
            shadow_pct=_pct(np, shadow, valid_mask),
            snow_mask=snow,
            snow_pct=_pct(np, snow, valid_mask),
            sources=sources,
            warnings=warnings,
        )


class LandsatQAPixelStrategy(CloudMaskStrategy):
    """Landsat QA_PIXEL strategy using the shared Collection 2 bit decoder.

    Every invalid QA_PIXEL condition is masked (``decode_landsat_qa_pixel``):
    fill is not an observation and leaves the percentage denominator; dilated
    cloud, cirrus and cloud count as cloud; shadow and snow are masked too.
    Version 1 masked bits 3-5 only, so fill/dilated-cloud/cirrus pixels passed
    as clear with quality 1.0 — the identity is bumped so the two never collide.
    Version 2 counted a sample the file declares missing as clear sky.
    """

    name = "landsat_qa_pixel"
    version = 3

    def apply(self, *, np, band_reader, band_mapping, target_shape, valid_mask=None) -> MaskResult:
        qa_idx = getattr(band_mapping, "qa_pixel", None) or getattr(band_mapping, "scl", None)
        if qa_idx is None:
            return MaskResult(
                strategy=self.name,
                mask=None,
                cloud_mask_applied=False,
                warnings=["landsat_qa_pixel_band_unavailable"],
            )
        qa = band_reader(qa_idx)
        if qa is None or getattr(qa, "shape", None) != target_shape:
            return MaskResult(
                strategy=self.name,
                mask=None,
                cloud_mask_applied=False,
                warnings=["landsat_qa_pixel_shape_mismatch_or_unreadable"],
            )
        values = np.ma.getdata(qa)
        missing = np.ma.getmaskarray(qa) | ~np.isfinite(values)
        bits = decode_landsat_qa_pixel(np, np.where(missing, LANDSAT_QA_FILL, values))
        combined = np.logical_or(bits.fill, bits.invalid_observation)
        # بكسل Fill ليس رصداً: لا يُحسَب «صافياً» في مقام النِّسَب.
        observed = np.logical_not(bits.fill)
        if valid_mask is not None:
            observed = np.logical_and(valid_mask, observed)
        return MaskResult(
            strategy=self.name,
            mask=combined,
            cloud_mask_applied=True,
            cloud_pct=_pct(np, bits.cloud, observed),
            shadow_mask=bits.shadow,
            shadow_pct=_pct(np, bits.shadow, observed),
            snow_mask=bits.snow,
            snow_pct=_pct(np, bits.snow, observed),
            sources=["QA_PIXEL"],
        )


class NoOpCloudMaskStrategy(CloudMaskStrategy):
    """Explicit no-op strategy for sources without cloud masks, such as drones."""

    name = "noop_unavailable"

    def apply(self, *, np, band_reader, band_mapping, target_shape, valid_mask=None) -> MaskResult:  # noqa: ARG002
        return MaskResult(
            strategy=self.name,
            mask=None,
            cloud_mask_applied=False,
            warnings=["source_has_no_native_cloud_mask"],
        )


def strategy_for_source_format(source_format: str | None) -> CloudMaskStrategy:
    """Return the source-native cloud mask strategy for a raster source."""

    value = (source_format or "").lower()
    if "sentinel2" in value or "sentinel-2" in value:
        return Sentinel2SCLStrategy()
    if "landsat" in value:
        return LandsatQAPixelStrategy()
    if "drone" in value:
        return NoOpCloudMaskStrategy()
    return NoOpCloudMaskStrategy()


# Published masks that took cloud out of the pixels. An allow-list: a name this service does not
# know proves nothing.
CLOUD_MASKS = frozenset(
    {
        "sentinel2_scl/1",
        "sentinel2_scl/2",
        "landsat_qa_pixel/2",
        f"{LandsatQAPixelStrategy.name}/{LandsatQAPixelStrategy.version}",
        "cdse-native-scl-datamask/2",
        "cdse-native-scl-datamask/3",
        "landsat-c2-qa-pixel-bits0-5/1",  # landsat_st: surface temperature
    }
)


# Took cirrus and dilated cloud for clear sky, and counted neither: its share of 0 is no evidence.
_LEAKING_MASK = f"{LandsatQAPixelStrategy.name}/1"


def cloud_is_unmasked(cloud_pct: float | None, mask: str | None) -> bool:
    """No known mask says which pixels cloud covers, and nothing reports that there was none.

    The share alone never refuses a masked image: it may describe the whole scene, and the field
    can be clear under it. An unreported share (``None``) is not clear sky (owner's rule).
    """
    return mask == _LEAKING_MASK or (cloud_pct != 0 and mask not in CLOUD_MASKS)


def qa_mask_version(strategy_name: str, *, sources: list[str] | None = None) -> str:
    """Published mask identity for an applied strategy (``<name>/<version>``)."""

    # Only the optional CLP branch changed semantics. Keep C1/SCL-only products
    # on their existing identity, and distinguish explicit units/NoData from
    # the old image-maximum heuristic when CLP actually participated.
    if strategy_name == Sentinel2SCLStrategy.name and "CLP" in (sources or []):
        return f"{strategy_name}/2"
    versions = {
        cls.name: cls.version
        for cls in (Sentinel2SCLStrategy, LandsatQAPixelStrategy, NoOpCloudMaskStrategy)
    }
    return f"{strategy_name}/{versions.get(strategy_name, 1)}"
