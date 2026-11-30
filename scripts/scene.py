"""Editable scenes, guarded property patches and reproducible session persistence.
No GUI backend is selected at import time. No pickle/eval/network interface.
"""
from __future__ import annotations
import copy
import hashlib
import json
import math
import os
from pathlib import Path
import re
import tempfile
import time
import platform
import importlib.metadata
from datetime import datetime, timezone

import numpy as np
from matplotlib.figure import Figure
from matplotlib.text import Text
from matplotlib.legend import Legend
from matplotlib.axes import Axes
from matplotlib.collections import Collection, LineCollection
from matplotlib.lines import Line2D
from matplotlib.patches import Patch
from matplotlib.image import AxesImage
from matplotlib import colors, font_manager

VERSION = "1.1.0"
EXPORT_FORMATS = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".tif": "tiff", ".tiff": "tiff", ".pdf": "pdf", ".svg": "svg"}


def software_versions():
    result = {"python": platform.python_version()}
    for module in ("matplotlib", "numpy", "geopandas", "rasterio", "pyproj", "Pillow"):
        try: result[module] = importlib.metadata.version(module)
        except importlib.metadata.PackageNotFoundError: result[module] = "not installed"
    return result


def parse_json(text):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Duplicate JSON key: {key}")
            result[key] = value
        return result
    return json.loads(text, object_pairs_hook=unique,
                      parse_constant=lambda v: (_ for _ in ()).throw(ValueError(f"Invalid JSON number: {v}")))


def read_json(path):
    for attempt in range(5):
        try:
            return parse_json(Path(path).read_text(encoding="utf-8-sig"))
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.02 * (attempt + 1))


def write_json(path, obj):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".pending-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(obj, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        for attempt in range(5):
            try:
                os.replace(name, path)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.02 * (attempt + 1))
    finally:
        if Path(name).exists():
            Path(name).unlink()


