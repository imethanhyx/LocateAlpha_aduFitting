"""Modal SAM3 endpoint for ADU Auto Water.

Deploy with:

    modal secret create mapbox-token MAPBOX_ACCESS_TOKEN=...
    modal secret create hf-token HF_TOKEN=...
    modal secret create adu-water-api-key ADU_WATER_API_KEY=...
    modal deploy modal_sam3_endpoint.py

The ADU app calls this endpoint when:

    ADU_WATER_BACKEND=cloud
    ADU_WATER_ENDPOINT=https://your-modal-url.modal.run
    ADU_WATER_API_KEY=...
"""

from __future__ import annotations

import io
import json
import math
import os
from pathlib import Path
import urllib.parse
import urllib.request

import modal
from fastapi import Request


app = modal.App("adu-sam3-water")

image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("libgl1", "libglib2.0-0")
    .pip_install(
        "fastapi[standard]",
        "huggingface_hub",
        "numpy",
        "opencv-python-headless",
        "pillow",
        "shapely",
        "torch",
        "torchvision",
        "transformers",
    )
)

if Path("sam3").is_dir():
    image = image.add_local_dir("sam3", "/root/sam3")


MODEL = None
PROCESSOR = None
DEVICE = None


def _auth_header_value(request):
    auth = request.headers.get("authorization", "")
    prefix = "Bearer "
    if not auth.startswith(prefix):
        return ""
    return auth[len(prefix) :].strip()


def _require_auth(request) -> None:
    expected = os.environ.get("ADU_WATER_API_KEY", "").strip()
    if not expected:
        return
    actual = _auth_header_value(request)
    if actual != expected:
        from fastapi import HTTPException

        raise HTTPException(status_code=401, detail="Invalid Auto Water endpoint token.")


def _device() -> str:
    import torch

    if torch.cuda.is_available():
        return "cuda"
    return "cpu"


def _load_sam3():
    global MODEL, PROCESSOR, DEVICE
    if MODEL is not None and PROCESSOR is not None:
        return MODEL, PROCESSOR, DEVICE

    import torch
    from transformers import Sam3Model, Sam3Processor

    DEVICE = _device()
    default_model = "/root/sam3" if os.path.exists("/root/sam3/config.json") else "facebook/sam3"
    model_id = os.environ.get("SAM3_MODEL_ID", default_model)
    MODEL = Sam3Model.from_pretrained(model_id).to(DEVICE)
    PROCESSOR = Sam3Processor.from_pretrained(model_id)
    MODEL.eval()
    torch.set_grad_enabled(False)
    return MODEL, PROCESSOR, DEVICE


def _validate_bounds(bounds) -> tuple[float, float, float, float]:
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 4:
        raise ValueError("bounds must be [west, south, east, north].")
    west, south, east, north = (float(value) for value in bounds)
    if west >= east or south >= north:
        raise ValueError("bounds are empty.")
    if not (-180 <= west <= 180 and -180 <= east <= 180 and -90 <= south <= 90 and -90 <= north <= 90):
        raise ValueError("bounds must be longitude/latitude coordinates.")
    return west, south, east, north


def _lonlat_to_tile(lon: float, lat: float, zoom: int) -> tuple[int, int]:
    n = 2**zoom
    x = math.floor((lon + 180) / 360 * n)
    lat_rad = math.radians(lat)
    y = math.floor((1 - math.asinh(math.tan(lat_rad)) / math.pi) / 2 * n)
    return x, y


def _tile_to_lonlat(x: int, y: int, zoom: int) -> tuple[float, float]:
    n = 2**zoom
    lon = x / n * 360 - 180
    lat_rad = math.atan(math.sinh(math.pi * (1 - 2 * y / n)))
    return lon, math.degrees(lat_rad)


def _lonlat_to_mercator(lon: float, lat: float) -> tuple[float, float]:
    radius = 6378137.0
    clipped_lat = max(min(lat, 85.05112878), -85.05112878)
    lon_rad = math.radians(lon)
    lat_rad = math.radians(clipped_lat)
    return radius * lon_rad, radius * math.log(math.tan(math.pi / 4 + lat_rad / 2))


def _mercator_to_lonlat(x: float, y: float) -> tuple[float, float]:
    radius = 6378137.0
    lon = math.degrees(x / radius)
    lat = math.degrees(2 * math.atan(math.exp(y / radius)) - math.pi / 2)
    return lon, lat


