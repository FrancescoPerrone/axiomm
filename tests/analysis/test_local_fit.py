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


def test_chi2_regime_threshold_must_be_positive():
    with pytest.raises(PayloadValidationError, match="chi2_regime_threshold"):
        LocalFitConfig(chi2_regime_threshold=0.0)


def test_reports_uncertainty_regime_and_expanded_sigma():
    """A good Gaussian fit is counting_limited; the expanded sigma is never below net_sigma."""
    y, _e, gain = _two_line_spectrum()
    ms = {m.label: m for m in LocalFitMeasurer(LocalFitConfig()).measure(
        y, _Ax(y.size, gain, 0.0), {"Si": 1.740, "Fe": 6.404}).measurements}
    for lab in ("Si", "Fe"):
        m = ms[lab]
        assert m.fit_reduced_chi2 is not None and m.fit_reduced_chi2 >= 0
        assert m.net_sigma_expanded is not None
        assert m.net_sigma_expanded >= m.net_sigma - 1e-9
        assert m.uncertainty_regime in ("counting_limited", "model_limited")
    # a clean Gaussian + counting noise fits well -> counting_limited, expanded ~ counting sigma
    assert ms["Fe"].uncertainty_regime == "counting_limited"
    assert ms["Fe"].net_sigma_expanded == pytest.approx(ms["Fe"].net_sigma, rel=0.5)


def test_model_limited_regime_flagged_when_shape_mismatches():
    """A peak with a low-energy tail the Gaussian cannot model inflates the window reduced chi^2 at
    high counts -> model_limited, and the expanded sigma exceeds the counting sigma."""
    gain, nch, cen, area = 0.01, 1000, 6.404, 2.0e6
    e = gain * np.arange(nch)
    s = _sigma(cen)
    y = 5.0 + area * np.exp(-0.5 * ((e - cen) / s) ** 2) / (s * math.sqrt(2 * math.pi)) * gain
    tau = 1.5 * s                                   # add a 15% low-energy exponential shelf
    tail = np.where(e <= cen, np.exp((e - cen) / tau), 0.0)
    y = y + 0.15 * area * tail / (tail.sum())
    ms = {m.label: m for m in LocalFitMeasurer(LocalFitConfig()).measure(
        y, _Ax(nch, gain, 0.0), {"Fe": cen}).measurements}
    m = ms["Fe"]
    assert m.uncertainty_regime == "model_limited"
    assert m.fit_reduced_chi2 > LocalFitConfig().chi2_regime_threshold
    assert m.net_sigma_expanded > m.net_sigma


# --- silicon-escape correction (opt-in; default OFF) ------------------------------------------

def _ti_fe_escape_spectrum(a_ti=60000.0, a_fe=300000.0, f_esc=0.02, gain=0.01, nch=1000, clean=True,
                           seed=7):
    """Ti Ka (4.511) + Fe Ka (6.404) + the Fe Ka silicon-escape satellite at 6.404-1.740=4.664 keV,
    which lands inside the Ti Ka fit window and biases the single-Gaussian Ti fit."""
    e = gain * np.arange(nch)
    y = 3.0 * np.ones(nch)
    for cen, area in ((4.511, a_ti), (6.404, a_fe), (6.404 - 1.740, f_esc * a_fe)):
        s = _sigma(cen)
        y = y + area * np.exp(-0.5 * ((e - cen) / s) ** 2) / (s * math.sqrt(2 * math.pi)) * gain
    if clean:
        return np.clip(y, 0.0, None), gain
    return np.random.default_rng(seed).poisson(np.clip(y, 0.0, None)).astype(float), gain


