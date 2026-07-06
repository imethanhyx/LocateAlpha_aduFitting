# ADU Placement Analysis - Project Summary

## Current Goal

This project is a local web app for ADU placement analysis. It reads parcel/house footprint files, finds the largest rectangular ADU placement that fits within the buildable area, and displays results in the browser.

The current app runs at:

```bash
MAPBOX_ACCESS_TOKEN="your_mapbox_token_here" .venv311/bin/python main.py --web --port 8765
```

Then open:

```text
http://127.0.0.1:8765/
```

The older `.venv` is Python 3.9 and still works for the basic app. SAM 2 requires Python 3.10 or newer, so the SAM-enabled app uses `.venv311`.

## Important Rule

Do not modify:

```text
last_working_version.py
```

It is kept as a reference backup.

## Project Codex Config

This workspace uses `.codex/config.toml` for project-local Codex preferences.

Enabled skills:

- `playwright`
- `define-goal`
- `frontend-design`
- `screenshot`
- `browser:control-in-app-browser`

Enabled plugin:

- `browser@openai-bundled`

Other document, spreadsheet, presentation, PDF, template, image generation, OpenAI docs, skill/plugin creation, and GitHub PR/CI skills are disabled for this workspace unless explicitly requested.

## Communication Preference

When explaining technical concepts, assume the user has no prior background in the topic. Define terms plainly, explain why each step matters, and connect the explanation back to this ADU app before using implementation details or jargon.

## Workspace Layout

```text
Internship/
  main.py
  last_working_version.py
  PROJECT_SUMMARY.md

  src/
    adu/
      config.py
      geometry.py
      plotting.py
      solver.py
      sam_water.py
      water.py
      web.py

  data/
    adu_sample.txt
    backup.txt
    auto_water.geojson
    custom_water.geojson
    parcels.geojson
    water_sample.geojson
    imaginary_parcels_with_house_holes.geojson
    varied_parcels_with_irregular_house_holes.geojson

  output/
    generated result files
```

## File Responsibilities

- `main.py`: small entrypoint. Decides whether to run the web app or CLI solver.
- `src/adu/config.py`: shared paths and defaults.
- `src/adu/geometry.py`: geometry cleanup and rectangle search algorithm.
- `src/adu/plotting.py`: Matplotlib plot generation.
- `src/adu/solver.py`: command-line solving workflow.
- `src/adu/sam_water.py`: auto-creates water polygons. It tries GeoSAM/SAM3 text-prompt detection first and falls back to the older SAM 2 plus color-filter workflow if GeoSAM is unavailable or fails.
- `src/adu/water.py`: loads water/unavailable polygons and converts water-labeled features into blocked geometry.
- `src/adu/web.py`: local HTTP server, API routes, HTML/CSS/JavaScript UI.
- `data/`: input parcel files.
- `output/`: generated result files.

## Current UI

Title:

```text
ADU Placement Analysis
```

User-facing controls:

- Input file dropdown
- Speed and precision:
  - Fast
  - Balanced
  - Detailed
- Distance from boundary
- Distance from house
- Optional water layer
- Mapbox parcel map with parcel and ADU result overlays
- Parcel-click popup for testing a custom ADU size on one parcel
- Auto Water button for satellite-image water detection with GeoSAM/SAM3, with SAM 2/color fallback

Technical controls were hidden from users:

- grid step
- angle precision
- max aspect
- candidates

Those are now mapped internally by `SEARCH_MODES` in `src/adu/web.py`.

## Current Solver Defaults / Rules

Minimum ADU dimensions are fixed at:

```text
10 x 10
```

The web app enforces this in `run_web_analysis()`.

CLI defaults were also changed to:

```text
--min-width 10
--min-height 10
```

## Progress Bar

The progress bar now uses real backend progress, not a fake timer.

The solver reports progress by parcel count through a callback in:

```text
src/adu/solver.py
```

The web app streams progress through:

```text
/api/run-stream
```

The browser only shows:

```text
Parcel X of Y
N% complete
```

Example stream:

```text
progress 1 2 0
progress 1 2 50
progress 2 2 100
result 2 1498.88 921.14
```

## Recent Bug Fix

The input dropdown disappeared because JavaScript had an invalid newline splitter:

