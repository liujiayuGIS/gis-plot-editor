"""GIS files and explicitly trusted local Figure factories -> EditableScene."""
from __future__ import annotations
import copy
import importlib.util
import math
from pathlib import Path
import sys

import numpy as np
from matplotlib.figure import Figure
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.colors import Normalize, BoundaryNorm, ListedColormap
from matplotlib import colormaps, colors as mpl_colors
from matplotlib.lines import Line2D
from matplotlib.patches import Patch
from matplotlib.ticker import FuncFormatter

from scene import CompositeFurniture, EditableScene, choose_font, file_hash, finite, font_check, vector


def resolve_path(path, base):
    if not isinstance(path, str) or not path: raise ValueError("A local path is required")
    if "://" in path: raise ValueError("Remote resources are not accepted; use an approved local file")
    return (Path(base) / path).resolve() if not Path(path).is_absolute() else Path(path).resolve()


def normalise_spec(spec, base):
    spec = copy.deepcopy(spec)
    if not isinstance(spec, dict): raise ValueError("spec must be an object")
    if spec.get("mode", "gis") == "factory":
        spec["factory"] = str(resolve_path(spec["factory"], base))
        spec["data_files"] = [str(resolve_path(p, base)) for p in spec.get("data_files", [])]
    else:
        spec["mode"] = "gis"
        if not isinstance(spec.get("layers"), list) or not spec["layers"]: raise ValueError("At least one GIS layer is required")
        for layer in spec["layers"]: layer["path"] = str(resolve_path(layer["path"], base))
    return spec


def inputs(spec):
    paths = [spec["factory"]] + spec.get("data_files", []) if spec.get("mode") == "factory" else [layer["path"] for layer in spec["layers"]]
    expanded = []
    for value in paths:
        path = Path(value)
        if not path.is_file(): raise FileNotFoundError(str(path))
        expanded.append(path)
        if path.suffix.lower() == ".shp":
            required = [path.with_suffix(s) for s in (".shx", ".dbf")]
            if not all(p.exists() for p in required): raise ValueError("Shapefile requires .shp/.shx/.dbf siblings")
            expanded.extend(required)
            expanded.extend(p for p in (path.with_suffix(".prj"), path.with_suffix(".cpg")) if p.exists())
    return {str(p): file_hash(p) for p in dict.fromkeys(expanded)}


def checked_crs(actual, layer):
    from pyproj import CRS
    declared = layer.get("source_crs")
    if actual is None:
        if not declared or layer.get("crs_confirmed") is not True:
            raise ValueError(f"CRS missing for {layer['path']}; confirm source_crs and crs_confirmed=true, do not guess EPSG:4326")
        return CRS.from_user_input(declared)
    actual = CRS.from_user_input(actual)
    if declared and not actual.equals(CRS.from_user_input(declared)):
        raise ValueError("source_crs conflicts with file metadata; repair metadata explicitly before plotting")
    return actual


def check_geographic_bounds(bounds, crs):
    if crs.is_geographic:
        xmin, ymin, xmax, ymax = bounds
        if xmin < -180.0001 or xmax > 180.0001 or ymin < -90.0001 or ymax > 90.0001:
            raise ValueError("Geographic x/y out of longitude/latitude range; verify axis order and source CRS")
        if xmax - xmin > 180:
            raise ValueError("Antimeridian-crossing data requires explicit splitting; this local editor does not silently wrap it")


def legend_handles(geometry_types, color, label, linewidth=.8, point_size=20):
    """Represent each geometry family instead of depicting roads/sites as polygons."""
    families = {"point" if "Point" in kind else "line" if "Line" in kind else "polygon" for kind in geometry_types}
    handles = []
    for family in sorted(families):
        name = label if len(families) == 1 else f"{label} ({family})"
        if family == "point": handles.append(Line2D([], [], marker="o", linestyle="", color=color, markersize=math.sqrt(point_size), label=name))
        elif family == "line": handles.append(Line2D([], [], color=color, linewidth=linewidth, label=name))
        else: handles.append(Patch(facecolor=color, label=name))
    return handles