def test_escape_correction_is_off_by_default_and_opt_in():
    """With the Fe-escape satellite present, the DEFAULT extractor is unchanged (biased Ti); the
    correction fires only when escape_correction=True AND escape_fraction>0."""
    y, gain = _ti_fe_escape_spectrum()
    lines = {"Ti": 4.511, "Fe": 6.404}
    ax = _Ax(y.size, gain, 0.0)
    default = {m.label: m.net for m in LocalFitMeasurer(LocalFitConfig()).measure(y, ax, lines).measurements}
    off = {m.label: m.net for m in LocalFitMeasurer(
        LocalFitConfig(escape_correction=False, escape_fraction=0.02)).measure(y, ax, lines).measurements}
    # correction flag off => identical to default; and enabling with zero fraction is also a no-op
    zero = {m.label: m.net for m in LocalFitMeasurer(
        LocalFitConfig(escape_correction=True, escape_fraction=0.0)).measure(y, ax, lines).measurements}
    assert off["Ti"] == pytest.approx(default["Ti"]) and off["Fe"] == pytest.approx(default["Fe"])
    assert zero["Ti"] == pytest.approx(default["Ti"])


def test_escape_correction_recovers_ti_area_from_fe_escape_bias():
    """The parent-constrained escape subtraction removes the Fe-escape bias on the Ti line: the
    corrected net is far closer to the true captured area than the uncorrected net."""
    a_ti, f = 60000.0, 0.02
    y, gain = _ti_fe_escape_spectrum(a_ti=a_ti, f_esc=f)
    lines = {"Ti": 4.511, "Fe": 6.404}
    ax = _Ax(y.size, gain, 0.0)
    truth = math.erf(LocalFitConfig().window_sigma / math.sqrt(2.0)) * a_ti   # captured truth
    uncorrected = {m.label: m.net for m in LocalFitMeasurer(LocalFitConfig()).measure(y, ax, lines).measurements}
    corrected = {m.label: m.net for m in LocalFitMeasurer(
        LocalFitConfig(escape_correction=True, escape_fraction=f)).measure(y, ax, lines).measurements}
    err_unc = abs(uncorrected["Ti"] / truth - 1.0)
    err_cor = abs(corrected["Ti"] / truth - 1.0)
    assert err_unc > 0.03                       # the escape biases the uncorrected Ti net (>3%)
    assert err_cor < 0.01                        # the correction recovers it to <1%
    assert err_cor < err_unc                     # and is unambiguously better


def test_escape_correction_only_touches_lines_with_a_parent_satellite_in_window():
    """Generality: Fe has no higher line whose escape lands in its window, so the correction
    leaves Fe untouched; only Ti (which the Fe satellite contaminates) changes."""
    y, gain = _ti_fe_escape_spectrum()
    lines = {"Ti": 4.511, "Fe": 6.404}
    ax = _Ax(y.size, gain, 0.0)
    default = {m.label: m.net for m in LocalFitMeasurer(LocalFitConfig()).measure(y, ax, lines).measurements}
    res = LocalFitMeasurer(LocalFitConfig(escape_correction=True, escape_fraction=0.02)).measure(y, ax, lines)
    corrected = {m.label: m.net for m in res.measurements}
    assert corrected["Fe"] == pytest.approx(default["Fe"])      # Fe unchanged
    assert corrected["Ti"] != pytest.approx(default["Ti"])      # Ti corrected
    assert any(d.code == "escape_correction_applied" for d in res.diagnostics)


def test_escape_fraction_uncertainty_propagates_into_corrected_net_sigma():
    """The configurable detector-response uncertainty inflates the corrected line's net_sigma:
    a non-zero escape_fraction_rel_sigma yields a larger Ti net_sigma than the zero-uncertainty fit."""
    y, gain = _ti_fe_escape_spectrum()
    lines = {"Ti": 4.511, "Fe": 6.404}
    ax = _Ax(y.size, gain, 0.0)
    s0 = {m.label: m.net_sigma for m in LocalFitMeasurer(
        LocalFitConfig(escape_correction=True, escape_fraction=0.02,
                       escape_fraction_rel_sigma=0.0)).measure(y, ax, lines).measurements}
    s3 = {m.label: m.net_sigma for m in LocalFitMeasurer(
        LocalFitConfig(escape_correction=True, escape_fraction=0.02,
                       escape_fraction_rel_sigma=0.3)).measure(y, ax, lines).measurements}
    assert s3["Ti"] > s0["Ti"] * 1.5            # response uncertainty dominates the Ti budget here
    assert s3["Fe"] == pytest.approx(s0["Fe"])  # Fe (uncorrected) uncertainty unchanged


