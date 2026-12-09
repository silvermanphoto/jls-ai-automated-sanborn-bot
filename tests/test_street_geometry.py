#!/usr/bin/env python3

from pathlib import Path
import sys
import tempfile
import unittest

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

from sanborn_geometry import StreetGeometry, constant_axis, hough_segments, intersect_axes


class StreetGeometryTests(unittest.TestCase):
    def test_axis_intersection(self):
        diagonal = {"a": 0.2, "b": 1.0, "c": -500.0}
        vertical = constant_axis("vertical", 1000)
        x, y = intersect_axes(diagonal, vertical)
        self.assertAlmostEqual(x, 1000)
        self.assertAlmostEqual(y, 300)

    def test_hough_segments_accepts_opencv_4_and_5_shapes(self):
        rows = [[10, 20, 300, 40], [5, 6, 7, 400]]
        expected = [(10.0, 20.0, 300.0, 40.0), (5.0, 6.0, 7.0, 400.0)]
        opencv4 = np.array(rows, dtype=np.int32).reshape(-1, 1, 4)
        opencv5 = np.array(rows, dtype=np.int32)
        self.assertEqual(hough_segments(opencv4), expected)
        self.assertEqual(hough_segments(opencv5), expected)

    def test_hough_segments_accepts_no_lines(self):
        self.assertEqual(hough_segments(None), [])
        self.assertEqual(hough_segments(np.empty((0, 4), dtype=np.int32)), [])
        self.assertEqual(hough_segments(np.empty((0, 1, 4), dtype=np.int32)), [])

    def test_paired_boundaries_recover_diagonal_street_center(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "diagonal.png"
            image = np.full((1000, 1200), 255, dtype=np.uint8)
            # Centerline y = -0.2x + 600, with two dark road boundaries.
            cv2.line(image, (0, 560), (1199, 320), 0, 4)
            cv2.line(image, (0, 640), (1199, 400), 0, 4)
            cv2.imwrite(str(path), image)
            geometry = StreetGeometry(path, 1200, 1000)
            axis = geometry.axis_for_labels(
                [
                    {
                        "source_x": 600,
                        "source_y": 480,
                        "ocr_confidence": 90,
                    }
                ],
                "horizontal",
            )
            self.assertEqual(axis["method"], "paired-road-boundaries")
            vertical = constant_axis("vertical", 900)
            x, y = intersect_axes(axis, vertical)
            self.assertAlmostEqual(x, 900, delta=3)
            self.assertAlmostEqual(y, 420, delta=5)


if __name__ == "__main__":
    unittest.main()
