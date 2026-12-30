"""Offline CSV calibration with an explicit caller-supplied predictor.

Verified rows in a tenant's yield_history.csv are compared to that predictor.
The district climate YAML supplies the farm-count threshold. When enough data
is available this tool produces a zone-factor candidate for offline review.
Live recommendation outcomes and model governance have separate owners.
"""

from __future__ import annotations

import csv
import math
import os
import statistics
from contextlib import ExitStack, suppress
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

import yaml


@dataclass
class CalibrationResult:
    district_id: str
    status: str  # "offline_candidate" | "pending" | "insufficient"
    zone_factor: float | None  # OUTPUT — null until enough data
    n_seasons: int
    n_farms: int
    farms_required: int
    method: str
    confidence: str  # high | medium | low (pseudoreplication-aware)
    note_ar: str
    n_records: int = 0


def read_yield_history(tenant_dir: Path) -> list[dict]:
    """Read actual weighed-harvest records (ground truth G1)."""
    path = tenant_dir / "yield_history.csv"
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        return [r for r in csv.DictReader(f) if r.get("verified") == "true"]


def _detect_trend(ratios: list[float]) -> str:
    """Is the series stable, rising, or falling? Determines calibration method.
    Honest: with <3 points we cannot assert a trend."""
    if len(ratios) < 3:
        return "insufficient"
    # simple monotonic check
    rising = all(ratios[i] <= ratios[i + 1] for i in range(len(ratios) - 1))
    falling = all(ratios[i] >= ratios[i + 1] for i in range(len(ratios) - 1))
    if rising and ratios[-1] > ratios[0] * 1.1:
        return "rising"
    if falling and ratios[-1] < ratios[0] * 0.9:
        return "falling"
    return "stable"


def calibrate_zone_factor(
    actual_yields: list[float],
    model_predicted: list[float],
) -> float | None:
    """Calibrate zone_factor, choosing method by data character.

    - stable series      -> simple mean (standard)
    - trending series     -> linearly increasing weights in input order
    Returns None if inputs invalid (no fabrication)."""
    if not actual_yields or len(actual_yields) != len(model_predicted):
        return None
    # An invalid forecast must not silently drop an independent farm while
    # leaving the district sample count unchanged. Zero harvests are real.
    ratios = []
    for actual, predicted in zip(actual_yields, model_predicted, strict=True):
        if (
            type(actual) not in (float, int)
            or type(predicted) not in (float, int)
            or actual < 0
            or predicted <= 0
            or not math.isfinite(actual)
            or not math.isfinite(predicted)
            or not math.isfinite(actual / predicted)
        ):
            return None
        ratios.append(actual / predicted)

    trend = _detect_trend(ratios)
    if trend in ("rising", "falling"):
        # Input positions carry weights 1 through N.
        weights = [i + 1 for i in range(len(ratios))]
        zf = sum(r * w for r, w in zip(ratios, weights, strict=True)) / sum(weights)
    else:
        zf = statistics.mean(ratios)  # stable or insufficient -> simple mean
    return round(zf, 3) if math.isfinite(zf) else None


def calibration_method_used(actual_yields: list[float], model_predicted: list[float]) -> str:
    """Report which method was applied + honest data-sufficiency note."""
    ratios = [a / p for a, p in zip(actual_yields, model_predicted, strict=True) if p and p > 0]
    trend = _detect_trend(ratios)
    if trend == "insufficient":
        return "simple_mean (⚠️ <3 نقاط — لا يمكن تأكيد اتجاه)"
    if trend in ("rising", "falling"):
        return f"linearly_weighted_ratio_mean (اتجاه {trend} — الأوزان من 1 إلى عدد السجلات وفق ترتيب الإدخال)"
    return "simple_mean (سلسلة مستقرة)"


def _confidence(n_farms: int, n_seasons: int) -> str:
    """Honest confidence: single-farm data is pseudoreplicated."""
    if n_farms >= 5 and n_seasons >= 3:
        return "high"
    if n_farms >= 2:
        return "medium"
    return "low"  # single farm — indicative only


