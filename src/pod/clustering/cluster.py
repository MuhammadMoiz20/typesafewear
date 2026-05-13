"""Cluster CLIP embeddings into themes.

HDBSCAN is the default — density-based, doesn't require choosing K up front,
naturally handles outliers (labeled -1). Falls back to KMeans (target=100)
when HDBSCAN over-fragments or refuses to produce enough clusters for the
operator's volume goal.

Strategy:
1. Run HDBSCAN with `min_cluster_size=max(5, N // 200)` to bias toward the
   spec's ~100-theme target on ~20k items.
2. Re-assign HDBSCAN's noise points (label=-1) to their nearest cluster
   centroid by cosine similarity. Operators can re-cluster from the
   dashboard if they want noise preserved.
3. If HDBSCAN produces fewer than `min_clusters` (default 20), fall back to
   KMeans with k=`target_clusters`.

Returns a `ClusterResult` carrying labels aligned with the input product_ids.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from pod.logging import get_logger

_log = get_logger(__name__)


@dataclass
class ClusterResult:
    product_ids: list[str]
    labels: np.ndarray  # int array, len == len(product_ids)
    algorithm: str  # "hdbscan" or "kmeans"
    n_clusters: int


def _kmeans(vectors: np.ndarray, k: int) -> np.ndarray:
    from sklearn.cluster import KMeans

    km = KMeans(n_clusters=k, n_init=10, random_state=42)
    labels: np.ndarray = km.fit_predict(vectors).astype(np.int64)
    return labels


def _hdbscan(vectors: np.ndarray, min_cluster_size: int) -> np.ndarray:
    import hdbscan

    clusterer = hdbscan.HDBSCAN(
        min_cluster_size=min_cluster_size,
        metric="euclidean",  # CLIP vectors are unit-normalized → Euclidean ~ cosine
        cluster_selection_method="eom",
    )
    labels: np.ndarray = clusterer.fit_predict(vectors).astype(np.int64)
    return labels


def _reassign_noise(vectors: np.ndarray, labels: np.ndarray) -> np.ndarray:
    """Reassign label=-1 points to nearest cluster centroid (cosine)."""
    if not np.any(labels == -1):
        return labels
    unique = sorted(set(labels.tolist()) - {-1})
    if not unique:
        return labels
    centroids = np.stack([vectors[labels == c].mean(axis=0) for c in unique])
    centroids = centroids / np.linalg.norm(centroids, axis=1, keepdims=True)

    noise_mask = labels == -1
    noise_vecs = vectors[noise_mask]
    sims = noise_vecs @ centroids.T
    nearest = sims.argmax(axis=1)
    out = labels.copy()
    out[noise_mask] = np.array([unique[i] for i in nearest], dtype=np.int64)
    return out


def cluster_embeddings(
    product_ids: list[str],
    vectors: np.ndarray,
    *,
    target_clusters: int = 100,
    min_clusters: int = 20,
    min_cluster_size: int | None = None,
    reassign_noise: bool = True,
) -> ClusterResult:
    n = len(product_ids)
    if n == 0:
        return ClusterResult([], np.zeros(0, dtype=np.int64), "none", 0)
    if n < min_clusters * 2:
        # Too few items for meaningful HDBSCAN; KMeans with k=min(n//2, target)
        k = max(2, min(n // 2, target_clusters))
        labels = _kmeans(vectors, k)
        _log.info("cluster.kmeans.small_n", n=n, k=k)
        return ClusterResult(product_ids, labels, "kmeans", int(labels.max()) + 1)

    mcs = min_cluster_size or max(5, n // 200)
    labels = _hdbscan(vectors, mcs)
    n_real = len(set(labels.tolist()) - {-1})
    _log.info("cluster.hdbscan", n=n, min_cluster_size=mcs, clusters=n_real,
              noise=int((labels == -1).sum()))

    if n_real < min_clusters:
        _log.warning("cluster.hdbscan.underfit", n_clusters=n_real, fallback="kmeans")
        labels = _kmeans(vectors, target_clusters)
        return ClusterResult(product_ids, labels, "kmeans", int(labels.max()) + 1)

    if reassign_noise:
        labels = _reassign_noise(vectors, labels)
    return ClusterResult(product_ids, labels, "hdbscan", n_real)
