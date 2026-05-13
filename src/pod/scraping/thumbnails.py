"""Generate 256px thumbnails of scraped images.

Thumbnails live at `data/images/thumbnails/{sha1_of_relative_path}.jpg`,
keyed by source path so we don't care about platform structure. Generation
is idempotent: if the thumbnail file exists, return its path unchanged.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from PIL import Image

from pod.config import settings

THUMB_SIZE = (256, 256)


def thumb_path_for(source_rel: str) -> Path:
    """Return the thumbnail path (absolute) for a given source rel path.

    Does not create the file — call `ensure_thumbnail` to materialize it.
    """
    h = hashlib.sha1(source_rel.encode("utf-8")).hexdigest()[:20]
    return settings.data_dir / "images" / "thumbnails" / f"{h}.jpg"


def ensure_thumbnail(source_rel: str) -> Path | None:
    """Create the thumbnail if missing. Returns the abs path or None on error."""
    source_abs = settings.data_dir / source_rel
    if not source_abs.exists():
        return None
    dest = thumb_path_for(source_rel)
    if dest.exists():
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        with Image.open(source_abs) as src:
            im = src.convert("RGB")
            im.thumbnail(THUMB_SIZE)
            im.save(dest, "JPEG", quality=82)
    except (OSError, ValueError):
        return None
    return dest
