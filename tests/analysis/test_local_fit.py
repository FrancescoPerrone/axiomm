"""Tests for the constrained local-fit peak backend (opt-in; corrected-composition path).

The key property: a fixed energy window captures an energy-dependent FRACTION of each line
(detector resolution grows with energy), biasing the ratio of lines at different energies; the
local fit removes that bias. These tests pin the bias removal, coherence, config, and wiring.
"""
from __future__ import annotations

import math

import numpy as np
import pytest

from axiomm.analysis.errors import PayloadValidationError
from axiomm.analysis.peaks import (
    LocalFitConfig,
    LocalFitMeasurer,
    NetIntensityMeasurer,
    get_peak_measurer,
)

NOISE, FANO, EPS = 0.05, 0.114, 3.85e-3


class _Ax:
    def __init__(self, n, scale, offset, units="keV"):
        self.size, self.scale, self.offset, self.units = n, scale, offset, units


def _sigma(e):
    return math.sqrt(NOISE ** 2 + FANO * EPS * e)


def _two_line_spectrum(a_si=4000.0, a_fe=120000.0, gain=0.01, nch=1000):
    """A low-energy Si line and a high-energy Fe line with KNOWN integrated areas."""
    e = gain * np.arange(nch)
    y = 2.0 * np.ones(nch)
    for cen, area in ((1.740, a_si), (6.404, a_fe)):
        s = _sigma(cen)
        y = y + area * np.exp(-0.5 * ((e - cen) / s) ** 2) / (s * math.sqrt(2 * math.pi)) * gain
    rng = np.random.default_rng(3)
    return rng.poisson(y).astype(float), e, gain


def test_local_fit_removes_fixed_window_energy_fraction_bias():
    y, _e, gain = _two_line_spectrum()
    lines = {"Si": 1.740, "Fe": 6.404}
    ax = _Ax(y.size, gain, 0.0)
    truth_ratio = 4000.0 / 120000.0

    net = {m.label: m.net for m in NetIntensityMeasurer().measure(y, ax, lines).measurements}
    lf = {m.label: m.net for m in LocalFitMeasurer().measure(y, ax, lines).measurements}
    net_ratio = net["Si"] / net["Fe"]
    lf_ratio = lf["Si"] / lf["Fe"]
    # the fixed window inflates Si/Fe substantially; the local fit recovers truth within ~8%
    assert net_ratio > truth_ratio * 1.15                       # biased high
    assert abs(lf_ratio - truth_ratio) / truth_ratio < 0.08     # unbiased


def test_local_fit_net_not_exceeding_gross():
    y, _e, gain = _two_line_spectrum()
    for m in LocalFitMeasurer().measure(y, _Ax(y.size, gain, 0.0), {"Si": 1.740, "Fe": 6.404}).measurements:
        assert 0.0 <= m.net <= m.gross
        assert m.background >= 0.0


def test_local_fit_out_of_range_line_marked():
    y, _e, gain = _two_line_spectrum()
    res = LocalFitMeasurer().measure(y, _Ax(y.size, gain, 0.0), {"HiZ": 15.0})  # above the 0-10 keV axis
    assert res.measurements[0].in_range is False and res.measurements[0].net == 0.0


def test_local_fit_insufficient_channels_is_unavailable_not_zero():
    # a coarse axis puts < 4 channels in the fit window -> explicit unavailable (in_range False),
    # NOT a measured zero, with an insufficient_channels diagnostic.
    y = np.full(60, 5.0)
    y[30] += 500.0
    res = LocalFitMeasurer().measure(y, _Ax(y.size, 0.5, 0.0), {"Fe": 6.404})  # 0.5 keV/ch -> ~2 ch window
    m = res.measurements[0]
    assert m.in_range is False and m.net == 0.0 and m.n_channels < 4
    assert any(d.code == "insufficient_channels" for d in res.diagnostics)


def test_local_fit_config_validation():
    for bad in ({"fano": 0.0}, {"eps_kev": -1.0}, {"window_sigma": 0.0}, {"noise_kev": -0.1}):
        with pytest.raises(PayloadValidationError):
            LocalFitConfig(**bad)


def test_local_fit_registered_and_provenance_backend():
    assert get_peak_measurer("local_fit") is LocalFitMeasurer
    y, _e, gain = _two_line_spectrum()
    res = LocalFitMeasurer().measure(y, _Ax(y.size, gain, 0.0), {"Fe": 6.404})
    assert res.provenance.backend == "local_fit"


def test_local_fit_captured_fraction_is_constant_across_energies():
    """The net integrates the fitted Gaussian over the SAME +/-k*sigma(E) window for every line,
    so the captured fraction (net / true area) equals erf(k/sqrt2) regardless of energy — which is
    exactly why cation ratios of lines at different energies are unbiased."""
    a_si, a_fe = 4000.0, 120000.0
    y, _e, gain = _two_line_spectrum(a_si=a_si, a_fe=a_fe)
    cfg = LocalFitConfig()
    nets = {m.label: m.net for m in LocalFitMeasurer(cfg).measure(
        y, _Ax(y.size, gain, 0.0), {"Si": 1.740, "Fe": 6.404}).measurements}
    frac_si, frac_fe = nets["Si"] / a_si, nets["Fe"] / a_fe
    expected = math.erf(cfg.window_sigma / math.sqrt(2.0))        # ~0.9876 for window_sigma=2.5
    assert abs(frac_si - expected) < 0.06 and abs(frac_fe - expected) < 0.03
    assert abs(frac_si - frac_fe) / frac_fe < 0.06               # constant across energies