def run_calibration(
    district_dir: Path,
    tenant_dirs: list[Path],
    model_predict_fn,
) -> CalibrationResult:
    """Evaluate a predictor on planting-time metadata, never the harvest label."""
    climate = yaml.safe_load((district_dir / "climate.yaml").read_text(encoding="utf-8"))
    district_id = climate["district_id"]
    farms_required = climate["calibration"].get("farms_required", 5)

    all_actual: list[float] = []
    all_pred: list[float] = []
    farms_with_data = 0
    season_years: set[int] = set()
    seen_files: set[tuple[int, int]] = set()
    for td in tenant_dirs:
        history = td / "yield_history.csv"
        try:
            stat = history.stat()
        except FileNotFoundError:
            continue
        identity = (stat.st_dev, stat.st_ino)
        if identity in seen_files:
            continue
        seen_files.add(identity)
        recs = read_yield_history(td)
        if recs:
            farms_with_data += 1
            for r in recs:
                year = (r.get("season_year") or "").strip()
                if len(year) == 4 and year.isascii() and year.isdigit():
                    season_years.add(int(year))
                all_actual.append(float(r["yield_t_ha"]))
                known = ("season_year", "zone_id", "crop", "variety", "area_ha", "planting_date")
                all_pred.append(model_predict_fn({k: r[k] for k in known if k in r}))

    seasons = len(season_years)

    # not enough farms -> stay pending (no fake number)
    if farms_with_data < farms_required:
        return CalibrationResult(
            district_id=district_id,
            status="pending",
            zone_factor=None,
            n_seasons=seasons,
            n_records=len(all_actual),
            n_farms=farms_with_data,
            farms_required=farms_required,
            method="awaiting_threshold",
            confidence=_confidence(farms_with_data, seasons),
            note_ar=(
                f"قيد المعايرة — {farms_with_data}/{farms_required} مزارع. "
                f"النواة العامة فقط حتى يكتمل الحد (تقدير الفريق)."
            ),
        )

    zf = calibrate_zone_factor(all_actual, all_pred)
    if zf is None:
        return CalibrationResult(
            district_id=district_id,
            status="insufficient",
            zone_factor=None,
            n_seasons=seasons,
            n_records=len(all_actual),
            n_farms=farms_with_data,
            farms_required=farms_required,
            method="no_valid_ratios",
            confidence="low",
            note_ar="بيانات غير صالحة للمعايرة",
        )

    return CalibrationResult(
        district_id=district_id,
        status="offline_candidate",
        zone_factor=zf,
        n_seasons=seasons,
        n_records=len(all_actual),
        n_farms=farms_with_data,
        farms_required=farms_required,
        method=calibration_method_used(all_actual, all_pred),
        confidence=_confidence(farms_with_data, seasons),
        note_ar=f"zone_factor={zf} من {seasons} مواسم، {farms_with_data} مزارع",
    )


def write_calibration(output_dir: Path, result: CalibrationResult) -> Path:
    """Write a standalone review artifact in the caller's output directory."""
    return write_offline_calibration_artifact(
        output_dir,
        Path("calibration_candidate.yaml"),
        {**asdict(result), "prediction_basis": "caller_supplied"},
    )


def write_offline_calibration_artifact(root: Path, relative_path: Path, evidence: dict) -> Path:
    """Replace one review artifact, anchored to the caller's chosen output directory."""
    if (
        relative_path.is_absolute()
        or ".." in relative_path.parts
        or relative_path.name not in {"calibration_candidate.yaml", "zone_factors.yaml"}
    ):
        raise ValueError("invalid offline calibration artifact path")

    payload = yaml.safe_dump(
        {**evidence, "review_required": True}, allow_unicode=True, sort_keys=False
    )
    if os.name != "posix":
        if relative_path.parent != Path("."):
            raise NotImplementedError(
                "scoped exports require no-follow directory descriptor support"
            )
        # No generated directory to traverse. The caller selected the whole parent.
        root.mkdir(parents=True, exist_ok=True)
        path = root / relative_path.name
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=root, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(payload)
                stream.close()
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
        return path
    root.mkdir(parents=True, exist_ok=True)
    # Pin each generated directory while descending. Checking a path and later
    # reopening its parent by name would allow a concurrent rename to redirect it.
    with ExitStack() as stack:
        parent = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        stack.callback(os.close, parent)
        for part in relative_path.parent.parts:
            with suppress(FileExistsError):
                os.mkdir(part, dir_fd=parent)
            parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, parent)
        temporary = f".calibration-{uuid4().hex}.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                stream.write(payload)
            os.replace(temporary, relative_path.name, src_dir_fd=parent, dst_dir_fd=parent)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=parent)
    return root / relative_path