def _parse_breaks(layer, cmap_name):
    raw = layer.get("breaks")
    if not isinstance(raw, list) or len(raw) < 2:
        raise ValueError("Classified encoding requires breaks with at least 2 strictly increasing finite numbers")
    breaks = [finite(v, "breaks") for v in raw]
    if any(breaks[i] >= breaks[i + 1] for i in range(len(breaks) - 1)):
        raise ValueError("Classified breaks must be strictly increasing")
    n_bins = len(breaks) - 1
    custom_colors = layer.get("colors")
    if custom_colors is not None:
        if not isinstance(custom_colors, list) or len(custom_colors) != n_bins:
            raise ValueError(f"Classified colors must be a list of {n_bins} colours matching breaks")
        for c in custom_colors:
            if not mpl_colors.is_color_like(c):
                raise ValueError(f"Invalid classified colour: {c}")
        cmap_obj = ListedColormap(custom_colors)
    else:
        cmap_obj = colormaps[cmap_name].resampled(n_bins)
    return breaks, cmap_obj, BoundaryNorm(breaks, ncolors=n_bins), custom_colors is not None


def _format_degree(value, pos_hemisphere, neg_hemisphere):
    if abs(value) < 1e-9:
        return "0°"
    hemi = pos_hemisphere if value > 0 else neg_hemisphere
    return f"{abs(value):g}°{hemi}"


def _resolve_clim(layer, data_min, data_max, lid, notices):
    if "clim" in layer and layer["clim"] is not None:
        low, high = vector(layer["clim"], 2, "clim")
        if low >= high:
            raise ValueError("Invalid clim: min must be less than max")
        return low, high
    low, high = float(data_min), float(data_max)
    if low == high:
        low, high = low - .5, high + .5
        notices.append(f"{lid}: constant field; display scale padded, metrics unchanged")
    if not math.isfinite(low + high) or low >= high:
        raise ValueError("Invalid clim")
    return low, high


