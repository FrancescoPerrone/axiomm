"""QI01/QI02 counting-basis repair, exercised end-to-end through the public ``Pipeline.run``.

These regressions pin the contract that the reported net's *counting standard uncertainty*
(``net_sigma``) follows the transformation actually applied to the reported intensity:

* with normalisation OFF the reported net is the raw cluster mean, so changing only the monitor
  divisor metadata must not move ``net`` or ``net_sigma`` (the divisor was never applied);
* with normalisation ON the per-channel corrected-mean counting variance is
  ``Sum_r a_r^2 X_r / M^2`` and propagates into ``net_sigma``;
* detection is graded on the summed photons (separate ``detection_significance``), and the peak
  set round-trips through the public peaks-io.

Cluster membership and valid pixels are held fixed (a single cluster over identical raw pixels)
so a change in segmentation cannot confound the uncertainty comparison.
"""

from __future__ import annotations

import numpy as np
import pytest

from axiomm.analysis.clustering import compute_cluster_counting_basis
from axiomm.analysis.mineralogy.reference import (
    ElementRef,
    MineralEndmember,
    MineralogyReference,
)
from axiomm.analysis.peaks import LocalFitConfig, LocalFitMeasurer, measure_peaks
from axiomm.analysis.peaks.io import read_peaks, write_peaks
from axiomm.analysis.quant import CompositionRules
from axiomm.io.converters.models import AxiommSignalPayload, AxisSpec
from axiomm.pipeline import Pipeline

NE = 400
SCALE = 0.02


def _cube(seed=0, counts=800.0, ny=10, nx=10):
    """Identical raw (y,x,E) photon cube every call for a fixed seed: Si+Ca+Mg lines, flat bg."""
    rng = np.random.default_rng(seed)
    e = np.arange(NE) * SCALE
    cube = np.full((ny, nx, NE), 3.0)
    for cen, amp in [(1.740, 300), (3.690, 220), (1.254, 160)]:   # Si, Ca, Mg
        cube += amp * counts / 300.0 * np.exp(-((e - cen) ** 2) / (2 * 0.05 ** 2))
    return rng.poisson(np.clip(cube, 0, None)).astype(float), ny, nx


def _payload(cube, norm):
    ny, nx, ne = cube.shape
    axes = (
        AxisSpec("y", "navigation", ny, index_in_array=0),
        AxisSpec("x", "navigation", nx, index_in_array=1),
        AxisSpec("Energy", "signal", ne, units="keV", scale=SCALE, offset=0.0, index_in_array=2),
    )
    return AxiommSignalPayload(data=cube, axes=axes, signal_kind="signal1d",
                               intensity_norm=np.asarray(norm, dtype=float))


def _reference():
    els = {
        "O": ElementRef("O", 0.525, 15.999, 8, None, "Ka"),
        "Mg": ElementRef("Mg", 1.254, 24.305, 12, ("MgO", 1, 1), "Ka"),
        "Si": ElementRef("Si", 1.740, 28.085, 14, ("SiO2", 1, 2), "Ka"),
        "Ca": ElementRef("Ca", 3.690, 40.078, 20, ("CaO", 1, 1), "Ka"),
    }
    minerals = (
        MineralEndmember("Forsterite", "olivine", {"Mg": 2, "Si": 1, "O": 4}, None, "i",
                         basis="atom_counts"),
        MineralEndmember("Diopside", "pyroxene", {"Ca": 1, "Mg": 1, "Si": 2, "O": 6}, None, "i",
                         basis="atom_counts"),
    )
    return MineralogyReference(
        name="qi_cb_ref", version="1", elements=els, minerals=minerals,
        structural_exclude=frozenset({"O"}),
        family_display={"olivine": "Ol", "pyroxene": "Px"})


def _rules():
    # matrix_corrected + local_fit is the path that builds the counting basis and threads the
    # corrected-mean variance into the reported fit.
    return CompositionRules(kfactor_mode="matrix_corrected", reference_element="Si")


def _run(norm, *, normalize, seed=0):
    cube, _ny, _nx = _cube(seed=seed)
    payload = _payload(cube, norm)
    r = Pipeline(groups=1, components=3, seed=0, reference=_reference(),
                 beam_energy_kev=15.0, reference_element="Si",
                 composition_rules=_rules(), normalize=normalize).run(payload)
    return r, cube, payload


def _si(pset):
    return next(m for m in pset.measurements if m.label == "Si")


# --- normalisation OFF: the reported uncertainty ignores an unapplied divisor ------------------

