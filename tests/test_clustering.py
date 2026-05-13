"""Clustering tests using synthetic vectors (no CLIP load)."""

from __future__ import annotations

import numpy as np
import pytest

from pod.clustering.cluster import cluster_embeddings


def _blob(center: np.ndarray, n: int, seed: int, jitter: float = 0.05) -> np.ndarray:
    rng = np.random.default_rng(seed)
    pts = center + rng.normal(0, jitter, size=(n, center.shape[0]))
    pts /= np.linalg.norm(pts, axis=1, keepdims=True) + 1e-12
    return pts


def test_kmeans_small_n() -> None:
    vecs = _blob(np.array([1.0, 0, 0, 0]), 5, seed=1)
    pids = [f"p{i}" for i in range(5)]
    res = cluster_embeddings(pids, vecs, target_clusters=10, min_clusters=20)
    assert res.algorithm == "kmeans"
    assert res.n_clusters >= 2


def test_hdbscan_three_blobs() -> None:
    # Use higher dim so HDBSCAN has signal to work with.
    dim = 16
    centers = [
        np.eye(dim)[0],
        np.eye(dim)[1],
        np.eye(dim)[2],
    ]
    vecs = np.concatenate([_blob(c, 60, seed=i) for i, c in enumerate(centers)])
    pids = [f"p{i}" for i in range(vecs.shape[0])]
    res = cluster_embeddings(pids, vecs, target_clusters=5, min_clusters=2,
                             min_cluster_size=10)
    assert res.algorithm in ("hdbscan", "kmeans")
    assert res.n_clusters >= 2
    # Each blob should be majority-assigned to a single cluster
    for blob_idx in range(3):
        labels_in_blob = res.labels[blob_idx * 60 : (blob_idx + 1) * 60]
        # >50% agreement (allowing noise reassignment fuzz)
        most_common = np.bincount(labels_in_blob).max()
        assert most_common > 30, f"blob {blob_idx} split badly: {labels_in_blob}"


def test_theme_naming_fallback() -> None:
    from pod.clustering.theme_naming import _fallback

    m = _fallback(7)
    assert m.name == "cluster-7"
    assert m.bucket == "graphics_plus_text"
    assert m.confidence == 0.0


def test_theme_naming_no_sdk(monkeypatch, tmp_path) -> None:  # type: ignore[no-untyped-def]
    """When SDK import fails, naming returns fallback gracefully."""
    from PIL import Image

    from pod.clustering import theme_naming

    p = tmp_path / "x.png"
    Image.new("RGB", (16, 16), (100, 100, 100)).save(p)

    async def _none(_prompt, _imgs):  # type: ignore[no-untyped-def]
        return None

    monkeypatch.setattr(theme_naming, "_query_sdk", _none)
    meta = theme_naming.name_cluster(3, [p])
    assert meta.name == "cluster-3"
    assert meta.confidence == 0.0


@pytest.mark.skipif("not config.getoption('--run-slow')", reason="requires CLIP weights download")
def test_clip_embedding_smoke(tmp_path) -> None:  # type: ignore[no-untyped-def]
    """Real CLIP smoke test — opt-in via --run-slow flag."""
    from PIL import Image

    from pod.clustering.embeddings import encode_images

    p = tmp_path / "img.png"
    Image.new("RGB", (224, 224), (128, 64, 200)).save(p)
    out = encode_images([p])
    assert out.shape == (1, 512)
    assert abs(np.linalg.norm(out[0]) - 1.0) < 1e-3
