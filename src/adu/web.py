"""HTTP server and browser UI for the ADU rectangle finder."""

from __future__ import annotations

import argparse
import base64
import cgi
import contextlib
import io
import json
import mimetypes
import os
import sys
import tempfile
import time
import traceback
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from shapely.geometry import shape

from src.adu.config import APP_ROOT, DATA_DIR, DEFAULT_INPUT, WEB_INPUT_EXTENSIONS
from src.adu.sam_water import auto_generate_water
from src.adu.solver import solve


sys.setrecursionlimit(max(sys.getrecursionlimit(), 10000))

CUSTOM_WATER_FILENAME = "custom_water.geojson"
MAX_UPLOAD_BYTES = 20 * 1024 * 1024

SEARCH_MODES = {
    "fast": {
        "grid_step": 5.0,
        "angle_precision": 2.0,
        "max_aspect_ratio": 3.0,
        "candidates_to_check": 100,
    },
    "balanced": {
        "grid_step": 2.01,
        "angle_precision": 1.0,
        "max_aspect_ratio": 3.0,
        "candidates_to_check": 250,
    },
    "detailed": {
        "grid_step": 1.0,
        "angle_precision": 0.5,
        "max_aspect_ratio": 3.0,
        "candidates_to_check": 600,
    },
}


def is_water_filename(filename: str) -> bool:
    water_words = ("water", "pond", "lake", "river", "stream", "wetland")
    return any(word in filename.lower() for word in water_words)


def available_data_files() -> list[str]:
    files = []
    for path in DATA_DIR.iterdir():
        if path.is_file() and path.suffix.lower() in WEB_INPUT_EXTENSIONS:
            files.append(path.name)
    return sorted(files)


def available_input_files() -> list[str]:
    files = [filename for filename in available_data_files() if not is_water_filename(filename)]
    default_name = DEFAULT_INPUT.name
    if default_name in files:
        return [default_name, *[filename for filename in files if filename != default_name]]
    return files


def available_water_files() -> list[str]:
    return [filename for filename in available_data_files() if is_water_filename(filename)]


def safe_input_path(filename: str) -> Path:
    candidate = (DATA_DIR / Path(filename).name).resolve()
    if candidate.parent != DATA_DIR or candidate.suffix.lower() not in WEB_INPUT_EXTENSIONS:
        raise ValueError("Choose a GeoJSON, JSON, or TXT data file from this folder.")
    if not candidate.exists():
        raise ValueError(f"Input file not found: {candidate.name}")
    return candidate


def validate_readable_dataset(path: Path, display_name: str | None = None) -> None:
    name = display_name or path.name
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Could not read {name}. Upload a valid GeoJSON, JSON, or TXT dataset.") from exc
    if not isinstance(data, dict) or data.get("type") != "FeatureCollection" or not isinstance(data.get("features"), list):
        raise ValueError(f"{name} must be a GeoJSON FeatureCollection.")


def save_uploaded_dataset(file_item) -> str:
    original_name = Path(getattr(file_item, "filename", "") or "").name
    if not original_name:
        raise ValueError("Choose a file to upload.")
    if Path(original_name).suffix.lower() not in WEB_INPUT_EXTENSIONS:
        raise ValueError("Upload a GeoJSON, JSON, or TXT data file.")

    content = file_item.file.read(MAX_UPLOAD_BYTES + 1)
    if len(content) > MAX_UPLOAD_BYTES:
        raise ValueError("Uploaded file is too large.")

    output_path = (DATA_DIR / original_name).resolve()
    if output_path.parent != DATA_DIR:
        raise ValueError("Invalid upload filename.")

    temp_file = tempfile.NamedTemporaryFile(
        delete=False,
        dir=DATA_DIR,
        prefix=".upload-",
        suffix=output_path.suffix,
    )
    temp_path = Path(temp_file.name)
    try:
        with temp_file:
            temp_file.write(content)
        validate_readable_dataset(temp_path, original_name)
        temp_path.replace(output_path)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    return output_path.name


def optional_layer_path(filename: str | None) -> Path | None:
    if not filename:
        return None
    if filename in {"", "__none__"}:
        return None
    return safe_input_path(filename)


def save_custom_water_layer(data: dict) -> str:
    features = data.get("features") or []
    water_features = []

    for index, feature in enumerate(features):
        geometry = feature.get("geometry") if isinstance(feature, dict) else None
        if not geometry or geometry.get("type") not in {"Polygon", "MultiPolygon"}:
            continue
        geom = shape(geometry)
        if geom.is_empty or not geom.is_valid:
            raise ValueError(f"Drawn water polygon {index + 1} is not valid.")
        water_features.append(
            {
                "type": "Feature",
                "properties": {
                    **(feature.get("properties") or {}),
                    "class": "water",
                    "source": "manual_draw",
                },
                "geometry": geometry,
            }
        )

    if not water_features:
        raise ValueError("Draw at least one water polygon before saving.")

    output = {
        "type": "FeatureCollection",
        "name": "custom_water",
        "features": water_features,
    }
    path = DATA_DIR / CUSTOM_WATER_FILENAME
    path.write_text(json.dumps(output, indent=2), encoding="utf-8")
    return CUSTOM_WATER_FILENAME


def slugify_filename(value: str, fallback: str = "saved_water") -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", value.strip()).strip("_").lower()
    return slug or fallback


def unique_data_filename(stem: str, suffix: str = ".geojson") -> str:
    candidate = f"{stem}{suffix}"
    counter = 2
    while (DATA_DIR / candidate).exists():
        candidate = f"{stem}_{counter}{suffix}"
        counter += 1
    return candidate


def normalized_water_feature_collection(data: dict, name: str, source: str) -> dict:
    features = data.get("features") or []
    water_features = []

    for index, feature in enumerate(features):
        geometry = feature.get("geometry") if isinstance(feature, dict) else None
        if not geometry or geometry.get("type") not in {"Polygon", "MultiPolygon"}:
            continue
        geom = shape(geometry)
        if geom.is_empty or not geom.is_valid:
            raise ValueError(f"Water polygon {index + 1} is not valid.")
        water_features.append(
            {
                "type": "Feature",
                "properties": {
                    **(feature.get("properties") or {}),
                    "class": "water",
                    "source": source,
                },
                "geometry": geometry,
            }
        )

    if not water_features:
        raise ValueError("Choose or generate a water layer before saving.")

    return {
        "type": "FeatureCollection",
        "name": name,
        "features": water_features,
    }


def save_water_layer_copy(payload: dict) -> str:
    requested_name = str(payload.get("name") or "saved_water")
    source_name = str(payload.get("source_filename") or "water_layer")
    stem = slugify_filename(requested_name)
    if "water" not in stem:
        stem = f"{stem}_water"
    filename = unique_data_filename(stem)
    output = normalized_water_feature_collection(
        payload,
        name=Path(filename).stem,
        source=f"saved_copy:{source_name}",
    )
    (DATA_DIR / filename).write_text(json.dumps(output, indent=2), encoding="utf-8")
    return filename


def coerce_float(payload: dict, key: str, default: float, minimum: float | None = None) -> float:
    value = payload.get(key, default)
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} must be a number.") from exc
    if minimum is not None and number < minimum:
        raise ValueError(f"{key} must be at least {minimum}.")
    return number


def coerce_int(payload: dict, key: str, default: int, minimum: int | None = None) -> int:
    value = payload.get(key, default)
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{key} must be an integer.") from exc
    if minimum is not None and number < minimum:
        raise ValueError(f"{key} must be at least {minimum}.")
    return number


def mapbox_access_token() -> str:
    return os.environ.get("MAPBOX_ACCESS_TOKEN", "").strip()


def error_payload(exc: Exception) -> dict:
    payload = {"error": str(exc)}
    frames = traceback.extract_tb(exc.__traceback__)
    if frames:
        frame = frames[-1]
        payload["detail"] = f"{Path(frame.filename).name}:{frame.lineno} in {frame.name}"
    return payload


def selected_feature_collection(input_path: Path, feature_index=None, feature_indices=None) -> dict | None:
    raw_indices = feature_indices if isinstance(feature_indices, list) else None
    if raw_indices is None and feature_index not in (None, ""):
        raw_indices = [feature_index]
    if not raw_indices:
        return None

    try:
        indices = sorted({int(index) for index in raw_indices})
    except (TypeError, ValueError) as exc:
        raise ValueError("Selected parcel indexes must be numbers.") from exc

    data = json.loads(input_path.read_text())
    features = data.get("features") or []
    invalid = [index for index in indices if index < 0 or index >= len(features)]
    if invalid:
        raise ValueError("One or more selected parcels were not found in the input file.")

    return {
        "type": "FeatureCollection",
        "name": f"{data.get('name', input_path.stem)}_selected_{len(indices)}",
        "crs": data.get("crs"),
        "features": [features[index] for index in indices],
    }


def requested_adu_fit(results: dict, requested_width: float, requested_height: float) -> bool:
    for feature in results.get("features", []):
        props = feature.get("properties", {})
        width = float(props.get("adu_width") or 0)
        height = float(props.get("adu_height") or 0)
        if (width >= requested_width and height >= requested_height) or (
            width >= requested_height and height >= requested_width
        ):
            return True
    return False


def best_possible_summary(results: dict) -> dict:
    features = results.get("features", [])
    if not features:
        return {"width": 0.0, "height": 0.0, "area": 0.0}

    best = max(features, key=lambda feature: float(feature.get("properties", {}).get("adu_area") or 0))
    props = best.get("properties", {})
    return {
        "width": float(props.get("adu_width") or 0),
        "height": float(props.get("adu_height") or 0),
        "area": float(props.get("adu_area") or 0),
    }


def shown_adu_summary(results: dict) -> dict:
    return best_possible_summary(results)


def solve_web_args(args: argparse.Namespace, progress_callback=None) -> tuple[dict, str, str]:
    log_buffer = io.StringIO()
    with contextlib.redirect_stdout(log_buffer):
        solve(args, progress_callback=progress_callback)

    results = json.loads(Path(args.output).read_text())
    plot_data = base64.b64encode(Path(args.plot_file).read_bytes()).decode("ascii")
    return results, plot_data, log_buffer.getvalue()