def build_gis(spec):
    from pyproj import CRS, Transformer
    import geopandas as gpd
    import rasterio
    from rasterio.vrt import WarpedVRT
    from rasterio.enums import Resampling
    from rasterio.transform import array_bounds
    from rasterio.windows import Window, from_bounds

    hashes = inputs(spec)
    if not spec.get("display_crs"): raise ValueError("display_crs must be explicitly selected for the map purpose")
    target = CRS.from_user_input(spec["display_crs"])
    extent = None
    if spec.get("extent") is not None:
        raw_extent = spec["extent"]
        if not isinstance(raw_extent, list) or len(raw_extent) != 4 or not all(not isinstance(v, bool) and isinstance(v, (float, int)) and math.isfinite(v) for v in raw_extent):
            raise ValueError("extent=[xmin,ymin,xmax,ymax] in display CRS")
        if raw_extent[0] >= raw_extent[2] or raw_extent[1] >= raw_extent[3]:
            raise ValueError("Invalid extent")
        extent = [float(v) for v in raw_extent]
    width, height = spec.get("size_mm", [180, 130])
    finite(width, "width_mm", 50, 1000); finite(height, "height_mm", 50, 1000)
    dpi = int(spec.get("preview_dpi", 110))
    finite(dpi, "preview_dpi", 36, 300)
    font = spec.get("font", choose_font())
    font_check(font, spec.get("title", ""))
    fig = Figure(figsize=(width / 25.4, height / 25.4), dpi=dpi, facecolor="white")
    FigureCanvasAgg(fig)
    ax = fig.add_axes([.10, .14, .64, .72])
    ax.set_aspect("equal", adjustable="box")
    ax.tick_params(labelsize=8, labelfontfamily=font)
    if spec.get("gridlines"):
        grid_cfg = spec["gridlines"]
        if grid_cfg is True:
            grid_cfg = {}
        elif not isinstance(grid_cfg, dict) or set(grid_cfg) - {"color", "alpha", "linestyle", "linewidth"}:
            raise ValueError("gridlines must be boolean or style object {color, alpha, linestyle, linewidth}")
        g_color = grid_cfg.get("color", "#9aa5b1")
        if not mpl_colors.is_color_like(g_color): raise ValueError(f"Invalid gridline colour: {g_color}")
        g_style = grid_cfg.get("linestyle", "--")
        if g_style not in {"-", "--", "-.", ":"}: raise ValueError("Invalid gridline linestyle")
        ax.set_axisbelow(True)
        ax.grid(True, color=g_color, alpha=finite(grid_cfg.get("alpha", 0.55), "gridlines.alpha", 0, 1),
                linestyle=g_style, linewidth=finite(grid_cfg.get("linewidth", 0.5), "gridlines.linewidth", 0, 10))
    if spec.get("degree_labels"):
        if not target.is_geographic:
            raise ValueError("degree_labels requires a geographic display_crs")
        ax.xaxis.set_major_formatter(FuncFormatter(lambda v, _: _format_degree(v, "E", "W")))
        ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: _format_degree(v, "N", "S")))
    x_unit = target.axis_info[0].unit_name if len(target.axis_info) > 0 else "map units"
    y_unit = target.axis_info[1].unit_name if len(target.axis_info) > 1 else x_unit
    ax.set_xlabel("Longitude (°)" if target.is_geographic else f"X ({x_unit})", fontfamily=font)
    ax.set_ylabel("Latitude (°)" if target.is_geographic else f"Y ({y_unit})", fontfamily=font)
    title = fig.text(.5, .95, spec.get("title", ""), ha="center", va="top", fontsize=13, fontfamily=font)
    objects = {"map.main": ax, "title": title, "map.xlabel": ax.xaxis.label, "map.ylabel": ax.yaxis.label}
    colorbars, records, notices, handles, metrics, locked_keys = {}, [], [], [], {}, {}
    layer_ids = set()
    for index, layer in enumerate(spec["layers"]):
        lid = layer.get("id", f"layer{index}")
        if lid in layer_ids: raise ValueError("Layer IDs must be unique")
        layer_ids.add(lid)
        path = Path(layer["path"])
        suffix = path.suffix.lower()
        zorder = finite(layer.get("zorder", index + 1), "zorder", -100, 1000)
        opacity = finite(layer.get("alpha", 1.), "alpha", 0, 1)
        cmap_name = layer.get("cmap", "viridis")
        if cmap_name not in colormaps: raise ValueError("Unknown colormap")
        record = {"id": lid, "path": str(path), "sha256": hashes[str(path)], "source": layer.get("source", "user local file")}
        if suffix in {".geojson", ".json", ".shp", ".gpkg"}:
            data = gpd.read_file(path, **({"layer": layer["layer"]} if layer.get("layer") else {}))
            source = checked_crs(data.crs, layer)
            if data.crs is None: data = data.set_crs(source)
            if data.empty: raise ValueError(f"Empty vector layer: {lid}")
            missing = data.geometry.isna() | data.geometry.is_empty
            invalid = ~data.geometry.is_valid & ~missing
            if missing.any() or invalid.any(): raise ValueError(f"{lid}: {int(missing.sum())} missing/empty and {int(invalid.sum())} invalid geometries; resolve explicitly")
            if not np.isfinite(data.total_bounds).all(): raise ValueError("Non-finite geometry bounds")
            check_geographic_bounds(data.total_bounds, source)
            projected = data.to_crs(target)
            if not np.isfinite(projected.total_bounds).all(): raise ValueError("Non-finite transformed geometry; target CRS may be unsuitable")
            field = layer.get("field")
            start = len(ax.collections)
            kwargs = {"ax": ax, "alpha": opacity, "zorder": zorder, "edgecolor": layer.get("edgecolor", "#596673"),
                      "linewidth": finite(layer.get("linewidth", .5), "linewidth", 0, 10), "markersize": finite(layer.get("point_size", 20), "point_size", 1, 5000),
                      "aspect": None}
            mappable, cb_kwargs, mappable_locks = None, {}, set()
            if not field:
                projected.plot(color=layer.get("color", "#83a8b6"), **kwargs)
                handles.extend(legend_handles(data.geom_type.unique(), layer.get("color", "#83a8b6"), layer.get("label", lid), kwargs["linewidth"], kwargs["markersize"]))
            else:
                if field not in data: raise ValueError(f"Missing field {field}")
                encoding = layer.get("encoding")
                if encoding not in {"continuous", "categorical", "classified"}: raise ValueError("Field requires explicit encoding: continuous, categorical or classified")
                values = data[field]
                record["missing_values"] = int(values.isna().sum())
                if encoding == "categorical":
                    categories = layer.get("categories")
                    mapping = layer.get("colors")
                    if not isinstance(categories, list) or not categories or not isinstance(mapping, dict) or not mapping or not set(str(x) for x in values.dropna()).issubset(set(categories)):
                        raise ValueError("Categorical encoding requires explicit categories (string order) and complete colors mapping")
                    if len(set(categories)) != len(categories): raise ValueError("Categorical categories must not contain duplicates")
                    if set(mapping) != set(categories): raise ValueError("Colors must cover exactly the categories")
                    cat_index = {c: i for i, c in enumerate(categories)}
                    cat_values = values.map(lambda x: cat_index[str(x)] if not __import__('pandas').isna(x) else np.nan)
                    color_map = ListedColormap([mapping[c] for c in categories])
                    norm = BoundaryNorm(np.arange(len(categories) + 1) - .5, len(categories))
                    projected.assign(__plotvalue=cat_values).plot(column="__plotvalue", cmap=color_map, norm=norm,
                      missing_kwds={"color": layer.get("missing_color", "#d6d6d6"), "label": "No data"}, **kwargs)
                    for c in categories:
                        handles.extend(legend_handles(data.geom_type.unique(), mapping[c], c, kwargs["linewidth"], kwargs["markersize"]))
                    if values.isna().any(): handles.extend(legend_handles(data.geom_type.unique(), layer.get("missing_color", "#d6d6d6"), layer.get("missing_label", "No data"), kwargs["linewidth"], kwargs["markersize"]))
                    record.update(field=field, encoding=encoding, categories=categories, colors=mapping)
                else:
                    try: numeric = values.to_numpy(dtype=float)
                    except (ValueError, TypeError): raise ValueError("Continuous/classified field must be numeric")
                    valid = numeric[np.isfinite(numeric)]
                    if not len(valid): raise ValueError("No finite metric values")
                    if np.isinf(numeric).any(): raise ValueError("Infinite metric values must be resolved explicitly")
                    cb_kwargs = {}
                    mappable_locks = set()
                    if encoding == "classified":
                        breaks, plot_cmap, norm, has_custom_colors = _parse_breaks(layer, cmap_name)
                        cb_kwargs = {"boundaries": breaks, "ticks": breaks}
                        mappable_locks = {"cmap", "clim"} if has_custom_colors else {"clim"}
                        record.update(field=field, encoding=encoding, range=[float(valid.min()), float(valid.max())], breaks=breaks, units=layer.get("units", "unspecified"))
                    else:
                        low, high = _resolve_clim(layer, valid.min(), valid.max(), lid, notices)
                        plot_cmap, norm = cmap_name, Normalize(low, high)
                        record.update(field=field, encoding=encoding, range=[float(valid.min()), float(valid.max())], clim=[low, high], units=layer.get("units", "unspecified"))
                    projected.plot(column=field, cmap=plot_cmap, norm=norm,
                        missing_kwds={"color": layer.get("missing_color", "#d6d6d6"), "label": "No data"}, **kwargs)
                    if values.isna().any():
                        handles.extend(legend_handles(data.geom_type.unique(), layer.get("missing_color", "#d6d6d6"), layer.get("missing_label", "No data"), kwargs["linewidth"], kwargs["markersize"]))
                    if not layer.get("units"): notices.append(f"{lid}: metric units unspecified; confirm before publication")
                    mappable = next((c for c in ax.collections[start:] if c.get_array() is not None), None)
            added = ax.collections[start:]
            for j, obj in enumerate(added):
                obj_key = f"layer.{lid}.{j}"
                objects[obj_key] = obj
                if obj is not mappable:
                    # Single-colour, categorical, and continuous NoData proxy layers
                    # must keep their colours locked so proxy legend entries never drift.
                    locked_keys[obj_key] = {'facecolor', 'edgecolor', 'cmap', 'clim'}
                elif mappable_locks:
                    locked_keys[obj_key] = set(mappable_locks)
            record.update(source_crs=source.to_wkt(), count=len(data), bounds=list(projected.total_bounds))
            if mappable is not None:
                key = next(key for key, obj in objects.items() if obj is mappable)
                cax = fig.add_axes([.77, .16 + .15 * len(colorbars), .025, .44])
                cax.tick_params(labelsize=8, labelfontfamily=font)
                bar = fig.colorbar(mappable, cax=cax, **cb_kwargs)
                bar.set_label(f"{field} ({layer.get('units', 'units unspecified')})", fontfamily=font)
                colorbars[key] = bar
                metrics[key] = valid.copy()
                objects[f"colorbar.{lid}"] = cax
                objects[f"colorbarlabel.{lid}"] = cax.yaxis.label
        elif suffix in {".tif", ".tiff"}:
            with rasterio.open(path) as source_file:
                source = checked_crs(source_file.crs, layer)
                check_geographic_bounds(source_file.bounds, source)
                rgb_bands = layer.get("bands")
                if rgb_bands is not None:
                    if not isinstance(rgb_bands, list) or len(rgb_bands) != 3 or any(not isinstance(b, int) or isinstance(b, bool) or b < 1 or b > source_file.count for b in rgb_bands):
                        raise ValueError("RGB raster bands must be 3 valid 1-based band indices")
                else:
                    band = layer.get("band", 1)
                    if not isinstance(band, int) or isinstance(band, bool) or band < 1 or band > source_file.count: raise ValueError("Raster band out of range")
                method = layer.get("resampling")
                if method not in {"nearest", "bilinear"}: raise ValueError("Raster requires explicit resampling=nearest or bilinear")
                if layer.get("encoding") == "categorical":
                    raise ValueError("Categorical raster requires an explicit discrete legend factory; do not render it as continuous")
                max_edge = int(layer.get("preview_max_edge", 1600))
                finite(max_edge, "preview_max_edge", 100, 4000)
                with WarpedVRT(source_file, src_crs=source, crs=target, resampling=getattr(Resampling, method)) as vrt:
                    full_bounds = [float(vrt.bounds.left), float(vrt.bounds.bottom), float(vrt.bounds.right), float(vrt.bounds.top)]
                    read_window, win_transform, src_w, src_h = None, vrt.transform, vrt.width, vrt.height
                    if extent is not None:
                        ix0, iy0 = max(extent[0], full_bounds[0]), max(extent[1], full_bounds[1])
                        ix1, iy1 = min(extent[2], full_bounds[2]), min(extent[3], full_bounds[3])
                        if ix0 < ix1 and iy0 < iy1:
                            win = from_bounds(ix0, iy0, ix1, iy1, transform=vrt.transform)
                            col0 = max(0, math.floor(win.col_off))
                            row0 = max(0, math.floor(win.row_off))
                            col1 = min(vrt.width, math.ceil(win.col_off + win.width))
                            row1 = min(vrt.height, math.ceil(win.row_off + win.height))
                            if col1 > col0 and row1 > row0:
                                read_window = Window(col0, row0, col1 - col0, row1 - row0)
                                win_transform = vrt.window_transform(read_window)
                                src_w, src_h = int(read_window.width), int(read_window.height)
                    scale = min(1., max_edge / max(src_w, src_h))
                    h, w = max(1, round(src_h * scale)), max(1, round(src_w * scale))
                    from affine import Affine
                    resize = Affine.scale(src_w / w, src_h / h)
                    transform = win_transform @ resize if hasattr(win_transform, '__matmul__') else win_transform * resize
                    left, bottom, right, top = array_bounds(h, w, transform)
                    key = f"layer.{lid}.0"
                    if rgb_bands is not None:
                        rgb = vrt.read(rgb_bands, window=read_window, out_shape=(3, h, w), masked=True, resampling=getattr(Resampling, method))
                        valid_mask = (~np.ma.getmaskarray(rgb)).all(axis=0) & np.isfinite(rgb.data).all(axis=0)
                        if not valid_mask.any(): raise ValueError("RGB raster contains no finite unmasked pixels")
                        if layer.get("stretch") is not None:
                            s_low, s_high = vector(layer["stretch"], 2, "stretch")
                            if s_low >= s_high: raise ValueError("RGB stretch requires min < max")
                            norm_rgb = np.clip((rgb.data.astype(float) - s_low) / (s_high - s_low), 0.0, 1.0)
                        elif rgb.dtype == np.uint8:
                            norm_rgb = rgb.data.astype(float) / 255.0
                        else:
                            sample = rgb.data[:, valid_mask].astype(float)
                            s_low, s_high = float(sample.min()), float(sample.max())
                            norm_rgb = np.zeros_like(rgb.data, dtype=float) if s_low == s_high else np.clip((rgb.data.astype(float) - s_low) / (s_high - s_low), 0.0, 1.0)
                        rgba = np.empty((h, w, 4), dtype=float)
                        rgba[..., :3] = np.moveaxis(norm_rgb, 0, -1)
                        rgba[..., 3] = valid_mask.astype(float)
                        im = ax.imshow(rgba, extent=[left, right, bottom, top], interpolation="nearest", alpha=opacity, zorder=zorder)
                        objects[key] = im
                        locked_keys[key] = {"cmap", "clim"}
                        record.update(source_crs=source.to_wkt(), bands=rgb_bands, encoding="rgb",
                                      source_shape=[source_file.height, source_file.width], display_shape=[h, w],
                                      resampling=method, bounds=full_bounds,
                                      nodata=source_file.nodata if source_file.nodata is None or math.isfinite(source_file.nodata) else "nonfinite")
                    else:
                        values = vrt.read(band, window=read_window, out_shape=(h, w), masked=True, resampling=getattr(Resampling, method))
                        values = np.ma.masked_invalid(values)
                        if values.count() == 0: raise ValueError("Raster contains no finite unmasked values")
                        cb_kwargs = {}
                        if layer.get("encoding") == "classified":
                            breaks, plot_cmap, norm, has_custom_colors = _parse_breaks(layer, cmap_name)
                            im = ax.imshow(values, extent=[left, right, bottom, top], cmap=plot_cmap, norm=norm,
                                           interpolation="nearest", alpha=opacity, zorder=zorder)
                            cb_kwargs = {"boundaries": breaks, "ticks": breaks}
                            locked_keys[key] = {"cmap", "clim"} if has_custom_colors else {"clim"}
                            record.update(encoding="classified", breaks=breaks)
                        else:
                            low, high = _resolve_clim(layer, values.min(), values.max(), lid, notices)
                            im = ax.imshow(values, extent=[left, right, bottom, top], cmap=cmap_name, vmin=low, vmax=high,
                                           interpolation="nearest", alpha=opacity, zorder=zorder)
                            record.update(encoding="continuous", clim=[low, high])
                        objects[key] = im
                        cax = fig.add_axes([.77, .16 + .15 * len(colorbars), .025, .44])
                        cax.tick_params(labelsize=8, labelfontfamily=font)
                        bar = fig.colorbar(im, cax=cax, **cb_kwargs)
                        bar.set_label(layer.get("label", f"{lid} ({layer.get('units', 'units unspecified')})"), fontfamily=font)
                        colorbars[key] = bar
                        metrics[key] = np.asarray(values.compressed()).copy()
                        objects[f"colorbar.{lid}"] = cax
                        objects[f"colorbarlabel.{lid}"] = cax.yaxis.label
                        record.update(source_crs=source.to_wkt(), band=band, source_shape=[source_file.height, source_file.width],
                                      display_shape=[h, w], resampling=method, range=[float(values.min()), float(values.max())],
                                      bounds=full_bounds, nodata=source_file.nodata if source_file.nodata is None or math.isfinite(source_file.nodata) else "nonfinite")
                    if read_window is not None:
                        record["windowed_bounds"] = [left, bottom, right, top]
                    if scale < 1: notices.append(f"{lid}: preview downsampled to {w}x{h}; high DPI export does not restore source raster detail")
        else: raise ValueError(f"Unsupported GIS format: {suffix}")
        records.append(record)
    if len(colorbars) > 1:
        raise ValueError("Multiple continuous layers need an explicit multi-panel factory; do not overlap colorbars")
    if extent is not None:
        ax.set_xlim(extent[0], extent[2]); ax.set_ylim(extent[1], extent[3])
        for rec in records:
            b = rec["bounds"]
            if b[0] < extent[0] or b[1] < extent[1] or b[2] > extent[2] or b[3] > extent[3]: notices.append(f"{rec['id']}: viewport clips layer bounds; confirm intentional study-area crop")
    if handles:
        legend_anchor = (.77, .66) if colorbars else (.77, .55)
        legend = fig.legend(handles=handles, loc="lower left", bbox_to_anchor=legend_anchor, borderaxespad=0,
                            prop={"family": font, "size": 8})
        objects["legend"] = legend
    if target.is_geographic: notices.append("Geographic display has position-dependent scale; no constant metre scale bar added")
    extra_texts = []
    if spec.get("north_arrow"):
        fig.canvas.draw()
        na_cfg = spec["north_arrow"] if isinstance(spec["north_arrow"], dict) else {}
        origin = vector(na_cfg.get("position", [.92, .80]), 2, "north_arrow.position")
        na_color = na_cfg.get("color", "#283d48")
        na_size = finite(na_cfg.get("fontsize", 9), "north_arrow.fontsize", 4, 48)
        inverse = Transformer.from_crs(target, target.geodetic_crs, always_xy=True)
        forward = Transformer.from_crs(target.geodetic_crs, target, always_xy=True)

        def _north_endpoint(pos):
            x, y = ax.transData.inverted().transform(ax.transAxes.transform(pos))
            lon, lat = inverse.transform(x, y)
            if not (math.isfinite(lon) and math.isfinite(lat)):
                raise ValueError("True north direction cannot be resolved at this location")
            nx, ny = forward.transform(lon, min(89.999, lat + .01))
            delta = ax.transData.transform([nx, ny]) - ax.transData.transform([x, y])
            length = np.linalg.norm(delta)
            if not np.isfinite(length) or length < 1e-12:
                raise ValueError("True north direction cannot be resolved")
            delta = delta / length * (.065 * ax.bbox.height)
            endpoint = ax.transAxes.inverted().transform(ax.transAxes.transform(pos) + delta)
            return [float(endpoint[0]), float(endpoint[1])], [float(lon), float(lat)]

        endpoint, evaluated_at = _north_endpoint(origin)
        arrow = ax.annotate("N", xy=endpoint, xytext=origin, xycoords="axes fraction", textcoords="axes fraction",
                            arrowprops={"arrowstyle": "->", "color": na_color}, color=na_color,
                            ha="center", va="center", fontsize=na_size, fontfamily=font, zorder=100)

        def _move_north(pos):
            ep, _ = _north_endpoint(pos)
            arrow.xy = tuple(ep)
            arrow.set_position(tuple(pos))

        def _color_north(c):
            arrow.set_color(c)
            if arrow.arrow_patch is not None:
                arrow.arrow_patch.set_color(c)

        objects["north_arrow"] = CompositeFurniture(
            fig, ax, [arrow], origin, color=na_color, fontsize=na_size,
            reposition=_move_north, recolor=_color_north, resize_font=arrow.set_fontsize, zorder=100.0,
        )
        extra_texts.append("N")
        records.append({"furniture": "true_north", "evaluated_at": evaluated_at, "placement": origin})
    if spec.get("scale_bar_m") is not None:
        if not target.is_projected or not target.axis_info: raise ValueError("Scale bar requires a projected CRS and declared local length")
        metres = finite(spec["scale_bar_m"], "scale_bar_m", .001, 1e8)
        conversion = target.axis_info[0].unit_conversion_factor
        sb_pos = vector(spec.get("scale_bar_position", [.08, .10]), 2, "scale_bar_position")
        sb_color = "#283d48"
        length = metres / conversion
        xmin, xmax = ax.get_xlim()
        if length > .4 * (xmax - xmin): raise ValueError("Scale bar is too long for viewport")
        inv = Transformer.from_crs(target, target.geodetic_crs, always_xy=True)

        def _scale_anchor(pos):
            x0, x1 = ax.get_xlim(); y0, y1 = ax.get_ylim()
            px, py = x0 + pos[0] * (x1 - x0), y0 + pos[1] * (y1 - y0)
            lon1, lat1 = inv.transform(px, py); lon2, lat2 = inv.transform(px + length, py)
            actual_m = target.get_geod().inv(lon1, lat1, lon2, lat2)[2]
            if not math.isfinite(actual_m) or abs(actual_m / metres - 1) > .02:
                raise ValueError("Local projection scale distortion exceeds 2%; choose a suitable local CRS/scale method")
            return px, py, actual_m

        x, y, actual = _scale_anchor(sb_pos)
        sb_text = f"{metres / 1000:g} km" if metres >= 1000 else f"{metres:g} m"
        bar_line = ax.plot([x, x + length], [y, y], color=sb_color, lw=2, zorder=100)[0]
        bar_label = ax.text(x + length / 2, y, sb_text, ha="center", va="bottom", color=sb_color, fontfamily=font, fontsize=8, zorder=100)

        def _move_scale(pos):
            nx, ny, _ = _scale_anchor(pos)
            bar_line.set_data([nx, nx + length], [ny, ny])
            bar_label.set_position((nx + length / 2, ny))

        def _color_scale(c):
            bar_line.set_color(c)
            bar_label.set_color(c)

        objects["scale_bar"] = CompositeFurniture(
            fig, ax, [bar_line, bar_label], sb_pos, color=sb_color, fontsize=8.0,
            reposition=_move_scale, recolor=_color_scale, resize_font=bar_label.set_fontsize, zorder=100.0,
        )
        extra_texts.append(sb_text)
        records.append({"furniture": "scale_bar", "metres": metres, "local_geodesic_metres": actual})
    rendered_text = "".join([
        spec.get("title", ""),
        ax.xaxis.label.get_text(),
        ax.yaxis.label.get_text(),
        *(str(h.get_label()) for h in handles),
        *(bar.ax.yaxis.label.get_text() for bar in colorbars.values()),
        *extra_texts,
    ])
    font_check(font, rendered_text)
    fig.canvas.draw()
    scene = EditableScene(fig, objects, {"data_hashes": hashes, "display_crs_wkt": target.to_wkt(),
                                          "layers": records, "results_locked": True,
                                          "boundary_review": "User must verify source/version and publication requirements; not an approval certificate"}, colorbars)
    scene.warnings = notices
    scene.metric_values = metrics
    scene.locked_properties.update(locked_keys)
    return scene


