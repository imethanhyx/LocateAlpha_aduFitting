"""Satellite-image water extraction with optional SAM 2 refinement."""

from __future__ import annotations

import io
import json
import math
import os
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from PIL import Image
from shapely.geometry import Polygon, shape
from shapely.ops import unary_union

from src.adu.config import DATA_DIR, MODEL_DIR
from src.adu.geometry import clean_geometry


AUTO_WATER_FILENAME = "auto_water.geojson"
SATELLITE_IMAGE_SIZE = 384
SAM_CHECKPOINT = MODEL_DIR / "checkpoints" / "sam2.1_hiera_tiny.pt"
SAM_CONFIG = "configs/sam2.1/sam2.1_hiera_t.yaml"

_SAM_GENERATOR = None
_SAM_ERROR = None


@dataclass(frozen=True)
class AutoWaterResult:
    filename: str
    feature_count: int
    method: str
    message: str


def selected_geojson_features(input_path: Path, feature_index=None) -> list[dict]:
    data = json.loads(input_path.read_text(encoding="utf-8"))
    features = data.get("features") or []
    if feature_index in (None, ""):
        return features

    index = int(feature_index)
    if index < 0 or index >= len(features):
        raise ValueError("Selected parcel was not found in the input file.")
    return [features[index]]


def lnglat_bounds(features: list[dict]) -> tuple[float, float, float, float]:
    geoms = parcel_geometries(features)
    if not geoms:
        raise ValueError("No parcel geometry was found for satellite analysis.")

    minx, miny, maxx, maxy = unary_union(geoms).bounds
    if not (-180 <= minx <= 180 and -180 <= maxx <= 180 and -90 <= miny <= 90 and -90 <= maxy <= 90):
        raise ValueError("Auto water needs longitude/latitude parcel data.")

    return square_bounds(minx, miny, maxx, maxy)


def parcel_geometries(features: list[dict]) -> list:
    geoms = [clean_geometry(shape(feature["geometry"])) for feature in features if feature.get("geometry")]
    return [geom for geom in geoms if geom is not None]


def square_bounds(min_lon: float, min_lat: float, max_lon: float, max_lat: float) -> tuple[float, float, float, float]:
    center_lat = (min_lat + max_lat) / 2
    lon_scale = max(math.cos(math.radians(center_lat)), 0.2)
    width = (max_lon - min_lon) * lon_scale
    height = max_lat - min_lat
    pad = max(width, height) * 0.35

    width += pad
    height += pad
    size = max(width, height, 0.0002)
    half_lon = (size / lon_scale) / 2
    half_lat = size / 2
    center_lon = (min_lon + max_lon) / 2
    return center_lon - half_lon, center_lat - half_lat, center_lon + half_lon, center_lat + half_lat


def fetch_satellite_image(bounds: tuple[float, float, float, float], mapbox_token: str) -> Image.Image:
    if not mapbox_token:
        raise ValueError("Set MAPBOX_ACCESS_TOKEN before using auto water.")

    min_lon, min_lat, max_lon, max_lat = bounds
    bbox = f"[{min_lon},{min_lat},{max_lon},{max_lat}]"
    encoded_bbox = urllib.parse.quote(bbox, safe="[],.-")
    query = urllib.parse.urlencode({"access_token": mapbox_token, "attribution": "false", "logo": "false"})
    url = (
        "https://api.mapbox.com/styles/v1/mapbox/satellite-v9/static/"
        f"{encoded_bbox}/{SATELLITE_IMAGE_SIZE}x{SATELLITE_IMAGE_SIZE}?{query}"
    )
    with urllib.request.urlopen(url, timeout=45) as response:
        return Image.open(io.BytesIO(response.read())).convert("RGB")