def _fetch_mapbox_image(bounds: tuple[float, float, float, float], zoom: int) -> tuple["Image.Image", tuple[float, float, float, float]]:
    from PIL import Image

    token = os.environ.get("MAPBOX_ACCESS_TOKEN", "").strip()
    if not token:
        raise ValueError("MAPBOX_ACCESS_TOKEN secret is required.")

    west, south, east, north = bounds
    nw_x, nw_y = _lonlat_to_tile(west, north, zoom)
    se_x, se_y = _lonlat_to_tile(east, south, zoom)
    x_min, x_max = min(nw_x, se_x), max(nw_x, se_x)
    y_min, y_max = min(nw_y, se_y), max(nw_y, se_y)

    tile_size = 512
    mosaic = Image.new("RGB", ((x_max - x_min + 1) * tile_size, (y_max - y_min + 1) * tile_size))
    query = urllib.parse.urlencode({"access_token": token})
    for row, y in enumerate(range(y_min, y_max + 1)):
        for col, x in enumerate(range(x_min, x_max + 1)):
            url = f"https://api.mapbox.com/v4/mapbox.satellite/{zoom}/{x}/{y}@2x.jpg?{query}"
            with urllib.request.urlopen(url, timeout=60) as response:
                tile = Image.open(io.BytesIO(response.read())).convert("RGB")
            if tile.size != (tile_size, tile_size):
                tile = tile.resize((tile_size, tile_size))
            mosaic.paste(tile, (col * tile_size, row * tile_size))

    nw_lon, nw_lat = _tile_to_lonlat(x_min, y_min, zoom)
    se_lon, se_lat = _tile_to_lonlat(x_max + 1, y_max + 1, zoom)
    return mosaic, (nw_lon, se_lat, se_lon, nw_lat)


