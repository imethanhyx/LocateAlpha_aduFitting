# ADU Placement Analysis - Project Summary

## Current Goal

This project is a local web app for ADU placement analysis. It reads parcel/house footprint files, finds the largest rectangular ADU placement that fits within the buildable area, and displays results in the browser.

The current app runs at:

```bash
.venv/bin/python main.py --web --port 8765
```

Then open:

```text
http://127.0.0.1:8765/
```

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
      web.py

  data/
    adu_sample.txt
    backup.txt
    parcels.geojson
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
- Mapbox parcel map with parcel and ADU result overlays
- Parcel-click popup for testing a custom ADU size on one parcel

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
.venv/bin/python main.py --web --port 8765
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

Start the server with a token like this:

```bash
MAPBOX_ACCESS_TOKEN="your_token_here" .venv/bin/python main.py --web --port 8765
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

## CLI Usage

Bare input filenames are resolved from `data/`.

Bare output filenames are written to `output/`.

Example:

```bash
.venv/bin/python main.py solve parcels.geojson cli_test.geojson --grid-step 5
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
- `last_working_version.py` was not modified.
