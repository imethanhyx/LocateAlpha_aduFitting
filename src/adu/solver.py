"""Command-line solver orchestration for ADU rectangle placement."""

from __future__ import annotations

import argparse
import math
from pathlib import Path

import geopandas as gpd

from src.adu.config import DATA_DIR, DEFAULT_INPUT, DEFAULT_OUTPUT, DEFAULT_PLOT, OUTPUT_DIR
from src.adu.geometry import (
    buildable_area,
    candidate_angles,
    clean_geometry,
    find_fixed_adu_rectangle,
    find_largest_adu_rectangle,
    parse_building_geometry,
)
from src.adu.plotting import plot_results
from src.adu.water import combined_water_geometry, extract_water_from_parcel_properties, load_water_layer

FEET_PER_METER = 3.280839895


def resolve_input_path(path_value) -> Path:
    path = Path(path_value)
    if path.exists():
        return path

    data_path = DATA_DIR / path.name
    if not path.is_absolute() and data_path.exists():
        return data_path

    return path


def resolve_output_path(path_value) -> Path:
    path = Path(path_value)
    if path.is_absolute() or path.parent != Path("."):
        return path
    return OUTPUT_DIR / path


def make_geodataframe(rows: list[dict], crs, columns: list[str]):
    if rows:
        return gpd.GeoDataFrame(rows, geometry="geometry", crs=crs)

    data = {column: [] for column in columns}
    return gpd.GeoDataFrame(data, geometry="geometry", crs=crs)


def choose_working_crs(parcels: gpd.GeoDataFrame, requested_crs: str | None):
    if requested_crs:
        return requested_crs

    if parcels.crs is not None and parcels.crs.is_geographic:
        try:
            return parcels.estimate_utm_crs()
        except RuntimeError:
            return parcels.crs

    return parcels.crs


def feet_per_crs_unit(crs) -> float:
    if crs is None:
        return 1.0

    try:
        unit_name = str(crs.axis_info[0].unit_name or "").lower()
    except (AttributeError, IndexError):
        return 1.0

    if "metre" in unit_name or "meter" in unit_name:
        return FEET_PER_METER
    if "foot" in unit_name or "feet" in unit_name:
        return 1.0
    return 1.0


def work_units_from_feet(value: float | None, feet_per_unit: float) -> float | None:
    if value is None:
        return None
    return value / feet_per_unit


def clean_intersection(first_geom, second_geom):
    first_geom = clean_geometry(first_geom)
    second_geom = clean_geometry(second_geom)
    if first_geom is None or second_geom is None or not first_geom.intersects(second_geom):
        return None
    return clean_geometry(first_geom.intersection(second_geom))


