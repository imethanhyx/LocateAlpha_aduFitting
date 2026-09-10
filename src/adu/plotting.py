"""Plot generation for ADU rectangle results."""

from __future__ import annotations

import math

from shapely.geometry import Polygon, box

from src.adu.geometry import polygon_parts

FEET_PER_METER = 3.280839895


def nice_scale_length(max_length: float) -> float | None:
    if max_length <= 0:
        return None

    magnitude = 10 ** int(math.floor(math.log10(max_length)))
    for multiplier in (5, 2, 1):
        candidate = multiplier * magnitude
        if candidate <= max_length:
            return candidate
    return magnitude / 2


def feet_per_plot_unit(crs) -> float:
    if crs is None:
        return 1.0

    unit_name = ""
    try:
        unit_name = str(crs.axis_info[0].unit_name or "").lower()
    except (AttributeError, IndexError):
        return 1.0

    if "metre" in unit_name or "meter" in unit_name:
        return FEET_PER_METER
    if "foot" in unit_name or "feet" in unit_name:
        return 1.0
    return 1.0


def geometry_items(*geodataframes):
    for gdf in geodataframes:
        if gdf is None or gdf.empty:
            continue
        for geom in gdf.geometry:
            if geom is not None and not geom.is_empty:
                yield geom


def draw_scale_bar(ax, crs, occupied_geometries=()) -> None:
    minx, maxx = ax.get_xlim()
    miny, maxy = ax.get_ylim()
    x_span = abs(maxx - minx)
    y_span = abs(maxy - miny)
    if x_span <= 0 or y_span <= 0:
        return

    feet_factor = feet_per_plot_unit(crs)
    label_length_feet = nice_scale_length(x_span * feet_factor * 0.22)
    if label_length_feet is None:
        return

    bar_length = label_length_feet / feet_factor
    padding_x = x_span * 0.055
    padding_y = y_span * 0.065
    tick_height = y_span * 0.012
    x_options = (minx + padding_x, maxx - padding_x - bar_length)
    y0 = miny + padding_y
    label_top = y0 + y_span * 0.052
    bar_boxes = [
        box(x0, y0 - tick_height, x0 + bar_length, label_top)
        for x0 in x_options
    ]
    occupied = list(occupied_geometries)
    overlaps = [
        sum(candidate.intersection(geom).area for geom in occupied if candidate.intersects(geom))
        for candidate in bar_boxes
    ]
    x0 = x_options[0 if overlaps[0] <= overlaps[1] else 1]

    ax.plot(
        [x0, x0 + bar_length],
        [y0, y0],
        color="#222222",
        linewidth=3,
        solid_capstyle="butt",
        zorder=25,
    )
    ax.plot([x0, x0], [y0 - tick_height, y0 + tick_height], color="#222222", linewidth=2, zorder=25)
    ax.plot(
        [x0 + bar_length, x0 + bar_length],
        [y0 - tick_height, y0 + tick_height],
        color="#222222",
        linewidth=2,
        zorder=25,
    )
    ax.text(
        x0 + bar_length / 2,
        y0 + y_span * 0.024,
        f"{label_length_feet:g} ft",
        ha="center",
        va="bottom",
        fontsize=9,
        fontweight="bold",
        color="#222222",
        zorder=26,
    )
    ax.set_xlim(minx, maxx)
    ax.set_ylim(miny, maxy)


def draw_legend(ax, items: list[tuple[str, str, float]]) -> None:
    x = 1.02
    y = 0.985
    row_height = 0.034
    swatch_width = 0.028
    swatch_height = 0.014
    backing_height = row_height * len(items) + 0.018

    ax.add_patch(
        plt_rectangle(
            (x - 0.012, y - backing_height + 0.004),
            0.275,
            backing_height,
            transform=ax.transAxes,
            facecolor="white",
            edgecolor="#d9e2df",
            alpha=0.95,
            linewidth=0.8,
            zorder=19,
            clip_on=False,
        )
    )

    for index, (label, color, alpha) in enumerate(items):
        row_y = y - (index * row_height)
        ax.add_patch(
            plt_rectangle(
                (x, row_y - swatch_height),
                swatch_width,
                swatch_height,
                transform=ax.transAxes,
                facecolor=color,
                edgecolor=color,
                alpha=alpha,
                linewidth=1,
                zorder=20,
                clip_on=False,
            )
        )
        ax.text(
            x + 0.035,
            row_y - swatch_height / 2,
            label,
            transform=ax.transAxes,
            ha="left",
            va="center",
            fontsize=9,
            color="#222222",
            zorder=21,
            clip_on=False,
        )


def plt_rectangle(*args, **kwargs):
    from matplotlib.patches import Rectangle

    return Rectangle(*args, **kwargs)