def _mask_to_polygon(mask, bounds: tuple[float, float, float, float]):
    import cv2
    from shapely.geometry import Polygon
    from shapely.validation import make_valid

    west, south, east, north = bounds
    west_m, south_m = _lonlat_to_mercator(west, south)
    east_m, north_m = _lonlat_to_mercator(east, north)
    height, width = mask.shape
    contours, _ = cv2.findContours((mask.astype("uint8") * 255), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    polygons = []
    for contour in contours:
        if len(contour) < 4 or cv2.contourArea(contour) < 35:
            continue
        coords = []
        for point in contour[:, 0, :]:
            x, y = float(point[0]), float(point[1])
            merc_x = west_m + (x / max(width - 1, 1)) * (east_m - west_m)
            merc_y = north_m - (y / max(height - 1, 1)) * (north_m - south_m)
            lon, lat = _mercator_to_lonlat(merc_x, merc_y)
            coords.append((lon, lat))
        polygon = make_valid(Polygon(coords))
        if polygon.is_empty:
            continue
        parts = getattr(polygon, "geoms", [polygon])
        polygons.extend(part for part in parts if part.geom_type == "Polygon" and part.area > 0)
    return polygons


def _rgb_to_hsv(rgb):
    import numpy as np

    rgb_float = rgb.astype("float32") / 255.0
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
    return np.dstack([hue, saturation * 255, maxc * 255]).astype("uint8")


def _water_seed_mask(image):
    import cv2
    import numpy as np

    rgb = np.asarray(image).astype("uint8")
    hsv = _rgb_to_hsv(rgb)
    red = rgb[:, :, 0].astype("int16")
    green = rgb[:, :, 1].astype("int16")
    blue = rgb[:, :, 2].astype("int16")
    hue = hsv[:, :, 0]
    saturation = hsv[:, :, 1]
    value = hsv[:, :, 2]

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
    green_gray_surface = (green > blue + 8) & (green > red + 10)
    warm_roof_or_soil = (red > blue + 15) & (red > green + 8)
    neutral_gray_surface = (saturation < 9) & (abs(blue - green) < 7) & (abs(green - red) < 7)
    mask = (
        blue_green_water | pool_water | muted_pool_water | pale_pool_water
    ) & ~vegetation & ~green_gray_surface & ~warm_roof_or_soil & ~neutral_gray_surface

    cleaned = mask.astype("uint8") * 255
    kernel = np.ones((5, 5), np.uint8)
    cleaned = cv2.morphologyEx(cleaned, cv2.MORPH_OPEN, kernel)
    cleaned = cv2.morphologyEx(cleaned, cv2.MORPH_CLOSE, kernel)
    return cleaned > 0


def _filtered_water_components(image):
    import cv2
    import numpy as np

    seed_mask = _water_seed_mask(image)
    labels_count, labels, stats, _ = cv2.connectedComponentsWithStats(seed_mask.astype("uint8"), 8)
    filtered = np.zeros(seed_mask.shape, dtype=bool)
    image_area = seed_mask.shape[0] * seed_mask.shape[1]

    for label in range(1, labels_count):
        area = int(stats[label, cv2.CC_STAT_AREA])
        if area < 120 or area > image_area * 0.45:
            continue

        width = int(stats[label, cv2.CC_STAT_WIDTH])
        height = int(stats[label, cv2.CC_STAT_HEIGHT])
        if width < 6 or height < 6:
            continue

        fill_ratio = area / max(width * height, 1)
        aspect = max(width, height) / max(min(width, height), 1)
        if fill_ratio < 0.12 or aspect > 7:
            continue

        component = labels == label
        if not _mask_has_water_color(component, image):
            continue
        filtered[component] = True

    return filtered


def _mask_has_water_color(mask, image) -> bool:
    import numpy as np

    segmentation = mask.astype(bool)
    if not segmentation.any():
        return False

    rgb = np.asarray(image).astype("uint8")
    pixels = rgb[segmentation].astype("float32")
    if pixels.size == 0:
        return False

    mean_red, mean_green, mean_blue = pixels.mean(axis=0)
    hsv_pixels = _rgb_to_hsv(rgb)[segmentation].astype("float32")
    mean_hue, mean_saturation, mean_value = hsv_pixels.mean(axis=0)
    likely_green_surface = mean_green > mean_blue + 8 and mean_green > mean_red + 10
    likely_warm_surface = mean_red > mean_blue + 12 and mean_red > mean_green + 7
    likely_gray_surface = mean_saturation < 8 and abs(mean_blue - mean_green) < 6 and abs(mean_green - mean_red) < 6
    likely_dark_green_surface = mean_value < 120 and mean_green > mean_blue + 2 and mean_green > mean_red + 12
    likely_shadow = mean_value < 100
    if likely_green_surface or likely_warm_surface or likely_gray_surface or likely_dark_green_surface or likely_shadow:
        return False

    blue_green_bias = mean_blue - mean_red
    green_red_bias = mean_green - mean_red
    pool_hue = 62 <= mean_hue <= 116
    cyan_or_blue = blue_green_bias > 7 and green_red_bias > 3
    muted_blue_gray = blue_green_bias > 4 and green_red_bias > 4 and mean_saturation >= 10
    pale_cyan = blue_green_bias > 3.5 and green_red_bias > 2.5 and mean_saturation >= 7 and mean_value >= 105
    return pool_hue and (cyan_or_blue or muted_blue_gray or pale_cyan)


def _detect_sam3(image, prompt: str, threshold: float):
    import numpy as np
    import torch

    model, processor, device = _load_sam3()
    inputs = processor(images=image, text=prompt, return_tensors="pt").to(device)
    with torch.no_grad():
        outputs = model(**inputs)
    height, width = np.asarray(image).shape[:2]
    result = processor.post_process_instance_segmentation(
        outputs,
        threshold=threshold,
        mask_threshold=0.5,
        target_sizes=[[height, width]],
    )[0]
    masks = result.get("masks", [])
    scores = result.get("scores", [])
    return masks, scores


def _feature_collection(polygons, scores, prompt: str, threshold: float) -> dict:
    features = []
    for index, polygon in enumerate(polygons):
        score = None
        if index < len(scores):
            item = scores[index]
            if item is not None:
                score = float(item.cpu()) if hasattr(item, "cpu") else float(item)
        features.append(
            {
                "type": "Feature",
                "properties": {
                    "class": "water",
                    "source": "modal_sam3",
                    "prompt": prompt,
                    "threshold": threshold,
                    "score": score,
                },
                "geometry": polygon.__geo_interface__,
            }
        )
    return {"type": "FeatureCollection", "features": features}


@app.function(
    image=image,
    gpu=os.environ.get("MODAL_GPU", "A10G"),
    timeout=900,
    secrets=[
        modal.Secret.from_name("mapbox-token"),
        modal.Secret.from_name("hf-token"),
        modal.Secret.from_name("adu-water-api-key"),
    ],
)
@modal.fastapi_endpoint(method="POST")
async def detect(payload: dict, request: Request):
    _require_auth(request)

    bounds = _validate_bounds(payload.get("bounds"))
    prompt = str(payload.get("prompt") or "swimming pool")
    threshold = float(payload.get("threshold", 0.35))
    min_area_m2 = float(payload.get("min_area_m2", 2))
    zoom = int(payload.get("zoom", 18))

    image, image_bounds = _fetch_mapbox_image(bounds, zoom)
    masks, scores = _detect_sam3(image, prompt, threshold)

    polygons = []
    kept_scores = []
    for mask, score in zip(masks, scores):
        mask_array = mask.cpu().numpy().astype("uint8") if hasattr(mask, "cpu") else mask.astype("uint8")
        for polygon in _mask_to_polygon(mask_array, image_bounds):
            # Convert the same rough m2 threshold to degrees by leaving final
            # parcel clipping/filtering to the ADU app. This endpoint avoids
            # dropping small pools too early.
            if min_area_m2 >= 0:
                polygons.append(polygon)
                kept_scores.append(score)

    if not polygons:
        for polygon in _mask_to_polygon(_filtered_water_components(image), image_bounds):
            polygons.append(polygon)
            kept_scores.append(None)

    return {
        "method": f"modal/sam3 ({prompt})",
        "geojson": _feature_collection(polygons, kept_scores, prompt, threshold),
    }


if __name__ == "__main__":
    # Keeps `python modal_sam3_endpoint.py` from doing nothing surprising.
    print("Use `modal serve modal_sam3_endpoint.py` or `modal deploy modal_sam3_endpoint.py`.")