def test_normalize_off_net_sigma_invariant_to_divisor():
    pytest.importorskip("sklearn")
    pytest.importorskip("xraylib")
    ny = nx = 10
    norm_a = np.linspace(0.5, 2.0, ny * nx).reshape(ny, nx)
    norm_b = (norm_a[::-1, ::-1] * 3.7)                       # wildly different divisor, same raw pixels
    ra, _c, _p = _run(norm_a, normalize=False)
    rb, _c2, _p2 = _run(norm_b, normalize=False)
    a, b = _si(ra.peaks[0]), _si(rb.peaks[0])
    # The divisor was never applied (normalize=False) -> raw cluster mean -> a_r = 1 uniformly.
    assert a.net == pytest.approx(b.net, rel=0, abs=0)
    assert a.net_sigma is not None and b.net_sigma is not None
    assert a.net_sigma == pytest.approx(b.net_sigma, rel=0, abs=0)


# --- normalisation ON: corrected-mean variance = Sum a_r^2 X_r / M^2 and it drives net_sigma ---

def test_normalize_on_variance_hand_calc_and_propagation():
    pytest.importorskip("sklearn")
    pytest.importorskip("xraylib")
    ny = nx = 10
    norm = np.linspace(0.6, 1.9, ny * nx).reshape(ny, nx)
    r, cube, payload = _run(norm, normalize=True)

    # a_r is the factor the normalisation applied to the reported mean: a_r = median(norm)/norm_r.
    median = float(np.nanmedian(norm))
    a = (median / norm).reshape(-1)

    cb = compute_cluster_counting_basis(r.clustering, payload, correction_factors=a)
    assert cb.counting_variance.shape[0] == 1                 # single fixed cluster

    # Hand calculation of the per-channel corrected-mean counting variance at the Si peak channel.
    flat = cube.reshape(ny * nx, NE)
    M = ny * nx
    si_ch = round(1.740 / SCALE)
    hand = float(np.sum(a ** 2 * flat[:, si_ch]) / (M * M))
    assert cb.counting_variance[0, si_ch] == pytest.approx(hand, rel=1e-9)

    # That same variance, forwarded to the measurer, reproduces the net_sigma the pipeline reported.
    rules = _rules()
    measurer = LocalFitMeasurer(LocalFitConfig(
        noise_kev=rules.resolution_noise_kev, fano=rules.resolution_fano,
        window_sigma=rules.peak_fit_window_sigma, detection_z=rules.detection_z))
    axis = next(ax for ax in payload.axes if ax.role == "signal")
    recomputed = measure_peaks(r.cluster_means, axis, _reference(), measurer=measurer,
                               channel_variance=cb.counting_variance)
    assert _si(recomputed[0]).net_sigma == pytest.approx(_si(r.peaks[0]).net_sigma, rel=1e-9)


# --- separate summed-photon detection evidence -------------------------------------------------

def test_detection_graded_on_summed_photons():
    pytest.importorskip("sklearn")
    pytest.importorskip("xraylib")
    ny = nx = 10
    norm = np.linspace(0.6, 1.9, ny * nx).reshape(ny, nx)
    r, _cube, _payload = _run(norm, normalize=True)
    si = _si(r.peaks[0])
    assert si.detection == "detected"
    assert si.detection_significance is not None
    # The summed-photon evidence (sqrt(M) stronger) is kept distinct from the reported net_sigma
    # and is larger than the reported net's own significance.
    assert si.detection_significance > (si.net / si.net_sigma)


# --- public peaks-io round trip preserves the new fields ---------------------------------------

def test_peaks_roundtrip_preserves_uncertainty_and_detection(tmp_path):
    pytest.importorskip("sklearn")
    pytest.importorskip("xraylib")
    ny = nx = 10
    norm = np.linspace(0.6, 1.9, ny * nx).reshape(ny, nx)
    r, _cube, _payload = _run(norm, normalize=True)
    pset = r.peaks[0]
    write_peaks(pset, tmp_path, "qi_cb")
    back = read_peaks(tmp_path, "qi_cb")
    for m0, m1 in zip(pset.measurements, back.measurements, strict=True):
        assert m1.label == m0.label
        assert m1.net == pytest.approx(m0.net)
        assert (m1.net_sigma is None and m0.net_sigma is None) or \
            m1.net_sigma == pytest.approx(m0.net_sigma)
        assert m1.detection == m0.detection
        assert (m1.detection_significance is None and m0.detection_significance is None) or \
            m1.detection_significance == pytest.approx(m0.detection_significance)