def file_hash(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def finite(value, name, lower=None, upper=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError(f"{name} must be a finite number")
    if lower is not None and value < lower or upper is not None and value > upper:
        raise ValueError(f"{name} is outside [{lower}, {upper}]")
    return float(value)


def vector(value, count, name):
    if not isinstance(value, (list, tuple)) or len(value) != count:
        raise ValueError(f"{name} needs {count} numbers")
    return [finite(x, name) for x in value]


def font_check(family, text):
    if not isinstance(family, str) or not family.strip():
        raise ValueError("fontfamily must be a non-empty installed family name")
    path = font_manager.findfont(font_manager.FontProperties(family=[family]), fallback_to_default=False)
    cmap = font_manager.get_font(path).get_charmap()
    absent = sorted({ord(c) for c in text if not c.isspace()} - set(cmap))
    if absent:
        raise ValueError("Font lacks glyphs: " + ", ".join(f"U+{x:04X}" for x in absent[:20]))
    return path


def choose_font():
    for name in ("Microsoft YaHei", "PingFang SC", "Hiragino Sans GB", "SimHei", "Noto Sans CJK SC", "DejaVu Sans"):
        try:
            font_manager.findfont(font_manager.FontProperties(family=name), fallback_to_default=False)
            return name
        except ValueError:
            pass
    return "DejaVu Sans"


class CompositeFurniture:
    """Rigid cartographic furniture (e.g. true-north arrow, scale bar).
    Cannot be split apart; moves and styles as a single constrained unit.
    """
    def __init__(self, figure, axes, artists, position, color="#283d48", fontsize=8.0,
                 reposition=None, recolor=None, resize_font=None, zorder=100.0):
        self.figure = figure
        self.axes = axes
        self._artists = list(artists)
        self._position = [float(position[0]), float(position[1])]
        self._color = colors.to_hex(color, keep_alpha=True)
        self._fontsize = float(fontsize)
        self._visible = True
        self._zorder = float(zorder)
        self._reposition = reposition
        self._recolor = recolor
        self._resize_font = resize_font
        self._gid = None

    def set_gid(self, gid):
        self._gid = gid
        for idx, artist in enumerate(self._artists):
            artist.set_gid(f"{gid}.{idx}")

    def set_picker(self, value):
        for artist in self._artists:
            try: artist.set_picker(value)
            except Exception: pass

    def get_visible(self): return self._visible
    def set_visible(self, value):
        self._visible = bool(value)
        for artist in self._artists: artist.set_visible(self._visible)

    def get_zorder(self): return self._zorder
    def set_zorder(self, value):
        self._zorder = float(value)
        for artist in self._artists: artist.set_zorder(self._zorder)

    def get_position(self): return list(self._position)
    def set_position(self, pos):
        pos = [float(pos[0]), float(pos[1])]
        if self._reposition is not None:
            self._reposition(pos)
        self._position = pos

    def get_color(self): return self._color
    def set_color(self, color):
        hex_color = colors.to_hex(color, keep_alpha=True)
        if self._recolor is not None:
            self._recolor(hex_color)
        self._color = hex_color

    def get_fontsize(self): return self._fontsize
    def set_fontsize(self, size):
        size = float(size)
        if self._resize_font is not None:
            self._resize_font(size)
        self._fontsize = size

    def get_transform(self):
        return self.axes.transAxes

    def contains(self, event):
        for artist in self._artists:
            try:
                hit, info = artist.contains(event)
                if hit: return True, info
            except Exception:
                pass
        return False, {}

    def get_window_extent(self, renderer):
        from matplotlib.transforms import Bbox
        boxes = [a.get_window_extent(renderer) for a in self._artists if a.get_visible()]
        if not boxes:
            return Bbox.from_bounds(0, 0, 0, 0)
        return Bbox.union(boxes)


def kind_of(artist):
    if isinstance(artist, CompositeFurniture): return "furniture"
    if isinstance(artist, Legend): return "legend"
    if isinstance(artist, Text): return "text"
    if isinstance(artist, Axes): return "axes"
    if isinstance(artist, AxesImage): return "image"
    if isinstance(artist, Collection): return "collection"
    if isinstance(artist, Line2D): return "line"
    if isinstance(artist, Patch): return "patch"
    raise TypeError(f"Unsupported editable object: {type(artist).__name__}")


def _compact_rgba(array):
    arr = np.asarray(array, dtype=float)
    if arr.size == 0:
        return []
    if arr.ndim == 2 and len(arr) > 1 and np.allclose(arr, arr[0]):
        return [arr[0].tolist()]
    return arr.tolist()


def _compact_floats(values):
    arr = np.asarray(values, dtype=float)
    if arr.size == 0:
        return []
    if arr.ndim == 1 and len(arr) > 1 and np.allclose(arr, arr[0]):
        return [float(arr[0])]
    return arr.tolist()


def _mapped_color_property(artist):
    if isinstance(artist, Collection) and artist.get_array() is not None:
        return "edgecolor" if isinstance(artist, LineCollection) else "facecolor"
    return None


COMMON = {"visible", "zorder"}
PROPERTIES = {
    "text": COMMON | {"text", "fontsize", "fontfamily", "color", "fontweight", "position", "ha", "va", "rotation"},
    "legend": COMMON | {"fontsize", "fontfamily", "position", "title", "framealpha", "edgecolor", "facecolor"},
    "axes": COMMON | {"position", "framecolor", "framelinewidth"},
    "image": COMMON | {"cmap", "clim", "alpha"},
    "collection": COMMON | {"cmap", "clim", "alpha", "edgecolor", "linewidth", "facecolor"},
    "line": COMMON | {"color", "linewidth", "alpha", "linestyle"},
    "patch": COMMON | {"edgecolor", "facecolor", "linewidth", "alpha"},
    "furniture": COMMON | {"position", "color", "fontsize"},
}


class EditableScene:
    """One persistent Figure; style edits never invoke the data/factory builder."""
    def __init__(self, figure, objects=None, provenance=None, colorbars=None):
        if not isinstance(figure, Figure):
            raise TypeError("figure must be a matplotlib.figure.Figure")
        self.figure = figure
        self.export_size_inches = figure.get_size_inches().tolist()
        if not hasattr(figure.canvas, 'get_renderer'):
            from matplotlib.backends.backend_agg import FigureCanvasAgg
            FigureCanvasAgg(figure)
        figure.canvas.draw()
        self.objects = {}
        self.provenance = copy.deepcopy(provenance or {})
        self.provenance.setdefault('software', software_versions())
        self.colorbars = colorbars or {}
        self.locked_properties = {}
        self.warnings = []
        self.revision = 0
        self.undo_stack = []
        self.redo_stack = []
        self.log = []
        self.processed_requests = {}
        self.metric_values = {}
        self.baseline = None
        for key, obj in (objects or {}).items():
            self.register(key, obj)
        if not self.objects:
            self.discover()
        self.baseline = self.snapshot()

    @classmethod
    def from_figure(cls, figure, objects=None, provenance=None, colorbars=None):
        return cls(figure, objects, provenance, colorbars)

    def register(self, key, artist):
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,119}", key):
            raise ValueError("Object IDs must be stable ASCII names, e.g. map.main or title")
        if key in self.objects:
            raise ValueError(f"Duplicate object ID: {key}")
        if artist.figure is not self.figure:
            raise ValueError("Registered object belongs to another Figure")
        kind_of(artist)
        if isinstance(artist, Text) and artist.axes is not None:
            ax = artist.axes
            for axis in (ax.xaxis, ax.yaxis):
                if artist is axis.label:
                    xy = ax.transAxes.inverted().transform(artist.get_transform().transform(artist.get_position()))
                    axis.set_label_coords(float(xy[0]), float(xy[1]))
        artist.set_gid(key)
        self.objects[key] = artist
        try: artist.set_picker(True)
        except Exception: pass
        return artist

    def discover(self):
        """Conservative discovery; project factories should register semantic IDs."""
        for i, ax in enumerate(self.figure.axes):
            self.register(f"axes.{i}", ax)
            if ax.title.get_text(): self.register(f"title.{i}", ax.title)
            if ax.xaxis.label.get_text(): self.register(f"xlabel.{i}", ax.xaxis.label)
            if ax.yaxis.label.get_text(): self.register(f"ylabel.{i}", ax.yaxis.label)
            if ax.get_legend(): self.register(f"legend.{i}", ax.get_legend())
            for j, text in enumerate(ax.texts): self.register(f"annotation.{i}.{j}", text)
        for i, text in enumerate(self.figure.texts): self.register(f"figuretext.{i}", text)
        for i, legend in enumerate(self.figure.legends): self.register(f"figurelegend.{i}", legend)

    def properties(self, key):
        obj = self.objects[key]
        kind = kind_of(obj)
        data = {"visible": bool(obj.get_visible()), "zorder": float(obj.get_zorder())}
        if kind == "text":
            data.update(text=obj.get_text(), fontsize=float(obj.get_fontsize()), fontfamily=obj.get_fontfamily()[0],
                        fontweight=obj.get_fontweight(), color=colors.to_hex(obj.get_color(), keep_alpha=True),
                        position=[float(x) for x in obj.get_position()], ha=obj.get_ha(), va=obj.get_va(), rotation=float(obj.get_rotation()))
        elif kind == "legend":
            texts = obj.get_texts()
            frame = obj.get_frame()
            pos = self.figure.transFigure.inverted().transform(obj.get_window_extent(self.figure.canvas.get_renderer()).get_points()[0])
            data.update(fontsize=float(texts[0].get_fontsize()) if texts else 10.,
                        fontfamily=texts[0].get_fontfamily()[0] if texts else choose_font(),
                        title=obj.get_title().get_text(), position=pos.tolist(),
                        framealpha=frame.get_alpha() if frame.get_alpha() is not None else 1.,
                        edgecolor=colors.to_hex(frame.get_edgecolor(), keep_alpha=True),
                        facecolor=colors.to_hex(frame.get_facecolor(), keep_alpha=True))
        elif kind == "axes":
            spine = next(iter(obj.spines.values()))
            data.update(position=list(obj.get_position().bounds), framecolor=colors.to_hex(spine.get_edgecolor(), keep_alpha=True),
                        framelinewidth=float(spine.get_linewidth()))
        elif kind == "furniture":
            data.update(position=obj.get_position(), color=obj.get_color(), fontsize=obj.get_fontsize())
        else:
            if "alpha" in PROPERTIES[kind]: data["alpha"] = obj.get_alpha() if obj.get_alpha() is not None else 1.
            if kind in ("image", "collection"):
                is_rgb_image = kind == "image" and obj.get_array() is not None and getattr(obj.get_array(), "ndim", 2) == 3
                if not is_rgb_image:
                    data["cmap"] = obj.get_cmap().name
                    low, high = obj.get_clim()
                    if low is not None and high is not None: data["clim"] = [float(low), float(high)]
            if kind == "line":
                data.update(color=colors.to_hex(obj.get_color(), keep_alpha=True), linewidth=float(obj.get_linewidth()), linestyle=obj.get_linestyle())
            if kind == "patch":
                data.update(facecolor=colors.to_hex(obj.get_facecolor(), keep_alpha=True), edgecolor=colors.to_hex(obj.get_edgecolor(), keep_alpha=True), linewidth=float(obj.get_linewidth()))
            # Collections may contain per-feature colours/widths. Collapse uniform
            # arrays and omit colormapped arrays derived from array+cmap+clim.
            if kind == "collection":
                mapped = _mapped_color_property(obj)
                if mapped != "facecolor":
                    data["facecolor"] = _compact_rgba(obj.get_facecolors())
                if mapped != "edgecolor":
                    data["edgecolor"] = _compact_rgba(obj.get_edgecolors())
                data["linewidth"] = _compact_floats(obj.get_linewidths())
        return data

    def snapshot(self):
        return {"objects": {key: self.properties(key) for key in self.objects}, "figure": {"size_inches": list(self.export_size_inches)}}

    def allowed_properties(self, key):
        obj = self.objects[key]
        allowed = PROPERTIES[kind_of(obj)] - set(self.locked_properties.get(key, []))
        if getattr(obj, 'arrow_patch', None) is not None:
            allowed -= {'position', 'rotation'}
        mapped = _mapped_color_property(obj)
        if mapped is not None:
            allowed.discard(mapped)
        return allowed

    def list_objects(self):
        return [{"id": key, "kind": kind_of(obj), "allowed": sorted(self.allowed_properties(key)), "properties": self.properties(key),
                 "coordinates": "figure_fraction" if isinstance(obj, (Legend, Axes)) else "axes_fraction" if isinstance(obj, CompositeFurniture) else "artist_transform"}
                for key, obj in self.objects.items()]

    def _validate(self, key, patch, internal=False):
        if key not in self.objects: raise ValueError(f"Unknown object: {key}")
        if not isinstance(patch, dict) or not patch: raise ValueError("patch must be a non-empty object")
        obj = self.objects[key]
        kind = kind_of(obj)
        unknown = set(patch) - (PROPERTIES[kind] if internal else self.allowed_properties(key))
        if unknown: raise ValueError(f"Unsupported properties for {kind}: {sorted(unknown)}")
        result = copy.deepcopy(patch)
        for name, value in result.items():
            if name == "visible" and not isinstance(value, bool): raise ValueError("visible must be boolean")
            if name in {"fontsize", "linewidth", "framelinewidth", "rotation", "zorder", "alpha", "framealpha"}:
                if internal and kind == "collection" and name == "linewidth": continue
                limits = (1, 200) if name == "fontsize" else (0, 1) if name in {"alpha", "framealpha"} else (0, 20) if "linewidth" in name else (-10000, 10000)
                result[name] = finite(value, name, *limits)
            if name in {"color", "edgecolor", "facecolor", "framecolor"}:
                if not (internal and kind == "collection" and isinstance(value, list)):
                    if not colors.is_color_like(value): raise ValueError(f"Invalid colour: {value}")
            if name in {"text", "title"} and (not isinstance(value, str) or len(value) > 10000): raise ValueError("text/title must be a bounded string")
            if name == "position":
                p = vector(value, 4 if kind == "axes" else 2, name)
                if kind == "axes" and (p[2] <= 0 or p[3] <= 0 or min(p) < 0 or p[0] + p[2] > 1.001 or p[1] + p[3] > 1.001):
                    raise ValueError("Axes frame must fit within figure fractions [x,y,width,height]")
                if kind == "legend" and any(x < 0 or x > 1 for x in p): raise ValueError("Legend anchor must fit within the figure")
                if kind == "furniture" and any(x < 0 or x > 1 for x in p): raise ValueError("Furniture anchor must fit within axes fraction [0, 1]")
                result[name] = p
            if name == "clim":
                p = vector(value, 2, name)
                if p[0] >= p[1]: raise ValueError("clim needs min < max")
                result[name] = p
            if name == "cmap":
                import matplotlib
                if not isinstance(value, str): raise ValueError("Unknown colour map")
                if value not in matplotlib.colormaps and not (internal and value == obj.get_cmap().name):
                    raise ValueError("Unknown colour map")
            if name == "ha" and value not in {"left", "center", "right"}: raise ValueError("Invalid ha")
            if name == "va" and value not in {"top", "center", "bottom", "baseline", "center_baseline"}: raise ValueError("Invalid va")
            if name == "fontweight" and value not in {"normal", "bold", "light", "medium", "semibold", "heavy", "black", 100, 200, 300, 400, 500, 600, 700, 800, 900}: raise ValueError("Invalid fontweight")
            if name == "linestyle" and value not in {"-", "--", "-.", ":", "", "None", "none"}: raise ValueError("Invalid linestyle")
        if kind in {"text", "legend"} and ("fontfamily" in result or "text" in result or "title" in result):
            text = result.get("text", obj.get_text()) if kind == "text" else result.get("title", obj.get_title().get_text()) + "".join(t.get_text() for t in obj.get_texts())
            family = result.get("fontfamily", self.properties(key)["fontfamily"])
            font_check(family, text)
        return result

    def _apply(self, key, patch):
        obj = self.objects[key]
        kind = kind_of(obj)
        mapped = _mapped_color_property(obj)
        for name, value in patch.items():
            if name in COMMON: getattr(obj, f"set_{name}")(value)
            elif kind == "collection" and name == mapped: continue
            elif kind == "text":
                getattr(obj, "set_" + name)(value)
                if name == "position" and obj.axes is not None and obj is obj.axes.title:
                    obj.axes._autotitlepos = False  # stop Matplotlib repositioning a dragged axes title
            elif kind == "legend":
                if name == "position":
                    obj.set_loc("lower left")
                    obj.set_bbox_to_anchor(value, transform=self.figure.transFigure)
                    obj.borderaxespad = 0
                elif name in {"fontfamily", "fontsize"}:
                    for text in list(obj.get_texts()) + [obj.get_title()]: getattr(text, "set_" + name)(value)
                elif name == "title": obj.set_title(value)
                else: getattr(obj.get_frame(), "set_" + ("alpha" if name == "framealpha" else name))(value)
            elif kind == "axes":
                if name == "position":
                    self.figure.set_layout_engine(None)
                    obj.set_position(value)
                else:
                    for spine in obj.spines.values(): getattr(spine, "set_" + ("edgecolor" if name == "framecolor" else "linewidth"))(value)
            elif name == "clim": obj.set_clim(*value)
            elif name == "cmap" and value == obj.get_cmap().name: pass
            else: getattr(obj, "set_" + name)(value)
        if key in self.colorbars:
            self.colorbars[key].update_normal(obj)

    def restore(self, state):
        if set(state.get("objects", {})) != set(self.objects): raise ValueError("Object registry differs from saved scene; do not guess IDs")
        self.export_size_inches = vector(state["figure"]["size_inches"], 2, "size_inches")
        if min(self.export_size_inches) <= 0: raise ValueError("Export size must be positive")
        for key, patch in state["objects"].items():
            validated = self._validate(key, patch, internal=True)
            self._apply(key, validated)
        self.figure.canvas.draw()

    def edit(self, patches, expected_revision=None):
        if expected_revision is not None and expected_revision != self.revision:
            raise ValueError(f"Revision conflict: expected {expected_revision}, current {self.revision}")
        if not isinstance(patches, list) or not patches or len(patches) > 100:
            raise ValueError("patches must contain 1..100 object patches")
        validated = [(item["target"], self._validate(item["target"], item["properties"])) for item in patches]
        before = self.snapshot()
        try:
            for key, patch in validated: self._apply(key, patch)
            self.figure.canvas.draw()
        except Exception:
            self.restore(before)
            raise
        after = self.snapshot()
        self.undo_stack.append(before)
        del self.undo_stack[:-100]
        self.redo_stack.clear()
        self.revision += 1
        self.log.append({"revision": self.revision, "utc": datetime.now(timezone.utc).isoformat(), "patches": patches})
        return after

    def undo(self):
        if not self.undo_stack: raise ValueError("Nothing to undo")
        current = self.snapshot()
        prior = self.undo_stack[-1]
        self.restore(prior)
        self.undo_stack.pop()
        self.redo_stack.append(current)
        self.revision += 1

    def redo(self):
        if not self.redo_stack: raise ValueError("Nothing to redo")
        current = self.snapshot()
        following = self.redo_stack[-1]
        self.restore(following)
        self.redo_stack.pop()
        self.undo_stack.append(current)
        self.revision += 1

    def color_scale_report(self):
        report = []
        for key, values in self.metric_values.items():
            low, high = self.objects[key].get_clim()
            report.append({"target": key, "data_range": [float(values.min()), float(values.max())],
                           "display_range": [float(low), float(high)], "count": int(values.size),
                           "below": int(np.count_nonzero(values < low)), "above": int(np.count_nonzero(values > high))})
        return report

    def style_template(self, include_color_scale=False):
        if not isinstance(include_color_scale, bool): raise ValueError("include_color_scale must be boolean")
        # Never copy titles, units, category meanings, visibility or geographic extents.
        permitted = {"fontsize", "fontfamily", "fontweight", "color", "position", "ha", "va", "rotation",
                     "framealpha", "edgecolor", "facecolor", "framecolor", "framelinewidth", "cmap"}
        if include_color_scale: permitted.add("clim")
        objects = {}
        for key, obj in self.objects.items():
            allowed = self.allowed_properties(key) & permitted
            if kind_of(obj) == "collection": allowed -= {"edgecolor", "facecolor"}
            props = {p: v for p, v in self.properties(key).items() if p in allowed}
            if props: objects[key] = {"kind": kind_of(obj), "properties": props}
        return {"version": 1, "size_mm": [x * 25.4 for x in self.export_size_inches],
                "includes_color_scale": include_color_scale, "objects": objects}

    def apply_style_template(self, template, expected_revision=None, include_color_scale=False):
        if not isinstance(template, dict) or template.get("version") != 1: raise ValueError("Unsupported style template")
        if not isinstance(include_color_scale, bool): raise ValueError("include_color_scale must be boolean")
        size = vector(template.get("size_mm"), 2, "size_mm")
        for length in size: finite(length, "size_mm", 50, 1000)
        allowed = self.style_template(include_color_scale)["objects"]
        patches = []
        for key, entry in template.get("objects", {}).items():
            if key not in self.objects: raise ValueError(f"Style object ID missing: {key}; map IDs explicitly before applying")
            if not isinstance(entry, dict) or entry.get("kind") != kind_of(self.objects[key]): raise ValueError("Style object type mismatch")
            props = entry.get("properties")
            if not isinstance(props, dict): raise ValueError("Style properties must be an object")
            permitted = set(allowed.get(key, {}).get("properties", {}))
            # A template may contain an explicit shared clim; applying it needs opt-in.
            props = {p: v for p, v in props.items() if p != "clim" or include_color_scale}
            if set(props) - permitted: raise ValueError(f"Style includes semantic/locked properties for {key}")
            if props: patches.append({"target": key, "properties": props})
        size_inches = [x / 25.4 for x in size]
        size_changed = not np.allclose(self.export_size_inches, size_inches)
        if not patches and not size_changed:
            raise ValueError("Style template has no applicable properties")
        if patches:
            self.edit(patches, expected_revision)
        else:
            if expected_revision is not None and expected_revision != self.revision:
                raise ValueError(f"Revision conflict: expected {expected_revision}, current {self.revision}")
            self.undo_stack.append(self.snapshot())
            del self.undo_stack[:-100]
            self.redo_stack.clear()
            self.revision += 1
            self.log.append({"revision": self.revision, "utc": datetime.now(timezone.utc).isoformat(), "patches": []})
        self.export_size_inches = size_inches
        self.log[-1]["size_mm"] = size
        return self.snapshot()

    def audit(self):
        current_size = self.figure.get_size_inches().copy()
        resized = not np.allclose(current_size, self.export_size_inches)
        try:
            if resized:
                self.figure.set_size_inches(self.export_size_inches)
            self.figure.canvas.draw()
            renderer = self.figure.canvas.get_renderer() if hasattr(self.figure.canvas, "get_renderer") else None
            issues = list(self.warnings)
            scales = self.color_scale_report()
            for scale in scales:
                if scale["below"] or scale["above"]:
                    issues.append(f"Colour scale clips {scale['target']}: below={scale['below']}, above={scale['above']} of {scale['count']}")
            if renderer:
                frame = self.figure.bbox
                boxes = []
                for key, obj in self.objects.items():
                    if not obj.get_visible() or kind_of(obj) not in {"text", "legend", "furniture"}: continue
                    try:
                        box = obj.get_window_extent(renderer)
                        if box.width == 0 or box.height == 0: continue
                        if box.x0 < frame.x0 - 1 or box.y0 < frame.y0 - 1 or box.x1 > frame.x1 + 1 or box.y1 > frame.y1 + 1:
                            issues.append(f"Clipped furniture: {key}")
                        for other, prior in boxes:
                            if box.overlaps(prior): issues.append(f"Furniture overlap: {other} / {key}")
                        boxes.append((key, box))
                    except (AttributeError, ValueError):
                        issues.append(f"Extent unavailable: {key}")
        finally:
            if resized:
                self.figure.set_size_inches(current_size)
                self.figure.canvas.draw()
        return {"revision": self.revision, "issues": list(dict.fromkeys(issues)), "color_scales": scales,
                "checklist": {"figure_size_mm": [round(x * 25.4, 3) for x in self.export_size_inches],
                              "display_crs_declared": bool(self.provenance.get("display_crs_wkt")),
                              "input_hashes_recorded": bool(self.provenance.get("data_hashes")),
                              "layers": self.provenance.get("layers", []),
                              "manual_review": ["地图证据遮挡", "投影适用范围", "数据来源与发表要求", "最终尺寸下的文字与线宽"]},
                "scope": "registered furniture clipping/overlap at physical export size plus GIS preflight; inspect map evidence and final-size output manually"}

    def export(self, path, dpi=300, overwrite=False, jpeg_quality=95, tiff_compression="tiff_lzw", transparent=False):
        path = Path(path).resolve()
        output_format = EXPORT_FORMATS.get(path.suffix.lower())
        if output_format is None: raise ValueError("Export supports TIFF (.tif/.tiff), PNG, JPEG (.jpg/.jpeg), PDF and SVG")
        finite(dpi, "dpi", 36, 1200)
        if not isinstance(transparent, bool): raise ValueError("transparent must be boolean")
        if not isinstance(jpeg_quality, int) or isinstance(jpeg_quality, bool) or not 1 <= jpeg_quality <= 100:
            raise ValueError("jpeg_quality must be an integer in 1..100")
        if tiff_compression not in {"tiff_lzw", "tiff_adobe_deflate", "raw"}: raise ValueError("Unsupported TIFF compression")
        if output_format == "jpeg" and transparent: raise ValueError("JPEG does not support transparency; use PNG/TIFF or transparent=false")
        sidecar = path.with_suffix(path.suffix + ".manifest.json")
        if not overwrite and (path.exists() or sidecar.exists()): raise FileExistsError("Export/manifest already exists; choose a new name")
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".render-", suffix=path.suffix, dir=path.parent)
        os.close(fd)
        import matplotlib
        current_size = self.figure.get_size_inches().copy()
        try:
            self.figure.set_size_inches(self.export_size_inches)
            # Inspect the physical export size, not the resized desktop preview.
            final_audit = self.audit()
            options = {}
            if output_format == "jpeg": options["pil_kwargs"] = {"quality": jpeg_quality, "subsampling": 0}
            if output_format == "tiff": options["pil_kwargs"] = {"compression": tiff_compression}
            with matplotlib.rc_context({"svg.fonttype": "none", "pdf.fonttype": 42, "savefig.bbox": None}):
                self.figure.savefig(tmp, format=output_format, dpi=dpi, bbox_inches=None, transparent=transparent,
                                    facecolor="white" if output_format == "jpeg" else ("none" if transparent else self.figure.get_facecolor()), **options)
            os.replace(tmp, path)
        finally:
            self.figure.set_size_inches(current_size)
            self.figure.canvas.draw()
            if Path(tmp).exists(): Path(tmp).unlink()
        write_json(sidecar, {"version": VERSION, "revision": self.revision, "dpi": dpi, "format": output_format,
                            "export_options": {"transparent": transparent, "jpeg_quality": jpeg_quality, "tiff_compression": tiff_compression},
                            "size_inches": list(self.export_size_inches), "provenance": self.provenance,
                            "state": self.snapshot(), "audit": final_audit, "sha256": file_hash(path)})
        return {"path": str(path), "manifest": str(sidecar), "revision": self.revision}

    def save_session(self, folder, spec):
        folder = Path(folder)
        write_json(folder / "session.json", {"version": VERSION, "spec": spec, "provenance": self.provenance,
                   "revision": self.revision, "state": self.snapshot(), "baseline": self.baseline,
                   "undo": self.undo_stack[-100:], "redo": self.redo_stack[-100:], "log": self.log,
                   "processed_requests": self.processed_requests})