def test_escape_config_validation():
    for bad in ({"escape_fraction": 1.0}, {"escape_fraction": -0.1},
                {"escape_fraction_rel_sigma": -0.5}, {"escape_line_kev": 0.0},
                {"escape_ratio_fn": 3.0}):
        with pytest.raises(PayloadValidationError):
            LocalFitConfig(**bad)


def _parent_target_escape_spectrum(target_kev, parent_kev, a_target=50000.0, a_parent=300000.0,
                                   f_esc=0.02, escape_line=1.740, gain=0.01, nch=1000, clean=True,
                                   seed=11):
    """A GENERIC target + parent pair: the parent's silicon-escape satellite at
    parent_kev-escape_line lands inside the target's fit window and biases the target fit."""
    e = gain * np.arange(nch)
    y = 3.0 * np.ones(nch)
    for cen, area in ((target_kev, a_target), (parent_kev, a_parent),
                      (parent_kev - escape_line, f_esc * a_parent)):
        s = _sigma(cen)
        y = y + area * np.exp(-0.5 * ((e - cen) / s) ** 2) / (s * math.sqrt(2 * math.pi)) * gain
    if clean:
        return np.clip(y, 0.0, None), gain
    return np.random.default_rng(seed).poisson(np.clip(y, 0.0, None)).astype(float), gain


def test_escape_correction_generalises_to_a_different_parent_target_pair():
    """Same code path, a DIFFERENT pair: a Cr-like parent (5.415 keV) whose escape at
    5.415-1.740=3.675 keV lands in a Ca-like target window (3.690 keV). No element identity is
    used — the correction is driven by energy overlap alone."""
    target, parent, f = 3.690, 5.415, 0.02
    y, gain = _parent_target_escape_spectrum(target_kev=target, parent_kev=parent, a_target=50000.0,
                                             f_esc=f)
    lines = {"Ca": target, "Cr": parent}
    ax = _Ax(y.size, gain, 0.0)
    truth = math.erf(LocalFitConfig().window_sigma / math.sqrt(2.0)) * 50000.0
    unc = {m.label: m.net for m in LocalFitMeasurer(LocalFitConfig()).measure(y, ax, lines).measurements}
    cor = {m.label: m.net for m in LocalFitMeasurer(
        LocalFitConfig(escape_correction=True, escape_fraction=f)).measure(y, ax, lines).measurements}
    assert abs(unc["Ca"] / truth - 1.0) > 0.03        # parent escape biases the target
    assert abs(cor["Ca"] / truth - 1.0) < 0.01        # correction recovers it
    assert cor["Cr"] == pytest.approx(unc["Cr"])      # the parent (no satellite in its window) is untouched


