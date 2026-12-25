"""Cloud share, boundary revision and scene choice when a measurement is missing or impossible."""

import tempfile
import unittest
from pathlib import Path

import numpy as np
import pytest
import rasterio
from raster_available_dates import create_date_accumulator
from raster_field_coverage import align_scenes_to_field_grid
from rasterio.transform import from_origin
from rasterio.warp import transform_geom
from scene_policy import select_backfill_scenes_by_policy

pytestmark = pytest.mark.unit


class Review(unittest.TestCase):
    def test_cloud(self):
        for bad in (-1, False, float("-inf"), float("nan"), 101, 10**400):
            days, add = create_date_accumulator(
                display_index=str, high_quality_clear_pct=80, min_clear_pct=50
            )
            add("2026-12-01", idx="ndvi", cloud_pct=bad)
            self.assertIsNone(days["2026-12-01"]["clear_pct"])

    def test_aoi(self):
        for aoi_cloud, chosen in ((-1, []), (0, ["a"]), (90, [])):
            scene = {
                "item_id": "a",
                "cloud_cover_pct": 0,
                "aoi_cloud_pct": aoi_cloud,
                "datetime": "2026-12-01T10:00:00Z",
            }
            picked = select_backfill_scenes_by_policy([scene])
            self.assertEqual([x["item_id"] for x in picked], chosen)

    def test_bad_field_measurement_never_becomes_clear(self):
        days, add = create_date_accumulator(
            display_index=str, high_quality_clear_pct=80, min_clear_pct=50
        )
        add("2026-12-01", scene_id="x", cloud_pct=0, aoi_cloud_pct=float("nan"))
        self.assertIsNone(days["2026-12-01"]["clear_pct"])
        add("2026-12-01", scene_id="x", cloud_pct=0, aoi_cloud_pct=90)
        self.assertEqual(days["2026-12-01"]["clear_pct"], 10)

    def test_field_over_tile(self):
        picked = select_backfill_scenes_by_policy(
            [
                {"item_id": "a", "cloud_cover_pct": 45, "aoi_cloud_pct": 2},
                {"item_id": "b", "cloud_cover_pct": 10, "aoi_cloud_pct": 65},
            ]
        )
        self.assertEqual([x["item_id"] for x in picked], ["a"])

    def test_revision_on_field_grid(self):
        with tempfile.TemporaryDirectory() as root:
            path = str(Path(root) / "scene.tif")
            with rasterio.open(
                path,
                "w",
                driver="GTiff",
                width=4,
                height=4,
                count=1,
                dtype="float32",
                crs="EPSG:32638",
                transform=from_origin(500000, 1660000, 10, 10),
            ) as dst:
                dst.write(np.ones((4, 4), dtype="float32"), 1)
            polygon = transform_geom(
                "EPSG:32638",
                "EPSG:4326",
                {
                    "type": "Polygon",
                    "coordinates": [
                        [
                            [500001, 1659999],
                            [500039, 1659999],
                            [500039, 1659961],
                            [500001, 1659961],
                            [500001, 1659999],
                        ]
                    ],
                },
            )
            scenes = [{"path": path, "geometry_revision": rev} for rev in (1, None, True, 2)]
            result = align_scenes_to_field_grid(scenes, polygon, 1)
            self.assertIsNotNone(result["scenes"][0]["values"])
            reasons = [sc["excluded_reason"] for sc in result["scenes"][1:]]
            unknown = "geometry_revision_unknown"
            self.assertEqual(reasons, [unknown, unknown, "geometry_revision_mismatch"])
            # The saved boundary's revision (or the boundary) is not known: the newest scene
            # that states one decides, so two boundaries never meet in one comparison.
            scenes = [
                {"path": path, "geometry_revision": rev, "datetime": f"2026-01-0{i}"}
                for i, rev in enumerate((1, 2, 2, None), start=1)
            ]
            for boundary in (polygon, None):
                result = align_scenes_to_field_grid(scenes, boundary, None)
                self.assertEqual(
                    [sc.get("excluded_reason") for sc in result["scenes"]],
                    ["geometry_revision_mismatch", None, None, unknown],
                )
            for revision, stated, error in (
                (None, None, unknown),
                (3, 2, "geometry_revision_mismatch"),
            ):
                scenes = [{"path": path, "geometry_revision": stated}] * 2
                self.assertEqual(
                    align_scenes_to_field_grid(scenes, polygon, revision), {"error": error}
                )
