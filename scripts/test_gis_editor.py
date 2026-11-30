"""Reproducible regression suite; all GIS observations are synthetic."""
import copy
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import warnings

import numpy as np
import geopandas as gpd
import rasterio
from affine import Affine
from shapely.geometry import Point, Polygon
from PIL import Image

from scene import EditableScene, read_json, write_json, file_hash
from gis import build_scene, normalise_spec, open_session
from transport import Mailbox, dispatch

ROOT = Path(__file__).resolve().parent.parent


class EditorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.demo = normalise_spec(read_json(ROOT / "assets/demo.json"), ROOT / "assets")
        self.scene = build_scene(self.demo, trusted=True)

    def tearDown(self): self.temp.cleanup()

    def vector(self, extension=".geojson", categorical=False):
        path = self.path / ("observations" + extension)
        data = gpd.GeoDataFrame({"value": [10., 20., 30.], "class": ["A", "B", "A"]},
             geometry=[Point(114, 22.5), Point(114.1, 22.6), Point(114.2, 22.55)], crs=4326)
        data.to_file(path, driver={".geojson": "GeoJSON", ".gpkg": "GPKG", ".shp": "ESRI Shapefile"}[extension])
        layer = {"id": "sites", "path": str(path), "field": "class" if categorical else "value",
                 "encoding": "categorical" if categorical else "continuous", "units": "score"}
        if categorical: layer.update(categories=["A", "B"], colors={"A": "#367ca4", "B": "#a87535"})
        return {"mode": "gis", "display_crs": "EPSG:32650", "title": "合成站点测试", "layers": [layer]}

    def test_same_figure_and_locked_values(self):
        original = self.scene.figure
        offsets = self.scene.objects["layer.group_a"].get_offsets().copy()
        self.scene.edit([{"target": "title", "properties": {"text": "修改后的标题", "fontsize": 18}},
                         {"target": "legend", "properties": {"position": [.73, .20]}},
                         {"target": "map.main", "properties": {"framecolor": "#777777"}}], expected_revision=0)
        self.assertIs(self.scene.figure, original)
        np.testing.assert_array_equal(self.scene.objects["layer.group_a"].get_offsets(), offsets)
        self.assertEqual(self.scene.objects["title"].get_text(), "修改后的标题")
        self.assertEqual(self.scene.revision, 1)

    def test_undo_redo(self):
        old = self.scene.objects["title"].get_text()
        self.scene.edit([{"target": "title", "properties": {"text": "after"}}])
        self.scene.undo(); self.assertEqual(self.scene.objects["title"].get_text(), old)
        self.scene.redo(); self.assertEqual(self.scene.objects["title"].get_text(), "after")

    def test_unknown_and_conflict(self):
        before = self.scene.snapshot()
        for patch in [{"xdata": [1, 2]}, {"fontsize": -1}, {"position": [float("nan"), 0]}]:
            with self.assertRaises(ValueError): self.scene.edit([{"target": "title", "properties": patch}])
        with self.assertRaises(ValueError): self.scene.edit([{"target": "title", "properties": {"text": "x"}}], 99)
        self.assertEqual(self.scene.snapshot(), before)

    def test_batch_validation(self):
        text = self.scene.objects["title"].get_text()
        with self.assertRaises(ValueError):
            self.scene.edit([{"target": "title", "properties": {"text": "not applied"}}, {"target": "bad", "properties": {"visible": True}}])
        self.assertEqual(self.scene.objects["title"].get_text(), text)

    def test_font_missing(self):
        with self.assertRaises(ValueError): self.scene.edit([{"target": "title", "properties": {"fontfamily": "DefinitelyMissingFamily123"}}])

    def test_restore_styles(self):
        folder = self.path / "session"
        scene, spec = open_session(folder, self.demo, True)
        scene.edit([{"target": "title", "properties": {"text": "persisted", "position": [.5, .88]}},
                    {"target": "legend", "properties": {"position": [.7, .2]}}])
        scene.save_session(folder, spec)
        rebuilt, _ = open_session(folder, trusted=True)
        self.assertEqual(rebuilt.objects["title"].get_text(), "persisted")
        self.assertEqual(rebuilt.revision, 1)
        np.testing.assert_allclose(rebuilt.properties("legend")["position"], [.7, .2])
        rebuilt.undo(); self.assertNotEqual(rebuilt.objects["title"].get_text(), "persisted")

    def test_changed_source_blocks_restore(self):
        factory = self.path / "factory.py"
        factory.write_bytes((ROOT / "assets/demo_factory.py").read_bytes())
        spec = dict(self.demo, factory=str(factory))
        open_session(self.path / "saved", spec, True)
        factory.write_text(factory.read_text(encoding="utf-8") + "\n# changed\n", encoding="utf-8")
        with self.assertRaises(ValueError): open_session(self.path / "saved", trusted=True)

    def test_export_dimensions_and_overwrite(self):
        for extension in (".png", ".pdf", ".svg"):
            path = self.path / ("figure" + extension)
            result = self.scene.export(path, dpi=100)
            self.assertEqual(read_json(result["manifest"])["sha256"], file_hash(path))
            with self.assertRaises(FileExistsError): self.scene.export(path)
        with Image.open(self.path / "figure.png") as im: self.assertEqual(im.size, (720, 500))
        self.assertIn("<svg", (self.path / "figure.svg").read_text(encoding="utf-8"))
        self.assertTrue((self.path / "figure.pdf").read_bytes().startswith(b"%PDF"))

    def test_resize_does_not_change_export_size(self):
        self.scene.figure.set_size_inches(10, 8)
        self.scene.export(self.path / 'resized.png', dpi=100)
        with Image.open(self.path / 'resized.png') as im:
            self.assertEqual(im.size, (720, 500))
        np.testing.assert_allclose(self.scene.figure.get_size_inches(), [10, 8])
        self.assertEqual(self.scene.snapshot()['figure']['size_inches'], [7.2, 5.0])

    def test_crs_required(self):
        spec = self.vector()
        spec.pop("display_crs")
        with self.assertRaises(ValueError): build_scene(spec)

    def test_missing_source_crs_required(self):
        path = self.path / "no_crs.shp"
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            gpd.GeoDataFrame({"v": [1]}, geometry=[Point(114, 22.5)]).to_file(path)
        self.assertTrue(any("'crs' was not provided" in str(w.message) for w in caught))
        spec = {"display_crs": "EPSG:32650", "layers": [{"path": str(path)}]}
        with self.assertRaises(ValueError): build_scene(spec)
        spec["layers"][0].update(source_crs="EPSG:4326", crs_confirmed=True)
        self.assertTrue(build_scene(spec).provenance["results_locked"])

    def test_crs_mismatch_required(self):
        spec = self.vector()
        spec["layers"][0]["source_crs"] = "EPSG:3857"
        with self.assertRaises(ValueError): build_scene(spec)

    def test_vector_formats(self):
        for extension in (".geojson", ".gpkg", ".shp"):
            scene = build_scene(self.vector(extension))
            self.assertEqual(scene.provenance["layers"][0]["count"], 3)
            self.assertIn("colorbar.sites", scene.objects)
            values = scene.objects["layer.sites.0"].get_array().copy()
            scene.edit([{"target": "title", "properties": {"text": "New title"}}])
            np.testing.assert_array_equal(values, scene.objects["layer.sites.0"].get_array())

    def test_categorical_legend(self):
        scene = build_scene(self.vector(categorical=True))
        self.assertIn("legend", scene.objects)
        self.assertEqual([t.get_text() for t in scene.objects["legend"].get_texts()], ["A", "B"])
        with self.assertRaises(ValueError):
            scene.edit([{"target": "layer.sites.0", "properties": {"facecolor": "red"}}])
        scene.edit([{"target": "title", "properties": {"text": "category edit"}}])
        scene.undo()
        self.assertEqual([t.get_text() for t in scene.objects["legend"].get_texts()], ["A", "B"])
        folder = self.path / "category-session"
        scene.save_session(folder, self.vector(categorical=True))
        rebuilt, _ = open_session(folder)
        self.assertEqual(rebuilt.objects["layer.sites.0"].get_cmap().name, scene.objects["layer.sites.0"].get_cmap().name)

    def test_colorbar_synchronisation(self):
        scene = build_scene(self.vector())
        scene.edit([{"target": "layer.sites.0", "properties": {"clim": [0, 40], "cmap": "plasma"}}])
        self.assertEqual(scene.colorbars["layer.sites.0"].mappable.get_clim(), (0, 40))
        scene.undo(); self.assertEqual(scene.colorbars["layer.sites.0"].mappable.get_clim(), (10, 30))

    def test_raster_mask_and_resampling(self):
        path = self.path / "values.tif"
        data = np.arange(100, dtype="float32").reshape(10, 10); data[0, 0] = -9999
        with rasterio.open(path, "w", driver="GTiff", height=10, width=10, count=1, dtype="float32", crs="EPSG:32650",
                           transform=Affine(100, 0, 200000, 0, -100, 2500000), nodata=-9999) as file: file.write(data, 1)
        spec = {"display_crs": "EPSG:32650", "layers": [{"path": str(path), "id": "raster", "resampling": "nearest"}]}
        scene = build_scene(spec)
        array = scene.objects["layer.raster.0"].get_array()
        self.assertTrue(np.ma.getmaskarray(array)[0, 0])
        self.assertEqual(float(array.max()), 99.)
        spec["layers"][0]["resampling"] = "bad"
        with self.assertRaises(ValueError): build_scene(spec)

    def test_invalid_geometry(self):
        path = self.path / "bad.geojson"
        gpd.GeoDataFrame({"x": [1]}, geometry=[Polygon([(114, 22), (115, 23), (115, 22), (114, 23), (114, 22)])], crs=4326).to_file(path)
        with self.assertRaises(ValueError): build_scene({"display_crs": "EPSG:32650", "layers": [{"path": str(path)}]})

    def test_scale_and_north(self):
        spec = self.vector(); spec.update(scale_bar_m=2000, north_arrow=True)
        scene = build_scene(spec)
        self.assertTrue(any(r.get("furniture") == "true_north" for r in scene.provenance["layers"]))
        spec["display_crs"] = "EPSG:4326"
        with self.assertRaises(ValueError): build_scene(spec)

    def test_factory_trust_boundary(self):
        with self.assertRaises(ValueError): build_scene(self.demo)

    def test_mailbox_idempotency(self):
        box = Mailbox(self.path, self.scene, self.demo)
        rid = "a" * 32
        write_json(self.path / "commands" / (rid + ".json"), {"op": "patch", "expected_revision": 0, "patches": [{"target": "title", "properties": {"text": "mailbox"}}]})
        box.process(); self.assertTrue(read_json(self.path / "responses" / (rid + ".json"))["ok"])
        box.process(); self.assertEqual(self.scene.revision, 1)
        with self.assertRaises(ValueError): dispatch(self.scene, {"op": "export", "path": str(self.path.parent / "escape.png")}, self.path, self.demo)

    def test_strict_json(self):
        path = self.path / "bad.json"
        for value in ('{"a":1,"a":2}', '{"a":NaN}', "{'a':1}"):
            path.write_text(value, encoding="utf-8")
            with self.assertRaises(ValueError): read_json(path)

    def test_continuous_missing_values_legend(self):
        path = self.path / "missing.geojson"
        gpd.GeoDataFrame({"value": [10., np.nan, 100.]},
                        geometry=[Point(114, 22.5), Point(114.1, 22.6), Point(114.2, 22.55)], crs=4326).to_file(path)
        scene = build_scene({"display_crs": "EPSG:32650", "layers": [{"id": "sites", "path": str(path),
                            "field": "value", "encoding": "continuous", "units": "score", "clim": [20, 80]}]})
        self.assertEqual([t.get_text() for t in scene.objects["legend"].get_texts()], ["No data"])
        report = scene.audit()["color_scales"][0]
        self.assertEqual((report["count"], report["below"], report["above"]), (2, 1, 1))
        self.assertEqual(scene.objects["legend"].legend_handles[0].__class__.__name__, "Line2D")

    def test_geometry_specific_legend_handles(self):
        from gis import legend_handles
        from matplotlib.lines import Line2D
        from matplotlib.patches import Patch
        point = legend_handles(["Point"], "blue", "Sites")[0]
        line = legend_handles(["LineString"], "red", "Roads")[0]
        polygon = legend_handles(["Polygon"], "gray", "Areas")[0]
        self.assertIsInstance(point, Line2D); self.assertEqual(point.get_marker(), "o")
        self.assertIsInstance(line, Line2D); self.assertEqual(line.get_linestyle(), "-")
        self.assertIsInstance(polygon, Patch)

    def test_audit_detects_clipping(self):
        self.scene.edit([{"target": "title", "properties": {"position": [2, 2]}}])
        self.assertTrue(any("Clipped" in x for x in self.scene.audit()["issues"]))

    def test_continuous_and_missing_layer_guards_and_clean_default_layout(self):
        path = self.path / "missing_guard.geojson"
        gpd.GeoDataFrame({"value": [10., np.nan, 100.]},
                        geometry=[Point(114, 22.5), Point(114.1, 22.6), Point(114.2, 22.55)], crs=4326).to_file(path)
        scene = build_scene({"display_crs": "EPSG:32650", "title": "Default layout check", "font": "DejaVu Sans",
                             "layers": [{"id": "sites", "path": str(path), "field": "value", "encoding": "continuous", "units": "score"}]})
        with self.assertRaises(ValueError):
            scene.edit([{"target": "layer.sites.0", "properties": {"facecolor": "red"}}])
        self.assertIn("layer.sites.1", scene.objects)
        for prop, val in (("facecolor", "red"), ("cmap", "plasma"), ("clim", [0, 50])):
            with self.assertRaises(ValueError):
                scene.edit([{"target": "layer.sites.1", "properties": {prop: val}}])
        issues = scene.audit()["issues"]
        self.assertFalse(any("Furniture overlap" in x or "Clipped furniture" in x for x in issues), issues)

    def test_raster_windowed_read_with_extent(self):
        path = self.path / "large.tif"
        data = np.arange(200 * 200, dtype="float32").reshape(200, 200)
        with rasterio.open(path, "w", driver="GTiff", height=200, width=200, count=1, dtype="float32", crs="EPSG:32650",
                           transform=Affine(10, 0, 200000, 0, -10, 2502000)) as file:
            file.write(data, 1)
        spec = {"display_crs": "EPSG:32650", "extent": [200000, 2501500, 200500, 2502000], "font": "DejaVu Sans",
                "layers": [{"path": str(path), "id": "dem", "resampling": "nearest", "preview_max_edge": 100, "units": "m"}]}
        scene = build_scene(spec)
        layer_rec = scene.provenance["layers"][0]
        self.assertEqual(layer_rec["display_shape"], [50, 50])
        self.assertIn("windowed_bounds", layer_rec)
        self.assertFalse(any("preview downsampled" in w for w in scene.warnings))
        self.assertTrue(any("viewport clips layer bounds" in w for w in scene.warnings))

    def test_explicit_invalid_clim_and_label_font_check(self):
        spec = self.vector()
        spec["layers"][0]["clim"] = [10, 10]
        with self.assertRaises(ValueError):
            build_scene(spec)
        cat_spec = self.vector(categorical=True)
        cat_spec["title"] = "English Title"
        cat_spec["font"] = "DejaVu Sans"
        cat_spec["layers"][0]["missing_label"] = "缺失值"
        # Put a Chinese category label on a Latin-only font to verify full-text glyph checking.
        path = self.path / "zh_cat.geojson"
        gpd.GeoDataFrame({"class": ["中文类别"]}, geometry=[Point(114, 22.5)], crs=4326).to_file(path)
        bad_font_spec = {"display_crs": "EPSG:32650", "title": "English Title", "font": "DejaVu Sans",
                         "layers": [{"id": "sites", "path": str(path), "field": "class", "encoding": "categorical",
                                     "categories": ["中文类别"], "colors": {"中文类别": "#367ca4"}}]}
        with self.assertRaises(ValueError):
            build_scene(bad_font_spec)

    def test_gridlines_and_degree_labels(self):
        spec = self.vector()
        spec.update(display_crs="EPSG:4326", title="Geographic Grid", font="DejaVu Sans",
                    gridlines={"color": "#999999", "alpha": 0.5, "linestyle": "--", "linewidth": 0.6},
                    degree_labels=True)
        scene = build_scene(spec)
        ax = scene.objects["map.main"]
        self.assertEqual(ax.xaxis.get_major_formatter()(114.0, 0), "114°E")
        self.assertEqual(ax.yaxis.get_major_formatter()(22.5, 0), "22.5°N")
        self.assertEqual(ax.xaxis.get_major_formatter()(0.0, 0), "0°")
        projected_spec = self.vector()
        projected_spec.update(title="Projected", font="DejaVu Sans", degree_labels=True)
        with self.assertRaises(ValueError):
            build_scene(projected_spec)

    def test_classified_vector_and_raster_breaks(self):
        spec = self.vector()
        spec.update(title="Classified Vector", font="DejaVu Sans")
        spec["layers"][0].update(encoding="classified", breaks=[0, 15, 25, 40], colors=["#edf8fb", "#66c2a4", "#006d2c"])
        scene = build_scene(spec)
        self.assertEqual(scene.provenance["layers"][0]["breaks"], [0.0, 15.0, 25.0, 40.0])
        with self.assertRaises(ValueError):
            scene.edit([{"target": "layer.sites.0", "properties": {"clim": [0, 50]}}])
        bad_spec = copy.deepcopy(spec)
        bad_spec["layers"][0]["breaks"] = [0, 25, 15]
        with self.assertRaises(ValueError):
            build_scene(bad_spec)

        rpath = self.path / "classified.tif"
        data = np.arange(100, dtype="float32").reshape(10, 10)
        with rasterio.open(rpath, "w", driver="GTiff", height=10, width=10, count=1, dtype="float32", crs="EPSG:32650",
                           transform=Affine(100, 0, 200000, 0, -100, 2500000)) as file:
            file.write(data, 1)
        rscene = build_scene({"display_crs": "EPSG:32650", "title": "Classified Raster", "font": "DejaVu Sans",
                              "layers": [{"id": "dem", "path": str(rpath), "resampling": "nearest",
                                          "encoding": "classified", "breaks": [0, 30, 60, 100], "units": "m"}]})
        self.assertIn("colorbar.dem", rscene.objects)
        with self.assertRaises(ValueError):
            rscene.edit([{"target": "layer.dem.0", "properties": {"clim": [0, 50]}}])

    def test_rgb_multiband_raster(self):
        path = self.path / "rgb.tif"
        rgb = np.zeros((3, 10, 10), dtype="uint8")
        rgb[0] = 200; rgb[1] = 120; rgb[2] = 60
        with rasterio.open(path, "w", driver="GTiff", height=10, width=10, count=3, dtype="uint8", crs="EPSG:32650",
                           transform=Affine(100, 0, 200000, 0, -100, 2500000)) as file:
            file.write(rgb)
        scene = build_scene({"display_crs": "EPSG:32650", "title": "RGB Basemap", "font": "DejaVu Sans",
                             "layers": [{"id": "sat", "path": str(path), "bands": [1, 2, 3], "resampling": "nearest"}]})
        self.assertEqual(scene.provenance["layers"][0]["encoding"], "rgb")
        self.assertEqual(scene.colorbars, {})
        self.assertNotIn("cmap", scene.allowed_properties("layer.sat.0"))
        scene.edit([{"target": "layer.sat.0", "properties": {"alpha": 0.7}}])
        self.assertAlmostEqual(scene.properties("layer.sat.0")["alpha"], 0.7)

    def test_composite_furniture_movable_stylable_and_audited(self):
        spec = self.vector()
        spec.update(title="Composite Furniture", font="DejaVu Sans", scale_bar_m=2000, north_arrow=True)
        scene = build_scene(spec)
        self.assertIn("north_arrow", scene.objects)
        self.assertIn("scale_bar", scene.objects)
        listed = {item["id"]: item for item in scene.list_objects()}
        self.assertEqual(listed["north_arrow"]["kind"], "furniture")
        self.assertEqual(listed["north_arrow"]["coordinates"], "axes_fraction")
        scene.edit([
            {"target": "north_arrow", "properties": {"position": [.84, .74], "color": "#112233", "fontsize": 11}},
            {"target": "scale_bar", "properties": {"position": [.12, .14], "color": "#112233", "fontsize": 9}},
        ], expected_revision=0)
        np.testing.assert_allclose(scene.properties("north_arrow")["position"], [.84, .74])
        scene.undo()
        np.testing.assert_allclose(scene.properties("north_arrow")["position"], [.92, .80])
        # Moving north_arrow onto scale_bar triggers overlap audit.
        scene.edit([{"target": "north_arrow", "properties": {"position": [.10, .10]}}], expected_revision=scene.revision)
        self.assertTrue(any("Furniture overlap" in issue for issue in scene.audit()["issues"]))


if __name__ == "__main__": unittest.main(verbosity=2)