def test_escape_ratio_fn_is_energy_dependent_and_overrides_constant():
    """A calibrated escape_ratio_fn is evaluated at the PARENT's photon energy and overrides the
    constant escape_fraction; a function returning a nonphysical ratio is rejected at use."""
    y, gain = _ti_fe_escape_spectrum(a_ti=60000.0, f_esc=0.02)
    lines = {"Ti": 4.511, "Fe": 6.404}
    ax = _Ax(y.size, gain, 0.0)
    truth = math.erf(LocalFitConfig().window_sigma / math.sqrt(2.0)) * 60000.0
    seen = []

    def resp(ep):                      # calibrated response: returns 0.02 at the Fe Ka energy
        seen.append(ep)
        return 0.02

    cor = {m.label: m.net for m in LocalFitMeasurer(
        LocalFitConfig(escape_correction=True, escape_fraction=0.0,   # constant off; fn must drive it
                       escape_ratio_fn=resp)).measure(y, ax, lines).measurements}
    assert any(abs(ep - 6.404) < 1e-6 for ep in seen)    # evaluated at the parent energy
    assert abs(cor["Ti"] / truth - 1.0) < 0.01           # same recovery as the constant case
    # a nonphysical calibrated ratio is rejected when applied
    bad = LocalFitMeasurer(LocalFitConfig(escape_correction=True, escape_ratio_fn=lambda ep: 1.5))
    with pytest.raises(PayloadValidationError):
        bad.measure(y, ax, lines)


def test_escape_interference_ratio_reported_and_marked_unavailable():
    """The applied-correction diagnostic reports a generic interference ratio
    (escape_area/target_area); when the target has no supporting area it is 'unavailable'."""
    # (a) a normal target: interference ratio is a finite number in the diagnostic
    y, gain = _ti_fe_escape_spectrum(a_ti=60000.0, f_esc=0.02)
    ax = _Ax(y.size, gain, 0.0)
    res = LocalFitMeasurer(LocalFitConfig(escape_correction=True, escape_fraction=0.02)).measure(
        y, ax, {"Ti": 4.511, "Fe": 6.404})
    diag = next(d for d in res.diagnostics if d.code == "escape_correction_applied" and "Ti" in d.message)
    assert "interference_ratio" in diag.message and "unavailable" not in diag.message
    # (b) a phantom target with NO real line, only the Fe escape in its window -> after subtraction
    #     the target area cannot support a ratio -> 'unavailable'
    y2, _g = _ti_fe_escape_spectrum(a_ti=0.0, f_esc=0.02)   # no Ti line, Fe + its escape only
    res2 = LocalFitMeasurer(LocalFitConfig(escape_correction=True, escape_fraction=0.02)).measure(
        y2, ax, {"Ti": 4.511, "Fe": 6.404})
    diag2 = next((d for d in res2.diagnostics
                  if d.code == "escape_correction_applied" and "Ti" in d.message), None)
    assert diag2 is not None and "interference_ratio(escape_area/target_area)=unavailable" in diag2.message


def test_escape_correction_uncertainty_is_calibrated_signed_refit():
    """REGRESSION for the uncertainty repair. Target 3.690 keV (1,000 counts) sits under a Cr-like
    parent's escape (parent 5.415 keV, 300,000 counts, ratio 0.02 -> 6,000-count satellite at
    3.675 keV). Over 1,500 Poisson draws the reported net_sigma must track the observed scatter of
    the corrected net (~128), NOT the deflated ~54 the clipped-residual + subtracted-model variance
    used to report. The signed refit uses the ORIGINAL count expectation for shot noise."""
    lam, gain = _parent_target_escape_spectrum(target_kev=3.690, parent_kev=5.415, a_target=1000.0,
                                               a_parent=300000.0, f_esc=0.02, clean=True)
    ax = _Ax(lam.size, gain, 0.0)
    cfg = LocalFitConfig(escape_correction=True, escape_fraction=0.02)
    rng = np.random.default_rng(211)
    nets, sigmas = [], []
    for _ in range(1500):
        y = rng.poisson(lam).astype(float)
        m = {mm.label: mm for mm in LocalFitMeasurer(cfg).measure(y, ax, {"Ca": 3.690, "Cr": 5.415}).measurements}
        nets.append(m["Ca"].net)
        sigmas.append(m["Ca"].net_sigma)
    observed = float(np.std(nets))
    reported = float(np.mean(sigmas))
    assert observed > 100.0                                   # the scatter the estimator actually has
    assert reported > 100.0                                   # NOT the deflated ~54
    assert abs(reported / observed - 1.0) < 0.15              # reported tracks observed (~129 vs ~128)
    # 1-sigma coverage of the known mean is near the Gaussian ideal
    nets_a = np.asarray(nets)
    cov = float(np.mean(np.abs(nets_a - nets_a.mean()) <= np.asarray(sigmas)))
    assert 0.6 <= cov <= 0.76


