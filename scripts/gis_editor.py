"""Tk desktop editor. All Artist mutations and draws happen on its main thread."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import sys
import time
import traceback

from matplotlib import colormaps, colors as mpl_colors
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.text import Text
from matplotlib.legend import Legend
from matplotlib.axes import Axes
import numpy as np

from scene import CompositeFurniture, choose_font, finite, parse_json, read_json, write_json
from gis import build_scene, normalise_spec, open_session
from transport import Mailbox, send
from session_lock import SessionLock

COLOR_PROPS = {"color", "edgecolor", "facecolor", "framecolor"}
ENUM_CHOICES = {
    "visible": ["true", "false"],
    "ha": ["left", "center", "right"],
    "va": ["top", "center", "bottom", "baseline", "center_baseline"],
    "fontweight": ["normal", "bold", "light", "medium", "semibold", "heavy", "black"],
    "linestyle": ["-", "--", "-.", ":", "None"],
}


def _ui_font(size, weight="normal"):
    family = "Microsoft YaHei" if sys.platform == "win32" else "PingFang SC" if sys.platform == "darwin" else "TkDefaultFont"
    return (family, size, weight)


def _require_tk():
    try:
        import tkinter as tk
        from tkinter import ttk, filedialog, messagebox, colorchooser
        from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg, NavigationToolbar2Tk
    except ImportError as exc:
        raise RuntimeError("Tkinter is unavailable in this Python environment; GUI requires Tk (render/send work headlessly)") from exc
    return tk, ttk, filedialog, messagebox, colorchooser, FigureCanvasTkAgg, NavigationToolbar2Tk


def _make_preview_toolbar(toolbar_cls, canvas, parent):
    class PreviewToolbar(toolbar_cls):
        # Data/extent changes are semantic edits, not untracked navigation edits.
        toolitems = tuple(item for item in toolbar_cls.toolitems if item[3] not in {'pan', 'zoom', 'save_figure', 'configure_subplots'})

    return PreviewToolbar(canvas, parent, pack_toolbar=False)


class Editor:
    def __init__(self, root, scene, folder, spec):
        tk, ttk, filedialog, messagebox, colorchooser, FigureCanvasTkAgg, NavigationToolbar2Tk = _require_tk()
        self._filedialog, self._messagebox, self._colorchooser = filedialog, messagebox, colorchooser
        self.root, self.scene, self.folder, self.spec = root, scene, Path(folder), spec
        self.root.title("GIS 出图编辑器 — " + self.folder.name)
        self.root.geometry("1180x820")
        self.root.minsize(940, 680)
        self.drag = None
        self.selected = None
        main = ttk.Frame(root); main.pack(fill="both", expand=True)
        left = ttk.Frame(main); left.pack(side="left", fill="both", expand=True)
        right = ttk.Frame(main, padding=12, width=320); right.pack(side="right", fill="y")
        ttk.Label(right, text="可编辑对象", font=_ui_font(12, "bold")).pack(anchor="w")
        self.objects = tk.Listbox(right, height=11, exportselection=False, width=34)
        self.objects.pack(fill="x", pady=6)
        for key in scene.objects: self.objects.insert("end", key)
        self.objects.bind("<<ListboxSelect>>", self.select_from_list)
        ttk.Label(right, text="属性").pack(anchor="w")
        self.prop = ttk.Combobox(right, state="readonly")
        self.prop.pack(fill="x", pady=4); self.prop.bind("<<ComboboxSelected>>", self.populate_value)
        ttk.Label(right, text="值（回车应用；位置为数字数组）").pack(anchor="w")
        val_row = ttk.Frame(right); val_row.pack(fill="x", pady=4)
        self.value = ttk.Combobox(val_row, width=24)
        self.value.pack(side="left", expand=True, fill="x")
        self.value.bind("<Return>", lambda _e: self.apply())
        self.color_btn = ttk.Button(val_row, text="选色", width=6, command=self.pick_color, state="disabled")
        self.color_btn.pack(side="left", padx=(4, 0))
        ttk.Button(right, text="应用修改", command=self.apply).pack(fill="x", pady=4)
        actions = ttk.Frame(right); actions.pack(fill="x", pady=4)
        ttk.Button(actions, text="撤销", command=lambda: self.history("undo")).pack(side="left", expand=True, fill="x")
        ttk.Button(actions, text="重做", command=lambda: self.history("redo")).pack(side="left", expand=True, fill="x")
        ttk.Button(right, text="检查布局与 GIS 提示", command=self.audit).pack(fill="x", pady=4)
        ttk.Button(right, text="保存会话", command=self.save).pack(fill="x", pady=4)
        exp_row = ttk.Frame(right); exp_row.pack(fill="x", pady=(6, 2))
        ttk.Label(exp_row, text="DPI").pack(side="left")
        self.export_dpi = tk.StringVar(value="300")
        ttk.Combobox(exp_row, textvariable=self.export_dpi, values=[150, 300, 600, 1200], width=7).pack(side="left", padx=(4, 8))
        ttk.Label(exp_row, text="JPG 质量").pack(side="left")
        self.export_jpeg_quality = tk.StringVar(value="95")
        ttk.Combobox(exp_row, textvariable=self.export_jpeg_quality, values=[80, 90, 95, 100], width=5).pack(side="left", padx=(4, 0))
        opt_row = ttk.Frame(right); opt_row.pack(fill="x", pady=2)
        ttk.Label(opt_row, text="TIFF 压缩").pack(side="left")
        self.export_tiff_compression = tk.StringVar(value="tiff_lzw")
        ttk.Combobox(opt_row, textvariable=self.export_tiff_compression, state="readonly",
                     values=["tiff_lzw", "tiff_adobe_deflate", "raw"], width=16).pack(side="left", padx=(4, 0), expand=True, fill="x")
        self.export_transparent = tk.BooleanVar(value=False)
        ttk.Checkbutton(right, text="透明背景（PNG / TIFF / PDF / SVG）", variable=self.export_transparent).pack(anchor="w", pady=2)
        ttk.Button(right, text="导出 TIFF / PNG / JPG / PDF / SVG", command=self.export).pack(fill="x", pady=4)
        tpl_row = ttk.Frame(right); tpl_row.pack(fill="x", pady=2)
        ttk.Button(tpl_row, text="保存样式模板", command=self.save_style).pack(side="left", expand=True, fill="x")
        ttk.Button(tpl_row, text="应用样式模板", command=self.load_style).pack(side="left", expand=True, fill="x")
        ttk.Label(right, text="拖拽：标题、注释、图例、图框、指北针、比例尺\n快捷键：Ctrl/Cmd+Z 撤销，Ctrl/Cmd+S 保存\n数据值/几何坐标：只读；改投影/范围请建新会话", wraplength=296, justify="left").pack(anchor="w", pady=8)
        self.status = tk.StringVar(value="已加载；样式编辑不会重跑分析")
        ttk.Label(root, textvariable=self.status, wraplength=1080, padding=8).pack(fill="x")
        self.canvas = FigureCanvasTkAgg(scene.figure, master=left)
        self.canvas.draw()
        self.canvas.get_tk_widget().pack(fill="both", expand=True)
        self.toolbar = _make_preview_toolbar(NavigationToolbar2Tk, self.canvas, left)
        self.toolbar.update(); self.toolbar.pack(fill="x")
        self.canvas.mpl_connect("button_press_event", self.press)
        self.canvas.mpl_connect("motion_notify_event", self.motion)
        self.canvas.mpl_connect("button_release_event", self.release)
        for seq, fn in (("<Control-z>", lambda _e: self._shortcut_history("undo")),
                        ("<Command-z>", lambda _e: self._shortcut_history("undo")),
                        ("<Control-y>", lambda _e: self._shortcut_history("redo")),
                        ("<Control-Shift-Z>", lambda _e: self._shortcut_history("redo")),
                        ("<Command-Shift-Z>", lambda _e: self._shortcut_history("redo")),
                        ("<Control-s>", lambda _e: self.save()),
                        ("<Command-s>", lambda _e: self.save())):
            root.bind_all(seq, fn)
        self.mailbox = Mailbox(folder, scene, spec)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.after(200, self.poll)

    def _shortcut_history(self, operation):
        if self.root.focus_get() is self.value:
            return
        self.history(operation)

    def select(self, key):
        self.selected = key
        keys = list(self.scene.objects)
        index = keys.index(key)
        self.objects.selection_clear(0, "end"); self.objects.selection_set(index); self.objects.see(index)
        allowed = self.scene.allowed_properties(key)
        self.prop["values"] = sorted(allowed)
        self.prop.set("position" if "position" in allowed else sorted(allowed)[0])
        self.populate_value()

    def select_from_list(self, event=None):
        chosen = self.objects.curselection()
        if chosen: self.select(self.objects.get(chosen[0]))

    def populate_value(self, event=None):
        if not self.selected: return
        prop = self.prop.get()
        value = self.scene.properties(self.selected).get(prop)
        if prop in COLOR_PROPS and isinstance(value, list) and len(value) == 1 and isinstance(value[0], list):
            try: value = mpl_colors.to_hex(value[0], keep_alpha=True)
            except Exception: pass
        if prop == "cmap":
            self.value["values"] = sorted(colormaps)
        else:
            self.value["values"] = ENUM_CHOICES.get(prop, [])
        self.color_btn.configure(state="normal" if prop in COLOR_PROPS else "disabled")
        self.value.set(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False))

    def pick_color(self):
        if not self.selected or self.prop.get() not in COLOR_PROPS: return
        initial = self.value.get().strip()
        if not mpl_colors.is_color_like(initial):
            initial = "#367ca4"
        else:
            initial = mpl_colors.to_hex(initial, keep_alpha=False)
        _, chosen = self._colorchooser.askcolor(color=initial, parent=self.root, title="选择颜色")
        if chosen:
            self.value.set(chosen)
            self.apply()

    def apply(self):
        if not self.selected: return
        text = self.value.get(); prop = self.prop.get()
        if prop in {'text', 'title', 'fontfamily', 'color', 'edgecolor', 'facecolor', 'framecolor', 'cmap', 'ha', 'va', 'linestyle'}:
            value = text
        else:
            try: value = parse_json(text)
            except (json.JSONDecodeError, ValueError): value = text
        try:
            self.scene.edit([{"target": self.selected, "properties": {prop: value}}])
            self.save(silent=True)
            self.canvas.draw_idle()
            self.status.set(f"已修改 {self.selected}.{prop}；版本 {self.scene.revision}")
        except Exception as exc: self._messagebox.showerror("修改未应用", str(exc), parent=self.root)

    def press(self, event):
        if event.button != 1 or self.toolbar.mode or event.x is None: return
        candidates = []
        for key, obj in self.scene.objects.items():
            if not obj.get_visible(): continue
            try:
                hit = obj.contains(event)[0]
                if hit:
                    priority = 0 if isinstance(obj, (Text, Legend, CompositeFurniture)) else 1 if isinstance(obj, Axes) else 2
                    candidates.append((priority, key, obj))
            except Exception: pass
        if not candidates: return
        _, key, obj = sorted(candidates, key=lambda row: row[0])[0]
        self.select(key)
        if not isinstance(obj, (Text, Legend, Axes, CompositeFurniture)): return
        # Geo annotations with arrow have coupled coordinates, so no drag support.
        if isinstance(obj, Text) and getattr(obj, "arrow_patch", None) is not None:
            self.status.set("带箭头注释不支持单独拖拽；需专用复合对象适配器")
            return
        start = self.scene.properties(key)["position"]
        if isinstance(obj, Legend):
            start = self.scene.figure.transFigure.inverted().transform(obj.get_window_extent(self.canvas.get_renderer()).get_points()[0]).tolist()
        self.drag = {"key": key, "obj": obj, "pixel": np.array([event.x, event.y]), "start": start,
                     "before": self.scene.snapshot(), "last": start, "changed": False}

    def motion(self, event):
        if self.drag is None or event.x is None or event.y is None: return
        d = self.drag; obj = d["obj"]
        transform = self.scene.figure.transFigure if isinstance(obj, (Legend, Axes)) else obj.get_transform()
        inv = transform.inverted()
        delta = inv.transform([event.x, event.y]) - inv.transform(d["pixel"])
        pos = list(d["start"])
        pos[0] += float(delta[0]); pos[1] += float(delta[1])
        if isinstance(obj, Axes):
            pos[0] = min(1 - pos[2], max(0, pos[0])); pos[1] = min(1 - pos[3], max(0, pos[1]))
        if isinstance(obj, Legend): pos = [min(.99, max(0, x)) for x in pos]
        if isinstance(obj, CompositeFurniture): pos = [min(.99, max(.01, x)) for x in pos]
        try:
            self.scene._apply(d["key"], {"position": pos})
            d["last"] = pos; d["changed"] = True
            self.canvas.draw_idle()
        except Exception as exc:
            self.status.set(str(exc))

    def release(self, event):
        if self.drag is None: return
        d, self.drag = self.drag, None
        if not d["changed"]: return
        # Commit through the same validation/history path used by Agent patches.
        self.scene.restore(d["before"])
        try:
            self.scene.edit([{"target": d["key"], "properties": {"position": d["last"]}}])
            self.save(silent=True); self.populate_value()
            self.status.set(f"已移动 {d['key']}；版本 {self.scene.revision}")
        except Exception as exc: self._messagebox.showerror("移动未应用", str(exc), parent=self.root)

    def history(self, operation):
        try:
            getattr(self.scene, operation)(); self.save(silent=True); self.canvas.draw_idle(); self.populate_value()
            self.status.set(f"{'已撤销' if operation == 'undo' else '已重做'}；版本 {self.scene.revision}")
        except Exception as exc: self.status.set(str(exc))

    def audit(self):
        audit = self.scene.audit()
        self._messagebox.showinfo("检查范围：布局预检，不代表科学/发布合规认证",
                            "图幅：" + " × ".join(str(x) for x in audit["checklist"]["figure_size_mm"]) + " mm\n" +
                            ("\n".join(audit["issues"]) or "注册文字/图例未发现裁切重叠。") +
                            "\n人工复核：" + "、".join(audit["checklist"]["manual_review"]), parent=self.root)

    def save_style(self):
        path = self._filedialog.asksaveasfilename(parent=self.root, defaultextension=".json", title="保存外观模板", filetypes=[("JSON", "*.json")])
        if not path: return
        shared = self._messagebox.askyesno("统一色标", "是否在模板中包含连续指标的色标范围？仅在指标含义和单位相同时共享。", parent=self.root)
        try: write_json(path, self.scene.style_template(shared))
        except Exception as exc: self._messagebox.showerror("模板保存失败", str(exc), parent=self.root)

    def load_style(self):
        path = self._filedialog.askopenfilename(parent=self.root, title="应用外观模板", filetypes=[("JSON", "*.json")])
        if not path: return
        try:
            template = read_json(path)
            shared = bool(template.get("includes_color_scale")) and self._messagebox.askyesno("统一色标", "模板包含色标范围。已确认两图的指标含义、单位一致，并应用该范围？", parent=self.root)
            self.scene.apply_style_template(template, self.scene.revision, shared)
            self.save(silent=True); self.canvas.draw_idle()
            if self.selected: self.populate_value()
        except Exception as exc: self._messagebox.showerror("模板未应用", str(exc), parent=self.root)

    def save(self, silent=False):
        import matplotlib
        figsize = self.scene.figure.get_size_inches().copy()
        try:
            self.scene.figure.set_size_inches(self.scene.export_size_inches)
            with matplotlib.rc_context({'savefig.bbox': None}):
                self.scene.figure.savefig(self.folder / 'preview.png', dpi=110, bbox_inches=None)
        finally:
            self.scene.figure.set_size_inches(figsize)
            self.scene.figure.canvas.draw()
        self.scene.save_session(self.folder, self.spec)
        if not silent: self.status.set(f"会话已保存：{self.folder / 'session.json'}")

    def export(self):
        try:
            dpi = finite(float(self.export_dpi.get()), "dpi", 36, 1200)
            jpeg_quality = int(self.export_jpeg_quality.get())
            if not 1 <= jpeg_quality <= 100: raise ValueError("jpeg_quality must be in 1..100")
        except ValueError as exc:
            self._messagebox.showerror("导出参数无效", str(exc), parent=self.root); return
        path = self._filedialog.asksaveasfilename(parent=self.root, initialdir=self.folder, defaultextension=".png",
                  filetypes=[("TIFF", "*.tif *.tiff"), ("PNG", "*.png"), ("JPEG", "*.jpg *.jpeg"), ("PDF", "*.pdf"), ("SVG", "*.svg")], title="导出成图（保留实际图幅尺寸）")
        if not path: return
        try:
            overwrite = False
            if Path(path).exists() or Path(path + ".manifest.json").exists():
                overwrite = self._messagebox.askyesno("确认替换", "将替换所选成图及对应来源记录，是否继续？", parent=self.root)
                if not overwrite: return
            result = self.scene.export(
                path, dpi=dpi, overwrite=overwrite,
                jpeg_quality=jpeg_quality,
                tiff_compression=self.export_tiff_compression.get(),
                transparent=bool(self.export_transparent.get()),
            )
            self.save(silent=True); self.status.set("已导出：" + result["path"])
        except Exception as exc: self._messagebox.showerror("导出失败", str(exc), parent=self.root)

    def poll(self):
        try:
            if self.drag is None:
                previous_revision = self.scene.revision
                if self.mailbox.process(): self.close(); return
                if self.scene.revision != previous_revision:
                    self.save(silent=True)
                    self.canvas.draw_idle()
                    if self.selected: self.populate_value()
            else: self.mailbox.heartbeat()
        except Exception as exc: self.status.set("命令处理异常：" + str(exc))
        self.root.after(200, self.poll)

    def close(self):
        try: self.save(silent=True); self.mailbox.finish()
        finally: self.root.destroy()


def acquire_lock(folder):
    return SessionLock(folder)


def gui(folder, spec_path=None, trusted=False):
    tk, *_ = _require_tk()
    lock = acquire_lock(folder)
    try:
        spec = None
        if not (Path(folder) / "session.json").exists():
            if spec_path is None: raise ValueError("A new session needs --spec")
            spec = normalise_spec(read_json(spec_path), Path(spec_path).parent)
        scene, spec = open_session(folder, spec, trusted)
        root = tk.Tk()
        Editor(root, scene, folder, spec)
        root.mainloop()
    finally:
        lock.release()


def welcome():
    tk, ttk, filedialog, messagebox, *_ = _require_tk()
    root = tk.Tk(); root.title("GIS 出图编辑器"); root.geometry("650x350")
    box = ttk.Frame(root, padding=24); box.pack(fill="both", expand=True)
    ttk.Label(box, text="GIS 出图编辑器", font=_ui_font(18, "bold")).pack(anchor="w", pady=10)
    ttk.Label(box, text="同一个画布持续编辑；指标与几何数据不随样式修改而重算。\n打开场景 JSON，或选择含 session.json 的目录恢复上次修改。", wraplength=600, justify="left").pack(anchor="w", pady=8)
    choice = {}
    def pick_spec():
        try:
            p = filedialog.askopenfilename(parent=root, title="选择场景配置", filetypes=[("JSON", "*.json")])
            if not p: return
            folder = filedialog.askdirectory(parent=root, title="选择新会话目录（不能已有 session.json）")
            if not folder: return
            if (Path(folder) / "session.json").exists():
                messagebox.showerror("目录已有会话", "所选目录已存在 session.json，请改用“恢复已保存会话”或选择新目录。", parent=root)
                return
            trusted = False
            if read_json(p).get("mode") == "factory":
                trusted = messagebox.askyesno("确认执行本地 Python", "该配置会执行本地绘图函数。请仅打开自己编写或已审查的代码，是否继续？", parent=root)
                if not trusted: return
            choice.update(folder=folder, spec=p, trusted=trusted); root.destroy()
        except Exception as exc:
            messagebox.showerror("无法打开场景配置", str(exc), parent=root)
    def restore():
        try:
            folder = filedialog.askdirectory(parent=root, title="选择已有会话目录")
            if not folder: return
            session_file = Path(folder) / "session.json"
            if not session_file.is_file():
                messagebox.showerror("未找到会话", "所选目录中没有 session.json。", parent=root)
                return
            saved = read_json(session_file)
            trusted = False
            if saved["spec"].get("mode") == "factory":
                trusted = messagebox.askyesno("确认执行已保存的绘图函数", "恢复时会重新执行本地绘图函数，再应用保存的样式。是否继续？", parent=root)
                if not trusted: return
            choice.update(folder=folder, spec=None, trusted=trusted); root.destroy()
        except Exception as exc:
            messagebox.showerror("无法恢复会话", str(exc), parent=root)
    def demo():
        try:
            folder = filedialog.askdirectory(parent=root, title="选择演示会话保存目录")
            if not folder: return
            assets = Path(sys._MEIPASS) / 'assets' if getattr(sys, 'frozen', False) else Path(__file__).parent.parent / 'assets'
            choice.update(folder=folder, spec=str(assets / 'demo.json'), trusted=True); root.destroy()
        except Exception as exc:
            messagebox.showerror("无法启动演示", str(exc), parent=root)
    for text, action in [("打开 GIS / Figure 场景配置", pick_spec), ("恢复已保存会话", restore), ("运行合成数据演示（不是真实研究结果）", demo)]:
        ttk.Button(box, text=text, command=action).pack(fill="x", pady=6)
    root.mainloop()
    if choice:
        try:
            gui(choice["folder"], choice["spec"], choice["trusted"])
        except Exception as exc:
            err_root = tk.Tk(); err_root.withdraw()
            try: messagebox.showerror("启动编辑器失败", str(exc), parent=err_root)
            finally: err_root.destroy()
            raise


def session_status(folder):
    folder = Path(folder)
    session_file = folder / "session.json"
    runtime_file = folder / "runtime.json"
    info = {
        "ok": True,
        "session": str(folder.resolve()),
        "session_exists": session_file.is_file(),
        "runtime_exists": runtime_file.is_file(),
        "state": "unknown",
        "pid": None,
        "revision": None,
        "heartbeat_age_s": None,
        "alive": False,
        "locked": False,
    }
    if session_file.is_file():
        saved = read_json(session_file)
        info["revision"] = saved.get("revision")
    if runtime_file.is_file():
        rt = read_json(runtime_file)
        age = max(0.0, time.time() - float(rt.get("heartbeat", 0)))
        info.update(
            state=rt.get("state", "unknown"),
            pid=rt.get("pid"),
            revision=rt.get("revision", info["revision"]),
            heartbeat_age_s=round(age, 3),
            alive=rt.get("state") == "running" and age <= 10.0,
        )
    if (folder / "editor.lock").exists():
        try:
            with SessionLock(folder):
                info["locked"] = False
        except RuntimeError:
            info["locked"] = True
    return info


def _load_command(command_arg, json_arg):
    if json_arg is not None:
        return parse_json(json_arg)
    if command_arg == "-":
        return parse_json(sys.stdin.read())
    return read_json(command_arg)


def main():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try: stream.reconfigure(encoding="utf-8")
            except Exception: pass
    parser = argparse.ArgumentParser(description="GIS editable plotting skill runtime")
    commands = parser.add_subparsers(dest="action", required=True)
    g = commands.add_parser("gui"); g.add_argument("--session"); g.add_argument("--spec"); g.add_argument("--trusted-factory", action="store_true")
    r = commands.add_parser("render"); r.add_argument("--session", required=True); r.add_argument("--spec"); r.add_argument("--trusted-factory", action="store_true"); r.add_argument("--output", required=True); r.add_argument("--dpi", type=int, default=300)
    r.add_argument("--jpeg-quality", type=int, default=95)
    r.add_argument("--tiff-compression", choices=["tiff_lzw", "tiff_adobe_deflate", "raw"], default="tiff_lzw")
    r.add_argument("--transparent", action="store_true")
    r.add_argument("--overwrite", action="store_true")
    s = commands.add_parser("send"); s.add_argument("--session", required=True); s.add_argument("--timeout", type=float, default=15)
    s_src = s.add_mutually_exclusive_group(required=True)
    s_src.add_argument("--command", help="Path to JSON command file, or '-' to read from stdin")
    s_src.add_argument("--json", dest="json_text", help="Inline JSON command string")
    st = commands.add_parser("status"); st.add_argument("--session", required=True)
    d = commands.add_parser("doctor")
    args = parser.parse_args()
    try:
        if args.action == "doctor":
            import matplotlib, geopandas, rasterio, pyproj, PIL
            try:
                import tkinter as tk
                tk_version = tk.TkVersion
            except ImportError:
                tk_version = None
            print(json.dumps({
                "ok": True,
                "python": sys.version,
                "matplotlib": matplotlib.__version__,
                "geopandas": geopandas.__version__,
                "rasterio": rasterio.__version__,
                "pyproj": pyproj.__version__,
                "pillow": PIL.__version__,
                "default_font": choose_font(),
                "tk": tk_version,
                "tk_available": tk_version is not None,
            }, ensure_ascii=False))
        elif args.action == "status":
            print(json.dumps(session_status(args.session), ensure_ascii=False))
        elif args.action == "send":
            result = send(args.session, _load_command(args.command, args.json_text), args.timeout)
            print(json.dumps(result, ensure_ascii=False)); return 0 if result["ok"] else 1
        elif args.action == "gui":
            if args.session: gui(args.session, args.spec, args.trusted_factory)
            else: welcome()
        elif args.action == "render":
            with SessionLock(args.session):
                spec = normalise_spec(read_json(args.spec), Path(args.spec).parent) if args.spec else None
                scene, spec = open_session(args.session, spec, args.trusted_factory)
                FigureCanvasAgg(scene.figure)
                result = scene.export(args.output, args.dpi, overwrite=args.overwrite, jpeg_quality=args.jpeg_quality, tiff_compression=args.tiff_compression, transparent=args.transparent)
            print(json.dumps({"ok": True, "result": result, "audit": scene.audit()}, ensure_ascii=False))
        return 0
    except Exception as exc:
        print(json.dumps({"ok": False, "error": {"type": type(exc).__name__, "message": str(exc)}}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