def water_seed_mask(image: Image.Image) -> np.ndarray:
    rgb = np.asarray(image).astype(np.uint8)
    hsv = _rgb_to_hsv(rgb)
    red = rgb[:, :, 0].astype(np.int16)
    green = rgb[:, :, 1].astype(np.int16)
    blue = rgb[:, :, 2].astype(np.int16)
    saturation = hsv[:, :, 1]
    value = hsv[:, :, 2]

    hue = hsv[:, :, 0]

    blue_green_water = (blue > red + 8) & (green > red + 3) & (value < 175) & (saturation > 18)
    pool_water = (
        (hue >= 66)
        & (hue <= 112)
        & (saturation > 22)
        & (value > 82)
        & (blue > red + 10)
        & (green > red + 5)
    )
    muted_pool_water = (
        (blue > red + 8)
        & (green > red + 6)
        & (blue >= green - 18)
        & (value >= 72)
        & (value <= 235)
        & (saturation >= 12)
        & (saturation <= 170)
    )
    pale_pool_water = (
        (hue >= 70)
        & (hue <= 116)
        & (saturation >= 7)
        & (saturation <= 95)
        & (value >= 105)
        & (value <= 245)
        & (blue > red + 4)
        & (green > red + 3)
        & (blue >= green - 32)
    )
    vegetation = (green > blue + 18) & (green > red + 12) & (hue >= 42) & (hue <= 82)
    warm_roof_or_soil = (red > blue + 15) & (red > green + 8)
    neutral_gray_surface = (saturation < 9) & (np.abs(blue - green) < 7) & (np.abs(green - red) < 7)
    mask = (
        blue_green_water | pool_water | muted_pool_water | pale_pool_water
    ) & ~vegetation & ~warm_roof_or_soil & ~neutral_gray_surface
    return clean_binary_mask(mask)


def _rgb_to_hsv(rgb: np.ndarray) -> np.ndarray:
    rgb_float = rgb.astype(np.float32) / 255.0
    maxc = rgb_float.max(axis=2)
    minc = rgb_float.min(axis=2)
    delta = maxc - minc

    hue = np.zeros_like(maxc)
    nonzero = delta > 1e-6
    red_is_max = (rgb_float[:, :, 0] == maxc) & nonzero
    green_is_max = (rgb_float[:, :, 1] == maxc) & nonzero
    blue_is_max = (rgb_float[:, :, 2] == maxc) & nonzero
    safe_delta = np.where(nonzero, delta, 1)
    hue[red_is_max] = ((rgb_float[:, :, 1] - rgb_float[:, :, 2]) / safe_delta)[red_is_max] % 6
    hue[green_is_max] = ((rgb_float[:, :, 2] - rgb_float[:, :, 0]) / safe_delta)[green_is_max] + 2
    hue[blue_is_max] = ((rgb_float[:, :, 0] - rgb_float[:, :, 1]) / safe_delta)[blue_is_max] + 4
    hue = hue * 30

    saturation = np.zeros_like(maxc)
    saturation[maxc > 0] = delta[maxc > 0] / maxc[maxc > 0]
    return np.dstack([hue, saturation * 255, maxc * 255]).astype(np.uint8)


def clean_binary_mask(mask: np.ndarray) -> np.ndarray:
    import cv2

    cleaned = mask.astype(np.uint8) * 255
    kernel = np.ones((5, 5), np.uint8)
    cleaned = cv2.morphologyEx(cleaned, cv2.MORPH_OPEN, kernel)
    cleaned = cv2.morphologyEx(cleaned, cv2.MORPH_CLOSE, kernel)
    return cleaned > 0