def solve(args: argparse.Namespace, progress_callback=None) -> None:
    input_path = resolve_input_path(args.input)
    output_path = resolve_output_path(args.output)
    plot_file = None if args.no_plot_file else resolve_output_path(args.plot_file)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if plot_file is not None:
        plot_file.parent.mkdir(parents=True, exist_ok=True)

    source_parcels = gpd.read_file(input_path)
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
        print(f"Reprojecting from {source_crs} to {work_crs} for projected search.")
        parcels = source_parcels.to_crs(work_crs)
    else:
        parcels = source_parcels

    feet_per_unit = feet_per_crs_unit(parcels.crs)
    square_feet_per_square_unit = feet_per_unit * feet_per_unit
    grid_step = work_units_from_feet(args.grid_step, feet_per_unit)
    setback = work_units_from_feet(args.setback, feet_per_unit)
    building_clearance = work_units_from_feet(args.building_clearance, feet_per_unit)
    water_clearance = work_units_from_feet(getattr(args, "water_clearance", 0.0), feet_per_unit)
    min_width = work_units_from_feet(args.min_width, feet_per_unit)
    min_height = work_units_from_feet(args.min_height, feet_per_unit)
    fixed_width = work_units_from_feet(getattr(args, "fixed_width", None), feet_per_unit)
    fixed_height = work_units_from_feet(getattr(args, "fixed_height", None), feet_per_unit)

    water_layer = load_water_layer(getattr(args, "water_layer", None), source_crs, work_crs)
    property_water = extract_water_from_parcel_properties(source_parcels, parcels.crs)
    water_geom = combined_water_geometry(water_layer, property_water)
    if water_geom is not None:
        water_area = water_geom.area * square_feet_per_square_unit
        print(f"Blocking water/unavailable area: {water_area:.2f} square feet.")

    result_rows = []
    buildable_rows = []
    water_rows = []
    total_parcels = len(parcels)
    if progress_callback is not None:
        progress_callback(0, total_parcels)

    for position, (idx, row) in enumerate(parcels.iterrows()):
        parcel_id = row.get("parcel_id", idx)
        print(f"Processing parcel {parcel_id}...")

        building = buildings.iloc[position] if position < len(buildings) else None
        parcel_water = None
        if water_geom is not None:
            parcel_water = clean_intersection(water_geom, row.geometry)
            if parcel_water is not None:
                water_rows.append({"parcel_id": parcel_id, "geometry": parcel_water})

        angles = candidate_angles(row.geometry, building, precision=args.angle_precision)
        buildable = buildable_area(
            row.geometry,
            building,
            parcel_setback=setback,
            building_clearance=building_clearance,
            blocked_geom=parcel_water,
            blocked_clearance=water_clearance,
        )
        if buildable is not None:
            buildable_rows.append({"parcel_id": parcel_id, "geometry": buildable})
            minx, miny, maxx, maxy = buildable.bounds
            cols = max(0, math.ceil((maxx - minx) / grid_step))
            rows = max(0, math.ceil((maxy - miny) / grid_step))
            print(f"  search grid ~{cols} x {rows}, angles={len(angles)}")

        rectangle = None
        if buildable is not None:
            if fixed_width is not None and fixed_height is not None:
                rectangle = find_fixed_adu_rectangle(
                    buildable=buildable,
                    angles=angles,
                    width=fixed_width,
                    height=fixed_height,
                    grid_step=grid_step,
                )
            else:
                rectangle = find_largest_adu_rectangle(
                    buildable=buildable,
                    angles=angles,
                    grid_step=grid_step,
                    min_width=min_width,
                    min_height=min_height,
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
            rectangle_area_feet = rectangle.area * square_feet_per_square_unit
            rectangle_width_feet = rectangle.width * feet_per_unit
            rectangle_height_feet = rectangle.height * feet_per_unit
            print(
                f"  area={rectangle_area_feet:.2f} sqft, "
                f"width={rectangle_width_feet:.2f} ft, "
                f"height={rectangle_height_feet:.2f} ft, "
                f"angle={rectangle.angle:.2f}"
            )
            result_rows.append(
                {
                    "parcel_id": parcel_id,
                    "adu_area": rectangle_area_feet,
                    "adu_width": rectangle_width_feet,
                    "adu_height": rectangle_height_feet,
                    "adu_angle": rectangle.angle,
                    "geometry": rectangle.geometry,
                }
            )

        if progress_callback is not None:
            progress_callback(position + 1, total_parcels)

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

    output_gdf.to_file(output_path, driver="GeoJSON")
    print(f"Saved {len(results_to_save)} ADU rectangle(s) to {output_path}")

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
    water_gdf = make_geodataframe(
        water_rows,
        parcels.crs,
        ["parcel_id", "geometry"],
    )
    plot_results(
        parcels,
        buildings_gdf,
        buildables_gdf,
        results_to_save,
        water_gdf,
        plot_file,
        args.show_plot,
        args.plot_dpi,
        getattr(args, "adu_facecolor", "#1fb897"),
        getattr(args, "adu_edgecolor", "#075f4c"),
        getattr(args, "adu_label", "ADU rectangle"),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Find largest ADU rectangles in parcel GeoJSON.")
    parser.add_argument("input", nargs="?", default=DEFAULT_INPUT)
    parser.add_argument("output", nargs="?", default=DEFAULT_OUTPUT)
    parser.add_argument("--grid-step", type=float, default=1.0, help="Search resolution in feet.")
    parser.add_argument(
        "--angle-precision",
        type=float,
        default=1.0,
        help="Cluster edge-derived angles to this many degrees to remove near-duplicate orientations.",
    )
    parser.add_argument("--setback", type=float, default=5.0, help="Required setback from the parcel boundary, in feet.")
    parser.add_argument(
        "--building-clearance",
        type=float,
        default=1.0,
        help="Required clearance around building/house footprints, in feet.",
    )
    parser.add_argument("--min-width", type=float, default=10.0, help="Minimum ADU rectangle width, in feet.")
    parser.add_argument("--min-height", type=float, default=10.0, help="Minimum ADU rectangle height, in feet.")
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
        help="Projected CRS used for internal search. Defaults to estimated local UTM for lat/lon inputs.",
    )
    parser.add_argument(
        "--water-layer",
        default=None,
        help="Optional GeoJSON file with water/unavailable polygons to subtract from buildable area.",
    )
    parser.add_argument(
        "--water-clearance",
        type=float,
        default=0.0,
        help="Required clearance around water/unavailable polygons, in feet.",
    )
    return parser
