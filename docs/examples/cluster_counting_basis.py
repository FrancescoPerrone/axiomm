"""Cluster-aggregation counting basis: detection on summed photons, net_sigma on the reported basis.

Runnable demonstration of the QI01/QI02 repair through the installed public API. It shows, for an
aggregated cluster spectrum, that:

  * detection is graded on the RAW SUMMED photons over the valid pixels (Poisson), so the detection
    significance grows as sqrt(M) when M independent pixels are aggregated — a weak line below
    detection in one pixel becomes detected once enough pixels are summed;
  * the reported intensity's ``net_sigma`` is the 1-sigma of the (normalised / corrected-mean)
    ``net`` on its OWN basis, so a sum and a correctly-represented mean of the SAME photons give a
    consistent area and consistent counting significance after unit conversion;
  * for unequal known per-pixel correction factors a_r the variance is ``Sum_r a_r^2 X_r / M^2``;
  * a deterministic change of intensity units leaves the significance (a ratio) invariant;
  * an absent line is NOT falsely detected as sensitivity rises (specificity preserved);
  * a corrected per-cluster result traces from a map payload through the saved peaks JSON, where
    ``detection`` (summed-photon grade), ``detection_significance`` (raw-count evidence) and
    ``net_sigma`` (reported-intensity 1-sigma) are stored distinctly.

Run:  python docs/examples/cluster_counting_basis.py
"""
from __future__ import annotations

import math
import tempfile

import numpy as np

from axiomm.analysis.clustering import ClusteringResult, compute_cluster_counting_basis
from axiomm.analysis.clustering.models import ClusterMeanSpectra
from axiomm.analysis.peaks import LocalFitMeasurer, measure_peaks
from axiomm.analysis.peaks.io import read_peaks, write_peaks
from axiomm.io.converters.models import AxiommSignalPayload, AxisSpec

NCH, GAIN = 512, 0.02
NOISE, FANO, EPS = 0.05, 0.114, 3.85e-3
LINE = 4.509            # a single "weak" line (Ti Ka energy); energies are just positions here


class _Ax:
    def __init__(self):
        self.size, self.scale, self.offset, self.units = NCH, GAIN, 0.0, "keV"


def _sigma(e):
    return math.sqrt(NOISE ** 2 + FANO * EPS * e)


def _per_pixel_expectation(peak_area_per_pixel, bg_per_channel, *, line=LINE):
    e = GAIN * np.arange(NCH)
    y = bg_per_channel * np.ones(NCH)
    if peak_area_per_pixel > 0:
        s = _sigma(line)
        y = y + peak_area_per_pixel * np.exp(-0.5 * ((e - line) / s) ** 2) / (s * math.sqrt(2 * math.pi)) * GAIN
    return y


def _clustering_one_cluster(n_pixels):
    """A trivial 1-cluster labelling of a 1 x n_pixels navigation grid."""
    labels = np.zeros(n_pixels, dtype=int)
    return ClusteringResult(labels=labels, label_map=labels.reshape(1, n_pixels),
                            cluster_ids=np.array([0]), n_clusters=1)


def _payload(cube):
    axes = (AxisSpec("x", "navigation", cube.shape[0], index_in_array=0),
            AxisSpec("y", "navigation", cube.shape[1], index_in_array=1),
            AxisSpec("Energy", "signal", cube.shape[2], index_in_array=2))
    return AxiommSignalPayload(data=cube, axes=axes, signal_kind="signal1d")


