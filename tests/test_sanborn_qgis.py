#!/usr/bin/env python3

import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import sanborn_paper  # noqa: E402
import sanborn_qgis  # noqa: E402
from sanborn_review import REQUIRED_ARTIFACTS  # noqa: E402
from sanborn_qgis import (  # noqa: E402
    EXPECTED_CRS,
    GROUP_NAME,
    INDEX_LAYER_NAME,
    PROTECTED_PROJECT,
    VERIFICATION_METHOD,
    ManifestError,
    build_plan,
    execute_code_payload,
    generate_pyqgis_code,
    load_manifests,
    tile_number_from_name,
)


# What gdalinfo would report for a finished sheet; the test rasters are not real TIFFs.
FAKE_SHEET_FACTS = {
    "width": 100,
    "height": 80,
    "wkt": 'PROJCS["WGS 84 / Pseudo-Mercator",AUTHORITY["EPSG","3857"]]',
    "axis_mapping": [1, 2],
    "geotransform": [-9393000.0, 0.05, 0.0, 3996000.0, 0.0, -0.05],
    "bands": [{"type": "Byte", "color": color} for color in ("Red", "Green", "Blue", "Alpha")],
}


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def file_record(path: Path) -> dict:
    return {"path": str(path), "bytes": path.stat().st_size, "sha256": file_sha256(path)}


def write_manifest(folder: Path, tile: int, **changes) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    raster = folder / f"Sanborn 1911 -- Tile {tile}_georeferenced.tif"
    raster.write_bytes(f"test raster for tile {tile}".encode("utf-8"))
    raster_digest = file_sha256(raster)
    source = folder / f"source-{tile}.jp2"
    points = folder / f"points-{tile}.points"
    source.write_bytes(f"source-{tile}".encode("utf-8"))
    points.write_bytes(f"points-{tile}".encode("utf-8"))
    source_digest = file_sha256(source)
    points_digest = file_sha256(points)
    seed_x = -9_393_000.0 + tile
    seed_y = 3_996_000.0
    tolerance = 250.0
    index_raster = folder / "index-raster.tif"
    index_preview = folder / "index-preview.png"
    if not index_raster.exists():
        index_raster.write_bytes(b"shared index raster evidence")
    if not index_preview.exists():
        index_preview.write_bytes(b"shared index preview evidence")
    index_evidence = {
        **file_record(index_raster),
        "width": 1000,
        "height": 1000,
        "geotransform": [-9394000, 1, 0, 3997000, 0, -1],
        "crs": EXPECTED_CRS,
    }
    preview_evidence = {
        **file_record(index_preview),
        "width": 1000,
        "height": 1000,
    }
    seed_file = folder / f"seed-{tile}.json"
    seed_file.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "index": index_evidence,
                "preview": preview_evidence,
                "seeds": [],
            }
        ),
        encoding="utf-8",
    )
    target_seed = {
        "status": "selected",
        "tile": tile,
        "map_x": seed_x,
        "map_y": seed_y,
        "suggested_max_distance": tolerance,
        "quality": "high",
        "review_required": False,
        "seed": {
            "tile": tile,
            "map_x": seed_x,
            "map_y": seed_y,
            "suggested_max_distance": tolerance,
            "quality": "high",
            "ambiguous": False,
            "crs": EXPECTED_CRS,
        },
        "provenance": {
            **file_record(seed_file),
            "index": index_evidence,
        },
    }
    expected_bbox = [
        seed_x - tolerance,
        seed_y - tolerance,
        seed_x + tolerance,
        seed_y + tolerance,
    ]
    ledger = raster.with_suffix(".georef.json")
    ledger_record = {
        "schema_version": 1,
        "source": {
            "path": str(source),
            "sha256": source_digest,
        },
        "points": {
            "path": str(points),
            "sha256": points_digest,
        },
        "transformation": {
            "type": sanborn_qgis_similarity_type(),
            "fit_model": "similarity",
            "pipeline": "local-first-similarity-v3",
            "target_crs": EXPECTED_CRS,
            "safety_limits": {
                "expected_target_seed": [seed_x, seed_y],
                "expected_target_bbox": expected_bbox,
                "max_target_seed_distance": tolerance,
            },
            "diagnostics": {
                "target_location_check": {
                    "passed": True,
                    "target_seed_within_tolerance": True,
                    "all_target_controls_inside_expected_bbox": True,
                    "expected_target_seed": [seed_x, seed_y],
                    "expected_target_bbox": expected_bbox,
                }
            },
        },
        "output": {
            "path": str(raster),
            "bytes": raster.stat().st_size,
            "sha256": raster_digest,
            "bands": ["Red", "Green", "Blue", "Alpha"],
            "band_checksums": [101, 102, 103, 104],
            "alpha_max": 255,
            "compression": "DEFLATE",
            "predictor": 2,
        },
        "protected_project": {
            "path": str(PROTECTED_PROJECT),
            "mtime_ns_before": 123456789,
            "mtime_ns_after": 123456789,
            "unchanged_during_run": True,
        },
    }
    ledger.write_text(json.dumps(ledger_record), encoding="utf-8")
    review_dir = folder / f"review-{tile}"
    review_dir.mkdir(exist_ok=True)
    artifacts = {}
    for key in REQUIRED_ARTIFACTS:
        artifact = review_dir / f"{key}.dat"
        artifact.write_bytes(f"{tile}-{key}".encode("utf-8"))
        artifacts[key] = file_record(artifact)
    osm = folder / "shared-osm.sqlite3"
    kauffman = folder / "shared-kauffman.tif"
    renderer = folder / "shared-renderer.py"
    osm.write_bytes(b"shared osm")
    kauffman.write_bytes(b"shared Kauffman")
    renderer.write_bytes(b"shared renderer")
    approval_token = hashlib.sha256(f"approval-{tile}".encode()).hexdigest()
    artifact_hashes = {key: artifacts[key]["sha256"] for key in REQUIRED_ARTIFACTS}
    review_record = {
        "schema_version": 4,
        "approved": True,
        "approval_token": approval_token,
        "source": {**file_record(source), "width": 100, "height": 100},
        "points": {**file_record(points), "controls": []},
        "safety_limits": {"target_seed_context": target_seed},
        "artifacts": artifacts,
        "provenance": {
            "osm_database": file_record(osm),
            "kauffman_map": file_record(kauffman),
            "renderer_code": {"test_renderer": file_record(renderer)},
            "font": {"pillow_builtin": True},
        },
    }
    approval_note = "Hashed local OSM street and Kauffman overlays checked"
    approval_record = {
        "schema_version": 3,
        "approval_token": approval_token,
        "approved_by": "Test reviewer",
        "approved_utc": "2026-07-15T00:00:00+00:00",
        "geographic_verification": {
            "reference_method": "local-osm-and-kauffman-packet",
            "note": approval_note,
            "artifact_sha256": artifact_hashes,
        },
    }
    review_json = review_dir / "review.json"
    approval_json = review_dir / "approval.json"
    review_json.write_text(json.dumps(review_record), encoding="utf-8")
    approval_json.write_text(json.dumps(approval_record), encoding="utf-8")
    record = {
        "schema_version": 3,
        "tile": tile,
        "path": str(raster),
        "raster_sha256": raster_digest,
        "ledger_path": str(ledger),
        "ledger_sha256": file_sha256(ledger),
        "source_sha256": source_digest,
        "points_sha256": points_digest,
        "review_dir": str(review_dir),
        "review_sha256": file_sha256(review_json),
        "approval_sha256": file_sha256(approval_json),
        "group": GROUP_NAME,
        "sort_key": tile,
        "brightness": 0,
        "gamma": 1.0,
        "contrast": 0,
        "opacity": 1.0,
        "expanded": False,
        "save_project": False,
        "review_token": approval_token,
        "geographic_verification": {
            "reference_method": VERIFICATION_METHOD,
            "note": approval_note,
            "artifact_sha256": artifact_hashes,
        },
        "target_seed": target_seed,
    }
    record.update(changes)
    manifest = folder / f"tile-{tile:04d}.json"
    manifest.write_text(json.dumps(record), encoding="utf-8")
    return manifest


def sanborn_qgis_similarity_type() -> str:
    return "Similarity: rotation + uniform scale + shift, least squares over all measured points"


def rewrite_ledger(manifest: Path, mutate) -> None:
    record = json.loads(manifest.read_text(encoding="utf-8"))
    ledger = Path(record["ledger_path"])
    ledger_record = json.loads(ledger.read_text(encoding="utf-8"))
    mutate(ledger_record)
    ledger.write_text(json.dumps(ledger_record), encoding="utf-8")
    record["ledger_sha256"] = file_sha256(ledger)
    manifest.write_text(json.dumps(record), encoding="utf-8")


class FakeRasterLayer:
    def __init__(self, path: str, name: str, layer_id: str = "raster-1"):
        self._path = path
        self._name = name
        self._id = layer_id

    def source(self):
        return self._path

    def name(self):
        return self._name

    def id(self):
        return self._id


class FakeLayerNode:
    def __init__(self, layer, name: str | None = None, parent=None):
        self._layer = layer
        self._name = name if name is not None else layer.name()
        self._parent = parent

    def layer(self):
        return self._layer

    def name(self):
        return self._name

    def parent(self):
        return self._parent

    def layerId(self):
        return self._layer.id() if self._layer is not None else "unresolved"

    def clone(self):
        return FakeLayerNode(self._layer, self._name)

    def setExpanded(self, expanded):
        self._expanded = expanded

    def isExpanded(self):
        return getattr(self, "_expanded", True)


