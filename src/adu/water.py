"""Water geometry loading helpers.

This module is intentionally data-based. A SAM or SAM 2 workflow can produce
water polygons later; the solver only needs those polygons as GeoJSON.
"""

from __future__ import annotations

import json
from pathlib import Path

import geopandas as gpd
from shapely.geometry import shape
from shapely.ops import unary_union

from src.adu.geometry import clean_geometry


WATER_PROPERTY_KEYS = {
    "water",
    "water_body",
    "waterbody",
    "pond",
    "lake",
    "stream",
    "river",
}

WATER_CLASS_VALUES = {
    "water",
    "water_body",
    "waterbody",
    "pond",
    "lake",
    "stream",
    "river",
    "reservoir",
    "wetland",
}


def _is_truthy_water_value(value) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in WATER_CLASS_VALUES | {"yes", "true", "1"}
    return False


def parse_property_geometry(value):
    if value is None:
        return None
    if hasattr(value, "geom_type"):
        return clean_geometry(value)
    if isinstance(value, dict):
        try:
            return clean_geometry(shape(value))
        except (TypeError, ValueError):
            return None
    if isinstance(value, str) and value.strip():
        try:
            return clean_geometry(shape(json.loads(value)))
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
    return None


def extract_water_from_parcel_properties(source_parcels: gpd.GeoDataFrame, work_crs) -> gpd.GeoSeries:
    water_geoms = []
    for _, row in source_parcels.iterrows():
        properties = row.to_dict()

        for key in WATER_PROPERTY_KEYS:
            geom = parse_property_geometry(properties.get(key))
            if geom is not None:
                water_geoms.append(geom)

        class_values = [
            properties.get("class"),
            properties.get("type"),
            properties.get("natural"),
            properties.get("landuse"),
            properties.get("feature"),
        ]
        if any(_is_truthy_water_value(value) for value in class_values):
            geom = clean_geometry(row.geometry)
            if geom is not None:
                water_geoms.append(geom)

    series = gpd.GeoSeries(water_geoms, crs=source_parcels.crs)
    if not series.empty and work_crs is not None and series.crs != work_crs:
        series = series.to_crs(work_crs)
    return series


def load_water_layer(path_value, source_crs, work_crs) -> gpd.GeoSeries:
    if not path_value:
        return gpd.GeoSeries([], crs=work_crs or source_crs)

    path = Path(path_value)
    water = gpd.read_file(path)
    if water.crs is None and source_crs is not None:
        water = water.set_crs(source_crs)
    if work_crs is not None and water.crs != work_crs:
        water = water.to_crs(work_crs)
    return gpd.GeoSeries([clean_geometry(geom) for geom in water.geometry], crs=water.crs).dropna()


def combined_water_geometry(*series_list: gpd.GeoSeries):
    geometries = []
    for series in series_list:
        geometries.extend(clean_geometry(geom) for geom in series if clean_geometry(geom) is not None)
    if not geometries:
        return None
    return clean_geometry(unary_union(geometries))