def _measure_sum_and_mean(raw_pixels, *, correction_factors=None, valid_mask=None):
    """Return (sum_measurement, mean_measurement) for one cluster of raw pixels.

    sum  : detection + significance on the summed photons (Poisson).
    mean : reported corrected mean with net_sigma on the Sum_r a_r^2 X_r / M^2 basis.
    """
    M = raw_pixels.shape[0]
    cube = raw_pixels.reshape(1, M, NCH)
    clustering = _clustering_one_cluster(M)
    basis = compute_cluster_counting_basis(clustering, _payload(cube),
                                           valid_mask=valid_mask, correction_factors=correction_factors)
    a = np.ones(M) if correction_factors is None else np.asarray(correction_factors, float)
    vmask = np.ones(M, bool) if valid_mask is None else np.asarray(valid_mask, bool)
    Mv = int(vmask.sum())
    reported_mean = (a[vmask, None] * raw_pixels[vmask]).sum(axis=0) / Mv   # Sum_r a_r X_r / M
    sum_means = ClusterMeanSpectra(means=basis.photon_sums, pixel_counts=basis.pixel_counts,
                                   cluster_ids=basis.cluster_ids, n_clusters=1)
    mean_means = ClusterMeanSpectra(means=reported_mean[None, :], pixel_counts=np.array([Mv]),
                                    cluster_ids=np.array([0]), n_clusters=1)
    sm = measure_peaks(sum_means, _Ax(), lines={"L": LINE},
                       measurer=LocalFitMeasurer())[0].measurements[0]
    mm = measure_peaks(mean_means, _Ax(), lines={"L": LINE}, measurer=LocalFitMeasurer(),
                       channel_variance=basis.counting_variance)[0].measurements[0]
    return sm, mm, basis