def run_web_analysis(payload: dict, progress_callback=None) -> dict:
    input_path = safe_input_path(str(payload.get("input") or DEFAULT_INPUT))
    mode = str(payload.get("search_mode") or "balanced")
    mode_settings = SEARCH_MODES.get(mode, SEARCH_MODES["balanced"])
    requested_width = coerce_float(payload, "adu_width", 10.0, minimum=1.0)
    requested_height = coerce_float(payload, "adu_height", 10.0, minimum=1.0)

    with tempfile.TemporaryDirectory(prefix="adu-web-") as temp_dir:
        output_path = Path(temp_dir) / "adu_results.geojson"
        plot_path = Path(temp_dir) / "adu_results.png"
        selected_input = selected_feature_collection(
            input_path,
            feature_index=payload.get("feature_index"),
            feature_indices=payload.get("feature_indices"),
        )
        analysis_input_path = input_path
        if selected_input is not None:
            analysis_input_path = Path(temp_dir) / "selected_parcel.geojson"
            analysis_input_path.write_text(json.dumps(selected_input))
        use_fixed_dimensions = bool(payload.get("fixed_dimensions")) and selected_input is not None

        args = argparse.Namespace(
            input=str(analysis_input_path),
            output=str(output_path),
            grid_step=mode_settings["grid_step"],
            angle_precision=mode_settings["angle_precision"],
            setback=coerce_float(payload, "setback", 5.0, minimum=0.0),
            building_clearance=coerce_float(payload, "building_clearance", 1.0, minimum=0.0),
            water_clearance=coerce_float(payload, "water_clearance", 0.0, minimum=0.0),
            min_width=0.0 if use_fixed_dimensions else 10.0,
            min_height=0.0 if use_fixed_dimensions else 10.0,
            max_aspect_ratio=mode_settings["max_aspect_ratio"],
            candidates_to_check=mode_settings["candidates_to_check"],
            plot_file=str(plot_path),
            plot_dpi=coerce_int(payload, "plot_dpi", 180, minimum=72),
            no_plot_file=False,
            show_plot=False,
            work_crs=payload.get("work_crs") or None,
            water_layer=str(optional_layer_path(payload.get("water_layer")) or "") or None,
            fixed_width=None,
            fixed_height=None,
            adu_facecolor="#1fb897",
            adu_edgecolor="#075f4c",
            adu_label="ADU rectangle",
        )

        largest_results, largest_plot_data, largest_log = solve_web_args(args, progress_callback=progress_callback)
        best_possible = best_possible_summary(largest_results)
        fits_requested = requested_adu_fit(largest_results, requested_width, requested_height)

        results = largest_results
        plot_data = largest_plot_data
        log_text = largest_log
        showing_fixed_adu = False
        result_mode = "largest"

        if use_fixed_dimensions and fits_requested:
            fixed_output_path = Path(temp_dir) / "fixed_adu_results.geojson"
            fixed_plot_path = Path(temp_dir) / "fixed_adu_results.png"
            fixed_args = argparse.Namespace(**{**vars(args)})
            fixed_args.output = str(fixed_output_path)
            fixed_args.plot_file = str(fixed_plot_path)
            fixed_args.fixed_width = requested_width
            fixed_args.fixed_height = requested_height
            fixed_args.adu_label = "Entered ADU"
            fixed_results, fixed_plot_data, fixed_log = solve_web_args(fixed_args)
            if fixed_results.get("features"):
                results = fixed_results
                plot_data = fixed_plot_data
                log_text = fixed_log
                showing_fixed_adu = True
                result_mode = "fixed"
            else:
                fits_requested = False

        if use_fixed_dimensions and not fits_requested:
            fallback_output_path = Path(temp_dir) / "fallback_adu_results.geojson"
            fallback_plot_path = Path(temp_dir) / "fallback_adu_results.png"
            fallback_args = argparse.Namespace(**{**vars(args)})
            fallback_args.output = str(fallback_output_path)
            fallback_args.plot_file = str(fallback_plot_path)
            fallback_args.adu_facecolor = "#d94f45"
            fallback_args.adu_edgecolor = "#8f2119"
            fallback_args.adu_label = "Fallback ADU rectangle"
            results, plot_data, log_text = solve_web_args(fallback_args)
            result_mode = "fallback"

        areas = [
            float(feature.get("properties", {}).get("adu_area") or 0)
            for feature in results.get("features", [])
        ]

    return {
        "input": input_path.name,
        "feature_count": len(results.get("features", [])),
        "total_area": sum(areas),
        "max_area": max(areas) if areas else 0,
        "results": results,
        "plot_data_url": f"data:image/png;base64,{plot_data}",
        "log": log_text,
        "requested_width": requested_width,
        "requested_height": requested_height,
        "fits_requested_adu": fits_requested,
        "showing_fixed_adu": showing_fixed_adu,
        "result_mode": result_mode,
        "is_custom_request": use_fixed_dimensions,
        "best_possible": best_possible,
        "shown_adu": shown_adu_summary(results),
    }


