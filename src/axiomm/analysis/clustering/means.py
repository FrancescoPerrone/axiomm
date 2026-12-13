"""Per-cluster mean spectra — a separate aggregation over the source signal.

This is intentionally *not* part of the clusterer: the clusterer never
depends on the source signal. Means are aligned row-for-row to the
clustering's ``cluster_ids`` so the relationship survives serialization.
"""

from __future__ import annotations

import numpy as np

from axiomm.analysis.clustering.models import (
    ClusterCountingBasis,
    ClusteringResult,
    ClusterMeanSpectra,
)
from axiomm.analysis.errors import PayloadValidationError
from axiomm.analysis.models import AnalysisProvenance, Diagnostic
from axiomm.analysis.reshape import pixels_by_channels


def compute_cluster_means(result: ClusteringResult, source, *, valid_mask=None) -> ClusterMeanSpectra:
    """Average ``source`` spectra by ``result`` label, aligned to cluster_ids.

    ``valid_mask`` is an optional per-pixel boolean (navigation-shaped or flat): pixels
    that are ``False`` are **excluded** from every cluster's mean, count and
    heterogeneity. It lets the cross-map normalization keep an invalid-divisor pixel out
    of the composition without writing ``NaN`` into the cube (which the strict reshape
    validation rejects). ``None`` (the default) keeps all pixels — finite data is unaffected.
    """
    flat = pixels_by_channels(source)
    labels = np.asarray(result.labels)
    if flat.n_pixels != labels.size:
        raise PayloadValidationError(
            f"source has {flat.n_pixels} pixels but the clustering labelled "
            f"{labels.size}."
        )
    if valid_mask is None:
        vmask = np.ones(labels.size, dtype=bool)
    else:
        vmask = np.asarray(valid_mask, dtype=bool).reshape(-1)
        if vmask.size != labels.size:
            raise PayloadValidationError(
                f"valid_mask has {vmask.size} pixels but the clustering labelled {labels.size}.")

    X = flat.matrix
    cluster_ids = np.asarray(result.cluster_ids)
    means = np.full((cluster_ids.size, flat.n_channels), np.nan, dtype=float)
    counts = np.zeros(cluster_ids.size, dtype=int)
    cluster_masks = []
    diagnostics: list[Diagnostic] = []

    for i, cid in enumerate(cluster_ids):
        mask = (labels == cid) & vmask       # valid members of this cluster
        cluster_masks.append(mask)
        count = int(mask.sum())
        counts[i] = count
        if count == 0:
            diagnostics.append(
                Diagnostic(
                    "warning",
                    "empty_cluster",
                    f"Cluster {int(cid)} has no pixels; its mean spectrum is NaN.",
                )
            )
            continue
        means[i] = X[mask].mean(axis=0)

    heterogeneity = np.full(cluster_ids.size, np.nan, dtype=float)
    total_counts = np.zeros(cluster_ids.size, dtype=float)
    # Heterogeneity = median cosine distance of member spectra to the mean.
    # KNOWN LIMITATIONS (deferred, see docs/user/analysis.md): the median is
    # insensitive to a minority (<50%) mixed population, and cosine distance
    # confounds genuine compositional mixing with Poisson counting noise at
    # low counts. Choosing an upper-quantile / fraction-exceeding metric and
    # a noise model is a scientific design decision pending count-controlled
    # validation. What is fixed here: a zero-norm member (a blank pixel)
    # carries no directional information and must NOT be scored as distance 0
    # (identical to the mean); it is excluded, and a degenerate all-zero mean
    # yields an undefined (NaN) heterogeneity rather than a false 0.
    for i, cid in enumerate(cluster_ids):
        total_counts[i] = float(means[i].sum())
        if counts[i] == 0:
            continue
        member = X[cluster_masks[i]]        # valid members only (honours valid_mask)
        mean_i = means[i]
        mean_norm = float(np.linalg.norm(mean_i))
        row_norms = np.linalg.norm(member, axis=1)
        valid = row_norms > 0
        n_blank = int((~valid).sum())
        if mean_norm == 0.0 or not valid.any():
            heterogeneity[i] = np.nan
            diagnostics.append(
                Diagnostic(
                    "warning",
                    "heterogeneity_undefined",
                    f"Cluster {int(cid)}: mean or all members have zero norm; "
                    "heterogeneity is undefined (NaN).",
                )
            )
            continue
        if n_blank:
            diagnostics.append(
                Diagnostic(
                    "info",
                    "blank_members_excluded",
                    f"Cluster {int(cid)}: {n_blank} zero-norm member spectra "
                    "excluded from the heterogeneity estimate.",
                )
            )
        mv = member[valid]
        denom = row_norms[valid] * mean_norm
        cos = (mv @ mean_i) / denom
        distances = 1.0 - cos
        # A cosine distance must lie in [0, 2]. Small floating-point excursions
        # past the ends are clamped; anything beyond tolerance signals corrupt
        # input (e.g. non-finite spectra that slipped a norm check) and makes
        # the estimate undefined rather than silently out-of-range (finding 4).
        tol = 1e-9
        if not np.all(np.isfinite(distances)) or float(distances.min()) < -tol \
                or float(distances.max()) > 2.0 + tol:
            heterogeneity[i] = np.nan
            diagnostics.append(
                Diagnostic(
                    "warning",
                    "heterogeneity_undefined",
                    f"Cluster {int(cid)}: cosine distance outside the admissible "
                    "[0, 2] interval; heterogeneity is undefined (NaN).",
                )
            )
            continue
        distances = np.clip(distances, 0.0, 2.0)
        heterogeneity[i] = float(np.median(distances))

    src_backend = result.provenance.backend if result.provenance else "unknown"
    provenance = AnalysisProvenance(
        tool="clustering",
        backend=src_backend,
        params={"aggregation": "cluster_means", "n_clusters": int(result.n_clusters)},
    )
    return ClusterMeanSpectra(
        means=means,
        pixel_counts=counts,
        cluster_ids=cluster_ids.copy(),
        n_clusters=int(result.n_clusters),
        heterogeneity=heterogeneity,
        total_counts=total_counts,
        provenance=provenance,
        diagnostics=diagnostics,
    )