```js
buffer.split("\n")
```

Inside the Python HTML string, this became an actual line break and broke JavaScript. It was fixed as:

```js
buffer.split("\\n")
```

Also added:

```css
[hidden] { display: none !important; }
```

so the progress bar is hidden until analysis starts.

## How To Run

Start web app:

```bash
MAPBOX_ACCESS_TOKEN="your_mapbox_token_here" .venv311/bin/python main.py --web --port 8765
```

Open:

```text
http://127.0.0.1:8765/
```

Stop server:

```text
Ctrl + C
```

You only need to restart the server after changing Python code. If only data files change, usually just refresh the page or rerun analysis.

## Mapbox Overlay

The web app includes a Mapbox map panel.

Backend endpoint:

```text
/api/mapbox-token
```

The server reads the token from:

```text
MAPBOX_ACCESS_TOKEN
```

Always start the web server with a token so the Mapbox parcel map and Auto Water features work:

```bash
MAPBOX_ACCESS_TOKEN="your_mapbox_token_here" .venv311/bin/python main.py --web --port 8765
```

The frontend loads the selected input file as a parcel overlay from:

```text
/files/<filename>
```

After analysis, the ADU result GeoJSON is added as a second overlay.

Important: Mapbox overlays require longitude/latitude GeoJSON. Some sample files use local drawing coordinates, so the app shows a message instead of trying to place those on a real basemap.

The default selected dataset is `adu_sample.txt` because it uses longitude/latitude coordinates and can be clicked on the Mapbox map. Parcels change to a darker green on hover. When a parcel is clicked, the app opens a Mapbox popup anchored to the parcel with an arrow. The user can enter:

- distance from boundary
- distance from house
- ADU width
- ADU length

Submitting the popup analyzes only the selected parcel. The solver first computes the largest possible ADU using the fixed 10x10 minimum, then compares the requested ADU dimensions against that result.

- If the requested ADU fits, the app runs a fixed-dimension placement and displays the entered ADU size on the selected parcel.
- If the requested ADU does not fit, the app shows a warning message and gives the largest possible ADU dimensions and area for that parcel. This fallback ignores the normal 10x10 minimum so it can report smaller possible rectangles such as 6x9. Fallback ADUs are colored red on the map and in the generated plot.

The result payload includes both `shown_adu` and `best_possible` so the UI can distinguish the fixed entered ADU from the largest possible ADU. The Matplotlib plot title is now neutral (`ADU Placement Results`) because the green rectangle may be either a fixed entered ADU or the largest possible fallback. The raw solver log block at the bottom of the UI was removed.

## Water Layer / SAM-Ready Workflow

The app can now treat water as unavailable land.

Current practical workflows:

1. Put a water polygon GeoJSON file in `data/`.
2. Choose it from the `Water layer` dropdown.
3. Run the analysis.

Or draw water manually in the map:

1. Click `Draw Water`.
2. Click around the water boundary on the map.
3. Click the first point again to finish the polygon.
4. Click `Save Water`.
5. The app saves `data/custom_water.geojson` and selects it as the active water layer.

Or auto-generate water from satellite imagery:

1. Click `Auto Water`.
2. The backend reads the selected input file and detects water inside valid parcel geometry only. It does not depend on where the user has panned or zoomed the map.
3. For a single parcel, it runs one detection around that parcel. For a multi-parcel file, it groups nearby parcels into batches, runs one detection per batch, clips detections back to the parcels in that batch, and merges the results.
4. The backend calls SAM3 with Mapbox satellite imagery and the text prompt `swimming pool`.
5. The detector filters by confidence and area, converts masks into longitude/latitude polygons, saves `data/auto_water.geojson`, and selects it as the active water layer.
6. In local development mode, if GeoSAM/SAM3 is unavailable or fails, the backend falls back to the older SAM 2/color workflow: fetch a Mapbox static satellite image, segment masks with SAM 2 when available, keep water-colored components, and save the same `data/auto_water.geojson` output.

The water layer is drawn as a semi-transparent yellow highlight on the Mapbox map and in the generated Matplotlib plot. The solver subtracts water from the buildable area before searching for ADU rectangles.

