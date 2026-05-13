"""CLIP image embeddings.

Uses OpenCLIP ViT-B-32 (laion2b_s34b_b79k weights — solid for stylistic
clustering of design imagery). Runs on MPS if available, else CPU.

The model and preprocess pipeline are loaded once per process and cached.
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import torch
from PIL import Image
from sqlalchemy import select
from sqlalchemy.orm import Session

from pod.config import settings
from pod.db.engine import session_scope
from pod.db.models import Embedding, ScrapedProduct, utcnow
from pod.logging import get_logger

_log = get_logger(__name__)

MODEL_NAME = "ViT-B-32"
PRETRAINED = "laion2b_s34b_b79k"

_model: Any = None
_preprocess: Any = None
_device: torch.device | None = None


def _pick_device() -> torch.device:
    if torch.backends.mps.is_available():
        return torch.device("mps")
    if torch.cuda.is_available():
        return torch.device("cuda")
    return torch.device("cpu")


def _load() -> tuple[Any, Any, torch.device]:
    global _model, _preprocess, _device
    if _model is not None and _preprocess is not None and _device is not None:
        return _model, _preprocess, _device

    import open_clip

    device = _pick_device()
    _log.info("clip.load.start", model=MODEL_NAME, pretrained=PRETRAINED, device=str(device))
    model, _, preprocess = open_clip.create_model_and_transforms(
        MODEL_NAME, pretrained=PRETRAINED
    )
    model.eval().to(device)
    _model, _preprocess, _device = model, preprocess, device
    _log.info("clip.load.done")
    return model, preprocess, device


def encode_images(paths: list[Path], *, batch_size: int = 32) -> np.ndarray:
    """Return an (N, D) float32 array of L2-normalized embeddings."""
    model, preprocess, device = _load()
    out: list[np.ndarray] = []
    for i in range(0, len(paths), batch_size):
        chunk = paths[i : i + batch_size]
        tensors: list[torch.Tensor] = []
        for p in chunk:
            with Image.open(p) as im:
                tensors.append(preprocess(im.convert("RGB")))
        batch = torch.stack(tensors).to(device)
        with torch.no_grad():
            feats = model.encode_image(batch)
            feats = feats / feats.norm(dim=-1, keepdim=True)
        out.append(feats.cpu().numpy().astype(np.float32))
    if not out:
        return np.zeros((0, 512), dtype=np.float32)
    return np.concatenate(out, axis=0)


@dataclass
class EmbedStats:
    total: int = 0
    embedded: int = 0
    skipped_existing: int = 0
    skipped_missing_file: int = 0


def _iter_pending(session: Session) -> Iterator[ScrapedProduct]:
    stmt = (
        select(ScrapedProduct)
        .outerjoin(Embedding, Embedding.product_id == ScrapedProduct.id)
        .where(Embedding.product_id.is_(None))
    )
    yield from session.scalars(stmt)


def embed_all_pending(*, batch_size: int = 32, force: bool = False) -> EmbedStats:
    """Embed every product missing an embedding row.

    With force=True, also re-embeds products that already have rows.
    """
    stats = EmbedStats()
    data_root = settings.data_dir

    with session_scope() as session:
        if force:
            products = list(session.scalars(select(ScrapedProduct)))
        else:
            products = list(_iter_pending(session))
        stats.total = len(products)

        valid: list[ScrapedProduct] = []
        paths: list[Path] = []
        for p in products:
            ap = data_root / p.image_path
            if not ap.exists():
                stats.skipped_missing_file += 1
                _log.warning("embed.missing_file", product_id=p.id, path=str(ap))
                continue
            valid.append(p)
            paths.append(ap)

        if not paths:
            return stats

        vectors = encode_images(paths, batch_size=batch_size)
        for product, vec in zip(valid, vectors, strict=True):
            buf = io.BytesIO()
            np.save(buf, vec, allow_pickle=False)
            blob = buf.getvalue()
            existing = session.get(Embedding, product.id)
            if existing:
                existing.vector = blob
                existing.model = MODEL_NAME
                existing.computed_at = utcnow()
            else:
                session.add(
                    Embedding(
                        product_id=product.id,
                        vector=blob,
                        model=MODEL_NAME,
                        computed_at=utcnow(),
                    )
                )
            stats.embedded += 1

    _log.info("embed.done", **stats.__dict__)
    return stats


def load_all_embeddings() -> tuple[list[str], np.ndarray]:
    """Return (product_ids, matrix) for clustering. Order is deterministic by product_id."""
    with session_scope() as session:
        rows = session.execute(
            select(Embedding.product_id, Embedding.vector).order_by(Embedding.product_id)
        ).all()
    if not rows:
        return [], np.zeros((0, 512), dtype=np.float32)
    ids: list[str] = []
    vecs: list[np.ndarray] = []
    for pid, blob in rows:
        ids.append(pid)
        vecs.append(np.load(io.BytesIO(blob), allow_pickle=False))
    return ids, np.stack(vecs)


def deserialize_vector(blob: bytes) -> np.ndarray:
    arr: np.ndarray = np.load(io.BytesIO(blob), allow_pickle=False)
    return arr


