"""Raster indicator formulas and quality metadata helpers."""

from __future__ import annotations

# Versioned identity of THIS band-math implementation (published in indicator
# provenance so downstream authority gates can pin the computing algorithm).
# /2: a normalized-difference pixel whose two bands are both 0 is no-data (NaN),
# not a valid 0.0. A ready asset computed under /1 is not reused (backfill and
# single-scene preflights match on this value), so it is recomputed on request.
ALGORITHM_VERSION = "sahool.band_math/2"

INDICATOR_FORMULAS = {
    "ndvi": "(NIR - RED) / (NIR + RED)",
    "evi": "2.5 * (NIR - RED) / (NIR + 6*RED - 7.5*BLUE + 1)",
    "savi": "1.5 * (NIR - RED) / (NIR + RED + 0.5)",
    "ndwi": "(GREEN - NIR) / (GREEN + NIR)",
    "ndmi": "(NIR - SWIR1) / (NIR + SWIR1)",
    "gndvi": "(NIR - GREEN) / (NIR + GREEN)",
    "ndre": "(NIR - REDEDGE) / (NIR + REDEDGE)  # النيتروجين/الكلوروفيل (red-edge)",
    "reci": "(NIR / REDEDGE) - 1  # Red-edge chlorophyll index",
    "gci": "(NIR / GREEN) - 1  # Green chlorophyll index",
    "arvi": "(NIR - (2*RED - BLUE)) / (NIR + (2*RED - BLUE))",
    "sipi": "(NIR - BLUE) / (NIR - RED)",
    "nbr": "(NIR - SWIR2) / (NIR + SWIR2)",
    "ccci": "NDRE / NDVI  # Canopy chlorophyll content index",
    "msi": "SWIR1 / NIR  # Moisture Stress Index (الإجهاد المائي)",
    "msavi": "(2*NIR + 1 - sqrt((2*NIR+1)^2 - 8*(NIR-RED))) / 2  # Modified SAVI (L ذاتي)",
    "moisture": "(NIR - SWIR1) / (NIR + SWIR1)  # NDMI رطوبة المحتوى (للواجهة)",
    "fapar": "أساسها NDVI (علاقة تجريبيّة)",
    "vari": "(GREEN - RED) / (GREEN + RED - BLUE)",
    "gli": "(2*GREEN - RED - BLUE) / (2*GREEN + RED + BLUE)",
    "tgi": "GREEN - 0.39*RED - 0.61*BLUE",
    "bsi": "((SWIR2+RED)-(NIR+BLUE)) / ((SWIR2+RED)+(NIR+BLUE))",
    "bi": "sqrt((RED^2+GREEN^2)/2)",
    "bi2": "sqrt((RED^2+GREEN^2+NIR^2)/3)",
    "ndti": "(SWIR1-SWIR2)/(SWIR1+SWIR2)",
    "dbsi": "((SWIR1-GREEN)/(SWIR1+GREEN)) - NDVI",
    "ndsi": "(SWIR1-SWIR2)/(SWIR1+SWIR2)  # salinity — حرج لليمن",
    "satvi": "((SWIR1-RED)/(SWIR1+RED+L))*(1+L) - SWIR2/2",
}


def quality_from_cloud_pct(cloud_pct: float | None, *, masked: bool = True) -> dict:
    """Return a conservative 0..1 quality/confidence score for a raster layer/pixel."""
    if cloud_pct is None:
        return {
            "confidence": 0.55,
            "quality": "unknown",
            "reason": "cloud_quality_unavailable",
        }
    cp = max(0.0, min(100.0, float(cloud_pct)))
    score = max(0.0, min(1.0, 1.0 - (cp / 100.0)))
    if not masked:
        score = min(score, 0.65)
    if cp <= 5:
        label = "high"
    elif cp <= 20:
        label = "medium"
    elif cp <= 50:
        label = "low"
    else:
        label = "very_low"
    return {
        "confidence": round(score, 3),
        "quality": label,
        "cloud_pct": round(cp, 3),
        "reason": "field_aoi_scl_cloud_pct",
    }


def pixel_quality(layer: dict, value: float | None) -> dict:
    """Quality metadata for a single sampled indicator pixel."""
    if value is None:
        return {"confidence": 0.0, "quality": "nodata", "reason": "nodata_or_cloud_masked"}
    from drone_quality import is_drone

    # Nothing measures cloud in a drone image: a stored share of 0 is no quality (ADR-0061).
    q = quality_from_cloud_pct(
        None if is_drone(layer) else layer.get("cloud_pct"),
        masked=bool(layer.get("cloud_mask_applied", True)),
    )
    if q["quality"] == "unknown" and layer.get("provider") in ("cdse", "sentinelhub", "element84"):
        q["reason"] = "provider_known_but_pixel_qa_unavailable"
    if layer.get("successor_unreadable"):
        q["reason"] = "successor_unreadable"  # the value of the version that was replaced
    elif layer.get("image_unconfirmed"):
        q["reason"] = "image_unconfirmed"  # the catalogue could not be asked whether it stands
    return q


def compute_cloud_pct(scl, np, *, cloud_classes) -> float | None:
    """Pure SCL cloud percentage helper used by tests and runtime.

    The denominator excludes SCL=0 NO_DATA pixels.  ``cloud_classes`` is injected
    by main.py from cdse_client so this module stays independent from CDSE.
    """
    if scl is None:
        return None
    valid = scl != 0
    valid_count = int(valid.sum())
    if valid_count == 0:
        return None
    cloud_count = int(np.isin(scl, cloud_classes).sum())
    return cloud_count / valid_count * 100.0
