"""Satellite-image water extraction with optional SAM 2 refinement."""

from __future__ import annotations

import base64
import io
import json
import math
import os
import shutil
import subprocess
import tempfile
import urllib.parse
import urllib.request
import uuid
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
GEOSAM_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "geosam_detect_water.R"
GEOSAM_PROMPT = os.environ.get("ADU_GEOSAM_WATER_PROMPT", "swimming pool")
GEOSAM_ZOOM = int(os.environ.get("ADU_GEOSAM_ZOOM", "18"))
GEOSAM_THRESHOLD = float(os.environ.get("ADU_GEOSAM_THRESHOLD", "0.35"))
GEOSAM_MIN_AREA_M2 = float(os.environ.get("ADU_GEOSAM_MIN_AREA_M2", "2"))
GEOSAM_MAX_VIEW_DEGREES = float(os.environ.get("ADU_GEOSAM_MAX_VIEW_DEGREES", "0.006"))
WATER_BATCH_MAX_VIEW_DEGREES = float(os.environ.get("ADU_WATER_BATCH_MAX_VIEW_DEGREES", str(GEOSAM_MAX_VIEW_DEGREES)))
WATER_BATCH_MAX_FEATURES = int(os.environ.get("ADU_WATER_BATCH_MAX_FEATURES", "1"))
WATER_BACKEND = os.environ.get("ADU_WATER_BACKEND", "local").strip().lower()
WATER_ENDPOINT = os.environ.get("ADU_WATER_ENDPOINT", "").strip()
WATER_API_KEY = os.environ.get("ADU_WATER_API_KEY", "").strip()
WATER_ENABLE_COLOR_FALLBACK = os.environ.get("ADU_WATER_ENABLE_COLOR_FALLBACK", "").strip().lower()
WATER_CLOUD_SEND_MAPBOX_TOKEN = os.environ.get("ADU_WATER_CLOUD_SEND_MAPBOX_TOKEN", "").strip().lower() in {
    "1",
    "true",
    "yes",
}
WATER_CLOUD_TIMEOUT_SECONDS = int(os.environ.get("ADU_WATER_CLOUD_TIMEOUT_SECONDS", "300"))

_SAM_GENERATOR = None
_SAM_ERROR = None


def color_fallback_enabled() -> bool:
    if WATER_ENABLE_COLOR_FALLBACK:
        return WATER_ENABLE_COLOR_FALLBACK in {"1", "true", "yes"}
    return WATER_BACKEND in {"", "local"}


def sam3_backend_method_name() -> str:
    if WATER_BACKEND == "gradio":
        return f"sam3/gradio ({GEOSAM_PROMPT})"
    if WATER_BACKEND == "cloud":
        return "sam3/cloud"
    if WATER_BACKEND in {"segment", "api"}:
        return f"sam3/segment ({GEOSAM_PROMPT})"
    return f"geosam/sam3 ({GEOSAM_PROMPT})"


@dataclass(frozen=True)
class AutoWaterResult:
    filename: str
    feature_count: int
    method: str
    message: str


def selected_geojson_features(input_path: Path, feature_index=None, feature_indices=None) -> list[dict]:
    data = json.loads(input_path.read_text(encoding="utf-8"))
    features = data.get("features") or []
    raw_indices = feature_indices if isinstance(feature_indices, list) else None
    if raw_indices is None and feature_index not in (None, ""):
        raw_indices = [feature_index]
    if not raw_indices:
        return features

    indices = sorted({int(index) for index in raw_indices})
    if any(index < 0 or index >= len(features) for index in indices):
        raise ValueError("One or more selected parcels were not found in the input file.")
    return [features[index] for index in indices]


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


def feature_geometry(feature: dict):
    geometry = feature.get("geometry")
    if not geometry:
        return None
    return clean_geometry(shape(geometry))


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


def bounds_view_size(bounds: tuple[float, float, float, float]) -> float:
    return max(bounds[2] - bounds[0], bounds[3] - bounds[1])