Important: SAM3 can use a semantic text prompt such as `water`, while SAM 2 only segments shapes. The fallback therefore still needs color filtering to decide which masks are water.

Example file:

```text
data/water_sample.geojson
data/custom_water.geojson
data/auto_water.geojson
```

GeoSAM/SAM3 files and environment:

```text
scripts/geosam_detect_water.R
src/adu/sam_water.py
/Users/ethanhe/.geosam/venvs/geosam
sam3/
```

`/Users/ethanhe/.geosam/venvs/geosam` is the GeoSAM uv environment. It uses Python 3.12, PyTorch with Apple Silicon MPS, `transformers`, `geopandas`, `rasterio`, `shapely`, and related geospatial dependencies. `geosam_status()` verified SAM3 classes and `facebook/sam3` Hugging Face access. The first GeoSAM detection may still populate GeoSAM's own Hugging Face model cache.

The local `sam3/` directory is a Hugging Face clone of `facebook/sam3`. Git LFS has downloaded the large weights:

```text
sam3/model.safetensors
sam3/sam3.pt
```

The Python backend calls `scripts/geosam_detect_water.R`, which runs:

```r
sam_detect(bbox = bbox, text = "swimming pool", source = "mapbox", zoom = 18)
sam_filter(..., min_area = 2, min_score = 0.35)
sam_as_sf(...)
```

Then it writes GeoJSON for Python to save as `data/auto_water.geojson`.

GeoSAM Auto Water defaults can be overridden with environment variables:

```bash
ADU_GEOSAM_WATER_PROMPT="swimming pool"
ADU_GEOSAM_ZOOM=18
ADU_GEOSAM_THRESHOLD=0.35
ADU_GEOSAM_MIN_AREA_M2=2
ADU_WATER_BATCH_MAX_FEATURES=12
ADU_WATER_BATCH_MAX_VIEW_DEGREES=0.006
```

Batching is used only for multi-parcel Auto Water runs. It keeps the detection view under `ADU_WATER_BATCH_MAX_VIEW_DEGREES`, so large datasets use far fewer SAM3 calls without asking SAM3 to inspect an overly large area. On `data/adu_sample.txt`, 790 parcels currently group into 67 batched detection calls.

## Cloud SAM3 / Inference Endpoint Plan

For a public website, users should not run SAM3 on their own devices. Many users will not have enough memory, a GPU, or the correct Python/R/geospatial dependencies. The browser should only show the app UI and send requests to the backend.

An inference endpoint is a web API that runs an AI model on a cloud machine. In this project, a SAM3 inference endpoint is a cloud service with SAM3 already loaded on a GPU. The ADU app sends parcel or parcel-batch satellite bounds and a prompt such as `swimming pool`; the endpoint returns GeoJSON water polygons.

Plain-language flow:

```text
User clicks Auto Water
  -> ADU backend reads the selected parcel file
  -> ADU backend sends one selected parcel or one nearby-parcel batch at a time to the SAM3 endpoint
  -> Cloud GPU runs SAM3 with the prompt "swimming pool"
  -> Endpoint returns water polygons
  -> ADU backend clips polygons to the selected parcel or batch parcels and saves data/auto_water.geojson
  -> Browser shows progress and displays the water layer
```

The app already has a backend switch:

```bash
ADU_WATER_BACKEND=local
```

or:

```bash
ADU_WATER_BACKEND=cloud
ADU_WATER_ENDPOINT=https://your-sam3-endpoint.example.com/detect
ADU_WATER_API_KEY=your-endpoint-key
```

`local` means this machine runs GeoSAM/SAM3 directly. This is useful for development.

`cloud` means this app calls a separate SAM3 web service. This is the recommended production setup. In cloud mode, the app intentionally rejects responses whose `method` does not include `sam3`; this avoids silently switching to a weaker model and compromising detection quality.

The cloud endpoint should accept JSON like:

```json
{
  "bounds": [-122.0, 37.0, -121.9, 37.1],
  "prompt": "swimming pool",
  "zoom": 18,
  "threshold": 0.35,
  "min_area_m2": 2,
  "response_format": "geojson"
}
```

And return:

```json
{
  "method": "modal/sam3 (swimming pool)",
  "geojson": {
    "type": "FeatureCollection",
    "features": []
  }
}
```

