"""The acceptance tool refuses a changed grid, footprint or error it cannot explain."""

import unittest

import numpy as np

from tools.eo_acceptance import raster, stac


class Review(unittest.TestCase):
    def test_grid(self):
        for key in ("proj:code", "proj:transform", "proj:shape", "bands"):
            for scope in ("asset", "properties"):

                def scene(v, key=key, scope=scope):
                    meta = {key: v}
                    return {
                        ("c", "a"): {
                            "properties": meta if scope == "properties" else {},
                            "assets": {"red": meta if scope == "asset" else {}},
                        }
                    }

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
            a = {("c", "a"): {"assets": {"B04": {key: 1}}}}
            b = {("c", "a"): {"assets": {"B04": {key: 2}}}}
            with self.subTest(key=key):
                self.assertFalse(stac.compare(a, b)["correctness_pass"])

    def test_catalogue_footprint_and_cloud_changes_block_parity(self):
        for update in (
            {"geometry": {"type": "Point", "coordinates": [44, 14]}},
            {"properties": {"eo:cloud_cover": 95}},
        ):
            self.assertFalse(
                stac.compare({("c", "a"): {}}, {("c", "a"): update})["correctness_pass"]
            )