def test_escape_correction_two_satellites_sum_shared_calibration_coherently():
    """Two parents whose escapes both land in the target window share ONE escape-fraction
    calibration, so their calibration error is fully correlated: the signed fit-weighted
    contributions are summed BEFORE squaring. A common calibration perturbation applied to BOTH
    satellites in the forward model is then tracked by the reported net_sigma (an independent
    sum-of-squares would under-report it)."""
    gain, nch = 0.01, 1000
    e = gain * np.arange(nch)
    tgt, p1, p2 = 4.511, 6.404, 6.300          # escapes at 4.664 and 4.560, both in the Ti window
    a_t, a_p, fesc, cal = 40000.0, 200000.0, 0.03, 0.3

    def g(cen, area):
        s = _sigma(cen)
        return area * np.exp(-0.5 * ((e - cen) / s) ** 2) / (s * math.sqrt(2 * math.pi)) * gain

    base = 3.0 + g(tgt, a_t) + g(p1, a_p) + g(p2, a_p)
    esc = g(p1 - 1.740, fesc * a_p) + g(p2 - 1.740, fesc * a_p)
    lines = {"Ti": tgt, "P1": p1, "P2": p2}
    ax = _Ax(nch, gain, 0.0)
    cfg = LocalFitConfig(escape_correction=True, escape_fraction=fesc, escape_fraction_rel_sigma=cal)
    cfg0 = LocalFitConfig(escape_correction=True, escape_fraction=fesc, escape_fraction_rel_sigma=0.0)

    # (a) structural: the shared calibration uncertainty inflates net_sigma above the cal=0 fit
    clean = np.clip(base + esc, 0.0, None)
    s_cal = {m.label: m.net_sigma for m in LocalFitMeasurer(cfg).measure(clean, ax, lines).measurements}
    s_0 = {m.label: m.net_sigma for m in LocalFitMeasurer(cfg0).measure(clean, ax, lines).measurements}
    assert s_cal["Ti"] > s_0["Ti"]

    # (b) MC: a COMMON fractional calibration error scales BOTH escapes each draw; the reported
    # net_sigma (coherent sum) must track the observed scatter.
    rng = np.random.default_rng(777)
    nets, sigmas = [], []
    for _ in range(1500):
        dcal = rng.normal(0.0, cal)
        y = rng.poisson(np.clip(base + (1.0 + dcal) * esc, 0.0, None)).astype(float)
        m = {mm.label: mm for mm in LocalFitMeasurer(cfg).measure(y, ax, lines).measurements}
        nets.append(m["Ti"].net)
        sigmas.append(m["Ti"].net_sigma)
    observed = float(np.std(nets))
    reported = float(np.mean(sigmas))
    assert abs(reported / observed - 1.0) < 0.15          # coherent sum tracks the correlated scatter
    nets_a = np.asarray(nets)
    cov = float(np.mean(np.abs(nets_a - nets_a.mean()) <= np.asarray(sigmas)))
    assert 0.6 <= cov <= 0.76


def test_escape_correction_preserves_original_gross():
    """The corrected measurement reports the ORIGINAL measured gross, not the sum of the signed
    escape-subtracted residual."""
    y, gain = _ti_fe_escape_spectrum(a_ti=60000.0, f_esc=0.02)
    ax = _Ax(y.size, gain, 0.0)
    unc = {m.label: m for m in LocalFitMeasurer(LocalFitConfig()).measure(y, ax, {"Ti": 4.511, "Fe": 6.404}).measurements}
    cor = {m.label: m for m in LocalFitMeasurer(
        LocalFitConfig(escape_correction=True, escape_fraction=0.02)).measure(
        y, ax, {"Ti": 4.511, "Fe": 6.404}).measurements}
    assert cor["Ti"].gross == pytest.approx(unc["Ti"].gross)   # original gross preserved
    assert cor["Ti"].net != pytest.approx(unc["Ti"].net)       # but the net is corrected