class FakeGroup:
    def __init__(self, children=None, parent=None, name=""):
        self._children = list(children or [])
        self._parent = parent
        self._name = name
        for child in self._children:
            child._parent = self

    def name(self):
        return self._name

    def children(self):
        return self._children

    def insertGroup(self, index, name):
        group = FakeGroup(name=name)
        self.insertChildNode(index, group)
        return group

    def insertLayer(self, index, layer):
        node = FakeLayerNode(layer)
        self.insertChildNode(index, node)
        return node

    def parent(self):
        return self._parent

    def removeChildNode(self, node):
        self._children.remove(node)
        node._parent = None

    def insertChildNode(self, index, node):
        self._children.insert(index, node)
        node._parent = self

    def takeChild(self, node):
        if node not in self._children:
            return False
        self.removeChildNode(node)
        return True

    def clone(self):
        return FakeGroup([child.clone() for child in self._children], name=self._name)

    def setExpanded(self, expanded):
        self._expanded = expanded

    def isExpanded(self):
        return getattr(self, "_expanded", False)


class FakeBridge:
    def __init__(self, enabled=True):
        self.enabled = enabled
        self.states = []

    def isEnabled(self):
        return self.enabled

    def setEnabled(self, enabled):
        self.enabled = enabled
        self.states.append(enabled)


class FakeRoot(FakeGroup):
    def findLayers(self):
        found = []

        def visit(group):
            for child in group.children():
                if isinstance(child, FakeLayerNode):
                    found.append(child)
                elif isinstance(child, FakeGroup):
                    visit(child)

        visit(self)
        return found


def generated_helper_namespace():
    core = types.ModuleType("qgis.core")
    core.Qgis = type(
        "FakeQgis",
        (),
        {"RasterColorInterpretation": type("RasterColorInterpretation", (), {"AlphaBand": 6})},
    )
    core.QgsLayerTreeGroup = FakeGroup
    core.QgsLayerTreeLayer = FakeLayerNode
    core.QgsProject = type("FakeProjectClass", (), {})
    core.QgsRasterLayer = FakeRasterLayer
    core.QgsMultiBandColorRenderer = type("FakeMultiBandRenderer", (), {})
    core.QgsContrastEnhancement = type("FakeContrastEnhancement", (), {"NoEnhancement": 0})
    core.QgsDataProvider = type(
        "FakeDataProvider", (), {"ProviderOptions": type("ProviderOptions", (), {})}
    )
    core.QgsRectangle = type("FakeRectangle", (), {"__init__": lambda self, *args: None})
    qgis = types.ModuleType("qgis")
    qgis.core = core
    namespace = {"PLAN": {}}
    definitions = sanborn_qgis._PYQGIS_BODY.split("SANBORN_QGIS_RESULT =", 1)[0]
    with mock.patch.dict(sys.modules, {"qgis": qgis, "qgis.core": core}):
        exec(definitions, namespace)
    return namespace



class FakePoint:
    def __init__(self, x, y):
        self._x, self._y = x, y

    def x(self):
        return self._x

    def y(self):
        return self._y


class FakeExtent:
    def __init__(self, x0=-9393000.0, y0=3995996.0, x1=-9392995.0, y1=3996000.0):
        self.box = (x0, y0, x1, y1)

    def xMinimum(self):
        return self.box[0]

    def yMinimum(self):
        return self.box[1]

    def xMaximum(self):
        return self.box[2]

    def yMaximum(self):
        return self.box[3]

    def width(self):
        return self.box[2] - self.box[0]

    def height(self):
        return self.box[3] - self.box[1]

    def center(self):
        return FakePoint((self.box[0] + self.box[2]) / 2, (self.box[1] + self.box[3]) / 2)


class FakeBlock:
    def __init__(self, valid):
        self._valid = valid

    def isValid(self):
        return self._valid


class FakeProvider:
    def __init__(self, layer):
        self.layer = layer

    def colorInterpretation(self, band):
        return 6 if band == 4 else band

    def xSize(self):
        return 100

    def ySize(self):
        return 80

    def block(self, band, rectangle, width, height):
        return FakeBlock(self.layer.source() not in LiveRaster.unreadable)


class FakeRenderer:
    def __init__(self, opacity=1.0, alpha=4):
        self._opacity, self._alpha = opacity, alpha

    def opacity(self):
        return self._opacity

    def alphaBand(self):
        return self._alpha

    def setAlphaBand(self, band):
        self._alpha = band

    def setOpacity(self, opacity):
        self._opacity = opacity

    def clone(self):
        return FakeRenderer(self._opacity, self._alpha)


class FakeBrightness:
    def __init__(self):
        self.values = [0, 1.0, 0]

    def brightness(self):
        return self.values[0]

    def gamma(self):
        return self.values[1]

    def contrast(self):
        return self.values[2]

    def setBrightness(self, value):
        self.values[0] = value

    def setGamma(self, value):
        self.values[1] = value

    def setContrast(self, value):
        self.values[2] = value


class LiveRaster(FakeRasterLayer):
    """A raster layer with enough of QgsRasterLayer for the live preflight and switch code."""

    unreadable = set()
    unswitchable = set()
    counter = 0

    def __init__(self, path, name, provider="gdal", layer_id=None):
        LiveRaster.counter += 1
        super().__init__(path, name, layer_id or f"live-{LiveRaster.counter}")
        self._provider_type = provider
        self._valid = True
        self._renderer = FakeRenderer()
        self._brightness = FakeBrightness()
        self.data_source_calls = []
        self.reloaded = False

    def isValid(self):
        return self._valid

    def crs(self):
        return types.SimpleNamespace(authid=lambda: "EPSG:3857")

    def bandCount(self):
        return 4

    def dataProvider(self):
        return FakeProvider(self)

    def renderer(self):
        return self._renderer

    def setRenderer(self, renderer):
        self._renderer = renderer

    def brightnessFilter(self):
        return self._brightness

    def hueSaturationFilter(self):
        return types.SimpleNamespace(invertColors=lambda: False)

    def extent(self):
        return FakeExtent()

    def reload(self):
        self.reloaded = True

    def providerType(self):
        return self._provider_type

    def setName(self, name):
        self._name = name

    def triggerRepaint(self):
        pass

    def setDataSource(self, source, name, provider, options):
        self.data_source_calls.append(source)
        self._path, self._name, self._provider_type = source, name, provider
        self._valid = source not in LiveRaster.unswitchable


class FakeMultiBandRenderer(FakeRenderer):
    def __init__(self, provider=None, red=1, green=2, blue=3, opacity=1.0, alpha=-1):
        super().__init__(opacity, alpha)
        self.bands = (red, green, blue)

    def setRedContrastEnhancement(self, value):
        assert value is None

    setGreenContrastEnhancement = setBlueContrastEnhancement = setRedContrastEnhancement

    def redBand(self):
        return self.bands[0]

    def greenBand(self):
        return self.bands[1]

    def blueBand(self):
        return self.bands[2]

    def redContrastEnhancement(self):
        return None

    greenContrastEnhancement = blueContrastEnhancement = redContrastEnhancement

    def clone(self):
        return FakeMultiBandRenderer(None, *self.bands, self._opacity, self._alpha)


class LiveRoot(FakeRoot):
    def findGroups(self, recursive=False):
        found = []

        def visit(group):
            for child in group.children():
                if isinstance(child, FakeGroup):
                    found.append(child)
                    visit(child)

        visit(self)
        return found


class LiveProject:
    """Enough of QgsProject for prepare_sanborn_layers to run end to end."""

    def __init__(self, filename, root, layers, dirty=False):
        self._filename, self._root, self._dirty = filename, root, dirty
        self.layers = {layer.id(): layer for layer in layers}
        self.bridge = FakeBridge()
        self.added = []

    def fileName(self):
        return self._filename

    def crs(self):
        return types.SimpleNamespace(authid=lambda: "EPSG:3857")

    def isDirty(self):
        return self._dirty

    def layerTreeRoot(self):
        return self._root

    def mapLayers(self):
        return dict(self.layers)

    def addMapLayer(self, layer, add_to_tree=True):
        self.layers[layer.id()] = layer
        self.added.append(layer.id())
        return layer

    def removeMapLayer(self, layer_id):
        self.layers.pop(layer_id)

    def layerTreeRegistryBridge(self):
        return self.bridge


def live_helper_namespace():
    helpers = generated_helper_namespace()
    helpers["QgsRasterLayer"] = LiveRaster
    helpers["PLAN"]["expected_raster_crs"] = EXPECTED_CRS
    LiveRaster.unreadable = set()
    LiveRaster.unswitchable = set()
    return helpers