def compute_cluster_counting_basis(result: ClusteringResult, raw_source, *, valid_mask=None,
                                   correction_factors=None) -> ClusterCountingBasis:
    """Per-cluster raw-counting evidence: summed photons and the reported-intensity counting variance.

    ``raw_source`` is the RAW-count cube/signal (pre-normalisation). ``valid_mask`` (per-pixel bool,
    nav-shaped or flat) excludes pixels exactly as :func:`compute_cluster_means` does.
    ``correction_factors`` is the per-pixel known factor ``a_r`` applied to form the reported intensity
    (e.g. ``median/divisor`` from the monitor normalisation); ``None`` means uniform ``a_r = 1`` (the
    raw cluster mean). For each cluster of M valid pixels this returns ``photon_sums = Sum_r X_r`` and
    ``counting_variance = Sum_r a_r^2 X_r / M^2`` per channel — the variance of ``Sum_r a_r X_r / M``.
    """
    flat = pixels_by_channels(raw_source)
    labels = np.asarray(result.labels)
    if flat.n_pixels != labels.size:
        raise PayloadValidationError(
            f"raw_source has {flat.n_pixels} pixels but the clustering labelled {labels.size}.")
    if valid_mask is None:
        vmask = np.ones(labels.size, dtype=bool)
    else:
        vmask = np.asarray(valid_mask, dtype=bool).reshape(-1)
        if vmask.size != labels.size:
            raise PayloadValidationError(
                f"valid_mask has {vmask.size} pixels but the clustering labelled {labels.size}.")
    if correction_factors is None:
        a = np.ones(labels.size, dtype=float)
        uniform = True
    else:
        a = np.asarray(correction_factors, dtype=float).reshape(-1)
        if a.size != labels.size:
            raise PayloadValidationError(
                f"correction_factors has {a.size} values but the clustering labelled {labels.size}.")
        if not np.all(np.isfinite(a)) or np.any(a < 0):
            raise PayloadValidationError("correction_factors must be finite and non-negative.")
        uniform = bool(np.allclose(a, a[vmask][0] if vmask.any() else 1.0))

    X = flat.matrix
    cluster_ids = np.asarray(result.cluster_ids)
    photon_sums = np.zeros((cluster_ids.size, flat.n_channels), dtype=float)
    counting_variance = np.full((cluster_ids.size, flat.n_channels), np.nan, dtype=float)
    counts = np.zeros(cluster_ids.size, dtype=int)
    diagnostics: list[Diagnostic] = []
    for i, cid in enumerate(cluster_ids):
        mask = (labels == cid) & vmask
        M = int(mask.sum())
        counts[i] = M
        if M == 0:
            diagnostics.append(Diagnostic(
                "warning", "empty_cluster",
                f"Cluster {int(cid)} has no valid pixels; counting basis is NaN."))
            continue
        Xc = X[mask]
        ac = a[mask]
        photon_sums[i] = Xc.sum(axis=0)
        counting_variance[i] = (ac[:, None] ** 2 * Xc).sum(axis=0) / (M * M)

    src_backend = result.provenance.backend if result.provenance else "unknown"
    provenance = AnalysisProvenance(
        tool="clustering", backend=src_backend,
        params={"aggregation": "cluster_counting_basis", "n_clusters": int(result.n_clusters),
                "correction_factors": "uniform" if uniform else "per_pixel",
                "basis": "photon_sum (detection, Poisson) + Sum_r a_r^2 X_r / M^2 "
                         "(reported-intensity counting variance); excludes correction-factor "
                         "uncertainty"})
    return ClusterCountingBasis(
        photon_sums=photon_sums, counting_variance=counting_variance, pixel_counts=counts,
        cluster_ids=cluster_ids.copy(), n_clusters=int(result.n_clusters),
        correction_factors_uniform=uniform, provenance=provenance, diagnostics=diagnostics)


__all__ = ["compute_cluster_counting_basis", "compute_cluster_means"]
