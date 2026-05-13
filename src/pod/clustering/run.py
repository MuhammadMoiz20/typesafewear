"""High-level `pod cluster` flow.

Embeds anything missing → clusters → writes Theme + ThemeAssignment rows →
optionally names each cluster via Agent SDK.

Re-runnable: deletes prior themes/assignments before writing new ones. We
do NOT preserve operator-edited theme names across re-runs — if the
operator has reviewed themes, surface this in the CLI before nuking.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np
from sqlalchemy import delete, select
from uuid_extensions import uuid7

from pod.clustering.cluster import cluster_embeddings
from pod.clustering.embeddings import embed_all_pending, load_all_embeddings
from pod.clustering.theme_naming import name_cluster
from pod.config import settings
from pod.db.engine import session_scope
from pod.db.models import ScrapedProduct, Theme, ThemeAssignment, utcnow
from pod.logging import get_logger

_log = get_logger(__name__)


@dataclass
class ClusterRunStats:
    products_embedded: int
    n_clusters: int
    algorithm: str
    themes_named: int


def _pick_representatives(
    vectors: np.ndarray, labels: np.ndarray, cluster_label: int, k: int = 9
) -> list[int]:
    """Return indices of k items closest to the cluster centroid."""
    member_idx = np.where(labels == cluster_label)[0]
    if len(member_idx) <= k:
        return [int(i) for i in member_idx.tolist()]
    member_vecs = vectors[member_idx]
    centroid = member_vecs.mean(axis=0)
    centroid /= np.linalg.norm(centroid) + 1e-12
    sims = member_vecs @ centroid
    top = member_idx[np.argsort(-sims)[:k]]
    return [int(i) for i in top.tolist()]


def run_clustering(
    *,
    target_clusters: int = 100,
    do_naming: bool = True,
    naming_samples: int = 9,
    force_reembed: bool = False,
) -> ClusterRunStats:
    embed_stats = embed_all_pending(force=force_reembed)
    product_ids, vectors = load_all_embeddings()
    if not product_ids:
        _log.warning("cluster.no_embeddings")
        return ClusterRunStats(embed_stats.embedded, 0, "none", 0)

    result = cluster_embeddings(product_ids, vectors, target_clusters=target_clusters)
    unique_labels = sorted(set(result.labels.tolist()) - {-1})

    data_root = settings.data_dir
    themes_named = 0

    with session_scope() as session:
        existing_paths = {
            pid: path
            for pid, path in session.execute(
                select(ScrapedProduct.id, ScrapedProduct.image_path)
            ).all()
        }
        session.execute(delete(ThemeAssignment))
        session.execute(delete(Theme))
        session.flush()

        for label in unique_labels:
            theme_id = str(uuid7())
            rep_indices = _pick_representatives(vectors, result.labels, label, k=naming_samples)
            rep_paths: list[Path] = []
            for idx in rep_indices:
                pid = product_ids[idx]
                rel = existing_paths.get(pid)
                if rel:
                    rep_paths.append(data_root / rel)

            if do_naming and rep_paths:
                meta = name_cluster(int(label), rep_paths)
                if meta.confidence > 0:
                    themes_named += 1
            else:
                from pod.clustering.theme_naming import _fallback

                meta = _fallback(int(label))

            session.add(
                Theme(
                    id=theme_id,
                    cluster_label=int(label),
                    name=meta.name,
                    description=meta.description,
                    bucket=meta.bucket,
                    reviewed=False,
                    created_at=utcnow(),
                )
            )

            # Assign all members to this theme; flag representatives.
            member_mask = result.labels == label
            rep_set = set(rep_indices[:3])  # top 3 are operator's initial representative picks
            for idx_in_all in np.where(member_mask)[0]:
                session.add(
                    ThemeAssignment(
                        product_id=product_ids[int(idx_in_all)],
                        theme_id=theme_id,
                        is_representative=int(idx_in_all) in rep_set,
                    )
                )

    return ClusterRunStats(
        products_embedded=embed_stats.embedded,
        n_clusters=result.n_clusters,
        algorithm=result.algorithm,
        themes_named=themes_named,
    )
