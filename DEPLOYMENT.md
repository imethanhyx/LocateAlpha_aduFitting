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
