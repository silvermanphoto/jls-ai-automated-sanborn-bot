#!/usr/bin/env python3
"""Re-anchoring the engine to the 2026-10-29 index raster (WGS 84 degrees)."""

import hashlib
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import sanborn_batch  # noqa: E402
import sanborn_index  # noqa: E402


DEGREE_TRANSFORM = [-84.43456444181028, 1.61958061642e-05, 0.0, 33.80721405737484, 0.0, -1.61958061642e-05]


class DegreeIndexRasterTests(unittest.TestCase):
    def test_degree_pixels_map_to_web_mercator_and_back(self):
        x, y = sanborn_index.pixel_to_map(3000, 3000, DEGREE_TRANSFORM, "EPSG:4326")
        lon = DEGREE_TRANSFORM[0] + 3000 * DEGREE_TRANSFORM[1]
        self.assertAlmostEqual(x, lon * 6378137.0 * 3.141592653589793 / 180.0, places=4)
        self.assertGreater(y, 3_990_000)
        self.assertLess(y, 4_010_000)
        back = sanborn_index.map_to_pixel(x, y, DEGREE_TRANSFORM, "EPSG:4326")
        self.assertAlmostEqual(back[0], 3000, places=6)
        self.assertAlmostEqual(back[1], 3000, places=6)

    def test_mercator_rasters_are_unchanged(self):
        transform = [1000, 2, 0, 2000, 0, -3]
        self.assertEqual(sanborn_index.pixel_to_map(10, 20, transform), (1020, 1940))
        self.assertEqual(sanborn_index.pixel_to_map(10, 20, transform, "EPSG:3857"), (1020, 1940))

    def test_other_crses_are_refused(self):
        with self.assertRaises(RuntimeError):
            sanborn_index.pixel_to_map(1, 1, DEGREE_TRANSFORM, "EPSG:4269")

    def test_raster_metadata_reads_wgs84_and_refuses_other_geographic(self):
        def gdal(wkt):
            payload = {"geoTransform": DEGREE_TRANSFORM, "size": [6494, 6582], "coordinateSystem": {"wkt": wkt}}
            return mock.Mock(stdout=json.dumps(payload))

        wgs84 = 'GEOGCRS["WGS 84",\n    DATUM["World Geodetic System 1984"],\n    ID["EPSG",4326]]'
        with mock.patch("sanborn_index.run", return_value=gdal(wgs84)):
            self.assertEqual(sanborn_index.raster_metadata(Path("x.tif"))["crs"], "EPSG:4326")
        nad83 = 'GEOGCRS["NAD83",\n    DATUM["North American Datum 1983"],\n    ID["EPSG",4269]]'
        with mock.patch("sanborn_index.run", return_value=gdal(nad83)):
            with self.assertRaises(RuntimeError):
                sanborn_index.raster_metadata(Path("x.tif"))


class IndexRecheckTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.raster = root / "index.tif"
        self.raster.write_bytes(b"old raster")
        old_digest = hashlib.sha256(b"old raster").hexdigest()
        self.index_json = root / "index" / "tile-location-seeds.json"
        self.index_json.parent.mkdir()
        self.index_json.write_text(
            json.dumps({"schema_version": 1, "index": {"path": str(self.raster), "sha256": old_digest}, "seeds": []}),
            encoding="utf-8",
        )
        overrides = self.index_json.parent / "tile-location-seeds-manual-overrides"
        overrides.mkdir()
        self.override_bytes = json.dumps(
            {
                "tile": 7,
                "seeds": [{"map_x": 1.0, "map_y": 2.0, "crs": "EPSG:3857", "suggested_max_distance": 90.0}],
                "history": [{"reviewer": "Joel", "note": "church corner", "confirmed_utc": "2026-09-26"}],
            }
        ).encode()
        (overrides / "tile-0007.json").write_bytes(self.override_bytes)
        self.database = root / "queue.sqlite3"
        with sanborn_batch.connect(self.database) as db:
            for tile, status, provenance in (
                (7, "review-ready", json.dumps({"index": {"sha256": old_digest}})),
                (8, "verified", json.dumps({"index": {"sha256": old_digest}})),
                (9, "queued", None),
            ):
                db.execute(
                    "INSERT INTO tiles(tile, status, target_seed_provenance_json, updated_utc) VALUES (?, ?, ?, 'x')",
                    (tile, status, provenance),
                )
            db.commit()

    def tearDown(self):
        self.temporary.cleanup()

    def test_unchanged_raster_is_refused(self):
        with self.assertRaisesRegex(RuntimeError, "unchanged"):
            sanborn_batch.index_recheck(self.index_json, self.database, stamp="T")

    def test_replaced_raster_sets_decisions_aside_without_losing_them(self):
        original_record = self.index_json.read_bytes()
        self.raster.write_bytes(b"new raster")
        sanborn_batch._SHA256_CACHE.clear()
        summary = sanborn_batch.index_recheck(self.index_json, self.database, stamp="T")
        self.assertEqual(summary["confirmed_locations"], 1)
        self.assertEqual(summary["queue_tiles"], 2)
        self.assertEqual(summary["verified_tiles"], 1)
        self.assertEqual(Path(summary["archived_seed_record"]).read_bytes(), original_record)
        self.assertEqual(self.index_json.read_bytes(), original_record)
        moved = Path(summary["recheck_overrides"]) / "tile-0007.json"
        self.assertEqual(moved.read_bytes(), self.override_bytes)
        self.assertFalse((self.index_json.parent / "tile-location-seeds-manual-overrides").exists())
        manifest = json.loads(Path(summary["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest["confirmed_locations"][0]["reviewer"], "Joel")
        self.assertEqual({item["tile"] for item in manifest["queue_tiles"]}, {7, 8})
        with sqlite3.connect(self.database) as db:
            events = db.execute(
                "SELECT tile FROM events WHERE event='index-recheck-required' ORDER BY tile"
            ).fetchall()
            statuses = dict(db.execute("SELECT tile, status FROM tiles").fetchall())
        self.assertEqual([row[0] for row in events], [7, 8])
        self.assertEqual(statuses, {7: "review-ready", 8: "verified", 9: "queued"})
        with self.assertRaisesRegex(RuntimeError, "already exists"):
            sanborn_batch.index_recheck(self.index_json, self.database, stamp="T")


if __name__ == "__main__":
    unittest.main()