def main():
    rng = np.random.default_rng(20261213)
    lam = _per_pixel_expectation(peak_area_per_pixel=3.0, bg_per_channel=0.5)

    print("== QI01/QI02 cluster counting basis ==\n")

    # (1) audited M=100 case: sum vs correctly-represented mean of the SAME photons -------------
    M = 100
    pix = rng.poisson(np.broadcast_to(lam, (M, NCH))).astype(float)
    sm, mm, _ = _measure_sum_and_mean(pix)
    sig_sum = sm.net / sm.net_sigma
    sig_mean = mm.net / mm.net_sigma
    print(f"(1) M={M}: sum net={sm.net:.1f} sigma={sm.net_sigma:.2f} significance={sig_sum:.2f} "
          f"detection={sm.detection}")
    print(f"        mean*M net={mm.net*M:.1f} (≈ sum net)  mean significance={sig_mean:.2f} "
          f"(≈ sum significance)")
    assert abs(mm.net * M - sm.net) / sm.net < 0.02
    assert abs(sig_mean - sig_sum) / sig_sum < 0.02
    print("     -> same photons: consistent area and counting significance after unit conversion.\n")

    # (2) significance grows as sqrt(M) -------------------------------------------------------
    print("(2) detection significance vs M (fixed per-pixel expectation):")
    for m in (1, 4, 16, 64, 256):
        p = rng.poisson(np.broadcast_to(lam, (m, NCH))).astype(float)
        s, _mm, _ = _measure_sum_and_mean(p)
        print(f"     M={m:4d}  sqrt(M)={math.sqrt(m):5.1f}  summed-photon significance={s.net/s.net_sigma:5.2f}")
    print("     -> grows ~ sqrt(M): the aggregation's counting information is now reflected.\n")

    # (3) M=1 edge: sum and mean are the same spectrum; net is identical ------------------------
    p1 = rng.poisson(lam).astype(float)[None, :]
    s1, m1, _ = _measure_sum_and_mean(p1)
    print(f"(3) M=1: sum net={s1.net:.2f}; mean net={m1.net:.2f} (identical area). Significance differs "
          f"only by the Poisson convention (detection uses model variance {s1.net/s1.net_sigma:.2f}; "
          f"reported uses observed-count variance {m1.net/m1.net_sigma:.2f}).")
    assert abs(s1.net - m1.net) < 1e-6
    print()

    # (4) masked pixels ------------------------------------------------------------------------
    pix2 = rng.poisson(np.broadcast_to(lam, (20, NCH))).astype(float)
    mask = np.ones(20, bool)
    mask[::4] = False                                # drop 5 pixels
    sM, _mM, _basisM = _measure_sum_and_mean(pix2, valid_mask=mask)
    print(f"(4) masked: {int(mask.sum())}/20 pixels valid; summed-photon detection={sM.detection}, "
          f"significance={sM.net/sM.net_sigma:.2f} (excluded pixels contribute nothing).\n")

    # (5) unequal per-pixel correction factors: variance uses Sum a_r^2 X_r / M^2 --------------
    pix3 = rng.poisson(np.broadcast_to(lam, (30, NCH))).astype(float)
    a = rng.uniform(0.5, 1.5, size=30)
    _s3, m3, basis3 = _measure_sum_and_mean(pix3, correction_factors=a)
    print(f"(5) unequal divisors: correction_factors_uniform={basis3.correction_factors_uniform}; "
          f"reported net_sigma={m3.net_sigma:.3f} on the Sum_r a_r^2 X_r / M^2 basis "
          f"(net_sigma/net={m3.net_sigma/m3.net:.4f}).\n")

    # (6) deterministic unit change leaves significance invariant -------------------------------
    pixu = rng.poisson(np.broadcast_to(lam, (50, NCH))).astype(float)
    su, _mu, _ = _measure_sum_and_mean(pixu)
    _su2, mu2, _ = _measure_sum_and_mean(pixu, correction_factors=np.full(50, 1000.0))   # x1000 units
    print(f"(6) x1000 unit change: significance {su.net/su.net_sigma:.2f} (base) vs "
          f"{mu2.net/mu2.net_sigma:.2f} (rescaled mean) — invariant; net scales, net_sigma scales with it.\n")

    # (7) weak-line status change with M (sensitivity) and absent-line specificity --------------
    weak = _per_pixel_expectation(peak_area_per_pixel=2.0, bg_per_channel=0.5)
    absent = _per_pixel_expectation(peak_area_per_pixel=0.0, bg_per_channel=0.5)
    def detect_rate(expectation, m, trials=60):
        hits = 0
        for _ in range(trials):
            p = rng.poisson(np.broadcast_to(expectation, (m, NCH))).astype(float)
            s, _mm, _ = _measure_sum_and_mean(p)
            hits += (s.detection == "detected")
        return hits / trials
    print("(7) weak line (sensitivity) and absent line (specificity) detection rate vs M:")
    for m in (1, 100):
        print(f"     M={m:4d}  weak-line detected={detect_rate(weak, m):.2f}  "
              f"absent-line false-detection={detect_rate(absent, m):.3f}")
    print("     -> a weak line crosses into 'detected' as M grows, while the absent line stays near 0.\n")

    # (8) map -> saved peaks JSON: the three quantities are stored distinctly -------------------
    M = 64
    cube = rng.poisson(np.broadcast_to(lam, (1, M, NCH))).astype(float)
    clustering = _clustering_one_cluster(M)
    basis = compute_cluster_counting_basis(clustering, _payload(cube))
    reported = ClusterMeanSpectra(means=cube.reshape(M, NCH).mean(axis=0)[None, :],
                                  pixel_counts=np.array([M]), cluster_ids=np.array([0]), n_clusters=1)
    peaks = measure_peaks(reported, _Ax(), lines={"L": LINE}, measurer=LocalFitMeasurer(),
                          channel_variance=basis.counting_variance)
    sum_means = ClusterMeanSpectra(means=basis.photon_sums, pixel_counts=basis.pixel_counts,
                                   cluster_ids=basis.cluster_ids, n_clusters=1)
    sum_graded = measure_peaks(sum_means, _Ax(), lines={"L": LINE}, measurer=LocalFitMeasurer())
    import dataclasses
    sg = sum_graded[0].measurements[0]
    m = peaks[0].measurements[0]
    graded = dataclasses.replace(m, detection=sg.detection,
                                 detection_significance=sg.net / sg.net_sigma)
    pset = dataclasses.replace(peaks[0], measurements=(graded,))
    with tempfile.TemporaryDirectory() as d:
        write_peaks(pset, d, "cluster0", overwrite=True)
        back = read_peaks(d, "cluster0").measurements[0]
    print("(8) map -> saved peaks JSON (round-tripped):")
    print(f"     net (reported intensity)      = {back.net:.3f}")
    print(f"     net_sigma (reported 1-sigma)   = {back.net_sigma:.3f}  (counting lower bound on net)")
    print(f"     detection (summed photons)     = {back.detection}")
    print(f"     detection_significance (raw)   = {back.detection_significance:.2f}  (raw-count evidence)")
    print("\nWhat a user can safely infer from the displayed uncertainty:")
    print("  net_sigma is an ESTIMATED COUNTING standard uncertainty of the reported intensity — a")
    print("  LOWER BOUND (random scatter only; excludes line-shape/background/calibration and the")
    print("  monitor-factor uncertainty). Detection reflects the full sqrt(M) counting evidence of the")
    print("  aggregated pixels, reported separately as detection_significance.")


if __name__ == "__main__":
    main()