def filtered_seed_components(seed_mask: np.ndarray, image: Image.Image | None = None) -> np.ndarray:
    import cv2

    labels_count, labels, stats, _ = cv2.connectedComponentsWithStats(seed_mask.astype(np.uint8), 8)
    filtered = np.zeros(seed_mask.shape, dtype=bool)
    image_area = seed_mask.shape[0] * seed_mask.shape[1]
    rgb = np.asarray(image).astype(np.uint8) if image is not None else None
    hsv = _rgb_to_hsv(rgb) if rgb is not None else None

    for label in range(1, labels_count):
        area = int(stats[label, cv2.CC_STAT_AREA])
        if area < 22 or area > image_area * 0.45:
            continue

        x = int(stats[label, cv2.CC_STAT_LEFT])
        y = int(stats[label, cv2.CC_STAT_TOP])
        width = int(stats[label, cv2.CC_STAT_WIDTH])
        height = int(stats[label, cv2.CC_STAT_HEIGHT])
        if width < 3 or height < 3:
            continue

        fill_ratio = area / max(width * height, 1)
        aspect = max(width, height) / max(min(width, height), 1)
        if fill_ratio < 0.12 or aspect > 7:
            continue
        if rgb is not None and not component_has_water_color(labels == label, rgb, hsv):
            continue

        filtered[labels == label] = True

    return filtered


def component_has_water_color(component: np.ndarray, rgb: np.ndarray, hsv: np.ndarray | None) -> bool:
    pixels = rgb[component].astype(np.float32)
    if pixels.size == 0:
        return False

    mean_red, mean_green, mean_blue = pixels.mean(axis=0)
    if hsv is not None:
        hsv_pixels = hsv[component].astype(np.float32)
        mean_hue, mean_saturation, mean_value = hsv_pixels.mean(axis=0)
    else:
        mean_hue, mean_saturation, mean_value = 0, 0, pixels.max(axis=1).mean()

    blue_green_bias = mean_blue - mean_red
    green_red_bias = mean_green - mean_red
    pool_hue = 62 <= mean_hue <= 116
    cyan_or_blue = blue_green_bias > 7 and green_red_bias > 3
    muted_blue_gray = blue_green_bias > 4 and green_red_bias > 4 and mean_saturation >= 10
    pale_cyan = blue_green_bias > 3.5 and green_red_bias > 2.5 and mean_saturation >= 7 and mean_value >= 105
    likely_vegetation = mean_green > mean_blue + 16 and mean_green > mean_red + 12 and 38 <= mean_hue <= 84
    likely_warm_surface = mean_red > mean_blue + 12 and mean_red > mean_green + 7
    likely_neutral_surface = mean_saturation < 8 and abs(mean_blue - mean_green) < 6 and abs(mean_green - mean_red) < 6
    likely_dark_green_surface = mean_value < 120 and mean_green > mean_blue + 2 and mean_green > mean_red + 12
    likely_shadow = mean_value < 100

    if likely_vegetation or likely_warm_surface or likely_neutral_surface or likely_dark_green_surface or likely_shadow:
        return False
    return pool_hue and (cyan_or_blue or muted_blue_gray or pale_cyan)


def sam_generator():
    global _SAM_GENERATOR, _SAM_ERROR
    if _SAM_GENERATOR is not None:
        return _SAM_GENERATOR
    if _SAM_ERROR is not None:
        return None
    if not SAM_CHECKPOINT.exists():
        _SAM_ERROR = f"SAM checkpoint missing: {SAM_CHECKPOINT}"
        return None

    try:
        import torch
        from sam2.automatic_mask_generator import SAM2AutomaticMaskGenerator
        from sam2.build_sam import build_sam2

        device = "mps" if torch.backends.mps.is_available() else "cpu"
        model = build_sam2(SAM_CONFIG, str(SAM_CHECKPOINT), device=device, apply_postprocessing=False)
        _SAM_GENERATOR = SAM2AutomaticMaskGenerator(
            model,
            points_per_side=8,
            pred_iou_thresh=0.78,
            stability_score_thresh=0.82,
            min_mask_region_area=48,
        )
    except Exception as exc:
        _SAM_ERROR = str(exc)
        return None

    return _SAM_GENERATOR