class SanbornQgisPlanTests(unittest.TestCase):
    def setUp(self):
        sanborn_qgis._SHA256_CACHE.clear()
        # Never read Joel's real baked sheets; each test builds its own.
        self.baked_folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.baked_folder.cleanup)
        baked_patch = mock.patch.object(
            sanborn_qgis, "BAKED_SHEET_FOLDER", Path(self.baked_folder.name)
        )
        baked_patch.start()
        self.addCleanup(baked_patch.stop)

        def read_approval(review_dir, **kwargs):
            folder = Path(review_dir)
            return (
                json.loads((folder / "review.json").read_text(encoding="utf-8")),
                json.loads((folder / "approval.json").read_text(encoding="utf-8")),
            )

        self.approval_patch = mock.patch.object(
            sanborn_qgis, "require_approval", side_effect=read_approval
        )
        self.approval_patch.start()
        self.facts_patch = mock.patch.object(
            sanborn_paper, "read_raster_facts", return_value=FAKE_SHEET_FACTS
        )
        self.facts_patch.start()
        self.paper_patch = mock.patch.object(sanborn_paper, "measure_paper", return_value=(178, 178, 178))
        self.paper_patch.start()
        self.strength_patch = mock.patch.object(sanborn_paper, "measure_strength", return_value=1.0)
        self.strength_patch.start()
        self.addCleanup(self.strength_patch.stop)
        self.background_patch = mock.patch.object(sanborn_paper, "measure_background", return_value=None)
        self.background_patch.start()
        self.addCleanup(self.background_patch.stop)

    def tearDown(self):
        self.paper_patch.stop()
        self.facts_patch.stop()
        self.approval_patch.stop()

    def test_name_parser_ignores_1911_year(self):
        self.assertEqual(tile_number_from_name("Sanborn 1911 -- Tile 196_georeferenced"), 196)
        self.assertEqual(tile_number_from_name("1911 Sanborn 485 Shmuel"), 485)
        self.assertIsNone(tile_number_from_name("1911 Sanborn Index Orthorectified"))

    def test_hash_cache_deduplicates_shared_files_and_rehashes_after_change(self):
        with tempfile.TemporaryDirectory() as temp:
            shared = Path(temp) / "shared-reference.tif"
            shared.write_bytes(b"first shared bytes")
            sanborn_qgis._SHA256_CACHE.clear()
            real_constructor = hashlib.sha256
            with mock.patch.object(
                sanborn_qgis.hashlib, "sha256", wraps=real_constructor
            ) as constructor:
                first = sanborn_qgis.sha256(shared)
                self.assertEqual(sanborn_qgis.sha256(shared), first)
                self.assertEqual(constructor.call_count, 1)
                shared.write_bytes(b"different shared bytes")
                second = sanborn_qgis.sha256(shared)
                self.assertNotEqual(second, first)
                self.assertEqual(constructor.call_count, 2)

    def test_live_hash_cache_rejects_conflicting_digest_for_one_canonical_path(self):
        with tempfile.TemporaryDirectory() as temp:
            shared = Path(temp) / "shared-evidence.dat"
            shared.write_bytes(b"one canonical file")
            digest = file_sha256(shared)
            namespace = generated_helper_namespace()
            item = {
                "path": str(shared),
                "raster_sha256": digest,
                "placed_path": str(shared),
                "placed_sha256": digest,
                "ledger_path": str(shared),
                "ledger_sha256": "0" * 64,
                "source_path": str(shared),
                "source_sha256": digest,
                "points_path": str(shared),
                "points_sha256": digest,
                "review_path": str(shared),
                "review_sha256": digest,
                "approval_path": str(shared),
                "approval_sha256": digest,
                "review_artifacts": [],
                "additional_evidence": [],
            }
            with self.assertRaisesRegex(RuntimeError, "SHA-256 changed"):
                namespace["_sanborn_verify_file_hashes"](item)

    def test_many_manifests_are_sorted_numerically(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            paths = [write_manifest(folder, 236), write_manifest(folder, 154)]
            records = load_manifests(paths)
            self.assertEqual([record["tile"] for record in records], [154, 236])

            plan = build_plan(paths)
            self.assertEqual(plan["protected_project"], str(PROTECTED_PROJECT))
            self.assertEqual(plan["expected_project_crs"], EXPECTED_CRS)
            self.assertEqual(plan["expected_raster_crs"], EXPECTED_CRS)
            self.assertEqual(plan["index_layer"], INDEX_LAYER_NAME)
            self.assertEqual(plan["group"], GROUP_NAME)
            self.assertEqual(plan["style"]["alpha_band"], 4)
            self.assertEqual([item["tile"] for item in plan["tiles"]], [154, 236])
            self.assertEqual(
                plan["tiles"][0]["raster_sha256"],
                file_sha256(Path(plan["tiles"][0]["path"])),
            )
            self.assertEqual(
                plan["tiles"][0]["ledger_sha256"],
                file_sha256(Path(plan["tiles"][0]["ledger_path"])),
            )
            self.assertFalse(plan["save_project"])

    def test_duplicate_tile_is_rejected(self):
        with tempfile.TemporaryDirectory() as first, tempfile.TemporaryDirectory() as second:
            paths = [write_manifest(Path(first), 154), write_manifest(Path(second), 154)]
            with self.assertRaises(ManifestError):
                load_manifests(paths)

    def test_manifest_must_preserve_rendering_and_no_save_contract(self):
        cases = (
            {"brightness": "invalid"},
            {"gamma": float("nan")},
            {"contrast": False},
            {"opacity": None},
            {"expanded": True},
            {"save_project": True},
            {"group": "Wrong group"},
            {"schema_version": 2},
        )
        for changes in cases:
            with self.subTest(changes=changes), tempfile.TemporaryDirectory() as temp:
                manifest = write_manifest(Path(temp), 154, **changes)
                with self.assertRaises(ManifestError):
                    build_plan([manifest])

    def test_completed_style_and_renderer_are_history_and_import_uses_current_style(self):
        with tempfile.TemporaryDirectory() as temp:
            path = write_manifest(Path(temp), 154, brightness=50, gamma=1.2, contrast=20)
            record = json.loads(path.read_text())
            review = json.loads((Path(record["review_dir"]) / "review.json").read_text())
            renderer = Path(next(iter(review["provenance"]["renderer_code"].values()))["path"])
            renderer.write_bytes(b"upgraded renderer")
            plan = build_plan([path])
            self.assertEqual(plan["style"], sanborn_qgis.STYLE)
            self.assertEqual(plan["tiles"][0]["recorded_style"]["brightness"], 50)
            self.assertNotIn(str(renderer), [item["path"] for item in plan["tiles"][0]["additional_evidence"]])

    def test_superseded_results_are_archivable_but_not_importable(self):
        for tile in (486, 487, 493, 494):
            with self.subTest(tile=tile), tempfile.TemporaryDirectory() as temp:
                path = write_manifest(Path(temp), tile)
                self.assertEqual(sanborn_qgis.load_manifest(path, for_import=False)["tile"], tile)
                with self.assertRaisesRegex(ManifestError, "superseded"):
                    build_plan([path])

    def test_raster_and_ledger_files_are_hash_verified(self):
        with tempfile.TemporaryDirectory() as temp:
            manifest = write_manifest(Path(temp), 154)
            record = json.loads(manifest.read_text(encoding="utf-8"))
            Path(record["path"]).write_bytes(b"substituted raster")
            with self.assertRaisesRegex(ManifestError, "raster SHA-256"):
                build_plan([manifest])

        with tempfile.TemporaryDirectory() as temp:
            manifest = write_manifest(Path(temp), 154)
            record = json.loads(manifest.read_text(encoding="utf-8"))
            with Path(record["ledger_path"]).open("ab") as handle:
                handle.write(b"tampered")
            with self.assertRaisesRegex(ManifestError, "ledger SHA-256"):
                build_plan([manifest])

    def test_every_authorization_input_is_live_hash_verified(self):
        selectors = {
            "source": lambda manifest, review: Path(
                json.loads(Path(manifest["ledger_path"]).read_text())["source"]["path"]
            ),
            "points": lambda manifest, review: Path(
                json.loads(Path(manifest["ledger_path"]).read_text())["points"]["path"]
            ),
            "review": lambda manifest, review: Path(manifest["review_dir"]) / "review.json",
            "approval": lambda manifest, review: Path(manifest["review_dir"]) / "approval.json",
            "artifact": lambda manifest, review: Path(
                review["artifacts"][REQUIRED_ARTIFACTS[0]]["path"]
            ),
            "OSM database": lambda manifest, review: Path(
                review["provenance"]["osm_database"]["path"]
            ),
            "Kauffman map": lambda manifest, review: Path(
                review["provenance"]["kauffman_map"]["path"]
            ),
            "seed record": lambda manifest, review: Path(
                manifest["target_seed"]["provenance"]["path"]
            ),
            "seed index raster": lambda manifest, review: Path(
                manifest["target_seed"]["provenance"]["index"]["path"]
            ),
            "seed index preview": lambda manifest, review: Path(
                json.loads(
                    Path(manifest["target_seed"]["provenance"]["path"]).read_text()
                )["preview"]["path"]
            ),
        }
        for label, select in selectors.items():
            with self.subTest(label=label), tempfile.TemporaryDirectory() as temp:
                path = write_manifest(Path(temp), 154)
                manifest = json.loads(path.read_text(encoding="utf-8"))
                review = json.loads(
                    (Path(manifest["review_dir"]) / "review.json").read_text(encoding="utf-8")
                )
                target = select(manifest, review)
                with target.open("ab") as handle:
                    handle.write(b"tampered")
                sanborn_qgis._SHA256_CACHE.clear()
                with self.assertRaises(ManifestError):
                    build_plan([path])

    def test_manifest_hashes_must_be_lowercase_sha256_and_match_ledger_provenance(self):
        cases = (
            {"raster_sha256": "not-a-digest"},
            {"ledger_sha256": "A" * 64},
            {"source_sha256": "0" * 64},
            {"points_sha256": "f" * 64},
        )
        for changes in cases:
            with self.subTest(changes=changes), tempfile.TemporaryDirectory() as temp:
                manifest = write_manifest(Path(temp), 154, **changes)
                with self.assertRaises(ManifestError):
                    build_plan([manifest])

    def test_ledger_content_is_validated_even_when_ledger_hash_is_current(self):
        cases = (
            lambda ledger: ledger["output"].update(sha256="0" * 64),
            lambda ledger: ledger["output"].update(bands=["Red", "Green", "Blue"]),
            lambda ledger: ledger["transformation"].update(target_crs="EPSG:4326"),
            lambda ledger: ledger["protected_project"].update(unchanged_during_run=False),
            lambda ledger: ledger["protected_project"].update(
                path="/tmp/not-the-protected-project.qgz"
            ),
        )
        for mutate in cases:
            with self.subTest(mutate=mutate), tempfile.TemporaryDirectory() as temp:
                manifest = write_manifest(Path(temp), 154)
                rewrite_ledger(manifest, mutate)
                with self.assertRaises(ManifestError):
                    build_plan([manifest])

    def test_only_exact_local_osm_and_kauffman_verification_is_accepted(self):
        rejected = (
            "local-osm",
            "local-kauffman",
            "qgis-osm-and-kauffman",
            "local-osm-and-kauffman-packet",
        )
        for method in rejected:
            with self.subTest(method=method), tempfile.TemporaryDirectory() as temp:
                manifest = write_manifest(
                    Path(temp),
                    154,
                    geographic_verification={
                        "reference_method": method,
                        "note": "A note alone is not enough.",
                        "artifact_sha256": {"overlay": "1" * 64},
                    },
                )
                with self.assertRaisesRegex(ManifestError, "must be exactly"):
                    build_plan([manifest])

    def test_filename_tile_must_match_manifest_tile(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            manifest = write_manifest(folder, 154)
            record = json.loads(manifest.read_text(encoding="utf-8"))
            wrong = folder / "Sanborn 1911 -- Tile 155_georeferenced.tif"
            wrong.write_bytes(b"wrong tile")
            record["path"] = str(wrong)
            manifest.write_text(json.dumps(record), encoding="utf-8")
            with self.assertRaises(ManifestError):
                build_plan([manifest])

    def test_generated_code_compiles_and_contains_live_safety_gates(self):
        with tempfile.TemporaryDirectory() as temp:
            manifest = write_manifest(Path(temp), 154)
            plan = build_plan([manifest])
            code = generate_pyqgis_code(plan)
            compile(code, "<generated-sanborn-pyqgis>", "exec")

            required_fragments = (
                "QgsProject.instance()",
                "_sanborn_sha256(path)",
                "_sanborn_verify_file_hashes(item)",
                "_sanborn_preflight_project_tiles(project, root, incoming, targets)",
                "_sanborn_source_filename_tile(layer)",
                "node.name()",
                "project.fileName()",
                "project.crs().authid()",
                "QgsRasterLayer(placed, item[\"layer_name\"] + \" verification probe\", \"gdal\")",
                "_sanborn_replace_source(layer, item[\"placed_path\"])",
                "def tile_number_from_name(name):",
                "Qgis.RasterColorInterpretation.AlphaBand",
                "project.addMapLayer(layer, False)",
                "brightness.setBrightness",
                "brightness.setGamma",
                "brightness.setContrast",
                "renderer.setOpacity",
                "renderer.setAlphaBand",
                "group.takeChild(node)",
                "group.insertChildNode(position, node)",
                "bridge.setEnabled(bridge_enabled)",
                "group.setExpanded(True)",
                "node.setExpanded(False)",
                "_sanborn_restore_after_failure(project, root, rollback)",
                "project.removeMapLayer(layer_id)",
                "os.stat(protected_project).st_mtime_ns",
            )
            for fragment in required_fragments:
                self.assertIn(fragment, code)
            self.assertNotIn("reorderGroupLayers", code)
            self.assertNotIn("QgsProject.write", code)
            self.assertNotIn("project.write(", code)
            self.assertNotIn("saveProject(", code)

            prepare = code.split("def prepare_sanborn_layers():", 1)[1]
            first_mutation = prepare.index("_sanborn_position_group(")
            hash_gate = "_sanborn_verify_file_hashes(item)"
            self.assertEqual(prepare.count(hash_gate), 2)
            first_hash_gate = prepare.index(hash_gate)
            second_hash_gate = prepare.index(hash_gate, first_hash_gate + 1)
            self.assertLess(first_hash_gate, first_mutation)
            self.assertGreater(second_hash_gate, prepare.index("# Postconditions:"))
            self.assertGreater(second_hash_gate, first_mutation)
            self.assertLess(
                prepare.index("_sanborn_preflight_project_tiles(project, root, incoming, targets)"),
                first_mutation,
            )
            self.assertNotIn("clean.vrt", code)
            self.assertNotIn("GDAL_VRT", code)

    def test_generated_code_contains_whole_project_identity_and_rollback_gates(self):
        with tempfile.TemporaryDirectory() as temp:
            code = generate_pyqgis_code(build_plan([write_manifest(Path(temp), 154)]))
            required_messages = (
                "points to a different raster",
                "displays tile {} but its source filename",
                '"is tile {}".format(',
                "could not remove newly registered layer",
                "could not restore the original Sanborn group",
                "rollback was incomplete",
            )
            for message in required_messages:
                self.assertIn(message, code)

    def test_live_preflight_rejects_same_tile_different_path_anywhere_in_project(self):
        helpers = generated_helper_namespace()
        conflicting = FakeRasterLayer(
            "/tmp/archive/Sanborn 1911 -- Tile 154_georeferenced.tif",
            "Sanborn 1911 -- Tile 154_georeferenced",
        )
        root = FakeRoot([FakeLayerNode(conflicting)])
        project = type(
            "FakeProject",
            (),
            {"mapLayers": lambda self: {conflicting.id(): conflicting}},
        )()
        incoming = {
            154: {"placed_path": "/tmp/current/Sanborn 1911 -- Tile 154_georeferenced.tif"}
        }
        with self.assertRaisesRegex(RuntimeError, "points to a different raster"):
            helpers["_sanborn_preflight_project_tiles"](project, root, incoming)

    def test_live_group_preflight_matches_displayed_and_source_filename_tiles(self):
        helpers = generated_helper_namespace()
        wrong_source = FakeRasterLayer(
            "/tmp/Sanborn 1911 -- Tile 236_georeferenced.tif",
            "Sanborn 1911 -- Tile 154_georeferenced",
        )
        group = FakeGroup(
            [FakeLayerNode(wrong_source, "Sanborn 1911 -- Tile 154_georeferenced")]
        )
        with self.assertRaisesRegex(RuntimeError, "displays tile 154.*source filename is tile 236"):
            helpers["_sanborn_check_group_contents"](group, {})

    def _preserved_pair_fixture(self, folder):
        full = folder / "Sanborn 1911 -- Tile 486_georeferenced_v4 1958 topo fit.tif"
        alpha = full.with_name(full.stem + " alpha" + full.suffix)
        full.write_bytes(b"corrected full sheet")
        alpha.write_bytes(b"corrected alpha sheet")
        decision = folder / "preserve-pair.json"
        decision.write_text(json.dumps({"schema_version": 1,
            "purpose": "preserve-existing-full-alpha-pair", "tile": 486,
            "approved_by": "Joel", "note": "Retain both previously corrected variants.",
            "variants": [{"role": role, "path": str(path.resolve()), "sha256": file_sha256(path)}
                         for role, path in (("full", full), ("alpha", alpha))]}))
        layers = [FakeRasterLayer(str(path.resolve()), "Sanborn 1911 - tile 486 (" + role + ")", layer_id=role)
                  for role, path in (("full", full), ("alpha", alpha))]
        group = FakeGroup([FakeLayerNode(layer) for layer in layers])
        helpers = generated_helper_namespace()
        helpers["PLAN"]["preserved_existing_variants"] = [sanborn_qgis.load_preserved_variant_pair(decision)]
        return decision, layers, group, helpers

    def test_explicit_existing_pair_survives_unrelated_import_and_stable_sort(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            decision, layers, group, helpers = self._preserved_pair_fixture(folder)
            manifest = write_manifest(folder, 495)
            plan = build_plan([manifest], preserve_existing_variants=decision)
            self.assertEqual(plan["preserved_existing_variants"][0]["tile"], 486)
            incoming = {495: plan["tiles"][0]}
            helpers["_sanborn_check_group_contents"](group, incoming)
            project = types.SimpleNamespace(mapLayers=lambda: {layer.id(): layer for layer in layers})
            helpers["_sanborn_preflight_project_tiles"](project, FakeRoot([group]), incoming)
            # Exercise the same post-insertion checks and ordering used by live
            # import, preserving both existing objects and their relative order.
            added = FakeRasterLayer(incoming[495]["placed_path"], "Sanborn 1911 - tile 495", "new-495")
            group.insertChildNode(0, FakeLayerNode(added))
            earlier = FakeRasterLayer("/tmp/Tile 236.tif", "Sanborn 1911 - tile 236", "earlier-236")
            group.insertChildNode(0, FakeLayerNode(earlier))
            bridge = FakeBridge()
            project.layerTreeRegistryBridge = lambda: bridge
            project.mapLayers = lambda: {layer.id(): layer for layer in [*layers, added, earlier]}
            original_nodes = list(group.children())
            self.assertEqual(helpers["_sanborn_numeric_order"](project, group), [236, 486, 486, 495])
            self.assertEqual(set(group.children()), set(original_nodes))
            self.assertEqual(bridge.states, [False, True])
            helpers["_sanborn_check_group_contents"](group, incoming)
            self.assertEqual([node.layer() for node in group.children()][1:3], layers)
            self.assertEqual(sum(node.layerId() == "new-495" for node in group.children()), 1)

    def test_numeric_order_restores_bridge_and_nodes_on_insert_failure(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                helpers = generated_helper_namespace()
                layers = [FakeRasterLayer(f"/tmp/Tile {tile}.tif", f"Tile {tile}", str(tile))
                          for tile in (495, 236)]
                group = FakeGroup([FakeLayerNode(layer) for layer in layers])
                original = list(group.children())
                bridge = FakeBridge(enabled)
                registry = {layer.id(): layer for layer in layers}
                project = types.SimpleNamespace(mapLayers=lambda: registry,
                                                layerTreeRegistryBridge=lambda: bridge)
                insert = group.insertChildNode
                def failing_insert(position, node):
                    self.assertFalse(bridge.isEnabled())
                    if position == 0:
                        raise RuntimeError("insertion failed")
                    insert(position, node)
                group.insertChildNode = failing_insert
                with self.assertRaisesRegex(RuntimeError, "insertion failed"):
                    helpers["_sanborn_numeric_order"](project, group)
                self.assertEqual(group.children(), original)
                self.assertEqual(bridge.isEnabled(), enabled)
                self.assertEqual(set(registry), {"495", "236"})

    def test_numeric_order_rejects_registry_change_and_restores_bridge(self):
        helpers = generated_helper_namespace()
        layers = [FakeRasterLayer(f"/tmp/Tile {tile}.tif", f"Tile {tile}", str(tile))
                  for tile in (495, 236)]
        group = FakeGroup([FakeLayerNode(layer) for layer in layers])
        bridge = FakeBridge()
        registry = {layer.id(): layer for layer in layers}
        project = types.SimpleNamespace(mapLayers=lambda: registry,
                                        layerTreeRegistryBridge=lambda: bridge)
        take = group.takeChild
        def corrupting_take(node):
            self.assertFalse(bridge.isEnabled())
            registry.pop(node.layerId())
            return take(node)
        group.takeChild = corrupting_take
        with self.assertRaisesRegex(RuntimeError, "layer registry changed"):
            helpers["_sanborn_numeric_order"](project, group)
        self.assertTrue(bridge.isEnabled())

    def _quadrant_helpers(self):
        helpers = generated_helper_namespace()
        with tempfile.TemporaryDirectory() as temp:
            plan = build_plan([write_manifest(Path(temp), 154)])
        helpers["PLAN"]["subfolders"] = plan["subfolders"]
        return helpers

    @staticmethod
    def _sheet(tile, layer_id=None):
        layer = FakeRasterLayer(f"/tmp/Sanborn 1911 -- Tile {tile}_georeferenced.tif",
                                f"Sanborn 1911 - Tile {tile}", layer_id or f"tile-{tile}")
        return FakeLayerNode(layer)

    @unittest.skipUnless(
        PROTECTED_PROJECT.exists(),
        "needs Joel's QGIS master project at its fixed path on his Mac",
    )
    def test_master_project_is_the_file_joel_resaved_on_2026_09_28(self):
        import sanborn_batch
        self.assertEqual(PROTECTED_PROJECT.name, "JLS Master Map File with 1911 Sanborns.qgz")
        self.assertEqual(sanborn_batch.PROTECTED_PROJECT, PROTECTED_PROJECT)
        collection = sanborn_qgis.COLLECTION
        self.assertTrue(collection.names_protected_project(PROTECTED_PROJECT))
        # Ledgers written before the rename name the former file as history.
        self.assertTrue(collection.names_protected_project(
            PROTECTED_PROJECT.with_name("JLS Master Map File.qgz")))
        self.assertFalse(collection.names_protected_project(
            PROTECTED_PROJECT.with_name("Some Other Project.qgz")))

    def test_quadrant_subfolder_is_chosen_by_printed_tile_number(self):
        helpers = self._quadrant_helpers()
        self.assertEqual([folder["name"] for folder in helpers["PLAN"]["subfolders"]],
                         ["NORTHWEST ATL", "NORTHEAST ATL", "SOUTHWEST ATL", "SOUTHEAST ATL"])
        expected = {1: "NORTHWEST ATL", 90: "NORTHWEST ATL", 99: "NORTHWEST ATL",
                    100: "NORTHEAST ATL", 151: "NORTHEAST ATL", 252: "NORTHEAST ATL",
                    299: "NORTHEAST ATL", 300: "SOUTHWEST ATL", 301: "SOUTHWEST ATL",
                    325: "SOUTHWEST ATL", 399: "SOUTHWEST ATL", 400: "SOUTHEAST ATL",
                    486: "SOUTHEAST ATL", 505: "SOUTHEAST ATL"}
        for tile, folder in expected.items():
            with self.subTest(tile=tile):
                self.assertEqual(helpers["_sanborn_subfolder_name"](tile), folder)
                self.assertEqual(sanborn_qgis.COLLECTION.subfolder_for(tile), folder)

    def test_sheet_is_placed_into_its_existing_quadrant_folder(self):
        helpers = self._quadrant_helpers()
        northeast = FakeGroup([self._sheet(236)], name="NORTHEAST ATL")
        southeast = FakeGroup([self._sheet(486)], name="SOUTHEAST ATL")
        group = FakeGroup([northeast, southeast], name=GROUP_NAME)
        root = FakeRoot([group])
        incoming = self._sheet(495).layer()
        container = helpers["_sanborn_sheet_container"](group, 495)
        self.assertIs(container, southeast)
        node = helpers["_sanborn_ensure_single_group_node"](root, container, incoming)
        self.assertIs(node.parent(), southeast)
        self.assertEqual(group.children(), [northeast, southeast])
        helpers["_sanborn_check_group_contents"](group, {495: {"path": incoming.source()}})

    def test_missing_quadrant_folders_are_created_in_fixed_order(self):
        helpers = self._quadrant_helpers()
        group = FakeGroup(name=GROUP_NAME)
        for tile in (486, 12, 310, 236):
            container = helpers["_sanborn_sheet_container"](group, tile)
            container.insertChildNode(0, self._sheet(tile))
        # The finished master's order, top to bottom (check_master.py).
        self.assertEqual([folder.name() for folder in group.children()],
                         ["NORTHWEST ATL", "NORTHEAST ATL", "SOUTHWEST ATL", "SOUTHEAST ATL"])
        self.assertIs(helpers["_sanborn_sheet_container"](group, 20), group.children()[0])
        self.assertEqual(len(group.children()), 4)
        helpers["_sanborn_check_group_contents"](group, {})

    def test_sheets_are_ordered_numerically_within_each_quadrant_folder(self):
        helpers = self._quadrant_helpers()
        northeast = FakeGroup([self._sheet(tile) for tile in (252, 151, 236)], name="NORTHEAST ATL")
        northwest = FakeGroup([self._sheet(tile) for tile in (90, 4)], name="NORTHWEST ATL")
        southeast = FakeGroup([self._sheet(tile) for tile in (505, 486, 495)], name="SOUTHEAST ATL")
        group = FakeGroup([northwest, northeast, southeast], name=GROUP_NAME)
        layers = [node.layer() for folder in group.children() for node in folder.children()]
        bridge = FakeBridge()
        project = types.SimpleNamespace(mapLayers=lambda: {layer.id(): layer for layer in layers},
                                        layerTreeRegistryBridge=lambda: bridge)
        order = helpers["_sanborn_numeric_order"](project, group)
        self.assertEqual(order, [4, 90, 151, 236, 252, 486, 495, 505])
        self.assertEqual(helpers["_sanborn_folder_order"](group), [
            ("NORTHWEST ATL", [4, 90]),
            ("NORTHEAST ATL", [151, 236, 252]),
            ("SOUTHEAST ATL", [486, 495, 505]),
        ])
        self.assertEqual(group.children(), [northwest, northeast, southeast])
        self.assertTrue(bridge.isEnabled())

    def test_every_sheet_legend_in_every_quadrant_folder_is_collapsed(self):
        helpers = self._quadrant_helpers()
        northeast = FakeGroup([self._sheet(151), self._sheet(236)], name="NORTHEAST ATL")
        southwest = FakeGroup([self._sheet(301)], name="SOUTHWEST ATL")
        group = FakeGroup([northeast, southwest], name=GROUP_NAME)
        sheets = helpers["_sanborn_sheet_nodes"](group)
        self.assertEqual({node.layerId() for node in sheets}, {"tile-151", "tile-236", "tile-301"})
        with tempfile.TemporaryDirectory() as temp:
            code = generate_pyqgis_code(build_plan([write_manifest(Path(temp), 154)]))
        prepare = code.split("def prepare_sanborn_layers():", 1)[1]
        self.assertIn("for node in _sanborn_sheet_nodes(group):\n            node.setExpanded(False)", prepare)
        self.assertIn("a Sanborn sheet legend remained expanded", prepare)

    def test_quadrant_layout_rejects_misplaced_sheets_and_unknown_folders(self):
        cases = {
            "loose sheet": lambda: FakeGroup([self._sheet(236)], name=GROUP_NAME),
            "wrong folder": lambda: FakeGroup(
                [FakeGroup([self._sheet(12)], name="NORTHEAST ATL")], name=GROUP_NAME),
            "unknown folder": lambda: FakeGroup(
                [FakeGroup([self._sheet(12)], name="MIDTOWN")], name=GROUP_NAME),
            "folders out of order": lambda: FakeGroup(
                [FakeGroup(name="SOUTHEAST ATL"), FakeGroup(name="NORTHEAST ATL")], name=GROUP_NAME),
            "nested folder": lambda: FakeGroup(
                [FakeGroup([FakeGroup(name="extra")], name="NORTHEAST ATL")], name=GROUP_NAME),
        }
        pattern = "directly in the Sanborn group|belongs in subfolder|unexpected subfolder|out of order|subgroup"
        for label, build in cases.items():
            with self.subTest(label):
                with self.assertRaisesRegex(RuntimeError, pattern):
                    self._quadrant_helpers()["_sanborn_check_group_contents"](build(), {})

    def test_quadrant_layout_accepts_joels_renamed_folders_and_the_atlas_helpers(self):
        # 2026-09-30: Joel appends number ranges to folder names, and the finished atlas keeps an
        # INSET MAPS folder and three helper layers beside the quadrant folders. None of that is a defect.
        helpers = self._quadrant_helpers()
        index = FakeLayerNode(FakeRasterLayer("/tmp/1911 Sanborns sheet index.gpkg",
                                              "1911 Sanborns - sheet index (click to identify)", "index"))
        merged = FakeLayerNode(FakeRasterLayer("/tmp/1911 Sanborns 20pct mosaic (darken).tif",
                                               "1911 Sanborns - merged 20% (far zoom)", "merged"))
        inset = FakeLayerNode(FakeRasterLayer("/tmp/Sanborn 1911 -- Tile 37 INSET MAP.tif",
                                              "Sanborn 1911 - Tile 37 INSET MAP", "inset-37"))
        northeast = FakeGroup([self._sheet(151)], name="NORTHEAST ATL")
        northwest = FakeGroup([self._sheet(37)], name="NORTHWEST ATL")
        southeast = FakeGroup([self._sheet(486)], name="SOUTHEAST ATL (#451-549)")
        southwest = FakeGroup([self._sheet(301)], name="SOUTHWEST ATL (#301-397)")
        group = FakeGroup([index, northwest, northeast, southwest, southeast,
                           FakeGroup([inset], name="INSET MAPS"), merged], name=GROUP_NAME)
        helpers["_sanborn_check_group_contents"](group, {})
        self.assertEqual(helpers["_sanborn_folder_order"](group), [
            ("NORTHWEST ATL", [37]), ("NORTHEAST ATL", [151]),
            ("SOUTHWEST ATL", [301]), ("SOUTHEAST ATL", [486]),
        ])
        self.assertIs(helpers["_sanborn_sheet_container"](group, 505), southeast)
        self.assertEqual({node.layerId() for node in helpers["_sanborn_sheet_nodes"](group)},
                         {"tile-151", "tile-37", "tile-486", "tile-301"})

    def test_rollback_treats_sheets_inside_quadrant_folders_as_inside_the_group(self):
        helpers = generated_helper_namespace()
        sheet = self._sheet(236)
        folder = FakeGroup([sheet], name="NORTHEAST ATL")
        group = FakeGroup([folder], name=GROUP_NAME)
        outside = FakeGroup([self._sheet(236)])
        self.assertTrue(helpers["_sanborn_is_within"](sheet, group))
        self.assertFalse(helpers["_sanborn_is_within"](outside.children()[0], group))

    def test_pair_requires_explicit_record_and_rejects_extra_or_repeated_variants(self):
        for change in ("no-record", "third-variant", "same-path", "arbitrary-other-tile"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temp:
                _, layers, group, helpers = self._preserved_pair_fixture(Path(temp))
                if change == "no-record":
                    helpers["PLAN"].clear()
                elif change == "third-variant":
                    group.insertChildNode(0, FakeLayerNode(FakeRasterLayer("/tmp/Tile 486_other.tif", "Tile 486", "third")))
                elif change == "same-path":
                    group._children[1] = FakeLayerNode(layers[0], parent=group)
                else:
                    for index in range(2):
                        group.insertChildNode(0, FakeLayerNode(FakeRasterLayer(f"/tmp/Tile 236_{index}.tif", "Tile 236", str(index))))
                with self.assertRaisesRegex(RuntimeError, "more than once"):
                    helpers["_sanborn_check_group_contents"](group, {})

    def test_preservation_record_does_not_authorize_importing_its_tile(self):
        with tempfile.TemporaryDirectory() as temp:
            decision, layers, group, helpers = self._preserved_pair_fixture(Path(temp))
            with mock.patch.object(sanborn_qgis, "load_manifests", return_value=[{"tile": 486}]):
                with self.assertRaisesRegex(ManifestError, "Cannot import a tile"):
                    build_plan([], preserve_existing_variants=decision)
            with self.assertRaisesRegex(RuntimeError, "more than once|cannot import"):
                helpers["_sanborn_check_group_contents"](group, {486: {"path": layers[0].source()}})

    def test_preserved_pair_requires_both_layers_already_loaded_and_current_hashes(self):
        for change in ("missing-pair", "missing-alpha", "changed-full", "changed-record"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temp:
                decision, layers, group, helpers = self._preserved_pair_fixture(Path(temp))
                if change == "missing-pair": group = None
                elif change == "missing-alpha": group._children.pop()
                elif change == "changed-full": Path(layers[0].source()).write_bytes(b"replaced pixels")
                else: decision.write_text(decision.read_text() + "\n")
                with self.assertRaisesRegex(RuntimeError, "not already present|evidence changed"):
                    helpers["_sanborn_check_group_contents"](group, {})

    def test_preservation_does_not_weaken_incoming_path_or_registry_duplicate_guards(self):
        with tempfile.TemporaryDirectory() as temp:
            _, _, group, helpers = self._preserved_pair_fixture(Path(temp))
            incoming = {495: {"tile": 495, "placed_path": "/tmp/Tile 495_current.tif",
                              "layer_name": "Sanborn 1911 - tile 495"}}
            other = FakeRasterLayer("/tmp/Tile 495_other.tif", "Tile 495", "other-495")
            project = types.SimpleNamespace(mapLayers=lambda: {other.id(): other})
            with self.assertRaisesRegex(RuntimeError, "points to a different raster"):
                helpers["_sanborn_preflight_project_tiles"](project, FakeRoot([group, FakeLayerNode(other)]), incoming)
            duplicates = [FakeRasterLayer(incoming[495]["placed_path"], "Tile 495", str(index)) for index in range(2)]
            project = types.SimpleNamespace(mapLayers=lambda: {layer.id(): layer for layer in duplicates})
            with self.assertRaisesRegex(RuntimeError, "already registered more than once"):
                helpers["_sanborn_preflight_raster"](project, incoming[495])

    def test_preserved_pair_rejects_additional_registry_layers_or_tree_nodes_anywhere(self):
        for change in ("duplicate-registry", "duplicate-tree", "third-source", "unresolved-node"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temp:
                _, layers, group, helpers = self._preserved_pair_fixture(Path(temp))
                registry = {layer.id(): layer for layer in layers}
                root = FakeRoot([group])
                if change == "duplicate-registry":
                    extra = FakeRasterLayer(layers[0].source(), "Tile 486", "duplicate")
                    registry[extra.id()] = extra
                elif change == "duplicate-tree":
                    root.insertChildNode(0, FakeLayerNode(layers[0]))
                elif change == "third-source":
                    extra = FakeRasterLayer("/tmp/Tile 486_unapproved.tif", "Tile 486", "third")
                    registry[extra.id()] = extra
                else:
                    root.insertChildNode(0, FakeLayerNode(None, "Tile 486"))
                project = types.SimpleNamespace(mapLayers=lambda: registry)
                with self.assertRaisesRegex(RuntimeError, "exactly one full and one alpha"):
                    helpers["_sanborn_preflight_project_tiles"](project, root, {495: {"placed_path": "/tmp/Tile 495.tif"}})

    def test_preservation_loader_rejects_invalid_authorization_and_variant_identity(self):
        for change in ("missing-note", "same-role", "wrong-tile", "hash-change", "not-alpha-sibling"):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as temp:
                folder = Path(temp)
                decision, _, _, _ = self._preserved_pair_fixture(folder)
                record = json.loads(decision.read_text())
                if change == "missing-note": record["note"] = " "
                elif change == "same-role": record["variants"][1]["role"] = "full"
                elif change == "wrong-tile": record["tile"] = 487
                elif change == "hash-change": record["variants"][0]["sha256"] = "0" * 64
                else:
                    other = folder / "Tile 486_other.tif"
                    other.write_bytes(b"other")
                    record["variants"][1].update(path=str(other.resolve()), sha256=file_sha256(other))
                decision.write_text(json.dumps(record))
                with self.assertRaises(ManifestError):
                    sanborn_qgis.load_preserved_variant_pair(decision)

    def test_live_rollback_removes_new_layer_and_new_group(self):
        helpers = generated_helper_namespace()
        added = FakeRasterLayer(
            "/tmp/Sanborn 1911 -- Tile 154_georeferenced.tif",
            "Sanborn 1911 -- Tile 154_georeferenced",
            layer_id="new-layer",
        )
        active_group = FakeGroup()
        root = FakeRoot([active_group])

        class Project:
            def __init__(self):
                self.layers = {added.id(): added}
                self.removed = []

            def mapLayers(self):
                return self.layers

            def removeMapLayer(self, layer_id):
                self.removed.append(layer_id)
                self.layers.pop(layer_id)

        project = Project()
        errors = helpers["_sanborn_restore_after_failure"](
            project,
            root,
            {
                "existing_group": None,
                "active_group": active_group,
                "added_layer_ids": [added.id()],
                "reused": {},
            },
        )
        self.assertEqual(errors, [])
        self.assertEqual(project.removed, [added.id()])
        self.assertNotIn(active_group, root.children())

    def test_execute_code_payload_wraps_the_same_generated_code(self):
        with tempfile.TemporaryDirectory() as temp:
            manifest = write_manifest(Path(temp), 154)
            plan = build_plan([manifest])
            payload = execute_code_payload(plan)
            self.assertEqual(set(payload), {"code"})
            self.assertEqual(payload["code"], generate_pyqgis_code(plan))

    # --- placement into the finished master (2026-11-10) ---

    VIEWING_COPY = ("/tmp/LOD Viewing Copies 2026-10-04/{n:03d}_Sanborn 1911 -- Tile {tile}/"
                    "Full resolution with eight LOD levels.vrt")

    def _bake(self, tile):
        baked = Path(self.baked_folder.name) / f"Sanborn 1911 -- Tile {tile}.tif"
        baked.write_bytes(f"baked tile {tile}".encode())
        return baked.resolve()

    def _finished_master(self, temp, plan, *, check_only=False, dirty=False, extra_root=(),
                         index_source="/tmp/index.tif", index_tiff="/tmp/index.tif"):
        """The master as ATLAS FINISHING.md 4c and check_master.py describe it."""
        project_file = Path(temp) / "JLS Master Map File with 1911 Sanborns.qgz"
        project_file.write_bytes(b"saved master")
        plan = json.loads(json.dumps(plan))
        plan["protected_project"] = str(project_file)
        plan["index_layer_source"] = index_tiff
        plan["check_only"] = check_only
        helpers = live_helper_namespace()
        helpers["PLAN"].clear()
        helpers["PLAN"].update(plan)
        helpers["QgsMultiBandColorRenderer"] = FakeMultiBandRenderer

        def sheet(tile, n):
            return FakeLayerNode(LiveRaster(self.VIEWING_COPY.format(n=n, tile=tile),
                                            f"Sanborn 1911 - Tile {tile}", layer_id=f"sheet-{tile}"))

        index = FakeLayerNode(LiveRaster(index_source, plan["index_layer"], layer_id="index"))
        atlas = FakeLayerNode(LiveRaster("type=xyz&url=file:///1911%20SANBORN%20BAKED/tiles/{z}/{x}/{y}.webp",
                                         "1911 Atlanta Sanborns - atlas", layer_id="atlas"))
        inset = FakeLayerNode(LiveRaster(self.VIEWING_COPY.format(n=45, tile="154 INSET MAP"),
                                         "Sanborn 1911 - Tile 154 INSET MAP", layer_id="inset-154"))
        backing = FakeLayerNode(LiveRaster("/tmp/1911 Sanborns footprint (white backing).gpkg",
                                           "1911 Sanborns - white backing", layer_id="backing"))
        folders = [
            FakeGroup([sheet(12, 1)], name="NORTHWEST ATL (#1-90)"),
            FakeGroup([sheet(151, 2), sheet(154, 3), sheet(236, 4)], name="NORTHEAST ATL (#151-252)"),
            FakeGroup([sheet(301, 5)], name="SOUTHWEST ATL (#301-325)"),
            FakeGroup([sheet(486, 6)], name="SOUTHEAST ATL (#400-549)"),
        ]
        group = FakeGroup([atlas, *folders, FakeGroup([inset], name="INSET MAPS"), backing],
                          name=GROUP_NAME)
        group.setExpanded(True)
        root = LiveRoot([*extra_root, index, group])
        layers = [node.layer() for node in root.findLayers()]
        project = LiveProject(str(project_file), root, layers, dirty=dirty)
        helpers["QgsProject"] = types.SimpleNamespace(instance=lambda: project)
        return helpers, project, root, group, project_file

    @staticmethod
    def _tree(root):
        def walk(node):
            if isinstance(node, FakeGroup):
                return (node.name(), [walk(child) for child in node.children()])
            return (node.name(), node.layerId(), node.layer().source() if node.layer() else None)
        return walk(root)

    def test_existing_sheet_on_a_viewing_copy_is_replaced_in_place_by_its_baked_file(self):
        with tempfile.TemporaryDirectory() as temp:
            baked = self._bake(154)
            plan = build_plan([write_manifest(Path(temp), 154)])
            item = plan["tiles"][0]
            self.assertEqual((item["placed_path"], item["placed_kind"]), (str(baked), "baked"))
            self.assertEqual(plan["warnings"], [])
            helpers, project, root, group, project_file = self._finished_master(temp, plan)
            layer = project.layers["sheet-154"]
            folder = group.children()[2]
            position = folder.children().index(next(n for n in folder.children() if n.layerId() == "sheet-154"))
            mtime = project_file.stat().st_mtime_ns
            with mock.patch("builtins.print"):
                result = helpers["prepare_sanborn_layers"]()
            self.assertEqual(result["replaced_tiles"], [154])
            self.assertEqual((result["imported_tiles"], result["reused_tiles"]), ([], []))
            self.assertEqual(result["placed_files"]["154"]["kind"], "baked")
            self.assertIs(project.layers["sheet-154"], layer)
            self.assertEqual(layer.source(), str(baked))
            self.assertEqual(layer.name(), "Sanborn 1911 - Tile 154")
            node = folder.children()[position]
            self.assertEqual((node.layerId(), node.name()), ("sheet-154", "Sanborn 1911 - Tile 154"))
            self.assertEqual([child.name() for child in group.children()][0], "1911 Atlanta Sanborns - atlas")
            self.assertEqual(group.children()[-1].name(), "1911 Sanborns - white backing")
            self.assertEqual(project.added, [])
            self.assertEqual((layer.brightnessFilter().values, layer.renderer().alphaBand()), ([0, 1.0, 0], 4))
            self.assertEqual(project.layers["inset-154"].source(), self.VIEWING_COPY.format(n=45, tile="154 INSET MAP"))
            self.assertEqual(project_file.stat().st_mtime_ns, mtime)

    def _index_viewing_copy(self, temp, original, built_from=b"live index"):
        folder = Path(temp) / "LOD Viewing Copies 2026-10-04" / "017_1911 Sanborn Index"
        folder.mkdir(parents=True)
        vrt = folder / "Full resolution with eight LOD levels.vrt"
        vrt.write_text("<VRTDataset/>", encoding="utf-8")
        if original is not None:
            (folder / "Verification.json").write_text(
                json.dumps({
                    "original_source": original,
                    "original_sha256": hashlib.sha256(built_from).hexdigest(),
                }), encoding="utf-8")
        return str(vrt)

    def test_index_layer_on_a_viewing_copy_of_the_recorded_index_passes_check_only(self):
        with tempfile.TemporaryDirectory() as temp:
            self._bake(154)
            plan = build_plan([write_manifest(Path(temp), 154)], check_only=True)
            self.assertEqual(plan["index_viewing_copy"]["verification_file"], "Verification.json")
            index = Path(temp) / "index.tif"
            index.write_bytes(b"live index")
            vrt = self._index_viewing_copy(temp, str(index))
            helpers, project, root, _, _ = self._finished_master(
                temp, plan, check_only=True, index_source=vrt, index_tiff=str(index))
            before = self._tree(root)
            with mock.patch("builtins.print"):
                result = helpers["prepare_sanborn_layers"]()
            self.assertEqual(result["status"], "check-only")
            self.assertEqual(self._tree(root), before)

    def test_index_viewing_copy_built_from_an_earlier_index_is_refused(self):
        with tempfile.TemporaryDirectory() as temp:
            self._bake(154)
            plan = build_plan([write_manifest(Path(temp), 154)], check_only=True)
            index = Path(temp) / "index.tif"
            index.write_bytes(b"live index")
            vrt = self._index_viewing_copy(temp, str(index), built_from=b"July index")
            helpers, project, root, _, _ = self._finished_master(
                temp, plan, check_only=True, index_source=vrt, index_tiff=str(index))
            with mock.patch("builtins.print"), self.assertRaisesRegex(
                    RuntimeError, "built from a different version of the index raster"):
                helpers["prepare_sanborn_layers"]()

    def test_index_layer_on_a_viewing_copy_of_another_file_is_refused(self):
        for original in ("/tmp/some other index.tif", None):
            with self.subTest(original=original), tempfile.TemporaryDirectory() as temp:
                self._bake(154)
                plan = build_plan([write_manifest(Path(temp), 154)], check_only=True)
                vrt = self._index_viewing_copy(temp, original)
                helpers, project, root, _, _ = self._finished_master(
                    temp, plan, check_only=True, index_source=vrt)
                with mock.patch("builtins.print"), self.assertRaisesRegex(
                        RuntimeError, "unexpected raster source"):
                    helpers["prepare_sanborn_layers"]()

    def test_check_only_reports_the_replacement_and_changes_nothing(self):
        with tempfile.TemporaryDirectory() as temp:
            baked = self._bake(154)
            plan = build_plan([write_manifest(Path(temp), 154), write_manifest(Path(temp), 155)],
                              check_only=True)
            self.assertTrue(plan["check_only"])
            helpers, project, root, group, _ = self._finished_master(temp, plan, check_only=True)
            before = self._tree(root)
            with mock.patch("builtins.print"):
                result = helpers["prepare_sanborn_layers"]()
            self.assertEqual(result["status"], "check-only")
            self.assertEqual(result["would_add_tiles"], [155])
            self.assertEqual([(r["tile"], r["to"]) for r in result["would_replace"]], [(154, str(baked))])
            self.assertIn("LOD Viewing Copies", result["would_replace"][0]["from"])
            self.assertEqual(result["group_action"], "would keep")
            self.assertEqual(len(result["warnings"]), 1)
            self.assertEqual(self._tree(root), before)
            self.assertEqual(project.added, [])
            self.assertEqual(project.layers["sheet-154"].data_source_calls, [])

    def test_new_sheet_is_inserted_in_number_order_and_an_unbaked_raster_is_warned_about(self):
        with tempfile.TemporaryDirectory() as temp:
            plan = build_plan([write_manifest(Path(temp), 155)])
            item = plan["tiles"][0]
            self.assertEqual((item["placed_path"], item["placed_kind"]), (item["path"], "finished"))
            self.assertRegex(plan["warnings"][0], "Tile 155: placing the unbaked finished raster.*color will differ")
            helpers, project, root, group, _ = self._finished_master(temp, plan)
            with mock.patch("builtins.print"):
                result = helpers["prepare_sanborn_layers"]()
            self.assertEqual((result["imported_tiles"], result["replaced_tiles"]), ([155], []))
            self.assertEqual(result["warnings"], plan["warnings"])
            northeast = group.children()[2]
            self.assertEqual([helpers["_sanborn_tile_number"](n.name()) for n in northeast.children()],
                             [151, 154, 155, 236])

    def test_baked_file_on_another_grid_is_not_placed(self):
        with tempfile.TemporaryDirectory() as temp:
            self._bake(154)
            shifted = dict(FAKE_SHEET_FACTS, geotransform=[-9392990.0, 0.05, 0.0, 3996000.0, 0.0, -0.05])
            self.facts_patch.stop()
            with mock.patch.object(sanborn_paper, "read_raster_facts",
                                   side_effect=lambda path: shifted
                                   if Path(path).name == "Sanborn 1911 -- Tile 154.tif"
                                   else FAKE_SHEET_FACTS):
                plan = build_plan([write_manifest(Path(temp), 154)])
            self.facts_patch.start()
            self.assertEqual(plan["tiles"][0]["placed_kind"], "finished")
            self.assertRegex(plan["warnings"][0], "not on the finished raster's grid")

    def test_failed_replacement_rolls_back_source_name_style_and_tree(self):
        with tempfile.TemporaryDirectory() as temp:
            baked = self._bake(154)
            plan = build_plan([write_manifest(Path(temp), 154)])
            helpers, project, root, group, _ = self._finished_master(temp, plan)
            layer = project.layers["sheet-154"]
            original = layer.source()
            layer.brightnessFilter().values[:] = [5, 1.1, 3]
            before = self._tree(root)
            LiveRaster.unswitchable = {str(baked)}
            with mock.patch("builtins.print"), self.assertRaisesRegex(RuntimeError, "could not point"):
                helpers["prepare_sanborn_layers"]()
            self.assertEqual(layer.source(), original)
            self.assertEqual(layer.name(), "Sanborn 1911 - Tile 154")
            self.assertEqual(layer.brightnessFilter().values, [5, 1.1, 3])
            self.assertEqual(self._tree(root), before)

    def test_unsaved_project_is_refused_before_anything_changes(self):
        with tempfile.TemporaryDirectory() as temp:
            self._bake(154)
            plan = build_plan([write_manifest(Path(temp), 154)])
            helpers, project, root, _, _ = self._finished_master(temp, plan, dirty=True)
            before = self._tree(root)
            with self.assertRaisesRegex(RuntimeError, "changes you have not saved"):
                helpers["prepare_sanborn_layers"]()
            self.assertEqual(self._tree(root), before)

    def test_inset_and_helper_layers_never_block_a_sheet_but_a_stray_copy_does(self):
        with tempfile.TemporaryDirectory() as temp:
            self._bake(154)
            plan = build_plan([write_manifest(Path(temp), 154)])
            stray = FakeLayerNode(LiveRaster("/tmp/old/Sanborn 1911 -- Tile 154_georeferenced.tif",
                                             "Sanborn 1911 -- Tile 154_georeferenced", layer_id="stray"))
            helpers, *_ = self._finished_master(temp, plan, extra_root=(stray,))
            with mock.patch("builtins.print"), self.assertRaisesRegex(RuntimeError, "points to a different raster"):
                helpers["prepare_sanborn_layers"]()

    def test_viewing_copy_tile_is_read_from_its_folder_and_must_agree_with_the_layer_name(self):
        helpers = self._quadrant_helpers()
        on_copy = LiveRaster(self.VIEWING_COPY.format(n=3, tile=154), "Sanborn 1911 - Tile 154")
        self.assertEqual(helpers["_sanborn_source_filename_tile"](on_copy), 154)
        wrong = LiveRaster(self.VIEWING_COPY.format(n=3, tile=236), "Sanborn 1911 - Tile 154")
        group = FakeGroup([FakeGroup([FakeLayerNode(wrong)], name="NORTHEAST ATL")], name=GROUP_NAME)
        with self.assertRaisesRegex(RuntimeError, "displays tile 154.*is tile 236"):
            helpers["_sanborn_check_group_contents"](group, {})

    def test_legacy_three_point_affine_evidence_is_never_placed_but_still_archives(self):
        with tempfile.TemporaryDirectory() as temp:
            manifest = write_manifest(Path(temp), 154)
            record = json.loads(manifest.read_text())
            review_json = Path(record["review_dir"]) / "review.json"
            review = json.loads(review_json.read_text())
            review["schema_version"] = 3
            review_json.write_text(json.dumps(review))
            record["review_sha256"] = file_sha256(review_json)
            manifest.write_text(json.dumps(record))
            with self.assertRaisesRegex(ManifestError, "old three-point affine stretch"):
                build_plan([manifest])
            self.assertEqual(sanborn_qgis.load_manifest(manifest, for_import=False)["tile"], 154)
        with tempfile.TemporaryDirectory() as temp:
            manifest = write_manifest(Path(temp), 154)
            rewrite_ledger(manifest, lambda ledger: ledger["transformation"].update(
                type="Polynomial 1 / global affine", fit_model=None, pipeline=None))
            with self.assertRaisesRegex(ManifestError, "old three-point affine stretch"):
                build_plan([manifest])
            self.assertEqual(sanborn_qgis.load_manifest(manifest, for_import=False)["tile"], 154)

    def test_missing_quadrant_folder_is_created_between_its_neighbors_beside_the_atlas_helpers(self):
        helpers = self._quadrant_helpers()
        atlas = FakeLayerNode(FakeRasterLayer("tiles", "1911 Atlanta Sanborns - atlas", "atlas"))
        backing = FakeLayerNode(FakeRasterLayer("backing", "1911 Sanborns - white backing", "backing"))
        group = FakeGroup([atlas, FakeGroup(name="NORTHWEST ATL"), FakeGroup(name="NORTHEAST ATL (#151-252)"),
                           FakeGroup(name="SOUTHEAST ATL"), FakeGroup(name="INSET MAPS"), backing],
                          name=GROUP_NAME)
        self.assertIsNone(helpers["_sanborn_sheet_container"](group, 310, create=False))
        created = helpers["_sanborn_sheet_container"](group, 310)
        self.assertEqual([child.name() for child in group.children()],
                         ["1911 Atlanta Sanborns - atlas", "NORTHWEST ATL", "NORTHEAST ATL (#151-252)",
                          "SOUTHWEST ATL", "SOUTHEAST ATL", "INSET MAPS", "1911 Sanborns - white backing"])
        self.assertIs(helpers["_sanborn_sheet_container"](group, 310), created)
        empty = FakeGroup([atlas.clone(), FakeGroup(name="INSET MAPS"), backing.clone()], name=GROUP_NAME)
        helpers["_sanborn_sheet_container"](empty, 486)
        self.assertEqual([child.name() for child in empty.children()][1], "SOUTHEAST ATL")

    def test_check_only_command_takes_no_backup_and_marks_the_plan(self):
        with tempfile.TemporaryDirectory() as temp:
            manifest = write_manifest(Path(temp), 154)
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(sanborn_qgis.sanborn_archive, "archive_project") as archive, \
                    mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
                self.assertEqual(sanborn_qgis.main([str(manifest), "--emit-code", "--check-only"]), 0)
            archive.assert_not_called()
            self.assertIn('"check_only":true', out.getvalue())
            self.assertIn("placing the unbaked finished raster", err.getvalue())

    def test_collection_option_drives_the_plan_not_only_the_backup(self):
        import dataclasses
        other = dataclasses.replace(sanborn_qgis.COLLECTION, group_name="TEST SANBORNS")
        with tempfile.TemporaryDirectory() as temp:
            manifest = write_manifest(Path(temp), 154, group="TEST SANBORNS")
            with self.assertRaises(ManifestError):
                build_plan([manifest])
            plan = build_plan([manifest], collection=other)
            self.assertEqual(plan["group"], "TEST SANBORNS")
            with mock.patch.object(sanborn_qgis.sanborn_collections, "get", return_value=other), \
                    mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                self.assertEqual(sanborn_qgis.main([str(manifest)]), 0)

    def test_generated_tile_parser_is_the_module_parser(self):
        helpers = generated_helper_namespace()
        for name in ("Sanborn 1911 -- Tile 196_georeferenced", "1911 Sanborn 485 Shmuel",
                     "1911 Sanborn Index Orthorectified", "045_Sanborn 1911 -- Tile 160 INSET MAP"):
            self.assertEqual(helpers["_sanborn_tile_number"](name), tile_number_from_name(name))
        self.assertNotIn("@TILE_NUMBER_FUNCTION@", sanborn_qgis._PYQGIS_BODY)


if __name__ == "__main__":
    unittest.main()