def web_app_html() -> str:
    return """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>ADU Placement Analysis</title>
  <link href="https://api.mapbox.com/mapbox-gl-js/v3.8.0/mapbox-gl.css" rel="stylesheet">
  <link href="https://api.mapbox.com/mapbox-gl-js/plugins/mapbox-gl-draw/v1.5.0/mapbox-gl-draw.css" rel="stylesheet">
  <script src="https://api.mapbox.com/mapbox-gl-js/v3.8.0/mapbox-gl.js"></script>
  <script src="https://api.mapbox.com/mapbox-gl-js/plugins/mapbox-gl-draw/v1.5.0/mapbox-gl-draw.js"></script>
  <style>
    :root {
      color-scheme: light;
      --bg: #edf2ef;
      --panel: #fffdf8;
      --panel-strong: #ffffff;
      --ink: #15201d;
      --muted: #64726e;
      --line: #d7e0dc;
      --line-strong: #bbc9c4;
      --accent: #0f806a;
      --accent-dark: #075f4c;
      --accent-soft: #e3f1ec;
      --blue: #2c6f91;
      --amber: #b97a32;
      --warning: #9b4d1f;
      --shadow-sm: 0 8px 22px rgba(21, 32, 29, 0.08);
      --shadow-md: 0 18px 46px rgba(21, 32, 29, 0.13);
    }
    * { box-sizing: border-box; }
    [hidden] { display: none !important; }
    body {
      margin: 0;
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background:
        linear-gradient(90deg, rgba(21, 32, 29, 0.035) 1px, transparent 1px),
        linear-gradient(180deg, rgba(21, 32, 29, 0.03) 1px, transparent 1px),
        var(--bg);
      background-size: 34px 34px;
      color: var(--ink);
    }
    .app {
      min-height: 100vh;
      display: grid;
      grid-template-columns: minmax(320px, 398px) minmax(0, 1fr);
    }
    aside {
      position: relative;
      background:
        linear-gradient(180deg, rgba(255, 255, 255, 0.96), rgba(255, 253, 248, 0.94)),
        var(--panel);
      border-right: 1px solid var(--line);
      padding: 28px;
      overflow: auto;
      box-shadow: 12px 0 34px rgba(21, 32, 29, 0.06);
    }
    aside::before {
      content: "";
      position: absolute;
      inset: 0 0 auto;
      height: 4px;
      background: linear-gradient(90deg, var(--accent), var(--blue), var(--amber));
    }
    main {
      min-width: 0;
      padding: 28px;
      display: grid;
      grid-template-rows: auto minmax(0, 1fr) auto;
      gap: 18px;
    }
    h1 {
      margin: 0 0 24px;
      padding-bottom: 18px;
      border-bottom: 1px solid var(--line);
      font-size: 27px;
      line-height: 1.15;
      letter-spacing: 0;
      font-weight: 850;
    }
    .subtle {
      margin: 0 0 22px;
      color: var(--muted);
      font-size: 14px;
      line-height: 1.45;
    }
    form {
      display: grid;
      gap: 18px;
    }
    fieldset {
      border: 0;
      padding: 0;
      margin: 0;
      display: grid;
      gap: 12px;
    }
    fieldset + fieldset {
      padding-top: 18px;
      border-top: 1px solid var(--line);
    }
    legend {
      padding: 0;
      margin: 0 0 4px;
      font-size: 13px;
      color: var(--muted);
      text-transform: uppercase;
      font-weight: 700;
      letter-spacing: 0;
    }
    label {
      display: grid;
      gap: 7px;
      font-size: 13px;
      font-weight: 650;
      color: #263331;
    }
    input, select {
      width: 100%;
      min-height: 38px;
      border: 1px solid var(--line);
      border-radius: 7px;
      background: #fcfdfb;
      padding: 8px 10px;
      color: var(--ink);
      font: inherit;
      font-size: 14px;
      box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.78);
    }
    input:hover, select:hover {
      border-color: var(--line-strong);
    }
    input:focus, select:focus, button:focus-visible {
      outline: 3px solid rgba(15, 128, 106, 0.18);
      outline-offset: 1px;
      border-color: var(--accent);
    }
    .grid2 {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 12px;
    }
    .upload-row {
      display: grid;
      gap: 7px;
    }
    .file-picker-button {
      width: 100%;
      border: 1px solid var(--line);
      background:
        linear-gradient(180deg, #ffffff, #f6faf7);
      color: var(--ink);
      padding: 9px 40px 9px 11px;
      text-align: left;
      font-weight: 650;
      position: relative;
      box-shadow: inset 0 1px 0 rgba(255, 255, 255, 0.9);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .file-picker-button::after {
      content: "Upload";
      position: absolute;
      right: 8px;
      top: 50%;
      transform: translateY(-50%);
      border: 1px solid var(--line);
      border-radius: 999px;
      background: var(--accent-soft);
      color: var(--accent-dark);
      padding: 2px 7px;
      font-size: 11px;
      font-weight: 800;
      letter-spacing: 0;
    }
    .file-picker-button:hover {
      border-color: rgba(15, 128, 106, 0.45);
      background: #f2faf6;
      color: var(--accent-dark);
    }
    .upload-status {
      color: var(--muted);
      font-size: 12px;
      line-height: 1.35;
    }
    .upload-status:empty {
      display: none;
    }
    .upload-status:not(:empty) {
      min-height: 18px;
      margin-top: -4px;
    }
    .mode-options {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 8px;
    }
    .mode-options label {
      display: flex;
      align-items: center;
      justify-content: center;
      min-height: 38px;
      border: 1px solid var(--line);
      border-radius: 7px;
      background: #fcfdfb;
      cursor: pointer;
      font-size: 14px;
      transition: border-color 0.16s ease, background 0.16s ease, transform 0.16s ease;
    }
    .mode-options label:hover {
      border-color: var(--line-strong);
      transform: translateY(-1px);
    }
    .mode-options input {
      position: absolute;
      opacity: 0;
      pointer-events: none;
      width: 1px;
      height: 1px;
    }
    .mode-options label:has(input:checked) {
      border-color: var(--accent);
      background: var(--accent-soft);
      color: var(--accent-dark);
      box-shadow: inset 0 0 0 1px rgba(15, 128, 106, 0.16);
    }
    button {
      min-height: 42px;
      border: 0;
      border-radius: 7px;
      background: linear-gradient(180deg, #159077, var(--accent));
      color: white;
      font: inherit;
      font-weight: 750;
      cursor: pointer;
      box-shadow: 0 10px 22px rgba(15, 128, 106, 0.22);
      transition: transform 0.16s ease, box-shadow 0.16s ease, background 0.16s ease;
    }
    button:hover {
      background: linear-gradient(180deg, #0f806a, var(--accent-dark));
      box-shadow: 0 12px 28px rgba(7, 95, 76, 0.24);
      transform: translateY(-1px);
    }
    button:disabled {
      cursor: wait;
      opacity: 0.65;
      transform: none;
    }
    .metrics {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 12px;
    }
    .metric {
      position: relative;
      background:
        linear-gradient(180deg, rgba(255, 255, 255, 0.98), rgba(255, 253, 248, 0.96));
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 15px 17px 16px;
      min-height: 82px;
      overflow: hidden;
      box-shadow: var(--shadow-sm);
    }
    .metric::before {
      content: "";
      position: absolute;
      inset: 0 auto 0 0;
      width: 4px;
      background: var(--accent);
    }
    .metric:nth-child(2)::before { background: var(--blue); }
    .metric:nth-child(3)::before { background: var(--amber); }
    .metric:hover {
      border-color: var(--line-strong);
    }
    .metric span {
      display: block;
      color: var(--muted);
      font-size: 12px;
      font-weight: 700;
      text-transform: uppercase;
    }
    .metric strong {
      display: block;
      margin-top: 8px;
      font-size: 25px;
      line-height: 1;
      letter-spacing: 0;
    }
    .result-message {
      border: 1px solid var(--line);
      border-left: 4px solid var(--accent);
      border-radius: 8px;
      background: #fff;
      color: var(--ink);
      padding: 12px 14px;
      font-size: 14px;
      line-height: 1.4;
    }
    .result-message.warning {
      border-left-color: var(--warning);
    }
    .viewer {
      min-height: 420px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background:
        linear-gradient(180deg, rgba(255, 255, 255, 0.94), rgba(248, 251, 249, 0.94));
      display: grid;
      place-items: center;
      overflow: hidden;
      box-shadow: var(--shadow-sm);
    }
    .map-panel {
      position: relative;
      min-height: 360px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      overflow: hidden;
      box-shadow: var(--shadow-md);
    }
    #map {
      width: 100%;
      height: 100%;
      min-height: 360px;
    }
    .map-status {
      position: absolute;
      left: 12px;
      bottom: 12px;
      max-width: calc(100% - 24px);
      border-radius: 7px;
      background: rgba(255, 255, 255, 0.94);
      border: 1px solid var(--line);
      color: var(--muted);
      padding: 8px 10px;
      font-size: 13px;
      line-height: 1.35;
      z-index: 2;
      box-shadow: var(--shadow-sm);
    }
    .map-tools {
      position: absolute;
      top: 12px;
      right: 56px;
      display: flex;
      flex-wrap: wrap;
      justify-content: flex-end;
      gap: 8px;
      z-index: 2;
    }
    .map-tools button {
      min-height: 34px;
      border: 1px solid var(--line);
      border-radius: 7px;
      background: rgba(255, 255, 255, 0.94);
      color: var(--ink);
      padding: 7px 10px;
      font-size: 13px;
      font-weight: 750;
      box-shadow: 0 6px 18px rgba(23, 33, 31, 0.12);
      backdrop-filter: blur(8px);
    }
    .map-tools select {
      min-height: 34px;
      border: 1px solid var(--line);
      border-radius: 7px;
      background: rgba(255, 255, 255, 0.94);
      color: var(--ink);
      padding: 7px 28px 7px 10px;
      font-size: 13px;
      font-weight: 750;
      box-shadow: 0 6px 18px rgba(23, 33, 31, 0.12);
      backdrop-filter: blur(8px);
    }
    .map-tools button:hover {
      background: var(--accent-soft);
      color: var(--accent-dark);
    }
    .map-tools button:disabled {
      cursor: not-allowed;
      opacity: 0.55;
      box-shadow: none;
    }
    .map-tools button:disabled:hover {
      background: rgba(255, 255, 255, 0.94);
      color: var(--ink);
    }
    .map-tools button.active {
      background: var(--accent);
      border-color: var(--accent);
      color: #fff;
    }
    .lasso-box {
      position: absolute;
      z-index: 6;
      pointer-events: none;
      border: 2px solid #0f806a;
      background: rgba(15, 128, 106, 0.14);
      box-shadow: 0 0 0 1px rgba(255, 255, 255, 0.72);
    }
    .viewer img {
      display: block;
      max-width: 100%;
      max-height: calc(100vh - 220px);
      object-fit: contain;
      background: white;
    }
    .placeholder {
      color: var(--muted);
      font-size: 15px;
      padding: 24px;
      text-align: center;
    }
    .error {
      color: var(--warning);
      font-size: 13px;
      min-height: 20px;
      margin-top: -4px;
    }
    .inline-actions {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 10px;
    }
    .inline-actions button {
      min-height: 38px;
      padding: 9px 10px;
      font-size: 13px;
    }
    .progress-wrap {
      display: grid;
      gap: 8px;
    }
    .progress-top {
      display: flex;
      justify-content: space-between;
      gap: 12px;
      color: var(--muted);
      font-size: 13px;
      font-weight: 650;
    }
    .progress-track {
      height: 11px;
      border-radius: 999px;
      overflow: hidden;
      background: #d7e0dc;
      box-shadow: inset 0 1px 2px rgba(21, 32, 29, 0.12);
    }
    .progress-fill {
      width: 0%;
      height: 100%;
      background: linear-gradient(90deg, var(--accent), var(--blue));
      transition: width 0.35s ease;
    }
    .parcel-popup .mapboxgl-popup-content {
      width: 330px;
      border-radius: 8px;
      box-shadow: 0 14px 34px rgba(23, 33, 31, 0.22);
      padding: 16px;
    }
    .parcel-popup .mapboxgl-popup-close-button {
      width: 28px;
      height: 28px;
      color: var(--muted);
      font-size: 20px;
    }
    .parcel-popup-form {
      display: grid;
      gap: 14px;
    }
    .parcel-popup-form h2 {
      margin: 0;
      padding-right: 24px;
      font-size: 18px;
      letter-spacing: 0;
    }
    .parcel-popup-form .grid2 {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }
    .parcel-popup-actions {
      display: flex;
      justify-content: flex-end;
      gap: 10px;
    }
    .secondary {
      background: #e6ecea;
      color: var(--ink);
      box-shadow: none;
    }
    .secondary:hover {
      background: #d9e2df;
      box-shadow: none;
    }
    .mapboxgl-ctrl-group {
      border-radius: 7px;
      overflow: hidden;
      box-shadow: 0 8px 22px rgba(21, 32, 29, 0.14) !important;
    }
    .mapboxgl-ctrl-scale {
      border-color: #1f3d35;
      color: var(--ink);
      background: rgba(255, 255, 255, 0.92);
      font-family: inherit;
      font-size: 12px;
      font-weight: 750;
      box-shadow: 0 6px 18px rgba(23, 33, 31, 0.12);
    }
    @media (prefers-reduced-motion: reduce) {
      *, *::before, *::after {
        transition-duration: 0.01ms !important;
        animation-duration: 0.01ms !important;
      }
    }
    @media (max-width: 860px) {
      .app { grid-template-columns: 1fr; }
      aside {
        border-right: 0;
        border-bottom: 1px solid var(--line);
        padding: 22px;
      }
      main { padding: 18px; }
      .metrics { grid-template-columns: 1fr; }
      .map-tools {
        left: 12px;
        right: 54px;
        justify-content: flex-start;
      }
      .map-tools select {
        flex: 1 1 100%;
      }
      .map-tools button {
        min-height: 32px;
        padding: 7px 9px;
        font-size: 12px;
      }
    }
  </style>
</head>
<body>
  <div class="app">
    <aside>
      <h1>ADU Placement Analysis</h1>
      <form id="controls">
        <fieldset>
          <legend>Dataset</legend>
          <label class="upload-row">
            Input file
            <button id="inputFileButton" class="file-picker-button" type="button">__DEFAULT_INPUT__</button>
            <input id="uploadInput" type="file" accept=".geojson,.json,.txt" hidden>
            <select id="input" name="input" hidden></select>
          </label>
          <div id="uploadStatus" class="upload-status" role="status"></div>
          <label>Water layer<select id="waterLayer" name="water_layer"></select></label>
          <div class="inline-actions">
            <button id="saveWaterCopy" type="button" class="secondary" disabled>Save Copy</button>
            <button id="exportWater" type="button" class="secondary" disabled>Export GeoJSON</button>
          </div>
        </fieldset>
        <fieldset>
          <legend>Search</legend>
          <div class="mode-options" role="radiogroup" aria-label="Speed and precision">
            <label><input type="radio" name="search_mode" value="fast">Fast</label>
            <label><input type="radio" name="search_mode" value="balanced" checked>Balanced</label>
            <label><input type="radio" name="search_mode" value="detailed">Detailed</label>
          </div>
          <div class="grid2">
            <label>Distance from boundary (ft)<input name="setback" type="number" min="0" step="any" value="5"></label>
            <label>Distance from house (ft)<input name="building_clearance" type="number" min="0" step="any" value="1"></label>
            <label>Distance from water (ft)<input name="water_clearance" type="number" min="0" step="any" value="0"></label>
          </div>
        </fieldset>
        <button id="autoWater" type="button">Auto Water Dataset</button>
        <div id="autoProgressWrap" class="progress-wrap" hidden>
          <div class="progress-top">
            <span id="autoProgressLabel">Preparing water detection</span>
            <span id="autoProgressPct">0%</span>
          </div>
          <div class="progress-track" aria-hidden="true">
            <div id="autoProgressFill" class="progress-fill"></div>
          </div>
        </div>
        <button id="run" type="submit">Run Analysis</button>
        <div id="progressWrap" class="progress-wrap" hidden>
          <div class="progress-top">
            <span id="progressLabel">Preparing analysis</span>
            <span id="progressPct">0%</span>
          </div>
          <div class="progress-track" aria-hidden="true">
            <div id="progressFill" class="progress-fill"></div>
          </div>
        </div>
        <div id="error" class="error" role="status"></div>
      </form>
    </aside>
    <main>
      <section class="metrics" aria-label="Result summary">
        <div class="metric"><span>Units found</span><strong id="count">0</strong></div>
        <div class="metric"><span>Total area</span><strong id="total">0 sqft</strong></div>
        <div class="metric"><span>Largest Unit</span><strong id="largest">0 sqft</strong></div>
      </section>
      <div id="resultMessage" class="result-message" hidden></div>
      <section class="map-panel" aria-label="Parcel map">
        <div id="map"></div>
        <div class="map-tools">
          <select id="mapStyle" aria-label="Map style">
            <option value="light">Map</option>
            <option value="satellite">Satellite</option>
          </select>
          <button id="goToParcels" type="button" disabled>Go to Parcels</button>
          <button id="selectParcels" type="button">Select Parcels</button>
          <button id="drawWater" type="button">Draw Water</button>
          <button id="saveWater" type="button" disabled>Save Water</button>
          <button id="clearWaterDraw" type="button" class="secondary" disabled>Clear</button>
        </div>
        <div id="mapStatus" class="map-status">Loading map...</div>
      </section>
      <section class="viewer" aria-label="Result plot">
        <div id="placeholder" class="placeholder">Choose a dataset and run the analysis.</div>
        <img id="plot" alt="ADU result plot" hidden>
      </section>
    </main>
  </div>
  <script>
    const input = document.querySelector("#input");
    const inputFileButton = document.querySelector("#inputFileButton");
    const uploadInput = document.querySelector("#uploadInput");
    const uploadStatus = document.querySelector("#uploadStatus");
    const waterLayer = document.querySelector("#waterLayer");
    const saveWaterCopyButton = document.querySelector("#saveWaterCopy");
    const exportWaterButton = document.querySelector("#exportWater");
    const form = document.querySelector("#controls");
    const runButton = document.querySelector("#run");
    const error = document.querySelector("#error");
    const plot = document.querySelector("#plot");
    const placeholder = document.querySelector("#placeholder");
    const resultMessage = document.querySelector("#resultMessage");
    const mapStatus = document.querySelector("#mapStatus");
    const autoWaterButton = document.querySelector("#autoWater");
    const drawWaterButton = document.querySelector("#drawWater");
    const saveWaterButton = document.querySelector("#saveWater");
    const clearWaterDrawButton = document.querySelector("#clearWaterDraw");
    const goToParcelsButton = document.querySelector("#goToParcels");
    const selectParcelsButton = document.querySelector("#selectParcels");
    const mapStyleSelect = document.querySelector("#mapStyle");
    const mapStyles = {
      light: "mapbox://styles/mapbox/light-v11",
      satellite: "mapbox://styles/mapbox/satellite-streets-v12"
    };
    const waterHighlightFill = "#2a76d2";
    const waterHighlightLine = "#124f96";
    const autoProgressWrap = document.querySelector("#autoProgressWrap");
    const autoProgressFill = document.querySelector("#autoProgressFill");
    const autoProgressPct = document.querySelector("#autoProgressPct");
    const autoProgressLabel = document.querySelector("#autoProgressLabel");
    const progressWrap = document.querySelector("#progressWrap");
    const progressFill = document.querySelector("#progressFill");
    const progressPct = document.querySelector("#progressPct");
    const progressLabel = document.querySelector("#progressLabel");
    const format = value => Number(value || 0).toLocaleString(undefined, { maximumFractionDigits: 1 });
    const formatArea = value => `${format(value)} sqft`;
    let progressTimer = null;
    let map = null;
    let mapLoaded = false;
    let selectedParcelData = null;
    let selectedWaterData = null;
    let latestResultsData = null;
    let selectedParcelFeatureIndex = null;
    let selectedParcelFeatureIndexes = [];
    let hoveredParcelFeatureIndex = null;
    let parcelPopup = null;
    let selectionPopup = null;
    let draw = null;
    let isDrawingWater = false;
    let isSelectingParcels = false;
    let lassoStartPoint = null;
    let lassoBoxElement = null;
    let suppressNextParcelClick = false;
    let mapParcelInteractionsBound = false;

    function hasWaterFeatures(data) {
      return Boolean(data && Array.isArray(data.features) && data.features.length);
    }

    function updateWaterLayerActions() {
      const canUseWater = waterLayer.value && waterLayer.value !== "__none__" && hasWaterFeatures(selectedWaterData);
      saveWaterCopyButton.disabled = !canUseWater;
      exportWaterButton.disabled = !canUseWater;
    }

    function setProgress(percent, label) {
      const value = Math.max(0, Math.min(100, Math.round(percent)));
      progressFill.style.width = `${value}%`;
      progressPct.textContent = `${value}% complete`;
      progressLabel.textContent = label;
    }

    function startProgress() {
      progressWrap.hidden = false;
      setProgress(0, "Parcel 1 of 1");
    }

    function finishProgress() {
      if (progressTimer) window.clearInterval(progressTimer);
      progressTimer = null;
      progressFill.style.width = "100%";
      progressPct.textContent = "100% complete";
    }

    function stopProgress(label) {
      if (progressTimer) window.clearInterval(progressTimer);
      progressTimer = null;
      setProgress(0, label);
      progressWrap.hidden = true;
    }

    function setAutoProgress(percent, label) {
      const value = Math.max(0, Math.min(100, Math.round(percent)));
      autoProgressFill.style.width = `${value}%`;
      autoProgressPct.textContent = `${value}% complete`;
      autoProgressLabel.textContent = label;
    }

    function formatDuration(seconds) {
      const value = Math.max(0, Math.round(Number(seconds || 0)));
      const minutes = Math.floor(value / 60);
      const remainingSeconds = value % 60;
      if (minutes <= 0) return `${remainingSeconds}s`;
      return `${minutes}m ${remainingSeconds}s`;
    }

    function startAutoProgress() {
      autoProgressWrap.hidden = false;
      setAutoProgress(0, "Preparing water detection");
    }

    function finishAutoProgress() {
      autoProgressFill.style.width = "100%";
      autoProgressPct.textContent = "100% complete";
    }

    function stopAutoProgress(label) {
      setAutoProgress(0, label);
      autoProgressWrap.hidden = true;
    }

    function emptyFeatureCollection() {
      return { type: "FeatureCollection", features: [] };
    }

    function collectCoordinates(geometry, output = []) {
      if (!geometry) return output;
      if (geometry.type === "Point") {
        output.push(geometry.coordinates);
      } else if (geometry.type === "MultiPoint" || geometry.type === "LineString") {
        output.push(...geometry.coordinates);
      } else if (geometry.type === "MultiLineString" || geometry.type === "Polygon") {
        for (const part of geometry.coordinates) collectCoordinates({ type: "LineString", coordinates: part }, output);
      } else if (geometry.type === "MultiPolygon") {
        for (const polygon of geometry.coordinates) {
          collectCoordinates({ type: "Polygon", coordinates: polygon }, output);
        }
      } else if (geometry.type === "GeometryCollection") {
        for (const item of geometry.geometries || []) collectCoordinates(item, output);
      }
      return output;
    }

    function boundsForGeoJSON(data) {
      const coordinates = [];
      for (const feature of data.features || []) collectCoordinates(feature.geometry, coordinates);
      const valid = coordinates.filter(coord =>
        Array.isArray(coord) &&
        coord.length >= 2 &&
        Number.isFinite(coord[0]) &&
        Number.isFinite(coord[1]) &&
        coord[0] >= -180 &&
        coord[0] <= 180 &&
        coord[1] >= -90 &&
        coord[1] <= 90
      );
      if (!valid.length) return null;
      return valid.reduce((bounds, coord) => bounds.extend(coord), new mapboxgl.LngLatBounds(valid[0], valid[0]));
    }

    function hasLngLatCoordinates(data) {
      const coordinates = [];
      for (const feature of data?.features || []) collectCoordinates(feature.geometry, coordinates);
      return coordinates.some(coord =>
        Array.isArray(coord) &&
        coord.length >= 2 &&
        Number.isFinite(coord[0]) &&
        Number.isFinite(coord[1]) &&
        coord[0] >= -180 &&
        coord[0] <= 180 &&
        coord[1] >= -90 &&
        coord[1] <= 90
      );
    }

    function setSourceData(name, data) {
      if (!mapLoaded || !map.getSource(name)) return;
      map.getSource(name).setData(data || emptyFeatureCollection());
    }

    function setAduLayerMode(mode) {
      if (!mapLoaded || !map.getLayer("adu-fill")) return;
      const isFallback = mode === "fallback";
      map.setPaintProperty("adu-fill", "fill-color", isFallback ? "#d94f45" : "#1fb897");
      map.setPaintProperty("adu-line", "line-color", isFallback ? "#8f2119" : "#075f4c");
      map.setPaintProperty("adu-fill", "fill-opacity", isFallback ? 0.78 : 0.7);
    }

    function fitMapToData(...collections) {
      if (!mapLoaded) return;
      const allFeatures = {
        type: "FeatureCollection",
        features: collections.flatMap(data => data?.features || [])
      };
      const bounds = boundsForGeoJSON(allFeatures);
      if (bounds) map.fitBounds(bounds, { padding: 42, duration: 500, maxZoom: 18 });
    }

    function updateGoToParcelsButton() {
      goToParcelsButton.disabled = !mapLoaded || !boundsForGeoJSON(selectedParcelData || emptyFeatureCollection());
    }

    function goToSelectedParcels() {
      const bounds = boundsForGeoJSON(selectedParcelData || emptyFeatureCollection());
      if (!mapLoaded || !bounds) {
        setMapStatus("Map overlay requires longitude/latitude GeoJSON before it can jump to parcels.");
        return;
      }
      map.fitBounds(bounds, { padding: 52, duration: 650, maxZoom: 18 });
      setMapStatus(`Centered on ${input.value}.`, false);
    }

    function addFeatureIndexes(data) {
      if (!data || !Array.isArray(data.features)) return data;
      data.features = data.features.map((feature, index) => ({
        ...feature,
        properties: {
          ...(feature.properties || {}),
          _feature_index: index
        }
      }));
      return data;
    }

    function setMapStatus(message, show = true) {
      mapStatus.textContent = message;
      mapStatus.hidden = !show;
    }

    function updateDrawButtons() {
      const hasDrawnWater = Boolean(drawnWaterFeatureCollection().features.length);
      drawWaterButton.classList.toggle("active", isDrawingWater);
      saveWaterButton.disabled = isDrawingWater || !hasDrawnWater;
      clearWaterDrawButton.disabled = !isDrawingWater && !hasDrawnWater;
    }

    function drawnWaterFeatureCollection() {
      if (!draw) return emptyFeatureCollection();
      const data = draw.getAll();
      return {
        type: "FeatureCollection",
        features: (data.features || []).filter(feature =>
          feature.geometry?.type === "Polygon" || feature.geometry?.type === "MultiPolygon"
        )
      };
    }

    function setHoveredParcel(index) {
      hoveredParcelFeatureIndex = index;
      if (!mapLoaded || !map.getLayer("parcel-hover-fill")) return;
      const filter = Number.isFinite(index)
        ? ["==", ["get", "_feature_index"], index]
        : ["==", ["get", "_feature_index"], -1];
      map.setFilter("parcel-hover-fill", filter);
      map.setFilter("parcel-hover-line", filter);
    }

    function selectedParcelFilter() {
      return selectedParcelFeatureIndexes.length
        ? ["in", ["get", "_feature_index"], ["literal", selectedParcelFeatureIndexes]]
        : ["==", ["get", "_feature_index"], -1];
    }

    function updateSelectedParcelLayers() {
      if (!mapLoaded || !map.getLayer("parcel-selected-fill")) return;
      const filter = selectedParcelFilter();
      map.setFilter("parcel-selected-fill", filter);
      map.setFilter("parcel-selected-line", filter);
    }

    function setSelectedParcels(indexes) {
      selectedParcelFeatureIndexes = Array.from(new Set(indexes.map(Number).filter(Number.isFinite))).sort((a, b) => a - b);
      updateSelectedParcelLayers();
      if (selectedParcelFeatureIndexes.length) {
        setMapStatus(`${selectedParcelFeatureIndexes.length} parcel(s) selected. Run Analysis will use this selection.`);
      }
    }

    function clearSelectedParcels() {
      selectedParcelFeatureIndexes = [];
      updateSelectedParcelLayers();
      if (selectionPopup) selectionPopup.remove();
      selectionPopup = null;
    }

    function openSelectionPopup(lngLat) {
      if (!selectedParcelFeatureIndexes.length) return;
      if (selectionPopup) selectionPopup.remove();
      selectionPopup = new mapboxgl.Popup({
        className: "parcel-popup",
        closeButton: true,
        closeOnClick: false,
        anchor: "bottom"
      })
        .setLngLat(lngLat)
        .setHTML(`
          <div class="parcel-popup-form">
            <h2>${selectedParcelFeatureIndexes.length} Parcels Selected</h2>
            <div class="parcel-popup-actions">
              <button class="secondary" type="button" data-action="clear-selection">Clear</button>
              <button type="button" data-action="auto-water-selection">Auto Water</button>
            </div>
          </div>
        `)
        .addTo(map);

      const popupElement = selectionPopup.getElement();
      popupElement.querySelector('[data-action="clear-selection"]').addEventListener("click", () => {
        clearSelectedParcels();
        setMapStatus("Parcel selection cleared.", false);
      });
      popupElement.querySelector('[data-action="auto-water-selection"]').addEventListener("click", async event => {
        const indexes = [...selectedParcelFeatureIndexes];
        if (!indexes.length) return;
        const button = event.currentTarget;
        button.disabled = true;
        button.textContent = "Finding...";
        try {
          await autoDetectWater(indexes);
        } finally {
          button.disabled = false;
          button.textContent = "Auto Water";
        }
      });
    }

    function updateSelectParcelsButton() {
      selectParcelsButton.classList.toggle("active", isSelectingParcels);
      selectParcelsButton.textContent = isSelectingParcels ? "Selecting..." : "Select Parcels";
    }

    function removeLassoBox() {
      if (lassoBoxElement) lassoBoxElement.remove();
      lassoBoxElement = null;
    }

    function setLassoMode(active) {
      isSelectingParcels = active;
      lassoStartPoint = null;
      removeLassoBox();
      updateSelectParcelsButton();
      if (!map) return;
      map.getCanvas().style.cursor = active ? "crosshair" : "";
      if (active) {
        map.dragPan.disable();
        setMapStatus("Drag a box around parcels to select them.");
      } else {
        map.dragPan.enable();
      }
    }

    function updateLassoBox(currentPoint) {
      if (!lassoStartPoint) return;
      if (!lassoBoxElement) {
        lassoBoxElement = document.createElement("div");
        lassoBoxElement.className = "lasso-box";
        document.querySelector(".map-panel").append(lassoBoxElement);
      }
      const mapRect = map.getContainer().getBoundingClientRect();
      const startX = lassoStartPoint.x + mapRect.left;
      const startY = lassoStartPoint.y + mapRect.top;
      const currentX = currentPoint.x + mapRect.left;
      const currentY = currentPoint.y + mapRect.top;
      const panelRect = document.querySelector(".map-panel").getBoundingClientRect();
      lassoBoxElement.style.left = `${Math.min(startX, currentX) - panelRect.left}px`;
      lassoBoxElement.style.top = `${Math.min(startY, currentY) - panelRect.top}px`;
      lassoBoxElement.style.width = `${Math.abs(currentX - startX)}px`;
      lassoBoxElement.style.height = `${Math.abs(currentY - startY)}px`;
    }

    function finishLassoSelection(endPoint) {
      if (!lassoStartPoint || !mapLoaded) return;
      const minX = Math.min(lassoStartPoint.x, endPoint.x);
      const maxX = Math.max(lassoStartPoint.x, endPoint.x);
      const minY = Math.min(lassoStartPoint.y, endPoint.y);
      const maxY = Math.max(lassoStartPoint.y, endPoint.y);
      removeLassoBox();
      lassoStartPoint = null;
      if (Math.abs(maxX - minX) < 8 || Math.abs(maxY - minY) < 8) {
        setMapStatus("Drag a larger box to select parcels.");
        return;
      }
      const features = map.queryRenderedFeatures(
        [
          [minX, minY],
          [maxX, maxY],
        ],
        { layers: ["parcel-fill"] }
      );
      const indexes = features.map(feature => Number(feature.properties?._feature_index));
      if (!indexes.length) {
        clearSelectedParcels();
        setMapStatus("No parcels were found inside the selection box.");
        return;
      }
      setSelectedParcels(indexes);
      openSelectionPopup(map.unproject([(minX + maxX) / 2, (minY + maxY) / 2]));
      suppressNextParcelClick = true;
      window.setTimeout(() => {
        suppressNextParcelClick = false;
      }, 150);
    }

    function openParcelPopup(feature, lngLat) {
      selectedParcelFeatureIndex = Number(feature.properties?._feature_index);
      const popupFeatureIndex = selectedParcelFeatureIndex;
      const parcelName = feature.properties?.parcel_id ?? selectedParcelFeatureIndex + 1;
      if (parcelPopup) parcelPopup.remove();
      parcelPopup = new mapboxgl.Popup({
        className: "parcel-popup",
        closeButton: true,
        closeOnClick: false,
        anchor: "bottom"
      })
        .setLngLat(lngLat)
        .setHTML(`
          <form class="parcel-popup-form">
            <h2>Parcel ${parcelName}</h2>
            <div class="grid2">
              <label>Distance from boundary (ft)<input name="setback" type="number" min="0" step="any" value="5"></label>
              <label>Distance from house (ft)<input name="building_clearance" type="number" min="0" step="any" value="1"></label>
              <label>Distance from water (ft)<input name="water_clearance" type="number" min="0" step="any" value="0"></label>
              <label>ADU width (ft)<input name="adu_width" type="number" min="1" step="any" value="20"></label>
              <label>ADU length (ft)<input name="adu_height" type="number" min="1" step="any" value="30"></label>
            </div>
            <div class="parcel-popup-actions">
              <button class="secondary" type="button" data-action="cancel">Cancel</button>
              <button class="secondary" type="button" data-action="auto-water">Auto Water</button>
              <button type="submit">Test Fit</button>
            </div>
          </form>
        `)
        .addTo(map);

      const popupElement = parcelPopup.getElement();
      popupElement.querySelector('[data-action="cancel"]').addEventListener("click", () => parcelPopup.remove());
      popupElement.querySelector('[data-action="auto-water"]').addEventListener("click", async event => {
        if (!Number.isFinite(popupFeatureIndex)) return;
        const button = event.currentTarget;
        button.disabled = true;
        button.textContent = "Finding...";
        try {
          await autoDetectWater(popupFeatureIndex);
        } finally {
          button.disabled = false;
          button.textContent = "Auto Water";
        }
      });
      popupElement.querySelector("form").addEventListener("submit", async event => {
        event.preventDefault();
        if (!Number.isFinite(popupFeatureIndex)) return;
        const payload = Object.fromEntries(new FormData(event.currentTarget).entries());
        payload.input = input.value;
        payload.water_layer = waterLayer.value;
        payload.search_mode = document.querySelector('input[name="search_mode"]:checked')?.value || "balanced";
        payload.feature_index = popupFeatureIndex;
        payload.fixed_dimensions = true;
        parcelPopup.remove();
        await runAnalysisPayload(payload);
      });
    }

    function addMapLayers() {
      if (map.getSource("parcels")) {
        return;
      }
      map.addSource("parcels", { type: "geojson", data: emptyFeatureCollection() });
      map.addSource("water", { type: "geojson", data: emptyFeatureCollection() });
      map.addSource("adus", { type: "geojson", data: emptyFeatureCollection() });

      map.addLayer({
        id: "parcel-fill",
        type: "fill",
        source: "parcels",
        paint: {
          "fill-color": "#87bfa9",
          "fill-opacity": 0.28
        }
      });
      map.addLayer({
        id: "parcel-line",
        type: "line",
        source: "parcels",
        paint: {
          "line-color": "#1f3d35",
          "line-width": 2
        }
      });
      map.addLayer({
        id: "parcel-selected-fill",
        type: "fill",
        source: "parcels",
        filter: selectedParcelFilter(),
        paint: {
          "fill-color": "#2a76d2",
          "fill-opacity": 0.42
        }
      });
      map.addLayer({
        id: "parcel-selected-line",
        type: "line",
        source: "parcels",
        filter: selectedParcelFilter(),
        paint: {
          "line-color": "#124f96",
          "line-width": 3
        }
      });
      map.addLayer({
        id: "water-fill",
        type: "fill",
        source: "water",
        paint: {
          "fill-color": waterHighlightFill,
          "fill-opacity": 0.68
        }
      });
      map.addLayer({
        id: "water-line",
        type: "line",
        source: "water",
        paint: {
          "line-color": waterHighlightLine,
          "line-width": 1.6
        }
      });
      map.addLayer({
        id: "parcel-hover-fill",
        type: "fill",
        source: "parcels",
        filter: ["==", ["get", "_feature_index"], -1],
        paint: {
          "fill-color": "#0b5d49",
          "fill-opacity": 0.58
        }
      });
      map.addLayer({
        id: "parcel-hover-line",
        type: "line",
        source: "parcels",
        filter: ["==", ["get", "_feature_index"], -1],
        paint: {
          "line-color": "#053b2f",
          "line-width": 3
        }
      });
      map.addLayer({
        id: "adu-fill",
        type: "fill",
        source: "adus",
        paint: {
          "fill-color": "#1fb897",
          "fill-opacity": 0.7
        }
      });
      map.addLayer({
        id: "adu-line",
        type: "line",
        source: "adus",
        paint: {
          "line-color": "#075f4c",
          "line-width": 2.5
        }
      });

      if (!mapParcelInteractionsBound) {
        mapParcelInteractionsBound = true;
        map.on("click", "parcel-fill", event => {
          if (isDrawingWater || isSelectingParcels || suppressNextParcelClick) return;
          const feature = event.features && event.features[0];
          if (feature) openParcelPopup(feature, event.lngLat);
        });
        map.on("mousemove", "parcel-fill", event => {
          if (isDrawingWater || isSelectingParcels) return;
          map.getCanvas().style.cursor = "pointer";
          const feature = event.features && event.features[0];
          if (!feature) return;
          const index = Number(feature.properties?._feature_index);
          if (index !== hoveredParcelFeatureIndex) setHoveredParcel(index);
        });
        map.on("mouseleave", "parcel-fill", () => {
          map.getCanvas().style.cursor = "";
          setHoveredParcel(null);
        });
        map.on("mousedown", event => {
          if (!isSelectingParcels || event.originalEvent.button !== 0) return;
          event.preventDefault();
          lassoStartPoint = event.point;
          updateLassoBox(event.point);
        });
        map.on("mousemove", event => {
          if (!isSelectingParcels || !lassoStartPoint) return;
          updateLassoBox(event.point);
        });
        map.on("mouseup", event => {
          if (!isSelectingParcels || !lassoStartPoint) return;
          finishLassoSelection(event.point);
          setLassoMode(false);
        });
      }
    }

    function restoreMapOverlayData() {
      if (!map || !map.getSource("parcels")) return;
      setSourceData("parcels", selectedParcelData || emptyFeatureCollection());
      setSourceData("water", selectedWaterData || emptyFeatureCollection());
      setSourceData("adus", latestResultsData || emptyFeatureCollection());
      setHoveredParcel(hoveredParcelFeatureIndex);
      updateSelectedParcelLayers();
    }

    function refreshCustomMapLayers() {
      addMapLayers();
      restoreMapOverlayData();
    }

    function changeMapStyle(styleName) {
      if (!map || !mapStyles[styleName]) return;
      map.setStyle(mapStyles[styleName]);
    }

    async function initMap() {
      if (!window.mapboxgl) {
        mapStatus.textContent = "Mapbox could not load. Check your internet connection.";
        return;
      }
      if (!window.MapboxDraw) {
        mapStatus.textContent = "Water drawing tools could not load. Check your internet connection.";
        return;
      }

      const response = await fetch("/api/mapbox-token");
      const data = await response.json();
      if (!data.token) {
        mapStatus.textContent = "Set MAPBOX_ACCESS_TOKEN before starting the server to enable the parcel map.";
        return;
      }

      mapboxgl.accessToken = data.token;
      map = new mapboxgl.Map({
        container: "map",
        style: mapStyles[mapStyleSelect.value] || mapStyles.light,
        center: [-98, 39],
        zoom: 3
      });
      map.addControl(new mapboxgl.NavigationControl({ showCompass: false }), "top-right");
      map.addControl(new mapboxgl.ScaleControl({ maxWidth: 140, unit: "imperial" }), "bottom-right");
      draw = new MapboxDraw({
        displayControlsDefault: false,
        controls: {
          polygon: true,
          trash: true
        },
        defaultMode: "simple_select",
        styles: [
          {
            id: "gl-draw-polygon-fill-inactive",
            type: "fill",
            filter: ["all", ["==", "active", "false"], ["==", "$type", "Polygon"], ["!=", "mode", "static"]],
            paint: {
              "fill-color": waterHighlightFill,
              "fill-outline-color": waterHighlightLine,
              "fill-opacity": 0.5
            }
          },
          {
            id: "gl-draw-polygon-fill-active",
            type: "fill",
            filter: ["all", ["==", "active", "true"], ["==", "$type", "Polygon"]],
            paint: {
              "fill-color": waterHighlightFill,
              "fill-outline-color": waterHighlightLine,
              "fill-opacity": 0.42
            }
          },
          {
            id: "gl-draw-polygon-stroke-inactive",
            type: "line",
            filter: ["all", ["==", "active", "false"], ["==", "$type", "Polygon"], ["!=", "mode", "static"]],
            layout: {
              "line-cap": "round",
              "line-join": "round"
            },
            paint: {
              "line-color": waterHighlightLine,
              "line-width": 2
            }
          },
          {
            id: "gl-draw-polygon-stroke-active",
            type: "line",
            filter: ["all", ["==", "active", "true"], ["==", "$type", "Polygon"]],
            layout: {
              "line-cap": "round",
              "line-join": "round"
            },
            paint: {
              "line-color": waterHighlightLine,
              "line-dasharray": [0.2, 2],
              "line-width": 2
            }
          },
          {
            id: "gl-draw-polygon-and-line-vertex-active",
            type: "circle",
            filter: ["all", ["==", "meta", "vertex"], ["==", "$type", "Point"]],
            paint: {
              "circle-radius": 4,
              "circle-color": "#ffffff",
              "circle-stroke-color": waterHighlightLine,
              "circle-stroke-width": 2
            }
          },
          {
            id: "gl-draw-polygon-midpoint",
            type: "circle",
            filter: ["all", ["==", "meta", "midpoint"], ["==", "$type", "Point"]],
            paint: {
              "circle-radius": 3,
              "circle-color": waterHighlightFill,
              "circle-stroke-color": waterHighlightLine,
              "circle-stroke-width": 1
            }
          }
        ]
      });
      map.addControl(draw, "top-right");
      map.on("draw.create", () => {
        isDrawingWater = false;
        updateDrawButtons();
        setMapStatus("Water area drawn. Save it to use it in analysis.");
      });
      map.on("draw.delete", updateDrawButtons);
      map.on("draw.update", updateDrawButtons);
      map.on("draw.selectionchange", updateDrawButtons);
      map.on("style.load", () => {
        mapLoaded = true;
        refreshCustomMapLayers();
        updateGoToParcelsButton();
        mapStatus.hidden = true;
      });
      map.on("error", () => {
        mapStatus.hidden = false;
        mapStatus.textContent = "Mapbox could not render the map. Check the access token.";
      });
    }

    async function loadParcelOverlay() {
      if (!input.value) return;
      const response = await fetch(`/files/${encodeURIComponent(input.value)}`);
      if (!response.ok) throw new Error(`Could not read ${input.value}.`);
      selectedParcelData = addFeatureIndexes(await response.json());
      selectedParcelFeatureIndex = null;
      clearSelectedParcels();
      setLassoMode(false);
      latestResultsData = null;
      if (selectedParcelData && hasLngLatCoordinates(selectedParcelData)) {
        mapStatus.hidden = true;
        setSourceData("parcels", selectedParcelData);
      } else {
        mapStatus.hidden = false;
        mapStatus.textContent = "Map overlay requires longitude/latitude GeoJSON. This file uses local drawing coordinates.";
        setSourceData("parcels", emptyFeatureCollection());
      }
      updateGoToParcelsButton();
      setSourceData("adus", emptyFeatureCollection());
      setAduLayerMode("largest");
      await loadWaterOverlay();
      fitMapToData(selectedParcelData, selectedWaterData);
    }

    async function loadWaterOverlay() {
      if (!waterLayer.value || waterLayer.value === "__none__") {
        selectedWaterData = null;
        setSourceData("water", emptyFeatureCollection());
        updateWaterLayerActions();
        return;
      }

      const response = await fetch(`/files/${encodeURIComponent(waterLayer.value)}`);
      selectedWaterData = await response.json();
      if (selectedWaterData && hasLngLatCoordinates(selectedWaterData)) {
        setSourceData("water", selectedWaterData);
      } else {
        mapStatus.hidden = false;
        mapStatus.textContent = "Water overlay requires longitude/latitude GeoJSON. This file uses local drawing coordinates.";
        setSourceData("water", emptyFeatureCollection());
      }
      updateWaterLayerActions();
    }

    async function loadDatasets(preferredInput = "") {
      const response = await fetch("/api/datasets");
      const data = await response.json();
      const defaultInput = "__DEFAULT_INPUT__";
      const currentInput = preferredInput || input.value || defaultInput;
      const currentWater = waterLayer.value || "__none__";
      input.innerHTML = "";
      for (const file of data.files) {
        const option = document.createElement("option");
        option.value = file;
        option.textContent = file;
        if (file === currentInput || (!currentInput && file === defaultInput)) option.selected = true;
        input.append(option);
      }
      inputFileButton.textContent = input.value || defaultInput;
      waterLayer.innerHTML = "";
      const noneOption = document.createElement("option");
      noneOption.value = "__none__";
      noneOption.textContent = "None";
      waterLayer.append(noneOption);
      for (const file of data.water_files || data.files) {
        const option = document.createElement("option");
        option.value = file;
        option.textContent = file;
        if (file === currentWater) option.selected = true;
        waterLayer.append(option);
      }
      await loadParcelOverlay();
    }

    async function uploadDataset() {
      const file = uploadInput.files && uploadInput.files[0];
      if (!file) return;

      uploadStatus.textContent = "Uploading...";
      error.textContent = "";
      const formData = new FormData();
      formData.append("file", file);

      try {
        const response = await fetch("/api/upload-dataset", {
          method: "POST",
          body: formData
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "Upload failed.");
        await loadDatasets(result.filename);
        input.value = result.filename;
        inputFileButton.textContent = result.filename;
        uploadStatus.textContent = `${result.filename} uploaded.`;
      } catch (err) {
        uploadStatus.textContent = "";
        error.textContent = err.message;
      } finally {
        uploadInput.value = "";
      }
    }

    async function saveDrawnWater() {
      const waterData = drawnWaterFeatureCollection();
      if (!waterData.features.length) {
        setMapStatus("Draw a water area before saving.");
        return;
      }

      saveWaterButton.disabled = true;
      saveWaterButton.textContent = "Saving...";
      try {
        const response = await fetch("/api/save-water-layer", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(waterData)
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "Water layer was not saved.");
        await loadDatasets();
        waterLayer.value = result.filename;
        await loadWaterOverlay();
        fitMapToData(selectedParcelData, selectedWaterData);
        draw.deleteAll();
        isDrawingWater = false;
        updateDrawButtons();
        setMapStatus(`${result.filename} saved and selected.`);
      } catch (err) {
        setMapStatus(err.message);
      } finally {
        saveWaterButton.textContent = "Save Water";
        updateDrawButtons();
      }
    }

    async function saveSelectedWaterCopy() {
      if (!hasWaterFeatures(selectedWaterData)) {
        setMapStatus("Choose or generate a water layer before saving a copy.");
        return;
      }

      const defaultName = waterLayer.value && waterLayer.value !== "__none__"
        ? waterLayer.value.replace(/\\.geojson$/i, "")
        : "saved_water";
      const requestedName = window.prompt("Save water layer as", defaultName);
      if (requestedName === null) return;

      saveWaterCopyButton.disabled = true;
      saveWaterCopyButton.textContent = "Saving...";
      try {
        const response = await fetch("/api/save-water-copy", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            ...selectedWaterData,
            name: requestedName,
            source_filename: waterLayer.value || "water_layer"
          })
        });
        const result = await response.json();
        if (!response.ok) throw new Error(result.error || "Water copy was not saved.");
        await loadDatasets();
        waterLayer.value = result.filename;
        await loadWaterOverlay();
        setMapStatus(`${result.filename} saved for later use.`);
      } catch (err) {
        setMapStatus(err.message);
      } finally {
        saveWaterCopyButton.textContent = "Save Copy";
        updateWaterLayerActions();
      }
    }

    function exportSelectedWaterGeojson() {
      if (!hasWaterFeatures(selectedWaterData)) {
        setMapStatus("Choose or generate a water layer before exporting.");
        return;
      }

      const filename = waterLayer.value && waterLayer.value !== "__none__"
        ? waterLayer.value
        : "water_layer.geojson";
      const blob = new Blob([JSON.stringify(selectedWaterData, null, 2)], { type: "application/geo+json" });
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename.endsWith(".geojson") ? filename : `${filename}.geojson`;
      document.body.append(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
      setMapStatus(`${link.download} exported.`);
    }

    async function autoDetectWater(featureSelection = null) {
      autoWaterButton.disabled = true;
      autoWaterButton.textContent = "Finding...";
      startAutoProgress();
      const selectedIndexes = Array.isArray(featureSelection)
        ? featureSelection.map(Number).filter(Number.isFinite)
        : [];
      const useSelectedParcels = selectedIndexes.length > 0;
      const useSelectedParcel = !useSelectedParcels && Number.isFinite(featureSelection);
      setMapStatus(
        useSelectedParcels
          ? `Running water detection for ${selectedIndexes.length} selected parcel(s).`
          : useSelectedParcel
          ? "Fetching satellite image for the selected parcel area and running water detection."
          : "Running water detection for all parcels in the dataset."
      );
      try {
        const payload = { input: input.value };
        if (useSelectedParcels) {
          payload.feature_indices = selectedIndexes;
        } else if (useSelectedParcel) {
          payload.feature_index = featureSelection;
        }
        const result = await streamAutoWater(payload);
        await loadDatasets();
        waterLayer.value = result.filename;
        await loadWaterOverlay();
        fitMapToData(selectedParcelData, selectedWaterData);
        setMapStatus(`${result.message} Method: ${result.method}.`);
        finishAutoProgress();
      } catch (err) {
        setMapStatus(err.message);
        stopAutoProgress("Water detection stopped");
      } finally {
        autoWaterButton.disabled = false;
        autoWaterButton.textContent = "Auto Water Dataset";
      }
    }

    input.addEventListener("change", () => {
      selectedParcelFeatureIndex = null;
      setHoveredParcel(null);
      inputFileButton.textContent = input.value || defaultInput;
      loadParcelOverlay().catch(err => {
        mapStatus.hidden = false;
        mapStatus.textContent = err.message;
        error.textContent = err.message;
      });
    });

    inputFileButton.addEventListener("click", () => {
      uploadInput.click();
    });

    uploadInput.addEventListener("change", () => {
      uploadDataset();
    });

    waterLayer.addEventListener("change", () => {
      loadWaterOverlay().then(() => fitMapToData(selectedParcelData, selectedWaterData)).catch(err => {
        mapStatus.hidden = false;
        mapStatus.textContent = err.message;
      });
    });

    mapStyleSelect.addEventListener("change", () => {
      changeMapStyle(mapStyleSelect.value);
    });

    goToParcelsButton.addEventListener("click", () => {
      goToSelectedParcels();
    });

    selectParcelsButton.addEventListener("click", () => {
      setLassoMode(!isSelectingParcels);
    });

    autoWaterButton.addEventListener("click", () => {
      autoDetectWater();
    });

    drawWaterButton.addEventListener("click", () => {
      if (!draw) return;
      setLassoMode(false);
      isDrawingWater = true;
      draw.changeMode("draw_polygon");
      updateDrawButtons();
      setMapStatus("Click around the water boundary. Click the first point again to finish.");
    });

    saveWaterButton.addEventListener("click", () => {
      saveDrawnWater();
    });

    saveWaterCopyButton.addEventListener("click", () => {
      saveSelectedWaterCopy();
    });

    exportWaterButton.addEventListener("click", () => {
      exportSelectedWaterGeojson();
    });

    clearWaterDrawButton.addEventListener("click", () => {
      if (!draw) return;
      draw.deleteAll();
      isDrawingWater = false;
      updateDrawButtons();
      setMapStatus("Drawn water area cleared.", false);
    });

    async function streamAutoWater(payload) {
      const response = await fetch("/api/auto-water-stream", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
      if (!response.ok) throw new Error("Auto water detection failed.");
      if (!response.body) throw new Error("Auto water progress streaming is not available.");

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let data = null;

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split("\\n");
        buffer = lines.pop();

        for (const line of lines) {
          if (!line.trim()) continue;
          const message = JSON.parse(line);
          if (message.type === "progress") {
            const timing = message.estimated_remaining_seconds != null
              ? ` · ETA ${formatDuration(message.estimated_remaining_seconds)} · total ${formatDuration(message.estimated_total_seconds)}`
              : "";
            setAutoProgress(
              message.percent,
              `Parcel ${message.current} of ${message.total}${timing}`
            );
          } else if (message.type === "result") {
            data = message.data;
          } else if (message.type === "error") {
            const detail = message.detail ? ` (${message.detail})` : "";
            throw new Error(`${message.error || "Auto water detection failed."}${detail}`);
          }
        }
      }

      if (!data) throw new Error("Auto water detection did not return results.");
      return data;
    }

    async function streamAnalysis(payload) {
      const response = await fetch("/api/run-stream", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
      if (!response.ok) throw new Error("Analysis failed.");
      if (!response.body) throw new Error("Progress streaming is not available.");

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let data = null;

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split("\\n");
        buffer = lines.pop();

        for (const line of lines) {
          if (!line.trim()) continue;
          const message = JSON.parse(line);
          if (message.type === "progress") {
            setProgress(
              message.percent,
              `Parcel ${message.current} of ${message.total}`
            );
          } else if (message.type === "result") {
            data = message.data;
          } else if (message.type === "error") {
            const detail = message.detail ? ` (${message.detail})` : "";
            throw new Error(`${message.error || "Analysis failed."}${detail}`);
          }
        }
      }

      if (!data) throw new Error("Analysis did not return results.");
      return data;
    }

    function largestPossibleText(data) {
      const best = data.best_possible || {};
      if (!best.area) return "No ADU placement was found for this parcel.";
      const width = Number(best.width || 0).toLocaleString(undefined, { maximumFractionDigits: 1 });
      const height = Number(best.height || 0).toLocaleString(undefined, { maximumFractionDigits: 1 });
      const area = Number(best.area || 0).toLocaleString(undefined, { maximumFractionDigits: 1 });
      return `Largest Unit: ${width} x ${height}, area ${area} sqft.`;
    }

    function shownAduText(data) {
      const shown = data.shown_adu || {};
      if (!shown.area) return "No ADU placement is shown.";
      const width = Number(shown.width || 0).toLocaleString(undefined, { maximumFractionDigits: 1 });
      const height = Number(shown.height || 0).toLocaleString(undefined, { maximumFractionDigits: 1 });
      const area = Number(shown.area || 0).toLocaleString(undefined, { maximumFractionDigits: 1 });
      return `Shown ADU: ${width} x ${height}, area ${area} sqft.`;
    }

    function updateResultMessage(data) {
      resultMessage.classList.remove("warning");
      if (data.is_custom_request && data.requested_width && data.requested_height) {
        const requested = `${data.requested_width} x ${data.requested_height}`;
        if (data.fits_requested_adu) {
          resultMessage.textContent = `Requested ADU ${requested} fits. ${shownAduText(data)} ${largestPossibleText(data)}`;
        } else {
          resultMessage.textContent = `Requested ADU ${requested} does not fit. ${largestPossibleText(data)}`;
          resultMessage.classList.add("warning");
        }
      } else {
        resultMessage.textContent = "";
        resultMessage.hidden = true;
        return;
      }
      resultMessage.hidden = false;
    }

    function showAnalysisResult(data) {
      document.querySelector("#count").textContent = data.feature_count;
      document.querySelector("#total").textContent = formatArea(data.total_area);
      document.querySelector("#largest").textContent = formatArea(data.max_area);
      latestResultsData = data.results;
      if (hasLngLatCoordinates(latestResultsData)) {
        setAduLayerMode(data.result_mode);
        setSourceData("adus", latestResultsData);
        fitMapToData(selectedParcelData, latestResultsData);
      }
      plot.src = data.plot_data_url;
      plot.hidden = false;
      placeholder.hidden = true;
      updateResultMessage(data);
      finishProgress();
    }

    async function runAnalysisPayload(payload) {
      error.textContent = "";
      runButton.disabled = true;
      runButton.textContent = "Running...";
      placeholder.textContent = "Computing ADU placements...";
      placeholder.hidden = false;
      plot.hidden = true;
      resultMessage.hidden = true;
      startProgress();

      try {
        const data = await streamAnalysis(payload);
        showAnalysisResult(data);
      } catch (err) {
        error.textContent = err.message;
        placeholder.textContent = "The analysis did not complete.";
        placeholder.hidden = false;
        stopProgress("Analysis stopped");
      } finally {
        runButton.disabled = false;
        runButton.textContent = "Run Analysis";
      }
    }

    form.addEventListener("submit", async event => {
      event.preventDefault();
      const payload = Object.fromEntries(new FormData(form).entries());
      if (selectedParcelFeatureIndexes.length) {
        payload.feature_indices = selectedParcelFeatureIndexes;
      }
      await runAnalysisPayload(payload);
    });

    initMap().catch(err => {
      mapStatus.hidden = false;
      mapStatus.textContent = err.message;
    });

    loadDatasets().catch(err => {
      error.textContent = err.message;
    });
  </script>
</body>
</html>""".replace("__DEFAULT_INPUT__", DEFAULT_INPUT.name)


