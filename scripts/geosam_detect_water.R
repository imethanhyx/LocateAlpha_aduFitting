suppressPackageStartupMessages({
  library(geosam)
  library(reticulate)
  library(sf)
})

script_args <- commandArgs(trailingOnly = FALSE)
script_file_arg <- grep("^--file=", script_args, value = TRUE)
script_dir <- if (length(script_file_arg)) {
  dirname(normalizePath(sub("^--file=", "", script_file_arg[[1]]), mustWork = TRUE))
} else {
  getwd()
}
project_root <- normalizePath(file.path(script_dir, ".."), mustWork = TRUE)
local_sam3 <- Sys.getenv("ADU_GEOSAM_SAM3_MODEL", unset = file.path(project_root, "sam3"))

if (dir.exists(local_sam3) && file.exists(file.path(local_sam3, "config.json"))) {
  Sys.setenv(GEOSAM_SAM3_MODEL = normalizePath(local_sam3, mustWork = TRUE))
  getFromNamespace(".get_module", "geosam")()
  py_run_string(
"
import os
import geosam_core

def _load_project_sam3(device=None):
    if geosam_core._MODEL is not None:
        return True

    from transformers import Sam3Processor, Sam3Model

    geosam_core._DEVICE = device or geosam_core.get_device()
    model_id = os.environ.get('GEOSAM_SAM3_MODEL', 'facebook/sam3')
    geosam_core._MODEL = Sam3Model.from_pretrained(model_id).to(geosam_core._DEVICE)
    geosam_core._PROCESSOR = Sam3Processor.from_pretrained(model_id)
    return True

geosam_core.load_model = _load_project_sam3
"
  )
}

args <- commandArgs(trailingOnly = TRUE)
if (length(args) < 7) {
  stop("Usage: geosam_detect_water.R west south east north prompt output zoom [threshold] [min_area]")
}

bbox <- as.numeric(args[1:4])
prompt <- args[[5]]
output <- args[[6]]
zoom <- as.integer(args[[7]])
threshold <- if (length(args) >= 8) as.numeric(args[[8]]) else 0.35
min_area <- if (length(args) >= 9) as.numeric(args[[9]]) else 2

mapbox_token <- Sys.getenv("MAPBOX_ACCESS_TOKEN", unset = "")
if (nzchar(mapbox_token) && !nzchar(Sys.getenv("MAPBOX_PUBLIC_TOKEN", unset = ""))) {
  Sys.setenv(MAPBOX_PUBLIC_TOKEN = mapbox_token)
}

empty_collection <- function(path) {
  cat('{"type":"FeatureCollection","features":[]}\n', file = path)
}

result <- sam_detect(
  bbox = bbox,
  text = prompt,
  source = "mapbox",
  zoom = zoom,
  threshold = threshold,
  min_area = min_area
)

if (is.null(result)) {
  empty_collection(output)
  quit(status = 0)
}

filtered <- sam_filter(result, min_area = min_area, min_score = threshold)
features <- sam_as_sf(filtered)
if (is.null(features) || nrow(features) == 0) {
  empty_collection(output)
  quit(status = 0)
}

features$class <- "water"
features$source <- "geosam_sam3"
features$prompt <- prompt
features$threshold <- threshold

st_write(features, output, driver = "GeoJSON", delete_dsn = TRUE, quiet = TRUE)
