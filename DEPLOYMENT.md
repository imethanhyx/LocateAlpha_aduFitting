# Deploying ADU Placement Analysis

This project is prepared for Render using `render.yaml`.

## Before deploying

Create a GitHub repository for this folder and push the project there. Do not commit local virtual environments or model checkpoint files. They are ignored by `.gitignore`.

## Render steps

1. Go to Render and create a new Blueprint from the GitHub repository.
2. Render will read `render.yaml`.
3. Add the environment variable `MAPBOX_ACCESS_TOKEN` in Render.
4. Deploy the service.

The public URL will be shown in Render after the deploy finishes.

## Local production-style run

```bash
MAPBOX_ACCESS_TOKEN="your-token" PORT=8765 python main.py --web --host 0.0.0.0
```

Then open:

```text
http://127.0.0.1:8765/
```

## Notes

SAM 2 and PyTorch are large dependencies. The app may need a paid Render instance rather than the free tier, especially when using Auto Water.

For public deployments, prefer cloud Auto Water inference so user devices and the web server do not need to load SAM3 locally:

```bash
ADU_WATER_BACKEND=cloud
ADU_WATER_ENDPOINT="https://your-sam3-endpoint.example.com/detect"
ADU_WATER_API_KEY="your-endpoint-key"
```

The endpoint must run SAM3 and return GeoJSON polygons in longitude/latitude coordinates. The app sends:

```json
{
  "bounds": [-122.0, 37.0, -121.9, 37.1],
  "prompt": "water",
  "zoom": 18,
  "threshold": 0.35,
  "min_area_m2": 2,
  "response_format": "geojson"
}
```

It should respond with either a GeoJSON `FeatureCollection` plus a `method` containing `sam3`, or:

```json
{
  "method": "geosam/sam3 (water)",
  "geojson": {
    "type": "FeatureCollection",
    "features": []
  }
}
```

The app intentionally rejects cloud responses whose `method` does not include `sam3`.

If SAM3 is exposed through a Gradio app instead of the GeoJSON cloud contract, use the Gradio backend:

```bash
ADU_WATER_BACKEND=gradio
ADU_WATER_ENDPOINT="https://your-gradio-app.gradio.live"
```

The Gradio backend calls `/gradio_api/call/run_image_segmentation`, converts returned annotation masks into map polygons, and keeps SAM3 out of the Render web process.

If SAM3 is exposed through the direct multipart `/segment` API, use:

```bash
ADU_WATER_BACKEND=segment
ADU_WATER_ENDPOINT="https://sam3api.locatealpha.com/segment"
```

The segment backend fetches the satellite image in the ADU app, posts it as `files=@satellite.png` with `text_query` and `conf_thresh`, then converts returned masks into map polygons.

## Deploying the Modal SAM3 Endpoint

This repo includes:

```text
modal_sam3_endpoint.py
```

That file defines a Modal web endpoint for SAM3 water detection. It receives parcel bounds from the ADU app, fetches a Mapbox satellite image, runs SAM3 on a Modal GPU, and returns GeoJSON polygons.

Install and log in to Modal:

```bash
pip install modal
modal setup
```

Create required secrets:

```bash
modal secret create mapbox-token MAPBOX_ACCESS_TOKEN="your-mapbox-token"
modal secret create hf-token HF_TOKEN="your-huggingface-token"
modal secret create adu-water-api-key ADU_WATER_API_KEY="choose-a-long-random-string"
```

Test with a temporary Modal URL:

```bash
modal serve modal_sam3_endpoint.py
```

Deploy with a persistent URL:

```bash
modal deploy modal_sam3_endpoint.py
```

Modal prints the endpoint URL after deployment. Put that URL into the ADU app environment:

```bash
ADU_WATER_BACKEND=cloud
ADU_WATER_ENDPOINT="https://your-modal-url.modal.run"
ADU_WATER_API_KEY="the-same-long-random-string"
ADU_WATER_CLOUD_SEND_MAPBOX_TOKEN=false
```

Then restart the ADU app. Auto Water will call Modal instead of running SAM3 locally.

Optional endpoint tuning:

```bash
MODAL_GPU=A10G
SAM3_MODEL_ID=facebook/sam3
ADU_WATER_IMAGE_SIZE=768
```

Use `A10G` first. If inference is too slow, try a larger GPU after confirming costs.