def test_escape_correction_includes_material_satellite_centre_just_outside_window():
    """A strong parent whose escape CENTRE is just outside the target window but whose tail reaches
    materially into it is still corrected (overlap, not centre-in-window, is the criterion)."""
    # target 3.690 (window upper edge ~3.850); parent 5.590 -> escape at 3.850 ... use 5.610 so the
    # escape centre 3.870 sits just OUTSIDE the window, tail reaching in.
    y, gain = _parent_target_escape_spectrum(target_kev=3.690, parent_kev=5.610, a_target=3000.0,
                                             a_parent=400000.0, f_esc=0.02)
    ax = _Ax(y.size, gain, 0.0)
    res = LocalFitMeasurer(LocalFitConfig(escape_correction=True, escape_fraction=0.02)).measure(
        y, ax, {"Ca": 3.690, "Zn": 5.610})
    applied = [d for d in res.diagnostics if d.code == "escape_correction_applied" and "Ca" in d.message]
    assert applied, "a material just-outside satellite should be corrected"


def test_escape_correction_skips_immaterial_satellite():
    """A weak parent whose escape tail is negligible against a strong target's counting noise is NOT
    subtracted: the target net is left exactly as the default extractor measured it."""
    y, gain = _parent_target_escape_spectrum(target_kev=3.690, parent_kev=5.610, a_target=80000.0,
                                             a_parent=500.0, f_esc=0.02)
    ax = _Ax(y.size, gain, 0.0)
    default = {m.label: m.net for m in LocalFitMeasurer(LocalFitConfig()).measure(
        y, ax, {"Ca": 3.690, "Zn": 5.610}).measurements}
    res = LocalFitMeasurer(LocalFitConfig(escape_correction=True, escape_fraction=0.02)).measure(
        y, ax, {"Ca": 3.690, "Zn": 5.610})
    corrected = {m.label: m.net for m in res.measurements}
    assert not any(d.code == "escape_correction_applied" and "Ca" in d.message for d in res.diagnostics)
    assert corrected["Ca"] == pytest.approx(default["Ca"])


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


def _main_plus_satellite(main_e=2.307, sat_e=2.464, main_area=2.0e5, ratio=0.11,
                         gain=0.01, nch=1200):
    """A main line with an unmodelled companion (Kbeta-like) sitting just past the +/-2.5 sigma
    window edge on a curved continuum — the configuration that tilts the local background."""
    e = gain * np.arange(nch)
    y = 4.0e4 * np.exp(-e / 3.0) + 2.0e3
    for cen, area in ((main_e, main_area), (sat_e, main_area * ratio)):
        s = _sigma(cen)
        y = y + area * np.exp(-0.5 * ((e - cen) / s) ** 2) / (s * math.sqrt(2 * math.pi)) * gain
    return y, e, gain, main_area


def test_satellites_default_is_byte_identical():
    """Omitting satellites, or passing an empty mapping, is the plain single-Gaussian fit."""
    y, _e, gain, _ = _main_plus_satellite()
    ax = _Ax(y.size, gain, 0.0)
    lines = {"S": 2.307}
    a = LocalFitMeasurer().measure(y, ax, dict(lines))
    b = LocalFitMeasurer().measure(y, ax, dict(lines), satellites={})
    c = LocalFitMeasurer().measure(y, ax, dict(lines), satellites={"S": []})
    assert a.measurements[0].net == b.measurements[0].net == c.measurements[0].net
    assert a.measurements[0].net_sigma == b.measurements[0].net_sigma