class AduWebHandler(BaseHTTPRequestHandler):
    server_version = "AduWeb/1.0"

    def log_message(self, format: str, *args) -> None:
        print(f"{self.address_string()} - {format % args}")

    def send_json(self, payload: dict, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_stream_event(self, payload: dict) -> None:
        try:
            self.wfile.write(json.dumps(payload).encode("utf-8") + b"\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError) as exc:
            raise ConnectionAbortedError("Client closed the progress stream.") from exc

    def do_GET(self) -> None:
        path = unquote(urlparse(self.path).path)
        if path == "/":
            self.send_html(web_app_html())
            return
        if path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.end_headers()
            return
        if path == "/api/datasets":
            self.send_json({"files": available_input_files(), "water_files": available_water_files()})
            return
        if path == "/api/mapbox-token":
            self.send_json({"token": mapbox_access_token()})
            return
        if path.startswith("/files/"):
            self.serve_local_file(path.removeprefix("/files/"))
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path == "/api/run-stream":
            self.handle_run_stream()
            return
        if path == "/api/save-water-layer":
            self.handle_save_water_layer()
            return
        if path == "/api/save-water-copy":
            self.handle_save_water_copy()
            return
        if path == "/api/auto-water-layer":
            self.handle_auto_water_layer()
            return
        if path == "/api/auto-water-stream":
            self.handle_auto_water_stream()
            return
        if path == "/api/upload-dataset":
            self.handle_upload_dataset()
            return

        if path != "/api/run":
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            result = run_web_analysis(payload)
        except Exception as exc:
            traceback.print_exc()
            self.send_json(error_payload(exc), HTTPStatus.BAD_REQUEST)
            return

        self.send_json(result)

    def handle_save_water_layer(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            filename = save_custom_water_layer(payload)
        except Exception as exc:
            traceback.print_exc()
            self.send_json(error_payload(exc), HTTPStatus.BAD_REQUEST)
            return

        self.send_json({"filename": filename})

    def handle_save_water_copy(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            filename = save_water_layer_copy(payload)
        except Exception as exc:
            traceback.print_exc()
            self.send_json(error_payload(exc), HTTPStatus.BAD_REQUEST)
            return

        self.send_json({"filename": filename})

    def handle_auto_water_layer(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            input_path = safe_input_path(str(payload.get("input") or DEFAULT_INPUT))
            result = auto_generate_water(
                input_path=input_path,
                mapbox_token=mapbox_access_token(),
                feature_index=payload.get("feature_index"),
                feature_indices=payload.get("feature_indices"),
            )
        except Exception as exc:
            traceback.print_exc()
            self.send_json(error_payload(exc), HTTPStatus.BAD_REQUEST)
            return

        self.send_json(
            {
                "filename": result.filename,
                "feature_count": result.feature_count,
                "method": result.method,
                "message": result.message,
            }
        )

    def handle_auto_water_stream(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
        except Exception as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        started_at = time.monotonic()

        def progress_callback(completed: int, total: int) -> None:
            if total <= 0:
                return
            current = total if completed >= total else min(max(completed + 1, 1), total)
            percent = round((completed / total) * 100)
            elapsed_seconds = time.monotonic() - started_at
            estimated_total_seconds = None
            estimated_remaining_seconds = None
            if completed > 0:
                estimated_total_seconds = elapsed_seconds * (total / completed)
                estimated_remaining_seconds = max(estimated_total_seconds - elapsed_seconds, 0)
            self.send_stream_event(
                {
                    "type": "progress",
                    "current": current,
                    "total": total,
                    "percent": percent,
                    "elapsed_seconds": round(elapsed_seconds, 1),
                    "estimated_total_seconds": round(estimated_total_seconds, 1)
                    if estimated_total_seconds is not None
                    else None,
                    "estimated_remaining_seconds": round(estimated_remaining_seconds, 1)
                    if estimated_remaining_seconds is not None
                    else None,
                }
            )

        try:
            input_path = safe_input_path(str(payload.get("input") or DEFAULT_INPUT))
            result = auto_generate_water(
                input_path=input_path,
                mapbox_token=mapbox_access_token(),
                feature_index=payload.get("feature_index"),
                feature_indices=payload.get("feature_indices"),
                progress_callback=progress_callback,
            )
            self.send_stream_event(
                {
                    "type": "result",
                    "data": {
                        "filename": result.filename,
                        "feature_count": result.feature_count,
                        "method": result.method,
                        "message": result.message,
                    },
                }
            )
        except ConnectionAbortedError:
            return
        except Exception as exc:
            traceback.print_exc()
            try:
                self.send_stream_event({"type": "error", **error_payload(exc)})
            except ConnectionAbortedError:
                return

    def handle_upload_dataset(self) -> None:
        try:
            content_type = self.headers.get("Content-Type", "")
            if not content_type.startswith("multipart/form-data"):
                raise ValueError("Upload must use multipart form data.")
            form = cgi.FieldStorage(
                fp=self.rfile,
                headers=self.headers,
                environ={
                    "REQUEST_METHOD": "POST",
                    "CONTENT_TYPE": content_type,
                },
            )
            file_item = form["file"] if "file" in form else None
            if file_item is None or not getattr(file_item, "filename", ""):
                raise ValueError("Choose a file to upload.")
            filename = save_uploaded_dataset(file_item)
        except ValueError as exc:
            self.send_json(error_payload(exc), HTTPStatus.BAD_REQUEST)
            return
        except Exception as exc:
            traceback.print_exc()
            self.send_json(error_payload(exc), HTTPStatus.BAD_REQUEST)
            return

        self.send_json({"filename": filename})

    def handle_run_stream(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
        except Exception as exc:
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        def progress_callback(completed: int, total: int) -> None:
            if total <= 0:
                return
            current = min(max(completed, 1), total)
            percent = round((completed / total) * 100)
            self.send_stream_event(
                {
                    "type": "progress",
                    "current": current,
                    "total": total,
                    "percent": percent,
                }
            )

        try:
            result = run_web_analysis(payload, progress_callback=progress_callback)
            self.send_stream_event({"type": "result", "data": result})
        except Exception as exc:
            traceback.print_exc()
            self.send_stream_event({"type": "error", **error_payload(exc)})

    def serve_local_file(self, filename: str) -> None:
        try:
            path = safe_input_path(filename)
        except ValueError:
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        body = path.read_bytes()
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if path.suffix.lower() in {".geojson", ".json", ".txt"}:
            content_type = "application/geo+json"
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def run_web_app(host: str, port: int) -> None:
    os.chdir(APP_ROOT)
    server = ThreadingHTTPServer((host, port), AduWebHandler)
    url_host = "localhost" if host in {"", "0.0.0.0", "::"} else host
    print(f"ADU web app running at http://{url_host}:{server.server_port}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping server.")
    finally:
        server.server_close()


def build_web_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the ADU Rectangle Finder web app.")
    parser.add_argument("--web", action="store_true", help="Run the browser-based web app.")
    parser.add_argument("--host", default="127.0.0.1", help="Host interface for the web app.")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")), help="Port for the web app.")
    return parser
