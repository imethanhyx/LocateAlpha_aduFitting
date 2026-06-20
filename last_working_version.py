"""
Find the largest rectangular ADU that fits inside an irregular parcel while
avoiding the existing house footprint represented as polygon holes.

Expected input:
    A GeoJSON file where each parcel is a Polygon or MultiPolygon. If a parcel
    has a house footprint, it should appear as an interior ring / hole.

Example:
    python main.py varied_parcels_with_irregular_house_holes.geojson adu_results.geojson

Useful faster test:
    python main.py varied_parcels_with_irregular_house_holes.geojson adu_results.geojson \
        --grid-step 2
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass

import geopandas as gpd
import numpy as np
from shapely import affinity
from shapely.geometry import GeometryCollection, MultiPolygon, Point, Polygon, box, shape
from shapely.prepared import prep


DEFAULT_INPUT = "adu_sample.txt"
DEFAULT_OUTPUT = "adu_results.geojson"
DEFAULT_PLOT = "adu_results.png"
MAX_HEIGHT_WIDTH_RATIO = 3.0


@dataclass(frozen=True)
class RectangleResult:
    geometry: Polygon
    area: float
    width: float
    height: float
    angle: float


def clean_geometry(geom):
    if geom is None or geom.is_empty:
        return None

    cleaned = geom.buffer(0)
    if cleaned.is_empty:
        return None

    return cleaned


def polygon_parts(geom) -> list[Polygon]:
    if geom is None or geom.is_empty:
        return []
    if isinstance(geom, Polygon):
        return [geom]
    if isinstance(geom, MultiPolygon):
        return list(geom.geoms)
    if isinstance(geom, GeometryCollection):
        return [part for part in geom.geoms if isinstance(part, Polygon)]
    return []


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


def normalize_angle(angle: float, precision: float) -> float:
    angle = angle % 180.0
    if precision > 0:
        angle = round(angle / precision) * precision
    return round(angle % 180.0, 6)


def candidate_angles(*geometries, precision: float = 1.0) -> list[float]:
    angles = {0.0, 90.0}

    for geom in geometries:
        for poly in polygon_parts(geom):
            rings = [poly.exterior, *poly.interiors]
            for ring in rings:
                coords = list(ring.coords)
                for p1, p2 in zip(coords, coords[1:]):
                    dx = p2[0] - p1[0]
                    dy = p2[1] - p1[1]

                    if abs(dx) < 1e-12 and abs(dy) < 1e-12:
                        continue

                    angle = math.degrees(math.atan2(dy, dx)) % 180
                    angles.add(normalize_angle(angle, precision))
                    angles.add(normalize_angle(angle + 90, precision))

    return sorted(angles)


def parse_building_geometry(value):
    if value is None:
        return None

    if hasattr(value, "geom_type"):
        return clean_geometry(value)

    if not isinstance(value, str) or not value.strip():
        return None

    try:
        return clean_geometry(shape(json.loads(value)))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def buildable_area(parcel_geom, building_geom, parcel_setback: float, building_clearance: float):
    parcel_geom = clean_geometry(parcel_geom)
    if parcel_geom is None:
        return None

    if parcel_setback > 0:
        parcel_geom = parcel_geom.buffer(-parcel_setback)
        parcel_geom = clean_geometry(parcel_geom)

    if parcel_geom is None:
        return None

    building_geom = clean_geometry(building_geom)
    if building_geom is not None:
        blocked = building_geom.buffer(building_clearance) if building_clearance > 0 else building_geom
        parcel_geom = clean_geometry(parcel_geom.difference(blocked))

    return parcel_geom


def histogram_rectangles(heights: list[int]):
    stack: list[tuple[int, int]] = []

    for index, height in enumerate([*heights, 0]):
        start = index
        while stack and stack[-1][1] > height:
            popped_start, popped_height = stack.pop()
            yield popped_start, index - 1, popped_height
            start = popped_start
        stack.append((start, height))


def is_rectangle(poly: Polygon, angle_tolerance_degrees: float = 0.25) -> bool:
    coords = list(poly.exterior.coords)[:-1]
    if len(coords) != 4:
        return False

    for index in range(4):
        previous_point = coords[index - 1]
        current_point = coords[index]
        next_point = coords[(index + 1) % 4]

        v1 = (
            previous_point[0] - current_point[0],
            previous_point[1] - current_point[1],
        )
        v2 = (
            next_point[0] - current_point[0],
            next_point[1] - current_point[1],
        )

        len1 = math.hypot(v1[0], v1[1])
        len2 = math.hypot(v2[0], v2[1])
        if len1 <= 1e-9 or len2 <= 1e-9:
            return False

        dot = v1[0] * v2[0] + v1[1] * v2[1]
        angle = math.degrees(math.acos(max(-1.0, min(1.0, dot / (len1 * len2)))))

        if abs(angle - 90.0) > angle_tolerance_degrees:
            return False

    return True


def largest_axis_aligned_rectangle(
    geom,
    grid_step: float,
    min_width: float,
    min_height: float,
    max_aspect_ratio: float | None,
    candidates_to_check: int,
) -> RectangleResult | None:
    minx, miny, maxx, maxy = geom.bounds
    xs = np.arange(minx, maxx + grid_step, grid_step)
    ys = np.arange(miny, maxy + grid_step, grid_step)

    if len(xs) < 2 or len(ys) < 2:
        return None

    heights = [0] * len(xs)
    rough_candidates: list[tuple[float, int, int, int, int]] = []

    prepared = prep(geom)

    for row, y in enumerate(ys):
        for col, x in enumerate(xs):
            if prepared.covers(Point(x, y)):
                heights[col] += 1
            else:
                heights[col] = 0

        for left, right, height_cells in histogram_rectangles(heights):
            width = (right - left) * grid_step
            height = (height_cells - 1) * grid_step

            if width <= 0 or height <= 0:
                continue
            if width + 1e-9 < min_width or height + 1e-9 < min_height:
                continue
            if height / width > MAX_HEIGHT_WIDTH_RATIO:
                continue

            aspect = max(width, height) / min(width, height)
            if max_aspect_ratio is not None and aspect > max_aspect_ratio:
                continue

            bottom = row - height_cells + 1
            area = width * height
            rough_candidates.append((area, left, right, bottom, row))

    rough_candidates.sort(reverse=True, key=lambda item: item[0])

    for _, left, right, bottom, top in rough_candidates[:candidates_to_check]:
        rect = box(xs[left], ys[bottom], xs[right], ys[top])
        if geom.covers(rect):
            minx, miny, maxx, maxy = rect.bounds
            return RectangleResult(
                geometry=rect,
                area=rect.area,
                width=maxx - minx,
                height=maxy - miny,
                angle=0.0,
            )

    return None


def largest_rectangle_at_angle(
    buildable,
    angle: float,
    grid_step: float,
    min_width: float,
    min_height: float,
    max_aspect_ratio: float | None,
    candidates_to_check: int,
) -> RectangleResult | None:
    origin = buildable.centroid
    rotated = affinity.rotate(buildable, -angle, origin=origin, use_radians=False)

    rect = largest_axis_aligned_rectangle(
        rotated,
        grid_step=grid_step,
        min_width=min_width,
        min_height=min_height,
        max_aspect_ratio=max_aspect_ratio,
        candidates_to_check=candidates_to_check,
    )

    if rect is None:
        return None

    rotated_back = affinity.rotate(rect.geometry, angle, origin=origin, use_radians=False)

    # Keep this exact check because the grid approximation can produce near misses.
    if not is_rectangle(rotated_back) or not buildable.covers(rotated_back):
        return None

    return RectangleResult(
        geometry=rotated_back,
        area=rotated_back.area,
        width=rect.width,
        height=rect.height,
        angle=angle,
    )


def find_largest_adu_rectangle(
    buildable,
    angles: list[float],
    grid_step: float,
    min_width: float,
    min_height: float,
    max_aspect_ratio: float | None,
    candidates_to_check: int,
) -> RectangleResult | None:
    buildable = clean_geometry(buildable)
    if buildable is None:
        return None

    best: RectangleResult | None = None

    for angle in angles:
        candidate = largest_rectangle_at_angle(
            buildable=buildable,
            angle=angle,
            grid_step=grid_step,
            min_width=min_width,
            min_height=min_height,
            max_aspect_ratio=max_aspect_ratio,
            candidates_to_check=candidates_to_check,
        )

        if candidate is not None and (best is None or candidate.area > best.area):
            best = candidate

    return best


def plot_results(
    parcels_gdf,
    buildings_gdf,
    buildables_gdf,
    results_gdf,
    plot_file: str | None,
    show_plot: bool,
    plot_dpi: int,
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
                    facecolor="#1fb897",
                    edgecolor="#075f4c",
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

    ax.set_title("Largest ADU Rectangle Results")
    ax.set_aspect("equal", adjustable="box")
    ax.autoscale(enable=True, axis="both", tight=True)
    ax.axis("off")

    handles = [
        plt.Line2D([0], [0], color="#222222", lw=2, label="Parcel"),
        plt.Line2D([0], [0], color="#cfcfcf", lw=6, label="Building footprint"),
        plt.Line2D([0], [0], color="#5d927e", lw=6, alpha=0.6, label="Buildable area after setback"),
        plt.Line2D([0], [0], color="#1fb897", lw=6, alpha=0.75, label="Best ADU rectangle"),
    ]
    ax.legend(handles=handles, loc="upper right")

    fig.tight_layout()

    if plot_file:
        fig.savefig(plot_file, dpi=plot_dpi)
        print(f"Saved plot to {plot_file}")

    if show_plot:
        plt.show()
    else:
        plt.close(fig)


def make_geodataframe(rows: list[dict], crs, columns: list[str]):
    if rows:
        return gpd.GeoDataFrame(rows, geometry="geometry", crs=crs)

    data = {column: [] for column in columns}
    return gpd.GeoDataFrame(data, geometry="geometry", crs=crs)


def choose_working_crs(parcels: gpd.GeoDataFrame, requested_crs: str | None):
    if requested_crs:
        return requested_crs

    if parcels.crs is not None and parcels.crs.is_geographic:
        return parcels.estimate_utm_crs()

    return parcels.crs


def solve(args: argparse.Namespace) -> None:
    source_parcels = gpd.read_file(args.input)
    source_crs = source_parcels.crs
    work_crs = choose_working_crs(source_parcels, args.work_crs)
    source_buildings = [parse_building_geometry(value) for value in source_parcels.get("building", [])]

    if source_buildings:
        buildings = gpd.GeoSeries(source_buildings, crs=source_crs)
        if work_crs is not None and source_crs != work_crs:
            buildings = buildings.to_crs(work_crs)
    else:
        buildings = gpd.GeoSeries([None] * len(source_parcels), crs=work_crs or source_crs)

    if work_crs is not None and source_crs != work_crs:
        print(f"Reprojecting from {source_crs} to {work_crs} for meter-based search.")
        parcels = source_parcels.to_crs(work_crs)
    else:
        parcels = source_parcels

    result_rows = []
    buildable_rows = []

    for position, (idx, row) in enumerate(parcels.iterrows()):
        parcel_id = row.get("parcel_id", idx)
        print(f"Processing parcel {parcel_id}...")

        building = buildings.iloc[position] if position < len(buildings) else None
        angles = candidate_angles(row.geometry, building, precision=args.angle_precision)
        buildable = buildable_area(
            row.geometry,
            building,
            parcel_setback=args.setback,
            building_clearance=args.building_clearance,
        )
        if buildable is not None:
            buildable_rows.append({"parcel_id": parcel_id, "geometry": buildable})
            minx, miny, maxx, maxy = buildable.bounds
            cols = max(0, math.ceil((maxx - minx) / args.grid_step))
            rows = max(0, math.ceil((maxy - miny) / args.grid_step))
            print(f"  search grid ~{cols} x {rows}, angles={len(angles)}")

        rectangle = None
        if buildable is not None:
            rectangle = find_largest_adu_rectangle(
                buildable=buildable,
                angles=angles,
                grid_step=args.grid_step,
                min_width=args.min_width,
                min_height=args.min_height,
                max_aspect_ratio=args.max_aspect_ratio,
                candidates_to_check=args.candidates_to_check,
            )

        if rectangle is None:
            print("  no rectangle found")
            result_rows.append(
                {
                    "parcel_id": parcel_id,
                    "adu_area": 0.0,
                    "adu_width": 0.0,
                    "adu_height": 0.0,
                    "adu_angle": None,
                    "geometry": None,
                }
            )
        else:
            print(
                f"  area={rectangle.area:.2f}, "
                f"width={rectangle.width:.2f}, "
                f"height={rectangle.height:.2f}, "
                f"angle={rectangle.angle:.2f}"
            )
            result_rows.append(
                {
                    "parcel_id": parcel_id,
                    "adu_area": rectangle.area,
                    "adu_width": rectangle.width,
                    "adu_height": rectangle.height,
                    "adu_angle": rectangle.angle,
                    "geometry": rectangle.geometry,
                }
            )

    results_gdf = make_geodataframe(
        result_rows,
        parcels.crs,
        [
            "parcel_id",
            "adu_area",
            "adu_width",
            "adu_height",
            "adu_angle",
            "geometry",
        ],
    )
    results_to_save = results_gdf[results_gdf.geometry.notnull()].copy()

    output_gdf = results_to_save
    if source_crs is not None and results_to_save.crs != source_crs:
        output_gdf = results_to_save.to_crs(source_crs)

    output_gdf.to_file(args.output, driver="GeoJSON")
    print(f"Saved {len(results_to_save)} ADU rectangle(s) to {args.output}")

    buildables_gdf = make_geodataframe(
        buildable_rows,
        parcels.crs,
        ["parcel_id", "geometry"],
    )
    building_rows = [
        {"parcel_id": row.get("parcel_id", idx), "geometry": buildings.iloc[position]}
        for position, (idx, row) in enumerate(parcels.iterrows())
        if position < len(buildings) and buildings.iloc[position] is not None
    ]
    buildings_gdf = make_geodataframe(
        building_rows,
        parcels.crs,
        ["parcel_id", "geometry"],
    )
    plot_file = None if args.no_plot_file else args.plot_file
    plot_results(
        parcels,
        buildings_gdf,
        buildables_gdf,
        results_to_save,
        plot_file,
        args.show_plot,
        args.plot_dpi,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Find largest ADU rectangles in parcel GeoJSON.")
    parser.add_argument("input", nargs="?", default=DEFAULT_INPUT)
    parser.add_argument("output", nargs="?", default=DEFAULT_OUTPUT)
    parser.add_argument("--grid-step", type=float, default=1.0, help="Search resolution in map units.")
    parser.add_argument(
        "--angle-precision",
        type=float,
        default=1.0,
        help="Cluster edge-derived angles to this many degrees to remove near-duplicate orientations.",
    )
    parser.add_argument("--setback", type=float, default=5.0, help="Required setback from the parcel boundary.")
    parser.add_argument(
        "--building-clearance",
        type=float,
        default=1.0,
        help="Required clearance around building/house footprints.",
    )
    parser.add_argument("--min-width", type=float, default=0.0, help="Minimum ADU rectangle width.")
    parser.add_argument("--min-height", type=float, default=0.0, help="Minimum ADU rectangle height.")
    parser.add_argument("--max-aspect-ratio", type=float, default=3.0, help="Maximum long side / short side.")
    parser.add_argument(
        "--candidates-to-check",
        type=int,
        default=250,
        help="How many high-area grid candidates to verify per angle.",
    )
    parser.add_argument("--plot-file", default=DEFAULT_PLOT, help="PNG path for the final plot.")
    parser.add_argument("--plot-dpi", type=int, default=400, help="Resolution for saved plot images.")
    parser.add_argument("--no-plot-file", action="store_true", help="Do not save a plot image.")
    parser.add_argument("--show-plot", action="store_true", help="Open the matplotlib plot window.")
    parser.add_argument(
        "--work-crs",
        default=None,
        help="Projected CRS used for meter-based search. Defaults to estimated local UTM for lat/lon inputs.",
    )
    return parser


if __name__ == "__main__":
    solve(build_parser().parse_args())
