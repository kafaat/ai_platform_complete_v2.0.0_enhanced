import unittest
import numpy as np
from tools.eo_acceptance import raster, stac
from raster_available_dates import create_date_accumulator
from scene_policy import select_backfill_scenes_by_policy


class Review(unittest.TestCase):
    def test_grid(self):
        for key in ("proj:code", "proj:transform", "proj:shape", "bands"):
            for scope in ("asset", "properties"):
                def scene(v):
                    meta = {key: v}
                    return {("c", "a"): {"properties": meta if scope == "properties" else {},
                                         "assets": {"red": meta if scope == "asset" else {}}}}
                self.assertFalse(stac.compare(scene([1]), scene([2]))["correctness_pass"])

    def test_cloud(self):
        for bad in (-1, False, float("-inf"), float("nan"), 101, 10**400):
            days, add = create_date_accumulator(display_index=str, high_quality_clear_pct=80,
                                                min_clear_pct=50)
            add("2026-12-01", idx="ndvi", cloud_pct=bad)
            self.assertIsNone(days["2026-12-01"]["clear_pct"])

    def test_aoi(self):
        def choose(pct):
            return select_backfill_scenes_by_policy([
                {"item_id": "a", "cloud_cover_pct": 0, "aoi_cloud_pct": pct,
                 "datetime": "2026-12-01T10:00:00Z"}])
        self.assertFalse(choose(-1))
        self.assertTrue(choose(0))
        self.assertFalse(choose(90))

    def test_mask(self):
        scl = np.array([0, 1, 3, 8, 9, 10, 11, np.nan, 4, 4, 4, 4])
        red = np.array([.2]*8 + [-.01, 0, .2, .2])
        nir = np.array([.6]*9 + [0, .2, .6])
        self.assertEqual(raster.valid_samples(red, nir, scl).tolist(), [False]*10+[True]*2)

    def test_error(self):
        for val in (np.nan, np.inf, .500002):
            with self.assertRaises(AssertionError):
                raster.checked_error(np.array([val]), np.array([.5]))
        self.assertLess(raster.checked_error(np.array([.5000001]), np.array([.5])), 1e-6)

    def test_bad_field_measurement_never_becomes_clear(self):
        days, add = create_date_accumulator(display_index=str, high_quality_clear_pct=80,
                                            min_clear_pct=50)
        add("2026-12-01", scene_id="x", cloud_pct=0, aoi_cloud_pct=float("nan"))
        self.assertIsNone(days["2026-12-01"]["clear_pct"])
        add("2026-12-01", scene_id="x", cloud_pct=0, aoi_cloud_pct=90)
        self.assertEqual(days["2026-12-01"]["clear_pct"], 10)

    def test_field_over_tile(self):
        picked = select_backfill_scenes_by_policy([
            {"item_id": "a", "cloud_cover_pct": 45, "aoi_cloud_pct": 2},
            {"item_id": "b", "cloud_cover_pct": 10, "aoi_cloud_pct": 65}])
        self.assertEqual([x["item_id"] for x in picked], ["a"])

    def test_reflectance(self):
        import band_math
        red = band_math.to_reflectance(np.array([3000.]), .0001, -.1, np)
        nir = band_math.to_reflectance(np.array([7000.]), .0001, -.1, np)
        raster.checked_error(band_math.ndvi(red, nir, np), np.array([.5]))
        self.assertTrue(np.isnan(band_math.ndvi(np.array([0]), np.array([0]), np)[0]))

    def test_revision_on_field_grid(self):
        import rasterio
        import tempfile
        from raster_field_coverage import align_scenes_to_field_grid
        from rasterio.transform import from_origin
        from pathlib import Path

        with tempfile.TemporaryDirectory() as root:
            path = str(Path(root) / "scene.tif")
            with rasterio.open(path, "w", driver="GTiff", width=4, height=4,
                               count=1, dtype="float32", crs="EPSG:32638",
                               transform=from_origin(500000, 1660000, 10, 10)) as dst:
                dst.write(np.ones((4, 4), dtype="float32"), 1)
            from rasterio.warp import transform_geom
            polygon = transform_geom("EPSG:32638", "EPSG:4326", {
                "type": "Polygon", "coordinates": [[[500001,1659999],[500039,1659999],
                [500039,1659961],[500001,1659961],[500001,1659999]]]})
            scenes = [{"path": path, "geometry_revision": rev} for rev in (1, None, True, 2)]
            result = align_scenes_to_field_grid(scenes, polygon, 1)
            self.assertIsNotNone(result["scenes"][0]["values"])
            for sc in result["scenes"][1:]:
                self.assertEqual(sc["excluded_reason"], "geometry_revision_mismatch")

    def test_native_cdse_radiometry_changes_block_catalog_parity(self):
        for key in ("raster:scale", "raster:offset", "file:checksum", "raster:data_type"):
            a = {("c", "a"): {"assets": {"B04": {key: 1}}}}
            b = {("c", "a"): {"assets": {"B04": {key: 2}}}}
            with self.subTest(key=key):
                self.assertFalse(stac.compare(a, b)["correctness_pass"])

    def test_catalogue_footprint_and_cloud_changes_block_parity(self):
        for update in ({"geometry": {"type": "Point", "coordinates": [44, 14]}},
                       {"properties": {"eo:cloud_cover": 95}}):
            self.assertFalse(stac.compare({("c", "a"): {}}, {("c", "a"): update})["correctness_pass"])
