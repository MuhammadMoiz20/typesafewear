"""Thin wrapper around `apify-client` plus a fixture mode for offline dev.

Two ways to get records:
- `run_actor(actor_id, input_dict)`  → calls Apify, yields items.
- `load_fixture(path)`               → yields items from a local JSON file.

Both yield raw dicts; parsing happens in `ingest.py`.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from pod.config import settings
from pod.logging import get_logger

_log = get_logger(__name__)


def run_actor(actor_id: str, run_input: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """Run an Apify actor synchronously and yield dataset items.

    Imports `apify_client` lazily so unit tests don't require the SDK to be
    importable when only fixture mode is exercised.
    """
    if not settings.apify_token:
        raise RuntimeError("APIFY_TOKEN not set in .env")

    from apify_client import ApifyClient  # local import — see docstring

    client = ApifyClient(settings.apify_token)
    _log.info("apify.run.start", actor=actor_id, input_keys=list(run_input))
    run = client.actor(actor_id).call(run_input=run_input)
    if not run:
        raise RuntimeError(f"Apify actor {actor_id} returned no run")
    dataset_id = run["defaultDatasetId"]
    _log.info("apify.run.done", actor=actor_id, dataset=dataset_id, status=run.get("status"))
    for item in client.dataset(dataset_id).iterate_items():
        yield dict(item)


def load_fixture(path: Path) -> Iterator[dict[str, Any]]:
    """Yield items from a JSON fixture.

    Accepts either a top-level list or `{"items": [...]}`.
    """
    data = json.loads(path.read_text())
    items = data if isinstance(data, list) else data.get("items", [])
    if not isinstance(items, list):
        raise ValueError(f"fixture {path} has unexpected shape")
    _log.info("apify.fixture.load", path=str(path), count=len(items))
    for item in items:
        if isinstance(item, dict):
            yield item
