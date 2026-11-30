"""Headless export/transaction/locking regression tests; no external GIS data."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import numpy as np
from matplotlib.figure import Figure
from matplotlib.backends.backend_agg import FigureCanvasAgg
from PIL import Image

from scene import EditableScene, read_json, write_json, file_hash
from session_lock import SessionLock
from transport import Mailbox, dispatch


def example_scene():
    fig = Figure(figsize=(3, 2.5), dpi=100)
    FigureCanvasAgg(fig)
    ax = fig.add_axes([.18, .2, .65, .6])
    points = ax.scatter([0, 1, 2], [0, 1, .5], c=[10, 50, 100], vmin=10, vmax=100)
    title = fig.text(.5, .95, "Example", ha="center", va="top", fontfamily="DejaVu Sans")
    scene = EditableScene(fig, {"title": title, "map.main": ax, "layer.sites.0": points})
    scene.metric_values = {"layer.sites.0": np.array([10., 50., 100.])}
    return scene


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.scene = example_scene()

    def tearDown(self): self.temp.cleanup()

    def test_raster_exports_dimensions_dpi_and_format(self):
        for index, (suffix, fmt) in enumerate([(".png", "PNG"), (".jpg", "JPEG"), (".jpeg", "JPEG"), (".tif", "TIFF"), (".tiff", "TIFF"), (".TIFF", "TIFF")]):
            with self.subTest(suffix=suffix):
                path = self.path / (f"map{index}" + suffix)
                result = self.scene.export(path, dpi=200)
                with Image.open(path) as im:
                    self.assertEqual(im.format, fmt)
                    self.assertEqual(im.size, (600, 500))
                    self.assertAlmostEqual(im.info["dpi"][0], 200, delta=.1)
                    if fmt == "JPEG":
                        self.assertEqual(im.mode, "RGB")
                        self.assertTrue(all(x > 245 for x in im.getpixel((0, 0))))
                    if fmt == "TIFF": self.assertEqual(im.tag_v2[259], 5)  # lossless LZW
                manifest = read_json(result["manifest"])
                self.assertEqual(manifest["sha256"], file_hash(path))
                self.assertEqual(manifest["size_inches"], [3., 2.5])
                with self.assertRaises(FileExistsError): self.scene.export(path)

    def test_vector_exports(self):
        self.scene.export(self.path / "map.pdf")
        self.scene.export(self.path / "map.svg")
        self.assertTrue((self.path / "map.pdf").read_bytes().startswith(b"%PDF"))
        self.assertIn("<svg", (self.path / "map.svg").read_text())

    def test_transparency_and_options(self):
        for suffix in (".png", ".tiff"):
            path = self.path / ("transparent" + suffix)
            self.scene.export(path, transparent=True)
            with Image.open(path) as im: self.assertEqual(im.convert("RGBA").getpixel((0, 0))[3], 0)
        for kwargs in ({"transparent": True}, {"jpeg_quality": 0}, {"jpeg_quality": True}, {"tiff_compression": "bad"}):
            with self.assertRaises(ValueError): self.scene.export(self.path / "bad.jpg", **kwargs)
        with self.assertRaises(ValueError): self.scene.export(self.path / "bad.gif")

    def test_export_audits_final_size_and_restores_preview(self):
        self.scene.figure.set_size_inches([6, 5])
        with patch.object(self.scene, "audit", wraps=self.scene.audit) as audit:
            self.scene.export(self.path / "map.png")
            self.assertEqual(audit.call_count, 1)
        np.testing.assert_allclose(self.scene.figure.get_size_inches(), [6, 5])

    def test_color_scale_reports_and_undo(self):
        self.scene.edit([{"target": "layer.sites.0", "properties": {"clim": [20, 80]}}])
        report = self.scene.audit()
        self.assertEqual((report["color_scales"][0]["below"], report["color_scales"][0]["above"]), (1, 1))
        self.assertTrue(any("Colour scale clips" in x for x in report["issues"]))
        self.scene.undo()
        self.assertEqual(self.scene.audit()["color_scales"][0]["below"], 0)

    def test_style_template_preserves_semantics_and_undo(self):
        self.scene.edit([{"target": "title", "properties": {"fontsize": 16, "text": "Source title"}},
                         {"target": "layer.sites.0", "properties": {"clim": [20, 80]}}])
        template = self.scene.style_template(True)
        other = example_scene()
        other.apply_style_template(template, 0)
        self.assertEqual(other.properties("title")["text"], "Example")
        self.assertEqual(other.properties("title")["fontsize"], 16)
        self.assertEqual(other.properties("layer.sites.0")["clim"], [10, 100])
        other.undo()
        self.assertNotEqual(other.properties("title")["fontsize"], 16)
        other.apply_style_template(template, other.revision, True)
        self.assertEqual(other.properties("layer.sites.0")["clim"], [20, 80])
        template["objects"]["title"]["properties"]["text"] = "Overwrite"
        before = other.snapshot()
        with self.assertRaises(ValueError): other.apply_style_template(template, other.revision)
        self.assertEqual(before, other.snapshot())

    def test_mutations_require_revision(self):
        for op in ("patch", "undo", "redo", "style_apply"):
            with self.assertRaises(ValueError): dispatch(self.scene, {"op": op}, self.path, {})

    def test_committed_command_recovers_missing_response(self):
        box = Mailbox(self.path, self.scene, {})
        rid = "a" * 32
        write_json(self.path / "commands" / (rid + ".json"),
                   {"op": "patch", "expected_revision": 0, "patches": [{"target": "title", "properties": {"text": "Changed"}}]})
        original = write_json
        def interrupted_write(path, value):
            if Path(path).parent.name == "responses": raise KeyboardInterrupt("simulated exit after commit")
            original(path, value)
        with patch("transport.write_json", side_effect=interrupted_write):
            with self.assertRaises(KeyboardInterrupt): box.process()
        saved = read_json(self.path / "session.json")
        rebuilt = example_scene(); rebuilt.restore(saved["state"])
        rebuilt.revision = saved["revision"]; rebuilt.processed_requests = saved["processed_requests"]
        Mailbox(self.path, rebuilt, {}).process()
        self.assertEqual(rebuilt.revision, 1)
        self.assertTrue(read_json(self.path / "responses" / (rid + ".json"))["ok"])

    def test_session_write_failure_rolls_back_mutation(self):
        box = Mailbox(self.path, self.scene, {})
        write_json(self.path / "commands" / ("b" * 32 + ".json"),
                   {"op": "patch", "expected_revision": 0, "patches": [{"target": "title", "properties": {"text": "Unsaved"}}]})
        with patch.object(self.scene, "save_session", side_effect=OSError("disk full")): box.process()
        self.assertEqual(self.scene.revision, 0)
        self.assertEqual(self.scene.objects["title"].get_text(), "Example")
        self.assertEqual(self.scene.processed_requests, {})

    def test_lock_blocks_other_process_despite_stale_heartbeat(self):
        write_json(self.path / "runtime.json", {"state": "running", "heartbeat": 0})
        code = "import sys; from session_lock import SessionLock; lock=SessionLock(sys.argv[1]); lock.release()"
        with SessionLock(self.path):
            result = subprocess.run([sys.executable, "-c", code, str(self.path)], cwd=Path(__file__).parent, capture_output=True)
            self.assertNotEqual(result.returncode, 0)
        result = subprocess.run([sys.executable, "-c", code, str(self.path)], cwd=Path(__file__).parent, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.path / "editor.lock").exists())

    def test_export_command_options(self):
        result = dispatch(self.scene, {"op": "export", "path": "map.tiff", "dpi": 150, "tiff_compression": "raw"}, self.path, {})
        with Image.open(result["path"]) as im:
            self.assertEqual(im.format, "TIFF")
            self.assertEqual(im.tag_v2[259], 1)

    def test_lock_released_by_process_exit(self):
        code = "import os,sys; from session_lock import SessionLock; lock=SessionLock(sys.argv[1]); os._exit(0)"
        result = subprocess.run([sys.executable, "-c", code, str(self.path)], cwd=Path(__file__).parent, capture_output=True)
        self.assertEqual(result.returncode, 0)
        with SessionLock(self.path): pass

    def test_factory_restore_keeps_command_receipts(self):
        from gis import open_session
        factory = self.path / "factory.py"
        factory.write_text("from matplotlib.figure import Figure\nfrom scene import EditableScene\ndef build_scene(params):\n f=Figure(figsize=(3,2.5)); t=f.text(.5,.9,'Example'); return EditableScene(f,{'title':t})\n")
        spec = {"mode": "factory", "factory": str(factory), "params": {}}
        scene, spec = open_session(self.path, spec, trusted=True)
        box = Mailbox(self.path, scene, spec)
        rid = "c" * 32
        write_json(self.path / "commands" / (rid + ".json"),
                   {"op": "patch", "expected_revision": 0, "patches": [{"target": "title", "properties": {"text": "Restored"}}]})
        box.process()
        (self.path / "responses" / (rid + ".json")).unlink()
        rebuilt, spec = open_session(self.path, trusted=True)
        Mailbox(self.path, rebuilt, spec).process()
        self.assertEqual(rebuilt.revision, 1)
        self.assertEqual(rebuilt.objects["title"].get_text(), "Restored")

    def test_audit_uses_physical_export_size_and_restores_preview(self):
        fig = Figure(figsize=(3, 2.5), dpi=100)
        FigureCanvasAgg(fig)
        t1 = fig.text(.5, .50, "Label One", ha="center", va="center", fontsize=14, fontfamily="DejaVu Sans")
        t2 = fig.text(.5, .56, "Label Two", ha="center", va="center", fontsize=14, fontfamily="DejaVu Sans")
        scene = EditableScene(fig, {"t1": t1, "t2": t2})
        # Enlarge preview window so the two labels do not overlap at preview size.
        scene.figure.set_size_inches([12, 10])
        report = scene.audit()
        self.assertTrue(any("Furniture overlap" in issue for issue in report["issues"]))
        np.testing.assert_allclose(scene.figure.get_size_inches(), [12, 10])

    def test_readonly_commands_skip_session_write_and_receipt_bloat(self):
        box = Mailbox(self.path, self.scene, {})
        for idx, op in enumerate(("list", "audit", "style_get")):
            rid = f"{idx:032x}"
            write_json(self.path / "commands" / (rid + ".json"), {"op": op})
        with patch.object(self.scene, "save_session", wraps=self.scene.save_session) as save_spy:
            box.process()
            self.assertEqual(save_spy.call_count, 0)
        self.assertEqual(self.scene.processed_requests, {})
        for idx in range(3):
            resp = read_json(self.path / "responses" / f"{idx:032x}.json")
            self.assertTrue(resp["ok"])

    def test_collection_snapshot_compacts_uniform_and_colormapped_arrays(self):
        fig = Figure(figsize=(3, 2.5), dpi=100)
        FigureCanvasAgg(fig)
        ax = fig.add_axes([.15, .15, .7, .7])
        x = np.linspace(0, 1, 50)
        mapped = ax.scatter(x, x, c=np.linspace(0, 100, 50), vmin=0, vmax=100, edgecolors="#222222", linewidths=0.5)
        uniform = ax.scatter(x, 1 - x, color="#367ca4", edgecolors="#111111", linewidths=0.8)
        per_feature = ax.scatter([0, .5, 1], [0, .5, 1], c=["#ff0000", "#00ff00", "#0000ff"])
        scene = EditableScene(fig, {"layer.mapped": mapped, "layer.uniform": uniform, "layer.custom": per_feature})
        mapped_props = scene.properties("layer.mapped")
        self.assertNotIn("facecolor", mapped_props)
        self.assertNotIn("facecolor", scene.allowed_properties("layer.mapped"))
        self.assertLessEqual(len(mapped_props["edgecolor"]), 1)
        self.assertLessEqual(len(mapped_props["linewidth"]), 1)
        self.assertEqual(len(scene.properties("layer.uniform")["facecolor"]), 1)
        self.assertEqual(len(scene.properties("layer.custom")["facecolor"]), 3)
        # Legacy snapshots containing colormapped facecolors must still restore cleanly.
        legacy = scene.snapshot()
        legacy["objects"]["layer.mapped"]["facecolor"] = [[1.0, 0.0, 0.0, 1.0]] * 50
        scene.restore(legacy)
        self.assertIsNotNone(scene.objects["layer.mapped"].get_array())

    def test_headless_cli_works_without_tkinter(self):
        code = "\n".join([
            "import contextlib, io, json, sys",
            "sys.modules['tkinter'] = None",
            "import gis_editor",
            "buf = io.StringIO()",
            "sys.argv = ['gis_editor.py', 'doctor']",
            "with contextlib.redirect_stdout(buf):",
            "    rc = gis_editor.main()",
            "gui_err = None",
            "try:",
            "    gis_editor.gui('unused')",
            "except RuntimeError as exc:",
            "    gui_err = str(exc)",
            "print(json.dumps({'rc': rc, 'out': json.loads(buf.getvalue()), 'gui_err': gui_err}))",
        ])
        result = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).parent, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual(payload["rc"], 0)
        self.assertTrue(payload["out"]["ok"])
        self.assertIsNone(payload["out"]["tk"])
        self.assertFalse(payload["out"]["tk_available"])
        self.assertIn("Tk", payload["gui_err"] or "")

    def test_style_template_size_only_change_and_undo(self):
        self.scene.apply_style_template({"version": 1, "size_mm": [85, 65], "objects": {}}, expected_revision=0)
        np.testing.assert_allclose(self.scene.export_size_inches, [85 / 25.4, 65 / 25.4])
        self.assertEqual(self.scene.revision, 1)
        self.scene.undo()
        np.testing.assert_allclose(self.scene.export_size_inches, [3.0, 2.5])
        with self.assertRaises(ValueError):
            self.scene.apply_style_template({"version": 1, "size_mm": [3.0 * 25.4, 2.5 * 25.4], "objects": {}}, expected_revision=self.scene.revision)

    def test_close_receipt_replay_does_not_close_reopened_session(self):
        box = Mailbox(self.path, self.scene, {})
        rid = "d" * 32
        write_json(self.path / "commands" / (rid + ".json"), {"op": "close"})
        self.scene.processed_requests[rid] = {"ok": True, "result": {"close": True, "revision": 0}}
        should_close = box.process()
        self.assertFalse(should_close)
        self.assertTrue(read_json(self.path / "responses" / (rid + ".json"))["ok"])

    def test_cli_doctor_render_overwrite_status_and_setup_probe(self):
        scripts_dir = Path(__file__).parent
        demo_spec = scripts_dir.parent / "assets" / "demo.json"
        doc = subprocess.run([sys.executable, str(scripts_dir / "gis_editor.py"), "doctor"], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(doc.returncode, 0, doc.stderr)
        doc_payload = json.loads(doc.stdout)
        self.assertTrue(doc_payload["ok"])
        self.assertIn("pillow", doc_payload)
        self.assertIn("default_font", doc_payload)

        session_dir = self.path / "cli-session"
        out_png = self.path / "cli-out.png"
        r1 = subprocess.run([sys.executable, str(scripts_dir / "gis_editor.py"), "render",
                             "--spec", str(demo_spec), "--session", str(session_dir),
                             "--trusted-factory", "--output", str(out_png), "--dpi", "100"], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(r1.returncode, 0, f"stdout={r1.stdout} stderr={r1.stderr}")
        self.assertTrue(out_png.is_file())

        r2 = subprocess.run([sys.executable, str(scripts_dir / "gis_editor.py"), "render",
                             "--session", str(session_dir), "--trusted-factory",
                             "--output", str(out_png), "--dpi", "100"], capture_output=True, text=True, encoding="utf-8")
        self.assertNotEqual(r2.returncode, 0)

        r3 = subprocess.run([sys.executable, str(scripts_dir / "gis_editor.py"), "render",
                             "--session", str(session_dir), "--trusted-factory",
                             "--output", str(out_png), "--dpi", "100", "--overwrite"], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(r3.returncode, 0, f"stdout={r3.stdout} stderr={r3.stderr}")

        st = subprocess.run([sys.executable, str(scripts_dir / "gis_editor.py"), "status", "--session", str(session_dir)], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(st.returncode, 0, st.stderr)
        st_payload = json.loads(st.stdout)
        self.assertTrue(st_payload["session_exists"])
        self.assertFalse(st_payload["alive"])
        self.assertFalse(st_payload["locked"])

        probe = subprocess.run([sys.executable, str(scripts_dir / "setup_runtime.py")], capture_output=True, text=True, encoding="utf-8")
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertFalse(json.loads(probe.stdout)["gui_started"])

    def test_cli_send_inline_json_stdin_and_locked_status(self):
        scripts_dir = Path(__file__).parent
        mb_dir = self.path / "mb-session"
        stop = threading.Event()
        with SessionLock(mb_dir):
            box = Mailbox(mb_dir, self.scene, {})
            def pump():
                while not stop.is_set():
                    try: box.process()
                    except Exception: pass
                    time.sleep(0.05)
            worker = threading.Thread(target=pump, daemon=True)
            worker.start()
            try:
                st = subprocess.run([sys.executable, str(scripts_dir / "gis_editor.py"), "status", "--session", str(mb_dir)], capture_output=True, text=True, encoding="utf-8")
                self.assertEqual(st.returncode, 0, f"stdout={st.stdout} stderr={st.stderr}")
                st_payload = json.loads(st.stdout)
                self.assertTrue(st_payload["alive"])
                self.assertTrue(st_payload["locked"])

                s1 = subprocess.run([sys.executable, str(scripts_dir / "gis_editor.py"), "send",
                                     "--session", str(mb_dir), "--json", '{"op":"list"}'], capture_output=True, text=True, encoding="utf-8")
                self.assertEqual(s1.returncode, 0, f"stdout={s1.stdout} stderr={s1.stderr}")
                self.assertTrue(json.loads(s1.stdout)["ok"])

                s2 = subprocess.run([sys.executable, str(scripts_dir / "gis_editor.py"), "send",
                                     "--session", str(mb_dir), "--command", "-"], input='{"op":"audit"}', capture_output=True, text=True, encoding="utf-8")
                self.assertEqual(s2.returncode, 0, f"stdout={s2.stdout} stderr={s2.stderr}")
                self.assertTrue(json.loads(s2.stdout)["ok"])
            finally:
                stop.set()
                worker.join(timeout=2)

    def test_render_example_showcase_generates_svg(self):
        import render_example
        out_svg = self.path / "showcase.svg"
        render_example.main(out_svg)
        self.assertIn("<svg", out_svg.read_text(encoding="utf-8"))


if __name__ == "__main__": unittest.main(verbosity=2)
