"""Shared configuration for the ADU rectangle finder."""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = PROJECT_ROOT / "data"
OUTPUT_DIR = PROJECT_ROOT / "output"
MODEL_DIR = PROJECT_ROOT / "models"
DEFAULT_INPUT = DATA_DIR / "adu_sample.txt"
DEFAULT_OUTPUT = OUTPUT_DIR / "adu_results.geojson"
DEFAULT_PLOT = OUTPUT_DIR / "adu_results.png"
APP_ROOT = PROJECT_ROOT
WEB_INPUT_EXTENSIONS = {".geojson", ".json", ".txt"}
DEFAULT_MPLCONFIGDIR = Path(tempfile.gettempdir()) / "adu_matplotlib"
DEFAULT_MPLCONFIGDIR.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("MPLCONFIGDIR", str(DEFAULT_MPLCONFIGDIR))
