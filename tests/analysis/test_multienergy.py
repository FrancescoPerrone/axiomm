"""Joint multi-energy composition inference prototype (identifiability + reduction + ordering)."""
from __future__ import annotations

import pytest

from axiomm.analysis.mineralogy.reference import ElementRef
from axiomm.analysis.peaks.models import PeakMeasurement, PeakMeasurementSet

xraylib = pytest.importorskip("xraylib")
from axiomm.analysis.quant import (
    AcquisitionObservation,
    CompositionRules,
    quantify_joint,
    quantify_matrix_corrected,
)
from axiomm.analysis.quant.matrix_correction import _import_xraylib, effective_k_factors

REF = {"Si": ElementRef("Si", 1.740, 28.085, 14, ("SiO2", 1, 2), "Ka"),
       "K": ElementRef("K", 3.314, 39.098, 19, ("K2O", 2, 1), "Ka"),
       "Ca": ElementRef("Ca", 3.690, 40.078, 20, ("CaO", 1, 1), "Ka"),
       "Ti": ElementRef("Ti", 4.511, 47.867, 22, ("TiO2", 1, 2), "Ka"),
       "Fe": ElementRef("Fe", 6.404, 55.845, 26, ("FeO", 1, 1), "Ka"),
       "O": ElementRef("O", 0.525, 15.999, 8, None, "Ka")}
ATW = {"Si": 28.085, "K": 39.098, "Ca": 40.078, "Ti": 47.867, "Fe": 55.845, "O": 15.999}


def _consistent_elmf(oxides):
    """Oxide wt% -> element mass fractions with STOICHIOMETRIC oxygen closure (so the forward matrix
    is in the family the inverse reconstructs)."""
    el = {}
    for sym, wt in (("Si", oxides["SiO2"]), ("Ti", oxides["TiO2"]), ("Fe", oxides["FeO"]),
                    ("Ca", oxides["CaO"]), ("K", oxides["K2O"])):
        _name, n_cat, n_o = REF[sym].oxide_form
        cat = n_cat * ATW[sym]
        oxmw = cat + n_o * ATW["O"]
        el[sym] = el.get(sym, 0.0) + wt * cat / oxmw
        el["O"] = el.get("O", 0.0) + wt * n_o * ATW["O"] / oxmw
    tot = sum(el.values())
    return {k: v / tot for k, v in el.items()}


_ELMF = _consistent_elmf({"SiO2": 51.0, "TiO2": 2.0, "FeO": 12.0, "CaO": 10.0, "K2O": 2.5})
RULES = CompositionRules(kfactor_mode="matrix_corrected", reference_element="Ca")
ELS = [REF[s] for s in ("Si", "K", "Ca", "Ti", "Fe", "O")]


def _fwd(symbols, exc, scale):
    """Forward-model detected line nets for the truth at one excitation with a per-acquisition scale."""
    xl = _import_xraylib()
    mf = {xl.SymbolToAtomicNumber(s): f for s, f in _ELMF.items()}
    cels = [REF[s] for s in symbols]
    S = effective_k_factors(cels, excitation_kev=exc, reference=symbols[0],
                            mass_fractions_by_z=mf, rules=RULES).sensitivities
    ms = []
    for s in symbols:
        net = scale * _ELMF[s] * S[s] * 1e6
        ms.append(PeakMeasurement(s, REF[s].line_energy_kev, net, net, 0.0, 13, True,
                                  net_sigma=max(net / 200.0, 1e-9), detection="detected"))
    return PeakMeasurementSet(measurements=tuple(ms))


def _ratio(w, a, b):
    ma, mb = w.get(a, 0) / ATW[a], w.get(b, 0) / ATW[b]
    return ma / mb if mb > 0 else None


def test_joint_known_response_recovers_truth_and_marks_status():
    obsA = AcquisitionObservation(4.6, _fwd(["Si", "K", "Ca"], 4.6, 1.0), "lowE")
    obsB = AcquisitionObservation(13.55, _fwd(["Si", "K", "Ca", "Ti", "Fe"], 13.55, 2.0), "highE",
                                  relative_response=2.0)
    r = quantify_joint([obsA, obsB], ELS, reference="Ca", rules=RULES)
    assert r.converged
    assert r.element_status["Si"] == "joint" and r.element_status["Fe"] == "single_acquisition"
    assert r.ratio_status["Fe/Si"] == "determined"
    # recovers the true Fe/Si (shared-engine consistency)
    true_fe_si = (_ELMF["Fe"] / ATW["Fe"]) / (_ELMF["Si"] / ATW["Si"])
    assert _ratio(r.wt_percent_element, "Fe", "Si") == pytest.approx(true_fe_si, rel=0.05)