def sam_refined_water_mask(image: Image.Image, seed_mask: np.ndarray) -> tuple[np.ndarray, str]:
    generator = sam_generator()
    seed_components = filtered_seed_components(seed_mask, image)
    if generator is None:
        return seed_components, "color fallback"

    masks = generator.generate(np.asarray(image))
    selected = np.zeros(seed_mask.shape, dtype=bool)
    for item in masks:
        segmentation = item.get("segmentation")
        if segmentation is None:
            continue
        segmentation = segmentation.astype(bool)
        area = segmentation.sum()
        if area < 60:
            continue
        overlap = np.logical_and(segmentation, seed_mask).sum() / max(area, 1)
        if area > seed_mask.size * 0.08 and overlap < 0.45:
            continue
        if overlap >= 0.18:
            selected |= segmentation

    if not selected.any():
        return seed_components, "color fallback (SAM found no water-like masks)"
    return clean_binary_mask(selected | seed_components), "sam2"


def mask_to_polygons(mask: np.ndarray, bounds: tuple[float, float, float, float]) -> list[Polygon]:
    import cv2

    min_lon, min_lat, max_lon, max_lat = bounds
    height, width = mask.shape
    contours, _ = cv2.findContours((mask.astype(np.uint8) * 255), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    polygons = []
    for contour in contours:
        if len(contour) < 4 or cv2.contourArea(contour) < 35:
            continue
        coords = []
        for point in contour[:, 0, :]:
            x, y = float(point[0]), float(point[1])
            lon = min_lon + (x / max(width - 1, 1)) * (max_lon - min_lon)
            lat = max_lat - (y / max(height - 1, 1)) * (max_lat - min_lat)
            coords.append((lon, lat))
        poly = clean_geometry(Polygon(coords))
        if poly is not None and poly.area > 0:
            polygons.append(poly)
    return polygons


def clip_polygons_to_features(polygons: list[Polygon], features: list[dict]) -> list[Polygon]:
    parcel_parts = parcel_geometries(features)
    if not parcel_parts:
        return []

    parcel_area = unary_union(parcel_parts)
    clipped_polygons = []
    min_area = parcel_area.area * 0.005

    for polygon in polygons:
        clipped = clean_geometry(polygon.intersection(parcel_area))
        if clipped is None or clipped.is_empty:
            continue
        parts = getattr(clipped, "geoms", [clipped])
        for part in parts:
            if part.geom_type == "Polygon" and part.area > min_area:
                clipped_polygons.append(part)

    return clipped_polygons


def save_polygons(polygons: list[Polygon], filename: str, method: str) -> str:
    features = []
    for poly in polygons:
        features.append(
            {
                "type": "Feature",
                "properties": {"class": "water", "source": method},
                "geometry": poly.__geo_interface__,
            }
        )

    data = {"type": "FeatureCollection", "name": Path(filename).stem, "features": features}
    (DATA_DIR / filename).write_text(json.dumps(data, indent=2), encoding="utf-8")
    return filename


def detect_water_polygons(features: list[dict], mapbox_token: str) -> tuple[list[Polygon], str]:
    bounds = lnglat_bounds(features)
    image = fetch_satellite_image(bounds, mapbox_token)
    seed = water_seed_mask(image)
    if not seed.any():
        return [], "color"

    mask, method = sam_refined_water_mask(image, seed)
    return clip_polygons_to_features(mask_to_polygons(mask, bounds), features), method


def auto_generate_water(input_path: Path, mapbox_token: str, feature_index=None) -> AutoWaterResult:
    selected_features = selected_geojson_features(input_path, feature_index)
    if feature_index in (None, "") and len(selected_features) > 1:
        selected_features = [selected_features[0]]

    polygons, method = detect_water_polygons(selected_features, mapbox_token)
    save_polygons(polygons, AUTO_WATER_FILENAME, method)
    if polygons:
        return AutoWaterResult(AUTO_WATER_FILENAME, len(polygons), method, f"Generated {len(polygons)} water polygon(s).")
    return AutoWaterResult(AUTO_WATER_FILENAME, 0, method, "No water-colored pixels were found.")
