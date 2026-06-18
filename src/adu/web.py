"""HTTP server and browser UI for the ADU rectangle finder."""

from __future__ import annotations

import argparse
import base64
import contextlib
import io
import json
import mimetypes
import os
import tempfile
import traceback
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

from src.adu.config import APP_ROOT, DATA_DIR, DEFAULT_INPUT, WEB_INPUT_EXTENSIONS
from src.adu.solver import solve


def available_input_files() -> list[str]:
    files = []
    for path in DATA_DIR.iterdir():
        if path.is_file() and path.suffix.lower() in WEB_INPUT_EXTENSIONS:
            files.append(path.name)
    return sorted(files)


def safe_input_path(filename: str) -> Path:
    candidate = (DATA_DIR / Path(filename).name).resolve()
    if candidate.parent != DATA_DIR or candidate.suffix.lower() not in WEB_INPUT_EXTENSIONS:
        raise ValueError("Choose a GeoJSON, JSON, or TXT data file from this folder.")
    if not candidate.exists():
        raise ValueError(f"Input file not found: {candidate.name}")
    return candidate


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


def run_web_analysis(payload: dict) -> dict:
    input_path = safe_input_path(str(payload.get("input") or DEFAULT_INPUT))

    with tempfile.TemporaryDirectory(prefix="adu-web-") as temp_dir:
        output_path = Path(temp_dir) / "adu_results.geojson"
        plot_path = Path(temp_dir) / "adu_results.png"
        args = argparse.Namespace(
            input=str(input_path),
            output=str(output_path),
            grid_step=coerce_float(payload, "grid_step", 2.01, minimum=0.01),
            angle_precision=coerce_float(payload, "angle_precision", 1.0, minimum=0.01),
            setback=coerce_float(payload, "setback", 5.0, minimum=0.0),
            building_clearance=coerce_float(payload, "building_clearance", 1.0, minimum=0.0),
            min_width=coerce_float(payload, "min_width", 0.0, minimum=0.0),
            min_height=coerce_float(payload, "min_height", 0.0, minimum=0.0),
            max_aspect_ratio=coerce_float(payload, "max_aspect_ratio", 3.0, minimum=1.0),
            candidates_to_check=coerce_int(payload, "candidates_to_check", 250, minimum=1),
            plot_file=str(plot_path),
            plot_dpi=coerce_int(payload, "plot_dpi", 180, minimum=72),
            no_plot_file=False,
            show_plot=False,
            work_crs=payload.get("work_crs") or None,
        )

        log_buffer = io.StringIO()
        with contextlib.redirect_stdout(log_buffer):
            solve(args)

        results = json.loads(output_path.read_text())
        areas = [
            float(feature.get("properties", {}).get("adu_area") or 0)
            for feature in results.get("features", [])
        ]
        plot_data = base64.b64encode(plot_path.read_bytes()).decode("ascii")

    return {
        "input": input_path.name,
        "feature_count": len(results.get("features", [])),
        "total_area": sum(areas),
        "max_area": max(areas) if areas else 0,
        "results": results,
        "plot_data_url": f"data:image/png;base64,{plot_data}",
        "log": log_buffer.getvalue(),
    }