def test_joint_overlap_line_fixes_unknown_scale():
    # Ca is measured in both acquisitions; its shared value fixes the (unknown) cross-energy scale.
    obsA = AcquisitionObservation(4.6, _fwd(["Si", "K", "Ca"], 4.6, 1.0), "lowE")
    obsB = AcquisitionObservation(13.55, _fwd(["Ca", "Ti", "Fe"], 13.55, 3.7), "highE")
    r = quantify_joint([obsA, obsB], ELS, reference="Ca", rules=RULES)
    assert r.acquisition_scales["highE"]["basis"] == "overlap"
    assert r.acquisition_scales["highE"]["scale"] == pytest.approx(3.7, rel=0.05)
    assert r.ratio_status["Fe/Si"] == "determined"
    true_fe_si = (_ELMF["Fe"] / ATW["Fe"]) / (_ELMF["Si"] / ATW["Si"])
    assert _ratio(r.wt_percent_element, "Fe", "Si") == pytest.approx(true_fe_si, rel=0.08)


def test_joint_unlinked_exposes_indeterminate_cross_ratio():
    # no shared line and no known response: the cross-energy ratio must be reported indeterminate,
    # NOT forced onto a shared composition.
    obsA = AcquisitionObservation(4.6, _fwd(["Si", "K"], 4.6, 1.0), "lowE")
    obsB = AcquisitionObservation(13.55, _fwd(["Ca", "Ti", "Fe"], 13.55, 5.0), "highE")
    r = quantify_joint([obsA, obsB], ELS, reference="Ca", rules=RULES)
    assert r.element_status["Si"] == "cross_indeterminate"
    assert r.ratio_status["Fe/Si"].startswith("indeterminate")
    assert r.ratio_status["Ca/Fe"] == "determined"             # both on the reference-scale acq
    assert any(d.code == "acquisition_unlinked" for d in r.diagnostics)


def test_joint_n1_reduces_to_single_energy():
    obs = AcquisitionObservation(13.55, _fwd(["Si", "K", "Ca", "Ti", "Fe"], 13.55, 1.0), "only")
    rj = quantify_joint([obs], ELS, reference="Ca", rules=RULES)
    qc, _k, _i = quantify_matrix_corrected(obs.peaks, ELS, excitation_kev=13.55, reference="Ca",
                                           rules=RULES)
    for s in ("Si", "Ca", "Ti", "Fe"):
        assert rj.wt_percent_element[s] == pytest.approx(qc.wt_percent_element[s], rel=1e-6)


def test_joint_is_order_independent():
    obsA = AcquisitionObservation(4.6, _fwd(["Si", "K", "Ca"], 4.6, 1.0), "lowE")
    obsB = AcquisitionObservation(13.55, _fwd(["Ca", "Ti", "Fe"], 13.55, 3.7), "highE")
    ab = quantify_joint([obsA, obsB], ELS, reference="Ca", rules=RULES)
    ba = quantify_joint([obsB, obsA], ELS, reference="Ca", rules=RULES)
    assert _ratio(ab.wt_percent_element, "Fe", "Si") == pytest.approx(
        _ratio(ba.wt_percent_element, "Fe", "Si"), rel=1e-9)
    assert ab.reference_acquisition == ba.reference_acquisition  # deterministic reference


def test_joint_conflicting_overlap_flagged():
    # two shared lines (Ca, K) whose scales disagree -> conflicting-evidence diagnostic.
    a = _fwd(["Si", "K", "Ca"], 4.6, 1.0)
    b = _fwd(["K", "Ca", "Ti", "Fe"], 13.55, 3.0)
    # corrupt K in acq B so the two overlap lines imply different scales
    bad = []
    for m in b.measurements:
        bad.append(PeakMeasurement(m.label, m.center_kev, m.net * (1.8 if m.label == "K" else 1.0),
                                   m.gross, m.background, m.n_channels, m.in_range,
                                   net_sigma=m.net_sigma, detection="detected"))
    obsA = AcquisitionObservation(4.6, a, "lowE")
    obsB = AcquisitionObservation(13.55, PeakMeasurementSet(measurements=tuple(bad)), "highE")
    r = quantify_joint([obsA, obsB], ELS, reference="Ca", rules=RULES)
    assert any(d.code == "cross_energy_scale_inconsistent" for d in r.diagnostics)
