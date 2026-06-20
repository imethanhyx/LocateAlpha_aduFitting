from __future__ import annotations

import urllib.request
from pathlib import Path


CHECKPOINT_URL = "https://dl.fbaipublicfiles.com/segment_anything_2/092824/sam2.1_hiera_tiny.pt"
CHECKPOINT_PATH = Path("models/checkpoints/sam2.1_hiera_tiny.pt")


def main() -> None:
    CHECKPOINT_PATH.parent.mkdir(parents=True, exist_ok=True)
    if CHECKPOINT_PATH.exists() and CHECKPOINT_PATH.stat().st_size > 1_000_000:
        print(f"SAM checkpoint already exists: {CHECKPOINT_PATH}")
        return

    print(f"Downloading SAM checkpoint to {CHECKPOINT_PATH}")
    urllib.request.urlretrieve(CHECKPOINT_URL, CHECKPOINT_PATH)
    print("SAM checkpoint downloaded.")


if __name__ == "__main__":
    main()