def test_satellite_removes_edge_clip_contamination():
    """An area-tied companion line removes the bias a window-edge satellite induces on the main net,
    while a well-fitting plain fit (low reduced chi^2) hides that bias."""
    y, _e, gain, truth = _main_plus_satellite()
    ax = _Ax(y.size, gain, 0.0)
    lines = {"S": 2.307}
    frac = math.erf(2.5 / math.sqrt(2.0))             # windowed-area fraction the net reports
    plain = LocalFitMeasurer().measure(y, ax, dict(lines)).measurements[0]
    sat = LocalFitMeasurer().measure(
        y, ax, dict(lines), satellites={"S": [(2.464, 0.11)]}).measurements[0]
    bias_plain = abs(plain.net - truth * frac) / (truth * frac)
    bias_sat = abs(sat.net - truth * frac) / (truth * frac)
    # the plain fit is biased low by the clipped companion, yet looks acceptable (low reduced chi^2)
    assert bias_plain > 0.02
    assert plain.fit_reduced_chi2 < 2.0
    # modelling the companion more than halves the bias
    assert bias_sat < 0.5 * bias_plain


def test_satellites_recorded_in_provenance():
    y, _e, gain, _ = _main_plus_satellite()
    ax = _Ax(y.size, gain, 0.0)
    res = LocalFitMeasurer().measure(y, ax, {"S": 2.307}, satellites={"S": [(2.464, 0.11)]})
    assert res.provenance.params["satellites_modelled"] == {"S": 1}
    assert "area-tied" in res.provenance.params["satellite_model"]
    # with none modelled the provenance says so
    res0 = LocalFitMeasurer().measure(y, ax, {"S": 2.307})
    assert res0.provenance.params["satellites_modelled"] == {}
    assert res0.provenance.params["satellite_model"].startswith("none")


def test_channel_variance_default_is_byte_identical():
    """Omitting channel_variance is the plain Poisson-on-value fit, unchanged."""
    y, _e, gain = _two_line_spectrum()
    lines = {"Si": 1.740, "Fe": 6.404}
    ax = _Ax(y.size, gain, 0.0)
    a = LocalFitMeasurer().measure(y, ax, lines).measurements
    b = LocalFitMeasurer().measure(y, ax, lines, channel_variance=None).measurements
    for ma, mb in zip(a, b, strict=True):
        assert ma.net == mb.net and ma.net_sigma == mb.net_sigma


def test_channel_variance_scales_net_sigma_not_net():
    """A provided per-channel variance sets net_sigma; net (the reported area) is unchanged.
    Scaling the variance by k scales net_sigma by sqrt(k)."""
    y, _e, gain = _two_line_spectrum()
    ax = _Ax(y.size, gain, 0.0)
    lines = {"Fe": 6.404}
    base_var = np.maximum(y, 1.0)
    m1 = LocalFitMeasurer().measure(y, ax, lines, channel_variance=base_var).measurements[0]
    # scaling the provided variance by 9 scales net_sigma by 3 and leaves net (the area) unchanged
    m9 = LocalFitMeasurer().measure(y, ax, lines, channel_variance=9.0 * base_var).measurements[0]
    assert m9.net == pytest.approx(m1.net)
    assert m9.net_sigma == pytest.approx(3.0 * m1.net_sigma, rel=1e-6)


def test_channel_variance_validation():
    y, _e, gain = _two_line_spectrum()
    ax = _Ax(y.size, gain, 0.0)
    with pytest.raises(PayloadValidationError):
        LocalFitMeasurer().measure(y, ax, {"Fe": 6.404}, channel_variance=np.ones(y.size - 1))
    with pytest.raises(PayloadValidationError):
        LocalFitMeasurer().measure(y, ax, {"Fe": 6.404}, channel_variance=-np.ones(y.size))
