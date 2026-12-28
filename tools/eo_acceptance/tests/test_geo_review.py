"""The acceptance tool refuses a changed grid, footprint or error it cannot explain."""

import unittest

import numpy as np

from tools.eo_acceptance import raster, stac

# A product that is matched, so that only the changed metadata can refuse it.
NAME = "S2A_MSIL2A_20250101T072311_N0511_R049_T38PMA_20250101T105906"


class Review(unittest.TestCase):
    def test_grid(self):
        for key in ("proj:code", "proj:transform", "proj:shape", "bands"):
            for scope in ("asset", "properties"):

                def scene(v, key=key, scope=scope):
                    meta = {key: v}
                    return {
                        ("c", "a"): {
                            "id": NAME,
                            "properties": meta if scope == "properties" else {},
                            "assets": {"red": meta if scope == "asset" else {}},
                        }
                    }

                self.assertTrue(stac.compare(scene([1]), scene([1]))["correctness_pass"])
                self.assertFalse(stac.compare(scene([1]), scene([2]))["correctness_pass"])

    def test_mask(self):
        scl = np.array([0, 1, 3, 8, 9, 10, 11, np.nan, 4, 4, 4, 4])
        red = np.array([0.2] * 8 + [-0.01, 0, 0.2, 0.2])
        nir = np.array([0.6] * 9 + [0, 0.2, 0.6])
        self.assertEqual(raster.valid_samples(red, nir, scl).tolist(), [False] * 10 + [True] * 2)

    def test_error(self):
        for val in (np.nan, np.inf, 0.500002):
            with self.assertRaises(AssertionError):
                raster.checked_error(np.array([val]), np.array([0.5]))
        self.assertLess(raster.checked_error(np.array([0.5000001]), np.array([0.5])), 1e-6)

    def test_reflectance(self):
        import band_math

        red = band_math.to_reflectance(np.array([3000.0]), 0.0001, -0.1, np)
        nir = band_math.to_reflectance(np.array([7000.0]), 0.0001, -0.1, np)
        raster.checked_error(band_math.ndvi(red, nir, np), np.array([0.5]))
        self.assertTrue(np.isnan(band_math.ndvi(np.array([0]), np.array([0]), np)[0]))

    def test_native_cdse_radiometry_changes_block_catalog_parity(self):
        for key in ("raster:scale", "raster:offset", "file:checksum", "raster:data_type"):
            a = {("c", "a"): {"id": NAME, "assets": {"B04": {key: 1}}}}
            b = {("c", "a"): {"id": NAME, "assets": {"B04": {key: 2}}}}
            with self.subTest(key=key):
                self.assertTrue(stac.compare(a, a)["correctness_pass"])
                self.assertFalse(stac.compare(a, b)["correctness_pass"])

    def test_catalogue_footprint_and_cloud_changes_block_parity(self):
        for update in (
            {"geometry": {"type": "Point", "coordinates": [44, 14]}},
            {"properties": {"eo:cloud_cover": 95}},
        ):
            one, changed = {("c", "a"): {"id": NAME}}, {("c", "a"): {"id": NAME, **update}}
            self.assertTrue(stac.compare(one, one)["correctness_pass"])
            self.assertFalse(stac.compare(one, changed)["correctness_pass"])
