"""Geometry cleanup and rectangle search logic."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass

import numpy as np
from shapely import affinity
from shapely.geometry import GeometryCollection, MultiPolygon, Point, Polygon, box, shape
from shapely.prepared import prep
from shapely.validation import make_valid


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

    try:
        cleaned = geom.buffer(0)
    except RecursionError:
        cleaned = make_valid(geom)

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

    if isinstance(value, dict):
        try:
            return clean_geometry(shape(value))
        except (TypeError, ValueError):
            return None

    if not isinstance(value, str) or not value.strip():
        return None

    try:
        return clean_geometry(shape(json.loads(value)))
    except (TypeError, ValueError, json.JSONDecodeError):
        return None


def buildable_area(
    parcel_geom,
    building_geom,
    parcel_setback: float,
    building_clearance: float,
    blocked_geom=None,
    blocked_clearance: float = 0.0,
):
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

    blocked_geom = clean_geometry(blocked_geom)
    if parcel_geom is not None and blocked_geom is not None:
        if blocked_clearance > 0:
            blocked_geom = clean_geometry(blocked_geom.buffer(blocked_clearance))
        parcel_geom = clean_geometry(parcel_geom.difference(blocked_geom))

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


def fixed_axis_aligned_rectangle(
    geom,
    width: float,
    height: float,
    grid_step: float,
) -> RectangleResult | None:
    minx, miny, maxx, maxy = geom.bounds
    if width <= 0 or height <= 0 or maxx - minx < width or maxy - miny < height:
        return None

    xs = np.arange(minx, maxx - width + grid_step, grid_step)
    ys = np.arange(miny, maxy - height + grid_step, grid_step)

    for y in ys:
        for x in xs:
            rect = box(x, y, x + width, y + height)
            if geom.covers(rect):
                return RectangleResult(
                    geometry=rect,
                    area=rect.area,
                    width=width,
                    height=height,
                    angle=0.0,
                )

    return None


def fixed_rectangle_at_angle(
    buildable,
    angle: float,
    width: float,
    height: float,
    grid_step: float,
) -> RectangleResult | None:
    origin = buildable.centroid
    rotated = affinity.rotate(buildable, -angle, origin=origin, use_radians=False)
    rect = fixed_axis_aligned_rectangle(rotated, width, height, grid_step)
    if rect is None:
        return None

    rotated_back = affinity.rotate(rect.geometry, angle, origin=origin, use_radians=False)
    if not is_rectangle(rotated_back) or not buildable.covers(rotated_back):
        return None

    return RectangleResult(
        geometry=rotated_back,
        area=rotated_back.area,
        width=width,
        height=height,
        angle=angle,
    )


def find_fixed_adu_rectangle(
    buildable,
    angles: list[float],
    width: float,
    height: float,
    grid_step: float,
) -> RectangleResult | None:
    buildable = clean_geometry(buildable)
    if buildable is None:
        return None

    dimensions = [(width, height)]
    if abs(width - height) > 1e-9:
        dimensions.append((height, width))

    for angle in angles:
        for rect_width, rect_height in dimensions:
            candidate = fixed_rectangle_at_angle(
                buildable=buildable,
                angle=angle,
                width=rect_width,
                height=rect_height,
                grid_step=grid_step,
            )
            if candidate is not None:
                return candidate

    return None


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
