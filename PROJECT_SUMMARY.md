# ADU Placement Analysis - Project Summary

## Current Goal

This project is a local web app for ADU placement analysis. It reads parcel/house footprint files, finds the largest rectangular ADU placement that fits within the buildable area, and displays results in the browser.

The current app runs at:

```bash
MAPBOX_ACCESS_TOKEN="your_token_here" .venv311/bin/python main.py --web --port 8765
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
- `src/adu/sam_water.py`: fetches Mapbox satellite imagery and uses SAM 2 plus color filtering to auto-create water polygons.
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
- Auto Water button for satellite-image water detection with SAM 2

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
MAPBOX_ACCESS_TOKEN="your_token_here" .venv311/bin/python main.py --web --port 8765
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
MAPBOX_ACCESS_TOKEN="your_token_here" .venv311/bin/python main.py --web --port 8765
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
2. The backend fetches a Mapbox satellite image for the selected parcel area.
3. SAM 2 segments the image into masks.
4. The app keeps masks that match water-like color/brightness patterns.
5. The app saves `data/auto_water.geojson` and selects it as the active water layer.

The water layer is drawn in blue on the Mapbox map and in the generated Matplotlib plot. The solver subtracts water from the buildable area before searching for ADU rectangles.

Important: SAM 2 segments shapes; it does not semantically label "water" by itself. The app combines SAM 2 masks with a water-color filter to decide which masks become water polygons.

Example file:

```text
data/water_sample.geojson
data/custom_water.geojson
data/auto_water.geojson
```

SAM 2 files:

```text
.venv311/
models/checkpoints/sam2.1_hiera_tiny.pt
src/adu/sam_water.py
```

The checkpoint is ignored by git because it is large. If it is missing, download it from Meta's official checkpoint URL:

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
- `/api/auto-water-layer` fetches Mapbox satellite imagery and returns `auto_water.geojson`.
- `last_working_version.py` was not modified.