def square_bounds_from_raw(raw_bounds: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
    minx, miny, maxx, maxy = raw_bounds
    return square_bounds(minx, miny, maxx, maxy)


def combine_raw_bounds(
    first: tuple[float, float, float, float],
    second: tuple[float, float, float, float],
) -> tuple[float, float, float, float]:
    return (
        min(first[0], second[0]),
        min(first[1], second[1]),
        max(first[2], second[2]),
        max(first[3], second[3]),
    )


def raw_bounds_can_batch(raw_bounds: tuple[float, float, float, float]) -> bool:
    return bounds_view_size(square_bounds_from_raw(raw_bounds)) <= WATER_BATCH_MAX_VIEW_DEGREES


def spatial_feature_batches(features: list[dict]) -> list[list[dict]]:
    if WATER_BATCH_MAX_FEATURES <= 1:
        return [[feature] for feature in features]

    entries = []
    invalid_batches = []
    for index, feature in enumerate(features):
        geom = feature_geometry(feature)
        if geom is None or geom.is_empty:
            invalid_batches.append([feature])
            continue
        centroid = geom.centroid
        entries.append(
            {
                "index": index,
                "feature": feature,
                "bounds": geom.bounds,
                "centroid": (centroid.x, centroid.y),
            }
        )

    remaining = sorted(entries, key=lambda item: (item["centroid"][1], item["centroid"][0], item["index"]))
    batches = []
    while remaining:
        batch = [remaining.pop(0)]
        batch_bounds = batch[0]["bounds"]
        centroid_sum_x = batch[0]["centroid"][0]
        centroid_sum_y = batch[0]["centroid"][1]

        while len(batch) < WATER_BATCH_MAX_FEATURES:
            batch_centroid_x = centroid_sum_x / len(batch)
            batch_centroid_y = centroid_sum_y / len(batch)
            best_index = None
            best_distance = None

            for candidate_index, candidate in enumerate(remaining):
                candidate_bounds = combine_raw_bounds(batch_bounds, candidate["bounds"])
                if not raw_bounds_can_batch(candidate_bounds):
                    continue
                dx = candidate["centroid"][0] - batch_centroid_x
                dy = candidate["centroid"][1] - batch_centroid_y
                distance = (dx * dx) + (dy * dy)
                if best_distance is None or distance < best_distance:
                    best_distance = distance
                    best_index = candidate_index

            if best_index is None:
                break

            batch.append(remaining.pop(best_index))
            batch_bounds = combine_raw_bounds(batch_bounds, batch[-1]["bounds"])
            centroid_sum_x += batch[-1]["centroid"][0]
            centroid_sum_y += batch[-1]["centroid"][1]

        batches.append([item["feature"] for item in batch])

    return batches + invalid_batches


def validated_lnglat_bounds(bounds) -> tuple[float, float, float, float]:
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 4:
        raise ValueError("Detection bounds must be [west, south, east, north].")

    min_lon, min_lat, max_lon, max_lat = (float(value) for value in bounds)
    if min_lon >= max_lon or min_lat >= max_lat:
        raise ValueError("Detection bounds are empty.")
    if not (-180 <= min_lon <= 180 and -180 <= max_lon <= 180 and -90 <= min_lat <= 90 and -90 <= max_lat <= 90):
        raise ValueError("Auto water needs longitude/latitude map bounds.")

    return square_bounds(min_lon, min_lat, max_lon, max_lat)


def raw_lnglat_bounds(bounds) -> tuple[float, float, float, float]:
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 4:
        raise ValueError("Detection bounds must be [west, south, east, north].")

    min_lon, min_lat, max_lon, max_lat = (float(value) for value in bounds)
    if min_lon >= max_lon or min_lat >= max_lat:
        raise ValueError("Detection bounds are empty.")
    if not (-180 <= min_lon <= 180 and -180 <= max_lon <= 180 and -90 <= min_lat <= 90 and -90 <= max_lat <= 90):
        raise ValueError("Auto water needs longitude/latitude map bounds.")

    return min_lon, min_lat, max_lon, max_lat


def require_reasonable_view(bounds: tuple[float, float, float, float]) -> None:
    width = bounds[2] - bounds[0]
    height = bounds[3] - bounds[1]
    if max(width, height) > GEOSAM_MAX_VIEW_DEGREES:
        raise ValueError("Zoom closer to the parcel area before using Auto Water, or click a parcel first.")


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


def geojson_polygons(path: Path) -> list[Polygon]:
    data = json.loads(path.read_text(encoding="utf-8"))
    polygons = []
    for feature in data.get("features") or []:
        geometry = feature.get("geometry") if isinstance(feature, dict) else None
        if not geometry:
            continue
        geom = clean_geometry(shape(geometry))
        if geom is None or geom.is_empty:
            continue
        parts = getattr(geom, "geoms", [geom])
        polygons.extend(part for part in parts if part.geom_type == "Polygon" and part.area > 0)
    return polygons


def geojson_polygons_from_data(data: dict) -> list[Polygon]:
    polygons = []
    for feature in data.get("features") or []:
        geometry = feature.get("geometry") if isinstance(feature, dict) else None
        if not geometry:
            continue
        geom = clean_geometry(shape(geometry))
        if geom is None or geom.is_empty:
            continue
        parts = getattr(geom, "geoms", [geom])
        polygons.extend(part for part in parts if part.geom_type == "Polygon" and part.area > 0)
    return polygons


def geosam_water_polygons(bounds, mapbox_token: str, square: bool = True) -> tuple[list[Polygon], str]:
    if not mapbox_token:
        raise ValueError("Set MAPBOX_ACCESS_TOKEN before using GeoSAM auto water.")
    if not GEOSAM_SCRIPT.exists():
        raise RuntimeError(f"GeoSAM detector script is missing: {GEOSAM_SCRIPT}")

    rscript = shutil.which("Rscript")
    if not rscript:
        raise RuntimeError("Rscript was not found. Install R and GeoSAM before using GeoSAM auto water.")

    validated_bounds = validated_lnglat_bounds(bounds) if square else raw_lnglat_bounds(bounds)
    with tempfile.NamedTemporaryFile(suffix=".geojson", delete=False) as temp_file:
        output_path = Path(temp_file.name)

    env = os.environ.copy()
    env["MAPBOX_ACCESS_TOKEN"] = mapbox_token
    env.setdefault("MAPBOX_PUBLIC_TOKEN", mapbox_token)

    command = [
        rscript,
        str(GEOSAM_SCRIPT),
        *(f"{value:.12f}" for value in validated_bounds),
        GEOSAM_PROMPT,
        str(output_path),
        str(GEOSAM_ZOOM),
        str(GEOSAM_THRESHOLD),
        str(GEOSAM_MIN_AREA_M2),
    ]
    try:
        completed = subprocess.run(
            command,
            cwd=GEOSAM_SCRIPT.parents[1],
            env=env,
            text=True,
            capture_output=True,
            timeout=900,
            check=False,
        )
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()
            raise RuntimeError(detail or f"GeoSAM exited with status {completed.returncode}.")
        return geojson_polygons(output_path), f"geosam/sam3 ({GEOSAM_PROMPT})"
    finally:
        output_path.unlink(missing_ok=True)


def cloud_water_polygons(bounds, mapbox_token: str, square: bool = True) -> tuple[list[Polygon], str]:
    if not WATER_ENDPOINT:
        raise ValueError("Set ADU_WATER_ENDPOINT when ADU_WATER_BACKEND=cloud.")

    validated_bounds = validated_lnglat_bounds(bounds) if square else raw_lnglat_bounds(bounds)
    payload = {
        "bounds": list(validated_bounds),
        "prompt": GEOSAM_PROMPT,
        "zoom": GEOSAM_ZOOM,
        "threshold": GEOSAM_THRESHOLD,
        "min_area_m2": GEOSAM_MIN_AREA_M2,
        "response_format": "geojson",
    }
    if WATER_CLOUD_SEND_MAPBOX_TOKEN:
        payload["mapbox_token"] = mapbox_token

    headers = {"Content-Type": "application/json"}
    if WATER_API_KEY:
        headers["Authorization"] = f"Bearer {WATER_API_KEY}"

    request = urllib.request.Request(
        WATER_ENDPOINT,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=WATER_CLOUD_TIMEOUT_SECONDS) as response:
        result = json.loads(response.read().decode("utf-8"))

    method = str(result.get("method") or "cloud")
    if "sam3" not in method.lower():
        raise RuntimeError(f"Cloud water endpoint did not report a SAM3 method: {method}")

    geojson = result.get("geojson") or result
    if not isinstance(geojson, dict) or geojson.get("type") != "FeatureCollection":
        raise RuntimeError("Cloud water endpoint must return a GeoJSON FeatureCollection or a 'geojson' field.")

    return geojson_polygons_from_data(geojson), method


def _read_gradio_event_data(body: str):
    for line in body.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            return json.loads(line.removeprefix("data:").strip())
    raise RuntimeError("Gradio endpoint did not return event data.")


def _image_data_url(image: Image.Image) -> str:
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def _gradio_request_json(url: str, payload: dict, timeout: int) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _multipart_form_data(fields: dict[str, str], files: list[tuple[str, str, bytes, str]]) -> tuple[bytes, str]:
    boundary = f"----LocateAlphaFormBoundary{uuid.uuid4().hex}"
    body = bytearray()
    for name, value in fields.items():
        body.extend(f"--{boundary}\r\n".encode("ascii"))
        body.extend(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("ascii"))
        body.extend(str(value).encode("utf-8"))
        body.extend(b"\r\n")
    for field_name, filename, content, content_type in files:
        body.extend(f"--{boundary}\r\n".encode("ascii"))
        disposition = f'Content-Disposition: form-data; name="{field_name}"; filename="{filename}"\r\n'
        body.extend(disposition.encode("utf-8"))
        body.extend(f"Content-Type: {content_type}\r\n\r\n".encode("ascii"))
        body.extend(content)
        body.extend(b"\r\n")
    body.extend(f"--{boundary}--\r\n".encode("ascii"))
    return bytes(body), f"multipart/form-data; boundary={boundary}"


def _segment_api_request(url: str, image: Image.Image, prompt: str, threshold: float, timeout: int):
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    body, content_type = _multipart_form_data(
        {"text_query": prompt, "conf_thresh": str(threshold)},
        [("files", "satellite.png", buffer.getvalue(), "image/png")],
    )
    headers = {"Content-Type": content_type}
    if WATER_API_KEY:
        headers["Authorization"] = f"Bearer {WATER_API_KEY}"
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def _decode_base64_image_mask(value: str, size: tuple[int, int]) -> np.ndarray | None:
    if "," in value and value.strip().lower().startswith("data:"):
        value = value.split(",", 1)[1]
    try:
        raw = base64.b64decode(value, validate=False)
        mask_image = Image.open(io.BytesIO(raw))
    except Exception:
        return None
    if mask_image.size != size:
        mask_image = mask_image.resize(size, Image.Resampling.NEAREST)
    if "A" in mask_image.getbands():
        return np.asarray(mask_image.convert("RGBA"))[:, :, 3] > 0
    return np.asarray(mask_image.convert("L")) > 0


def _decode_rle_mask(item: dict, size: tuple[int, int]) -> np.ndarray | None:
    rle = item.get("rle") or item
    counts = rle.get("counts") if isinstance(rle, dict) else None
    rle_size = rle.get("size") if isinstance(rle, dict) else None
    if not isinstance(counts, list) or not isinstance(rle_size, (list, tuple)) or len(rle_size) != 2:
        return None

    height, width = int(rle_size[0]), int(rle_size[1])
    values = np.zeros(height * width, dtype=bool)
    index = 0
    fill = False
    for count in counts:
        next_index = min(index + int(count), values.size)
        if fill:
            values[index:next_index] = True
        index = next_index
        fill = not fill
        if index >= values.size:
            break

    mask = values.reshape((width, height)).T
    if mask.shape != (size[1], size[0]):
        mask_image = Image.fromarray(mask.astype("uint8") * 255, mode="L").resize(size, Image.Resampling.NEAREST)
        return np.asarray(mask_image) > 0
    return mask


def _mask_array_from_segment_payload(item, size: tuple[int, int]) -> np.ndarray | None:
    if isinstance(item, list):
        mask = np.asarray(item)
        if mask.ndim == 2:
            return mask.astype(bool)

    if not isinstance(item, dict):
        return None

    for key in ("mask", "segmentation", "data", "image", "png", "base64", "mask_png_b64"):
        value = item.get(key)
        if isinstance(value, list):
            mask = np.asarray(value)
            if mask.ndim == 2:
                return mask.astype(bool)
        if isinstance(value, str):
            decoded = _decode_base64_image_mask(value, size)
            if decoded is not None:
                return decoded
        if isinstance(value, dict):
            decoded = _mask_array_from_segment_payload(value, size)
            if decoded is not None:
                return decoded

    return _decode_rle_mask(item, size)


def segment_api_water_polygons(bounds, mapbox_token: str, square: bool = True) -> tuple[list[Polygon], str]:
    if not WATER_ENDPOINT:
        raise ValueError("Set ADU_WATER_ENDPOINT to the /segment API URL when ADU_WATER_BACKEND=segment.")

    validated_bounds = validated_lnglat_bounds(bounds) if square else raw_lnglat_bounds(bounds)
    image = fetch_satellite_image(validated_bounds, mapbox_token)
    result = _segment_api_request(WATER_ENDPOINT, image, GEOSAM_PROMPT, GEOSAM_THRESHOLD, WATER_CLOUD_TIMEOUT_SECONDS)

    first = result[0] if isinstance(result, list) and result else result
    masks = first.get("masks") if isinstance(first, dict) else None
    if not masks:
        return [], f"sam3/segment ({GEOSAM_PROMPT})"

    merged = np.zeros((image.height, image.width), dtype=bool)
    for item in masks:
        mask = _mask_array_from_segment_payload(item, image.size)
        if mask is None:
            continue
        if mask.shape != merged.shape:
            mask_image = Image.fromarray(mask.astype("uint8") * 255, mode="L").resize(image.size, Image.Resampling.NEAREST)
            mask = np.asarray(mask_image) > 0
        merged |= mask

    if not merged.any():
        return [], f"sam3/segment ({GEOSAM_PROMPT})"
    return mask_to_polygons(clean_binary_mask(merged), validated_bounds), f"sam3/segment ({GEOSAM_PROMPT})"


def gradio_water_polygons(bounds, mapbox_token: str, square: bool = True) -> tuple[list[Polygon], str]:
    if not WATER_ENDPOINT:
        raise ValueError("Set ADU_WATER_ENDPOINT to the Gradio app URL when ADU_WATER_BACKEND=gradio.")

    validated_bounds = validated_lnglat_bounds(bounds) if square else raw_lnglat_bounds(bounds)
    image = fetch_satellite_image(validated_bounds, mapbox_token)
    gradio_base = WATER_ENDPOINT.rstrip("/")
    api_name = os.environ.get("ADU_WATER_GRADIO_API_NAME", "run_image_segmentation").strip().lstrip("/")
    call_url = f"{gradio_base}/gradio_api/call/{api_name}"

    payload = {
        "data": [
            {
                "url": _image_data_url(image),
                "orig_name": "satellite.png",
                "mime_type": "image/png",
                "meta": {"_type": "gradio.FileData"},
            },
            GEOSAM_PROMPT,
            GEOSAM_THRESHOLD,
        ]
    }
    start = _gradio_request_json(call_url, payload, WATER_CLOUD_TIMEOUT_SECONDS)
    event_id = start.get("event_id")
    if not event_id:
        raise RuntimeError("Gradio endpoint did not return an event id.")

    with urllib.request.urlopen(f"{call_url}/{event_id}", timeout=WATER_CLOUD_TIMEOUT_SECONDS) as response:
        event_data = _read_gradio_event_data(response.read().decode("utf-8"))

    result = event_data[0] if isinstance(event_data, list) and event_data else event_data
    annotations = result.get("annotations") if isinstance(result, dict) else None
    if not annotations:
        return [], f"sam3/gradio ({GEOSAM_PROMPT})"

    mask = np.zeros((image.height, image.width), dtype=bool)
    for annotation in annotations:
        mask_url = ((annotation or {}).get("image") or {}).get("url")
        if not mask_url:
            continue
        with urllib.request.urlopen(mask_url, timeout=60) as response:
            mask_image = Image.open(io.BytesIO(response.read())).convert("RGBA")
        if mask_image.size != image.size:
            mask_image = mask_image.resize(image.size, Image.Resampling.NEAREST)
        mask |= np.asarray(mask_image)[:, :, 3] > 0

    if not mask.any():
        return [], f"sam3/gradio ({GEOSAM_PROMPT})"
    return mask_to_polygons(clean_binary_mask(mask), validated_bounds), f"sam3/gradio ({GEOSAM_PROMPT})"


def sam3_water_polygons(bounds, mapbox_token: str, square: bool = True) -> tuple[list[Polygon], str]:
    if WATER_BACKEND == "gradio":
        return gradio_water_polygons(bounds, mapbox_token, square=square)
    if WATER_BACKEND == "cloud":
        return cloud_water_polygons(bounds, mapbox_token, square=square)
    if WATER_BACKEND in {"segment", "api"}:
        return segment_api_water_polygons(bounds, mapbox_token, square=square)
    if WATER_BACKEND not in {"", "local"}:
        raise ValueError("ADU_WATER_BACKEND must be 'local', 'cloud', 'gradio', or 'segment'.")
    return geosam_water_polygons(bounds, mapbox_token, square=square)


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


def features_intersecting_bounds(features: list[dict], bounds: tuple[float, float, float, float]) -> list[dict]:
    view = Polygon(
        [
            (bounds[0], bounds[1]),
            (bounds[2], bounds[1]),
            (bounds[2], bounds[3]),
            (bounds[0], bounds[3]),
            (bounds[0], bounds[1]),
        ]
    )
    matches = []
    for feature in features:
        geometry = feature.get("geometry")
        if not geometry:
            continue
        geom = clean_geometry(shape(geometry))
        if geom is not None and not geom.is_empty and geom.intersects(view):
            matches.append(feature)
    return matches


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
    try:
        polygons, method = sam3_water_polygons(bounds, mapbox_token)
        clipped = clip_polygons_to_features(polygons, features)
        if clipped:
            return clipped, method
        if not color_fallback_enabled():
            print("SAM3 auto water found no clipped polygons; skipping color/SAM2 fallback.")
            return [], method
        print(f"SAM3 auto water found no clipped polygons; falling back to color/SAM2 detection.")
    except Exception as exc:
        if not color_fallback_enabled():
            print(f"SAM3 auto water failed; skipping color/SAM2 fallback: {exc}")
            return [], sam3_backend_method_name()
        print(f"SAM3 auto water failed; falling back to color/SAM2 detection: {exc}")

    image = fetch_satellite_image(bounds, mapbox_token)
    seed = water_seed_mask(image)
    if not seed.any():
        return [], "color"

    mask, method = sam_refined_water_mask(image, seed)
    return clip_polygons_to_features(mask_to_polygons(mask, bounds), features), method


def detect_water_polygons_per_feature(features: list[dict], mapbox_token: str, progress_callback=None) -> tuple[list[Polygon], str]:
    all_polygons = []
    methods = []
    total = len(features)
    processed = 0

    if progress_callback is not None:
        progress_callback(0, total)

    batches = spatial_feature_batches(features)
    for batch_index, batch in enumerate(batches):
        try:
            polygons, method = detect_water_polygons(batch, mapbox_token)
        except Exception as exc:
            start = processed + 1
            end = processed + len(batch)
            print(f"Auto water skipped parcel batch {batch_index + 1} ({start}-{end}): {exc}")
        else:
            methods.append(method)
            all_polygons.extend(polygons)
        processed += len(batch)
        if progress_callback is not None:
            progress_callback(processed, total)

    method = methods[0] if methods and all(item == methods[0] for item in methods) else "mixed"
    return all_polygons, method


def detect_water_polygons_in_bounds(bounds, mapbox_token: str, clip_features: list[dict] | None = None) -> tuple[list[Polygon], str]:
    validated_bounds = raw_lnglat_bounds(bounds)
    require_reasonable_view(validated_bounds)
    try:
        polygons, method = sam3_water_polygons(validated_bounds, mapbox_token, square=False)
        if clip_features is not None:
            polygons = clip_polygons_to_features(polygons, clip_features)
        if polygons:
            return polygons, method
        if not color_fallback_enabled():
            print("SAM3 auto water found no clipped polygons; skipping color/SAM2 fallback.")
            return [], method
        print(f"SAM3 auto water found no clipped polygons; falling back to color/SAM2 detection.")
    except Exception as exc:
        if not color_fallback_enabled():
            print(f"SAM3 auto water failed; skipping color/SAM2 fallback: {exc}")
            return [], sam3_backend_method_name()
        print(f"SAM3 auto water failed; falling back to color/SAM2 detection: {exc}")

    image = fetch_satellite_image(validated_bounds, mapbox_token)
    seed = water_seed_mask(image)
    if not seed.any():
        return [], "color"

    mask, method = sam_refined_water_mask(image, seed)
    polygons = mask_to_polygons(mask, validated_bounds)
    if clip_features is not None:
        polygons = clip_polygons_to_features(polygons, clip_features)
    return polygons, method


def auto_generate_water(
    input_path: Path,
    mapbox_token: str,
    feature_index=None,
    feature_indices=None,
    progress_callback=None,
) -> AutoWaterResult:
    selected_features = selected_geojson_features(input_path, feature_index, feature_indices)
    if len(selected_features) > 1:
        polygons, method = detect_water_polygons_per_feature(
            selected_features,
            mapbox_token,
            progress_callback=progress_callback,
        )
    else:
        if progress_callback is not None:
            progress_callback(0, len(selected_features))
        polygons, method = detect_water_polygons(selected_features, mapbox_token)
        if progress_callback is not None:
            progress_callback(len(selected_features), len(selected_features))
    save_polygons(polygons, AUTO_WATER_FILENAME, method)
    if polygons:
        return AutoWaterResult(AUTO_WATER_FILENAME, len(polygons), method, f"Generated {len(polygons)} water polygon(s).")
    return AutoWaterResult(AUTO_WATER_FILENAME, 0, method, "No water features were found.")
