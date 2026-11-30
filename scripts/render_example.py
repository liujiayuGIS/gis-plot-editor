"""Render the README's explicitly synthetic GIS editing showcase; no real measurements."""
from pathlib import Path
import numpy as np
from matplotlib.figure import Figure
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.lines import Line2D
from matplotlib.patches import Patch, Polygon as MplPolygon
from scene import CompositeFurniture, EditableScene


def main(output=None):
    fig = Figure(figsize=(7.6, 4.9), dpi=110, facecolor="white")
    FigureCanvasAgg(fig)
    ax = fig.add_axes([.10, .16, .60, .68])
    ax.set_aspect("equal", adjustable="box")
    ax.set_axisbelow(True)
    ax.grid(True, color="#cbd5e1", linestyle="--", linewidth=0.6, alpha=0.7)

    # Synthetic elevation-like surface (not real terrain data)
    gx, gy = np.meshgrid(np.linspace(0, 10, 80), np.linspace(0, 7, 56))
    surface = 120 + 65 * np.exp(-((gx - 3.6) ** 2 + (gy - 4.4) ** 2) / 7.5) + 38 * np.exp(-((gx - 7.4) ** 2 + (gy - 2.4) ** 2) / 5.0)
    im = ax.imshow(surface, extent=[0, 10, 0, 7], origin="lower", cmap="YlGnBu", vmin=115, vmax=200, alpha=0.88, zorder=1)

    # Synthetic zone boundary polygon & monitoring sites
    zone = MplPolygon([(1.4, 1.3), (5.8, 1.0), (8.6, 2.8), (7.8, 5.9), (3.1, 6.2), (1.1, 4.1)],
                      closed=True, facecolor="none", edgecolor="#1e3a5f", linewidth=1.4, linestyle="-", zorder=3)
    ax.add_patch(zone)
    sites_a = ax.scatter([2.4, 3.8, 5.1, 6.9], [4.9, 3.9, 5.2, 2.8], color="#d97706", edgecolor="#ffffff", linewidth=0.9, s=68, zorder=5)
    sites_b = ax.scatter([2.9, 4.7, 7.2], [2.4, 2.1, 4.5], color="#b91c1c", edgecolor="#ffffff", linewidth=0.9, s=68, marker="^", zorder=5)

    ax.set(xlim=(0, 10), ylim=(0, 7), xlabel="Synthetic X (km)", ylabel="Synthetic Y (km)")
    ax.tick_params(labelsize=8, labelfontfamily="DejaVu Sans")

    cax = fig.add_axes([.74, .18, .024, .42])
    cax.tick_params(labelsize=8, labelfontfamily="DejaVu Sans")
    bar = fig.colorbar(im, cax=cax)
    bar.set_label("Synthetic index (units)", fontfamily="DejaVu Sans", fontsize=9)

    title = fig.text(.50, .94, "Editable GIS Scene", ha="center", va="top", fontsize=13, fontfamily="DejaVu Sans")
    note = fig.text(.10, .04, "SYNTHETIC DEMO / No measured geographic locations", fontsize=8.5, color="#64748b", fontfamily="DejaVu Sans")
    legend = fig.legend(
        handles=[
            Patch(facecolor="none", edgecolor="#1e3a5f", linewidth=1.4, label="Study zone"),
            Line2D([], [], marker="o", ls="", color="#d97706", markeredgecolor="#ffffff", markersize=7, label="Sites A"),
            Line2D([], [], marker="^", ls="", color="#b91c1c", markeredgecolor="#ffffff", markersize=7, label="Sites B"),
        ],
        loc="lower left", bbox_to_anchor=(.74, .66), borderaxespad=0,
        prop={"family": "DejaVu Sans", "size": 8.5},
    )
    arrow = ax.annotate("N", xy=(.92, .91), xytext=(.92, .81), xycoords="axes fraction", textcoords="axes fraction",
                        arrowprops={"arrowstyle": "->", "color": "#1e293b", "lw": 1.4},
                        color="#1e293b", ha="center", va="center", fontsize=9.5, fontweight="bold", fontfamily="DejaVu Sans", zorder=100)
    bar_line = ax.plot([0.8, 2.8], [0.65, 0.65], color="#1e293b", lw=2.2, zorder=100)[0]
    bar_lbl = ax.text(1.8, 0.80, "2 km", ha="center", va="bottom", color="#1e293b", fontsize=8.5, fontfamily="DejaVu Sans", zorder=100)

    north = CompositeFurniture(fig, ax, [arrow], [.92, .81], color="#1e293b", fontsize=9.5,
                               recolor=lambda c: (arrow.set_color(c), arrow.arrow_patch.set_color(c)),
                               resize_font=arrow.set_fontsize)
    scale = CompositeFurniture(fig, ax, [bar_line, bar_lbl], [.08, .09], color="#1e293b", fontsize=8.5,
                               recolor=lambda c: (bar_line.set_color(c), bar_lbl.set_color(c)),
                               resize_font=bar_lbl.set_fontsize)

    scene = EditableScene(
        fig,
        {"title": title, "legend": legend, "note": note, "map.main": ax, "colorbar.surface": cax,
         "colorbarlabel.surface": cax.yaxis.label, "layer.surface.0": im, "layer.zone": zone,
         "layer.sites_a": sites_a, "layer.sites_b": sites_b, "north_arrow": north, "scale_bar": scale},
        colorbars={"layer.surface.0": bar},
    )
    scene.edit([
        {"target": "title", "properties": {"text": "Editable GIS Figure (Same Persistent Scene)", "fontsize": 14, "color": "#1e3a5f", "fontweight": "bold"}},
        {"target": "legend", "properties": {"position": [.74, .65], "framealpha": 0.92}},
    ], expected_revision=0)

    import matplotlib
    target_path = Path(output) if output else Path(__file__).resolve().parent.parent / "assets/demo-edited.svg"
    with matplotlib.rc_context({"svg.fonttype": "none", "savefig.bbox": None}):
        fig.savefig(target_path, metadata={"Date": None})


if __name__ == "__main__":
    main()