def draw_polygon(
    ax,
    poly: Polygon,
    facecolor: str,
    edgecolor: str,
    linewidth: float,
    alpha: float = 1.0,
    hole_facecolor: str | None = None,
    zorder: int = 1,
) -> None:
    exterior_x, exterior_y = poly.exterior.xy
    ax.fill(
        exterior_x,
        exterior_y,
        facecolor=facecolor,
        edgecolor=edgecolor,
        linewidth=linewidth,
        alpha=alpha,
        zorder=zorder,
    )

    for hole in poly.interiors:
        hole_x, hole_y = hole.xy
        ax.fill(
            hole_x,
            hole_y,
            facecolor=hole_facecolor or "white",
            edgecolor=edgecolor,
            linewidth=max(0.8, linewidth * 0.8),
            alpha=1.0,
            zorder=zorder + 1,
        )


def plot_results(
    parcels_gdf,
    buildings_gdf,
    buildables_gdf,
    results_gdf,
    water_gdf,
    plot_file: str | None,
    show_plot: bool,
    plot_dpi: int,
    adu_facecolor: str = "#1fb897",
    adu_edgecolor: str = "#075f4c",
    adu_label: str = "ADU rectangle",
) -> None:
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(figsize=(12, 10))

    for geom in parcels_gdf.geometry:
        for poly in polygon_parts(geom):
            draw_polygon(
                ax,
                poly,
                facecolor="#f7f1e7",
                edgecolor="#222222",
                linewidth=1.5,
                hole_facecolor="#f7f1e7",
                zorder=1,
            )

    if not buildables_gdf.empty:
        for geom in buildables_gdf.geometry:
            for poly in polygon_parts(geom):
                draw_polygon(
                    ax,
                    poly,
                    facecolor="#dcefe8",
                    edgecolor="#5d927e",
                    linewidth=0.9,
                    alpha=0.6,
                    zorder=2,
                )

    if not buildings_gdf.empty:
        for geom in buildings_gdf.geometry:
            for poly in polygon_parts(geom):
                draw_polygon(
                    ax,
                    poly,
                    facecolor="#cfcfcf",
                    edgecolor="#222222",
                    linewidth=0.9,
                    alpha=1.0,
                    zorder=5,
                )

    if water_gdf is not None and not water_gdf.empty:
        for geom in water_gdf.geometry:
            for poly in polygon_parts(geom):
                draw_polygon(
                    ax,
                    poly,
                    facecolor="#2a76d2",
                    edgecolor="#124f96",
                    linewidth=1.1,
                    alpha=0.72,
                    zorder=5,
                )

    for geom in parcels_gdf.geometry:
        for poly in polygon_parts(geom):
            exterior_x, exterior_y = poly.exterior.xy
            ax.plot(exterior_x, exterior_y, color="#222222", linewidth=1.5, zorder=4)
            for hole in poly.interiors:
                hole_x, hole_y = hole.xy
                ax.fill(
                    hole_x,
                    hole_y,
                    facecolor="#cfcfcf",
                    edgecolor="#222222",
                    linewidth=1.2,
                    alpha=1.0,
                    zorder=5,
                )

    if not results_gdf.empty:
        for geom in results_gdf.geometry:
            for poly in polygon_parts(geom):
                draw_polygon(
                    ax,
                    poly,
                    facecolor=adu_facecolor,
                    edgecolor=adu_edgecolor,
                    linewidth=1.8,
                    alpha=0.75,
                    zorder=6,
                )

        for _, row in results_gdf.iterrows():
            centroid = row.geometry.centroid
            ax.text(
                centroid.x,
                centroid.y,
                f"{row['adu_area']:.0f}",
                ha="center",
                va="center",
                fontsize=8,
                color="#073b32",
            )

    ax.set_title("ADU Placement Results")
    ax.set_aspect("equal", adjustable="box")
    ax.autoscale(enable=True, axis="both", tight=True)
    draw_scale_bar(
        ax,
        getattr(parcels_gdf, "crs", None),
        geometry_items(buildings_gdf, water_gdf, results_gdf),
    )
    ax.axis("off")

    fig.tight_layout(rect=[0, 0, 0.76, 1])
    draw_legend(
        ax,
        [
            ("Parcel", "#222222", 1.0),
            ("Building footprint", "#cfcfcf", 1.0),
            ("Water / unavailable area", "#2a76d2", 0.72),
            ("Buildable area after setback", "#5d927e", 0.6),
            (adu_label, adu_facecolor, 0.75),
        ],
    )

    if plot_file:
        fig.savefig(plot_file, dpi=plot_dpi)
        print(f"Saved plot to {plot_file}")

    if show_plot:
        plt.show()
    else:
        plt.close(fig)