def web_app_html() -> str:
    return """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>ADU Rectangle Finder</title>
  <style>
    :root {
      color-scheme: light;
      --bg: #f4f7f6;
      --panel: #ffffff;
      --ink: #17211f;
      --muted: #62716d;
      --line: #d9e2df;
      --accent: #12866f;
      --accent-dark: #075f4c;
      --warning: #9b4d1f;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: Inter, ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: var(--bg);
      color: var(--ink);
    }
    .app {
      min-height: 100vh;
      display: grid;
      grid-template-columns: minmax(310px, 390px) minmax(0, 1fr);
    }
    aside {
      background: var(--panel);
      border-right: 1px solid var(--line);
      padding: 24px;
      overflow: auto;
    }
    main {
      min-width: 0;
      padding: 24px;
      display: grid;
      grid-template-rows: auto minmax(0, 1fr) auto;
      gap: 16px;
    }
    h1 {
      margin: 0 0 4px;
      font-size: 24px;
      line-height: 1.15;
      letter-spacing: 0;
    }
    .subtle {
      margin: 0 0 22px;
      color: var(--muted);
      font-size: 14px;
      line-height: 1.45;
    }
    form {
      display: grid;
      gap: 16px;
    }
    fieldset {
      border: 0;
      padding: 0;
      margin: 0;
      display: grid;
      gap: 12px;
    }
    legend {
      padding: 0;
      margin: 0 0 2px;
      font-size: 13px;
      color: var(--muted);
      text-transform: uppercase;
      font-weight: 700;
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
      background: #fff;
      padding: 8px 10px;
      color: var(--ink);
      font: inherit;
      font-size: 14px;
    }
    input:focus, select:focus {
      outline: 2px solid rgba(18, 134, 111, 0.22);
      border-color: var(--accent);
    }
    .grid2 {
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 12px;
    }
    button {
      min-height: 42px;
      border: 0;
      border-radius: 7px;
      background: var(--accent);
      color: white;
      font: inherit;
      font-weight: 750;
      cursor: pointer;
    }
    button:hover { background: var(--accent-dark); }
    button:disabled {
      cursor: wait;
      opacity: 0.65;
    }
    .metrics {
      display: grid;
      grid-template-columns: repeat(3, minmax(0, 1fr));
      gap: 12px;
    }
    .metric {
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 14px 16px;
      min-height: 76px;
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
      font-size: 24px;
      line-height: 1;
    }
    .viewer {
      min-height: 420px;
      border: 1px solid var(--line);
      border-radius: 8px;
      background: #fff;
      display: grid;
      place-items: center;
      overflow: hidden;
    }
    .viewer img {
      display: block;
      max-width: 100%;
      max-height: calc(100vh - 220px);
      object-fit: contain;
    }
    .placeholder {
      color: var(--muted);
      font-size: 15px;
      padding: 24px;
      text-align: center;
    }
    .log {
      background: #111816;
      color: #d6e9e3;
      border-radius: 8px;
      padding: 14px;
      max-height: 180px;
      overflow: auto;
      font: 12px/1.45 ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      white-space: pre-wrap;
    }
    .error {
      color: var(--warning);
      font-size: 13px;
      min-height: 20px;
      margin-top: -4px;
    }
    @media (max-width: 860px) {
      .app { grid-template-columns: 1fr; }
      aside { border-right: 0; border-bottom: 1px solid var(--line); }
      main { padding: 16px; }
      .metrics { grid-template-columns: 1fr; }
    }
  </style>
</head>
<body>
  <div class="app">
    <aside>
      <h1>ADU Rectangle Finder</h1>
      <p class="subtle">Run the parcel-fit solver against local datasets and inspect the generated placement plot.</p>
      <form id="controls">
        <fieldset>
          <legend>Dataset</legend>
          <label>Input file<select id="input" name="input"></select></label>
        </fieldset>
        <fieldset>
          <legend>Search</legend>
          <div class="grid2">
            <label>Grid step<input name="grid_step" type="number" min="0.01" step="any" value="2.01"></label>
            <label>Angle precision<input name="angle_precision" type="number" min="0.01" step="any" value="1"></label>
            <label>Setback<input name="setback" type="number" min="0" step="any" value="5"></label>
            <label>Building clearance<input name="building_clearance" type="number" min="0" step="any" value="1"></label>
            <label>Min width<input name="min_width" type="number" min="0" step="any" value="0"></label>
            <label>Min height<input name="min_height" type="number" min="0" step="any" value="0"></label>
            <label>Max aspect<input name="max_aspect_ratio" type="number" min="1" step="any" value="3"></label>
            <label>Candidates<input name="candidates_to_check" type="number" min="1" step="1" value="250"></label>
          </div>
        </fieldset>
        <button id="run" type="submit">Run Analysis</button>
        <div id="error" class="error" role="status"></div>
      </form>
    </aside>
    <main>
      <section class="metrics" aria-label="Result summary">
        <div class="metric"><span>Rectangles</span><strong id="count">0</strong></div>
        <div class="metric"><span>Total area</span><strong id="total">0</strong></div>
        <div class="metric"><span>Largest</span><strong id="largest">0</strong></div>
      </section>
      <section class="viewer" aria-label="Result plot">
        <div id="placeholder" class="placeholder">Choose a dataset and run the analysis.</div>
        <img id="plot" alt="ADU result plot" hidden>
      </section>
      <pre id="log" class="log" hidden></pre>
    </main>
  </div>
  <script>
    const input = document.querySelector("#input");
    const form = document.querySelector("#controls");
    const runButton = document.querySelector("#run");
    const error = document.querySelector("#error");
    const plot = document.querySelector("#plot");
    const placeholder = document.querySelector("#placeholder");
    const log = document.querySelector("#log");

    const format = value => Number(value || 0).toLocaleString(undefined, { maximumFractionDigits: 1 });

    async function loadDatasets() {
      const response = await fetch("/api/datasets");
      const data = await response.json();
      input.innerHTML = "";
      for (const file of data.files) {
        const option = document.createElement("option");
        option.value = file;
        option.textContent = file;
        if (file === "parcels.geojson") option.selected = true;
        input.append(option);
      }
    }

    form.addEventListener("submit", async event => {
      event.preventDefault();
      error.textContent = "";
      runButton.disabled = true;
      runButton.textContent = "Running...";
      placeholder.textContent = "Computing ADU rectangles...";
      placeholder.hidden = false;
      plot.hidden = true;
      log.hidden = true;

      const payload = Object.fromEntries(new FormData(form).entries());
      try {
        const response = await fetch("/api/run", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload)
        });
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || "Analysis failed.");

        document.querySelector("#count").textContent = data.feature_count;
        document.querySelector("#total").textContent = format(data.total_area);
        document.querySelector("#largest").textContent = format(data.max_area);
        plot.src = data.plot_data_url;
        plot.hidden = false;
        placeholder.hidden = true;
        log.textContent = data.log.trim();
        log.hidden = false;
      } catch (err) {
        error.textContent = err.message;
        placeholder.textContent = "The analysis did not complete.";
        placeholder.hidden = false;
      } finally {
        runButton.disabled = false;
        runButton.textContent = "Run Analysis";
      }
    });

    loadDatasets().catch(err => {
      error.textContent = err.message;
    });
  </script>
</body>
</html>"""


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
            self.send_json({"files": available_input_files()})
            return
        if path.startswith("/files/"):
            self.serve_local_file(path.removeprefix("/files/"))
            return
        self.send_error(HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if urlparse(self.path).path != "/api/run":
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        try:
            length = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(length) or b"{}")
            result = run_web_analysis(payload)
        except Exception as exc:
            traceback.print_exc()
            self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        self.send_json(result)

    def serve_local_file(self, filename: str) -> None:
        try:
            path = safe_input_path(filename)
        except ValueError:
            self.send_error(HTTPStatus.NOT_FOUND)
            return

        body = path.read_bytes()
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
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
    parser.add_argument("--port", type=int, default=8000, help="Port for the web app.")
    return parser