def build_factory(spec, trusted=False):
    if not trusted: raise ValueError("Local Python factory executes code; inspect it and explicitly pass --trusted-factory")
    hashes = inputs(spec)
    path = Path(spec["factory"])
    if path.suffix.lower() != ".py": raise ValueError("Factory must be a local .py file")
    module_spec = importlib.util.spec_from_file_location("gis_user_factory", path)
    module = importlib.util.module_from_spec(module_spec)
    sys.path.insert(0, str(path.parent))
    try:
        module_spec.loader.exec_module(module)
        function = getattr(module, spec.get("function", "build_scene"))
        scene = function(copy.deepcopy(spec.get("params", {})))
    finally: sys.path.pop(0)
    if isinstance(scene, Figure):
        scene = EditableScene.from_figure(scene)
    if not isinstance(scene, EditableScene): raise TypeError("Factory must return EditableScene or Figure")
    if not hasattr(scene.figure.canvas, "get_renderer"): FigureCanvasAgg(scene.figure)
    scene.figure.canvas.draw()
    scene.provenance.update(data_hashes=hashes, trusted_factory=str(path), results_locked=True)
    scene.baseline = scene.snapshot()
    if not scene.provenance.get("display_crs_wkt"):
        scene.warnings.append("Factory CRS is unverified; declare display_crs_wkt and source layer CRS in provenance")
    return scene


def build_scene(spec, trusted=False):
    return build_factory(spec, trusted) if spec.get("mode") == "factory" else build_gis(spec)


def open_session(folder, spec=None, trusted=False):
    from scene import read_json
    folder = Path(folder)
    if (folder / "session.json").exists():
        if spec is not None: raise ValueError("Existing session: restore it without supplying a new spec")
        saved = read_json(folder / "session.json")
        spec = saved["spec"]
        current = inputs(spec)
        if current != saved["provenance"]["data_hashes"]:
            raise ValueError("Data/factory changed since save; create a new session instead of silently restoring against different inputs")
        scene = build_scene(spec, trusted)
        scene.restore(saved["state"])
        scene.provenance = saved["provenance"]
        scene.revision = saved["revision"]
        scene.baseline = saved["baseline"]
        scene.undo_stack = saved["undo"]
        scene.redo_stack = saved["redo"]
        scene.log = saved["log"]
        scene.processed_requests = saved.get("processed_requests", {})
    else:
        if spec is None: raise ValueError("New session requires a spec")
        scene = build_scene(spec, trusted)
    scene.save_session(folder, spec)
    return scene, spec