def test_detect_line_overlaps_is_public_and_groups_unresolved_lines():
    """Standalone callers can reproduce the pipeline's eligibility via the public helper."""
    from axiomm.analysis.quant import detect_line_overlaps
    groups = detect_line_overlaps({"Ti": 4.510, "Ba": 4.466, "Fe": 6.404}, resolution_kev=0.10)
    assert any(set(g) == {"Ti", "Ba"} for g in groups)          # Ti/Ba flagged together
    assert not any("Fe" in g for g in groups)                   # Fe is resolved


def test_local_fit_grades_evidence_and_reports_uncertainty():
    """Each line gets a 1-sigma net uncertainty and a Currie-level grade: a strong line is
    'detected'; a line that is pure noise (no injected peak) is 'below_detection' or
    'measured_zero', NEVER 'detected'. The raw fitted net is preserved regardless."""
    a_si, a_fe = 4000.0, 120000.0
    y, _e, gain = _two_line_spectrum(a_si=a_si, a_fe=a_fe)
    ms = {m.label: m for m in LocalFitMeasurer(LocalFitConfig()).measure(
        y, _Ax(y.size, gain, 0.0), {"Si": 1.740, "Fe": 6.404, "Cr": 5.415}).measurements}
    # strong lines: detected, with a positive finite uncertainty
    assert ms["Fe"].detection == "detected" and ms["Si"].detection == "detected"
    assert ms["Fe"].net_sigma is not None and ms["Fe"].net_sigma > 0
    assert ms["Fe"].net > ms["Fe"].net_sigma * LocalFitConfig().detection_z
    # Cr has NO injected peak -> not significant: never 'detected'
    assert ms["Cr"].detection in ("below_detection", "measured_zero")
    # raising detection_z makes the criterion stricter (never turns a non-detection into a detection)
    ms_strict = {m.label: m for m in LocalFitMeasurer(LocalFitConfig(detection_z=50.0)).measure(
        y, _Ax(y.size, gain, 0.0), {"Si": 1.740, "Fe": 6.404}).measurements}
    assert ms_strict["Si"].detection in ("below_detection", "measured_zero")  # Si now sub-threshold
    assert ms_strict["Si"].net == pytest.approx(ms["Si"].net)                 # raw net unchanged


def test_detection_z_must_be_nonnegative():
    with pytest.raises(PayloadValidationError, match="detection_z"):
        LocalFitConfig(detection_z=-1.0)


def _multiline_spectrum(noise, fano, gain=0.01, nch=1000, seed=5):
    """Strong lines across 1.7-8.6 keV with a KNOWN resolution sigma(E)=sqrt(noise^2+fano*eps*E)."""
    e = gain * np.arange(nch)
    y = 3.0 * np.ones(nch)
    for cen, area in ((1.740, 60000), (3.690, 90000), (4.511, 80000), (6.404, 150000), (8.639, 70000)):
        s = math.sqrt(noise ** 2 + fano * EPS * cen)
        y = y + area * np.exp(-0.5 * ((e - cen) / s) ** 2) / (s * math.sqrt(2 * math.pi)) * gain
    return np.random.default_rng(seed).poisson(y).astype(float), gain


def test_calibrate_detector_resolution_recovers_known_model_count_space():
    """The count-space calibration recovers the injected (noise, fano) from the observed peak
    widths alone — no reference composition involved."""
    from axiomm.analysis.peaks import calibrate_detector_resolution
    y, gain = _multiline_spectrum(noise=0.045, fano=0.12)
    lines = {"Si": 1.740, "Ca": 3.690, "Ti": 4.511, "Fe": 6.404, "Zn": 8.639}
    cal = calibrate_detector_resolution(y, _Ax(y.size, gain, 0.0), lines, min_snr=8.0)
    assert cal.n_lines_used >= 4
    # the recovered widths put sigma(E) much closer to the TRUE model than to a too-narrow one
    rec_sig = math.sqrt(cal.noise_kev ** 2 + cal.fano * cal.eps_kev * 6.404)
    inj_sig = math.sqrt(0.045 ** 2 + 0.12 * EPS * 6.404)
    assert abs(rec_sig - inj_sig) / inj_sig < 0.15
    assert cal.provenance.backend == "resolution_calibration"
    assert "reference composition NOT used" in cal.provenance.params["basis"]


def test_calibrate_detector_resolution_needs_two_lines():
    from axiomm.analysis.peaks import calibrate_detector_resolution
    y, gain = _multiline_spectrum(noise=0.05, fano=0.114)
    with pytest.raises(PayloadValidationError, match="DISTINCT energies"):
        calibrate_detector_resolution(y, _Ax(y.size, gain, 0.0), {"Fe": 6.404}, min_snr=8.0)


def test_calibrate_detector_resolution_rejects_duplicate_energy():
    # two labels at the IDENTICAL energy leave the model rank-deficient -> must be rejected, not
    # returned as a min-norm artefact.
    from axiomm.analysis.peaks import calibrate_detector_resolution
    y, gain = _multiline_spectrum(noise=0.05, fano=0.114)
    with pytest.raises(PayloadValidationError, match="DISTINCT energies"):
        calibrate_detector_resolution(y, _Ax(y.size, gain, 0.0),
                                      {"Fe_a": 6.404, "Fe_b": 6.404}, min_snr=8.0)
