"""FastAPI app factory + static/thumbnail serving."""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from pod.config import settings
from pod.dashboard.routes import clusters as clusters_routes
from pod.dashboard.routes import designs as designs_routes
from pod.dashboard.routes import jobs as jobs_routes
from pod.dashboard.routes import prompts as prompts_routes
from pod.dashboard.routes import workers as workers_routes
from pod.dashboard.templating import templates  # noqa: F401 — re-export for tests
from pod.logging import configure_logging
from pod.scraping.thumbnails import ensure_thumbnail

_STATIC_DIR = Path(__file__).parent / "static"


def create_app() -> FastAPI:
    configure_logging()
    app = FastAPI(title="pod-pipeline dashboard", docs_url=None, redoc_url=None)

    _STATIC_DIR.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")

    @app.get("/thumb/{rel_path:path}")
    def thumb(rel_path: str) -> FileResponse:
        """Serve (and lazily generate) a 256px thumbnail for a stored image."""
        # Defense in depth: only allow paths inside images/.
        # Allow both scraped sources ("images/...") and generated designs
        # ("designs/...") through the same thumbnail pipeline.
        if ".." in rel_path or not rel_path.startswith(("images/", "designs/")):
            raise HTTPException(status_code=400, detail="invalid path")
        abs_thumb = ensure_thumbnail(rel_path)
        if abs_thumb is None:
            # Fall back to the source if thumbnailing failed.
            source = settings.data_dir / rel_path
            if not source.exists():
                raise HTTPException(status_code=404)
            return FileResponse(source)
        return FileResponse(abs_thumb)

    app.include_router(clusters_routes.router)
    app.include_router(prompts_routes.router)
    app.include_router(designs_routes.router)
    app.include_router(jobs_routes.router)
    app.include_router(workers_routes.router)

    @app.get("/")
    def root() -> dict[str, str]:
        return {"status": "ok", "ui": "/clusters"}

    return app


app = create_app()
