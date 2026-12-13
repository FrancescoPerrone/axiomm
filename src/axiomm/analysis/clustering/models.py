"""Clustering result payloads.

Both carry ``provenance``/``diagnostics`` by composition (not by
inheriting a metadata base). Everything aligns to an explicit
``cluster_ids`` ordering so labels are treated as identifiers, not a
contiguous 0..k-1 range (HDBSCAN-noise safe).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np

from axiomm.analysis.models import AnalysisProvenance, Diagnostic


@dataclass
class ClusteringResult:
    """Labels for each pixel plus their navigation-shaped map.

    ``masks`` is a computed property (single source of truth =
    ``label_map`` + ``cluster_ids``), so it is never serialized
    redundantly and cannot drift. There is deliberately no ``means``
    field — mean spectra are produced separately by
    :func:`axiomm.analysis.clustering.means.compute_cluster_means`.
    """

    labels: np.ndarray
    label_map: np.ndarray
    cluster_ids: np.ndarray
    n_clusters: int
    provenance: AnalysisProvenance | None = None
    diagnostics: list[Diagnostic] = field(default_factory=list)

    @property
    def masks(self) -> np.ndarray:
        """Boolean masks ``(n_clusters, *nav_shape)`` aligned to ``cluster_ids``."""
        return np.stack(
            [self.label_map == cid for cid in self.cluster_ids], axis=0
        )


@dataclass
class ClusterMeanSpectra:
    """Per-cluster mean spectra, aligned row-for-row to ``cluster_ids``."""

    means: np.ndarray
    pixel_counts: np.ndarray
    cluster_ids: np.ndarray
    n_clusters: int
    heterogeneity: np.ndarray | None = None   # per cluster; median cosine distance to mean
    total_counts: np.ndarray | None = None    # per cluster; mean-spectrum total counts
    provenance: AnalysisProvenance | None = None
    diagnostics: list[Diagnostic] = field(default_factory=list)


@dataclass
class ClusterCountingBasis:
    """Per-cluster RAW-counting evidence, aligned row-for-row to ``cluster_ids``.

    Separate from :class:`ClusterMeanSpectra` (which holds the intensity used for composition). This
    carries what the counting statistics actually support:

    * ``photon_sums`` — ``Sum_r X_r`` over the valid cluster pixels (raw summed photons). Poisson
      variance equals the value, so detection graded on this uses the full ``sqrt(M)`` counting
      information of the aggregated pixels.
    * ``counting_variance`` — the per-channel variance of the REPORTED aggregated intensity
      ``Sum_r a_r X_r / M`` on its own basis: ``Sum_r a_r^2 lambda_r / M^2`` (estimated with
      ``lambda_r = X_r``). With uniform ``a_r`` this is the raw-mean variance; with unequal known
      pixel correction factors it is the corrected-mean variance. It does NOT include any uncertainty
      of the correction factors ``a_r`` themselves (those are treated as known) — kept identifiable
      and excluded, not folded in silently.
    """

    photon_sums: np.ndarray
    counting_variance: np.ndarray
    pixel_counts: np.ndarray
    cluster_ids: np.ndarray
    n_clusters: int
    correction_factors_uniform: bool = True
    provenance: AnalysisProvenance | None = None
    diagnostics: list[Diagnostic] = field(default_factory=list)


__all__ = ["ClusterCountingBasis", "ClusterMeanSpectra", "ClusteringResult"]