Good hosting options:

- Modal: easiest for a custom Python GPU endpoint and fast iteration.
- Hugging Face Inference Endpoints: managed model-serving product, good fit for Hugging Face-hosted SAM3 but may need a custom container for geospatial postprocessing.
- RunPod Serverless: flexible GPU workers, more Docker-oriented.
- AWS/GCP/Azure GPU services: more production infrastructure, more setup.

Recommended path: use Modal first for the SAM3 endpoint, then point this app's `ADU_WATER_ENDPOINT` at the Modal URL.

Current Modal endpoint work:

```text
modal_sam3_endpoint.py
https://imethanhyx--adu-sam3-water-detect-dev.modal.run
```

The endpoint currently:

- uses FastAPI `Request` for bearer-token authentication
- fetches the same Mapbox satellite tile family as GeoSAM: `mapbox.satellite/{z}/{x}/{y}@2x.jpg`
- runs SAM3 on the full tile mosaic, not a cropped Static Images API render
- converts mask pixels back to longitude/latitude through Web Mercator tile bounds
- returns raw SAM3 masks to the ADU backend, which clips them to parcel geometry
- mounts the local `sam3/` model directory into Modal when present, with Hugging Face as fallback

Restart Modal serve:

```bash
.venv311/bin/python -m modal serve modal_sam3_endpoint.py
```

Then test:

```bash
curl -X POST "https://imethanhyx--adu-sam3-water-detect-dev.modal.run" \
  -H "Content-Type: application/json" \
  -d '{
    "bounds": [-122.01314091682434, 37.36064949270862, -122.01277613639832, 37.36082004486839],
    "prompt": "swimming pool",
    "zoom": 18,
    "threshold": 0.35,
    "min_area_m2": 2,
    "response_format": "geojson"
  }'
```

If the Modal secret `ADU_WATER_API_KEY` is set, include:

```bash
-H "Authorization: Bearer YOUR_KEY"
```

Latest verification:

- Parcel 244 direct Modal detection returned the correct swimming pool among tile-level detections, with centroid near `-122.012858, 37.360757`.
- Cloud-mode app detection for Parcel 244 returned `feature_count=1` and `method="modal/sam3 (swimming pool)"`.
- Full `data/adu_sample.txt` run used 67 batched calls for 790 parcels, found 45 water features, and took 493.246 seconds. Many batches still fell back to SAM2/color because SAM3 returned no polygons after parcel clipping, so fallback remains a significant runtime cost.

SAM 2 fallback files:

```text
.venv311/
models/checkpoints/sam2.1_hiera_tiny.pt
src/adu/sam_water.py
```

The SAM 2 checkpoint is ignored by git because it is large. If it is missing and fallback refinement is needed, download it from Meta's official checkpoint URL:

```bash
curl -L https://dl.fbaipublicfiles.com/segment_anything_2/092824/sam2.1_hiera_tiny.pt -o models/checkpoints/sam2.1_hiera_tiny.pt
```

CLI example:

```bash
.venv311/bin/python main.py solve adu_sample.txt water_test.geojson --water-layer data/water_sample.geojson --plot-file water_test.png
```

## CLI Usage

Bare input filenames are resolved from `data/`.

Bare output filenames are written to `output/`.

Example:

```bash
.venv311/bin/python main.py solve parcels.geojson cli_test.geojson --grid-step 5
```

This reads:

```text
data/parcels.geojson
```

and writes:

```text
output/cli_test.geojson
```

## Verification Status

Last verified:

- Python files compile.
- Web app runs on `http://127.0.0.1:8765/`.
- Input dropdown shows files from `data/`.
- No browser console errors after the newline fix.
- `/api/run-stream` returns real progress events.
- Non-stream `/api/run` still returns valid results.
- `/api/mapbox-token` returns the configured Mapbox token, or an empty string if not set.
- `/api/auto-water-layer` and `/api/auto-water-stream` try GeoSAM/SAM3 prompt-based water detection and return `auto_water.geojson`.
- Modal cloud Auto Water was verified on Parcel 244 and on the full `data/adu_sample.txt` dataset. The full run found 45 water features in 493.246 seconds using 67 batched calls for 790 parcels.
- `last_working_version.py` was not modified.
