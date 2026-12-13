"""Joint multi-energy composition inference prototype (identifiability + reduction + ordering)."""
from __future__ import annotations

import pytest

from axiomm.analysis.errors import PayloadValidationError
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


def test_joint_result_records_acquisition_energies():
    obsA = AcquisitionObservation(4.6, _fwd(["Si", "K", "Ca"], 4.6, 1.0), "lowE")
    obsB = AcquisitionObservation(13.55, _fwd(["Si", "K", "Ca", "Ti", "Fe"], 13.55, 2.0), "highE",
                                  relative_response=2.0)
    r = quantify_joint([obsA, obsB], ELS, reference="Ca", rules=RULES)
    assert r.acquisition_energies == {"lowE": 4.6, "highE": 13.55}


def test_joint_result_save_load_identifies_acquisitions_and_energies(tmp_path):
    from axiomm.analysis.quant.io import read_joint, write_joint
    obsA = AcquisitionObservation(4.6, _fwd(["Si", "K", "Ca"], 4.6, 1.0), "lowE")
    obsB = AcquisitionObservation(13.55, _fwd(["Si", "K", "Ca", "Ti", "Fe"], 13.55, 2.0), "highE",
                                  relative_response=2.0)
    r = quantify_joint([obsA, obsB], ELS, reference="Ca", rules=RULES)
    write_joint(r, tmp_path, "sample")
    back = read_joint(tmp_path, "sample")
    assert back.acquisition_energies == {"lowE": 4.6, "highE": 13.55}
    assert back.reference_acquisition == r.reference_acquisition
    assert back.n_acquisitions == 2
    assert back.ratio_status["Fe/Si"] == r.ratio_status["Fe/Si"]
    assert back.ratio_value.get("Fe/Si") == pytest.approx(r.ratio_value.get("Fe/Si"))


def test_joint_result_records_three_energies():
    a1 = AcquisitionObservation(4.6, _fwd(["Si", "K", "Ca"], 4.6, 1.0), "e1")
    a2 = AcquisitionObservation(9.0, _fwd(["Si", "Ca", "Ti"], 9.0, 1.5), "e2", relative_response=1.5)
    a3 = AcquisitionObservation(13.55, _fwd(["Si", "Ca", "Ti", "Fe"], 13.55, 2.0), "e3",
                                relative_response=2.0)
    r = quantify_joint([a1, a2, a3], ELS, reference="Ca", rules=RULES)
    assert r.acquisition_energies == {"e1": 4.6, "e2": 9.0, "e3": 13.55}
    assert r.n_acquisitions == 3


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


def test_joint_transitive_chain_links_through_middle():
    # acq3 shares no line with the reference, only with acq2, which shares with acq1 -> acq3 must be
    # linked transitively (overlap_chain), and its unique element placed on the reference scale.
    # Fe-Ti (a1) -- Ti -- Ca (a2) -- Ca -- Si (a3): a1 and a3 share NO line; both link only through a2.
    a1 = AcquisitionObservation(13.55, _fwd(["Fe", "Ti"], 13.55, 1.0), "e1")
    a2 = AcquisitionObservation(5.0, _fwd(["Ti", "Ca"], 5.0, 2.0), "e2")
    a3 = AcquisitionObservation(4.2, _fwd(["Ca", "Si"], 4.2, 3.0), "e3")
    r = quantify_joint([a1, a2, a3], ELS, reference="Fe", rules=RULES)
    assert all(r.acquisition_scales[lab]["linked"] for lab in ("e1", "e2", "e3"))     # all linked
    assert any("chain" in r.acquisition_scales[lab]["basis"] for lab in ("e1", "e2", "e3"))  # transitive
    assert r.element_status["Si"] in ("single_acquisition", "joint")                 # placed on ref scale
    assert r.element_status["Fe"] in ("single_acquisition", "joint")
    assert r.ratio_status["Fe/Si"] == "determined"
    true_fe_si = (_ELMF["Fe"] / ATW["Fe"]) / (_ELMF["Si"] / ATW["Si"])
    assert _ratio(r.wt_percent_element, "Fe", "Si") == pytest.approx(true_fe_si, rel=0.1)


def test_joint_known_response_without_overlap_links():
    # no shared line at all; the two acquisitions are linked by their known responses (common scale).
    a1 = AcquisitionObservation(13.55, _fwd(["Ti", "Fe"], 13.55, 1.0), "hi", relative_response=1.0)
    a2 = AcquisitionObservation(4.2, _fwd(["Si", "K"], 4.2, 2.5), "lo", relative_response=2.5)
    r = quantify_joint([a1, a2], ELS, reference="Fe", rules=RULES)
    assert all(r.acquisition_scales[lab]["linked"] for lab in ("hi", "lo"))
    assert any(r.acquisition_scales[lab]["basis"] == "known_response" for lab in ("hi", "lo"))
    assert r.element_status["Si"] in ("single_acquisition", "joint")
    assert r.ratio_status["Fe/Si"] == "determined"


def test_joint_response_convention_is_anchor_stable():
    # The determined ratios must not depend on which acquisition is auto-chosen as the reference.
    # Give both a known response; flip which one has more detected lines to flip the anchor.
    hi = AcquisitionObservation(13.55, _fwd(["Si", "K", "Ca", "Ti", "Fe"], 13.55, 1.0), "hi",
                                relative_response=1.0)
    lo = AcquisitionObservation(4.2, _fwd(["Si", "K", "Ca"], 4.2, 2.5), "lo", relative_response=2.5)
    r1 = quantify_joint([hi, lo], ELS, reference="Ca", rules=RULES)
    r2 = quantify_joint([lo, hi], ELS, reference="Ca", rules=RULES)   # order flipped
    assert _ratio(r1.wt_percent_element, "Fe", "Si") == pytest.approx(
        _ratio(r2.wt_percent_element, "Fe", "Si"), rel=1e-9)


def test_joint_disconnected_component_is_unlinked():
    # ref {Fe,Ti,Ca}; {Si,K} forms its own component (shares nothing with ref) -> unlinked.
    a1 = AcquisitionObservation(13.55, _fwd(["Fe", "Ti", "Ca"], 13.55, 1.0), "ref")
    a2 = AcquisitionObservation(4.2, _fwd(["Si", "K"], 4.2, 2.0), "b")
    a3 = AcquisitionObservation(4.2, _fwd(["Si"], 4.2, 2.0), "c")                     # shares Si w/ b only
    r = quantify_joint([a1, a2, a3], ELS, reference="Ca", rules=RULES)
    assert r.acquisition_scales["b"]["linked"] is False
    assert r.element_status["Si"] == "cross_indeterminate"
    assert r.ratio_status["Fe/Si"].startswith("indeterminate")


def test_joint_ratio_uncertainty_is_propagated():
    a1 = AcquisitionObservation(4.6, _fwd(["Si", "K", "Ca"], 4.6, 1.0), "lowE")
    a2 = AcquisitionObservation(13.55, _fwd(["Ca", "Ti", "Fe"], 13.55, 3.7), "highE")
    r = quantify_joint([a1, a2], ELS, reference="Ca", rules=RULES)
    assert r.ratio_status["Fe/Si"] == "determined"
    assert r.ratio_rel_sigma["Fe/Si"] is not None and r.ratio_rel_sigma["Fe/Si"] > 0


def test_joint_applies_same_secondary_physics_as_single_energy():
    pytest.importorskip("fisx")                       # secondary-fluorescence enhancement needs fisx
    rules = CompositionRules(kfactor_mode="matrix_corrected", reference_element="Ca",
                             secondary_fluorescence=True)
    a1 = AcquisitionObservation(4.6, _fwd(["Si", "K", "Ca"], 4.6, 1.0), "lowE")
    a2 = AcquisitionObservation(13.55, _fwd(["Si", "K", "Ca", "Ti", "Fe"], 13.55, 2.0), "highE",
                                relative_response=2.0)
    r = quantify_joint([a1, a2], ELS, reference="Ca", rules=rules)
    assert r.physics["secondary_requested"] is True and r.physics["secondary_applied"] is True
    assert r.physics["fluorescence_order"] == 2


def test_joint_n1_reduces_with_exclusions_and_convergence():
    # N=1 must reproduce the single-energy corrected result EXACTLY, including below-detection
    # exclusions and convergence/reportability.
    from axiomm.analysis.peaks.models import PeakMeasurement
    from axiomm.analysis.peaks.models import PeakMeasurementSet as PMS
    base = {m.label: m for m in _fwd(["Si", "K", "Ca", "Ti", "Fe"], 13.55, 1.0).measurements}
    # force Ti below detection
    ms = []
    for s, m in base.items():
        det = "below_detection" if s == "Ti" else m.detection
        net = 5.0 if s == "Ti" else m.net
        ms.append(PeakMeasurement(s, m.center_kev, net, net, 0.0, 13, True,
                                  net_sigma=max(m.net_sigma or 1.0, 1.0), detection=det))
    obs = AcquisitionObservation(13.55, PMS(measurements=tuple(ms)), "only")
    r = quantify_joint([obs], ELS, reference="Ca", rules=RULES)
    qc, _k, _i = quantify_matrix_corrected(obs.peaks, ELS, excitation_kev=13.55, reference="Ca",
                                           rules=RULES)
    assert ("Ti" not in r.wt_percent_element) == ("Ti" not in qc.wt_percent_element)
    assert r.element_status["Ti"] == "not_detected"
    for s in ("Si", "Ca", "Fe"):
        assert r.wt_percent_element[s] == pytest.approx(qc.wt_percent_element[s], rel=1e-6)


def test_final_ratios_anchor_invariant_and_response_cancels():
    # The auditor's exact case: A: Ca 100, Fe 200 ; B: Ca 120, Si 80 ; 2% line uncertainties; both
    # responses 1.0 at 10%. The FINAL Ca/Fe (and its uncertainty) must not depend on which acquisition
    # is the reference. And Fe/Ti from a SINGLE acquisition must have the shared response cancel.
    from axiomm.analysis.quant.multienergy import _solve_joint_log
    by_sym = {s: REF[s] for s in ("Si", "K", "Ca", "Ti", "Fe")}
    empty = PeakMeasurementSet(measurements=())
    obs = [AcquisitionObservation(13.55, empty, "A", relative_response=1.0, relative_response_rel_sigma=0.10),
           AcquisitionObservation(4.6, empty, "B", relative_response=1.0, relative_response_rel_sigma=0.10)]
    xraw = [{"Ca": {"x": 100.0, "rel": 0.02}, "Fe": {"x": 200.0, "rel": 0.02}},
            {"Ca": {"x": 120.0, "rel": 0.02}, "Si": {"x": 80.0, "rel": 0.02}}]
    import math
    res = {}
    for ref_idx in (0, 1):
        sol = _solve_joint_log(by_sym, xraw, obs, ref_idx, ["A", "B"], "Ca", RULES)
        cafe = math.exp(sol["lnC"]["Ca"] - sol["lnC"]["Fe"])
        res[ref_idx] = (cafe, sol["ratio_rel"]("Ca", "Fe"))
    assert res[0][0] == pytest.approx(res[1][0], rel=1e-9)       # Ca/Fe value anchor-invariant
    assert res[0][1] == pytest.approx(res[1][1], rel=1e-9)       # and its uncertainty
    # Fe/Ti both in A: the shared response uncertainty cancels -> ~sqrt(2)*2%, no 10% response term
    xraw2 = [{"Ca": {"x": 100.0, "rel": 0.02}, "Fe": {"x": 200.0, "rel": 0.02}, "Ti": {"x": 50.0, "rel": 0.02}},
             {"Ca": {"x": 120.0, "rel": 0.02}, "Si": {"x": 80.0, "rel": 0.02}}]
    sol = _solve_joint_log(by_sym, xraw2, obs, 0, ["A", "B"], "Ca", RULES)
    assert sol["ratio_rel"]("Fe", "Ti") == pytest.approx(math.sqrt(2) * 0.02, rel=0.1)


def test_overlap_absorbs_known_common_multiplier_without_shifting_ratios():
    # Multiplying every line of ONE acquisition by a common factor is a pure response change; with an
    # overlap link the joint solver absorbs it into that acquisition's scale and the composition ratios
    # are unchanged (only the scale moves).
    import math

    from axiomm.analysis.quant.multienergy import _solve_joint_log
    by_sym = {s: REF[s] for s in ("Si", "K", "Ca", "Ti", "Fe")}
    empty = PeakMeasurementSet(measurements=())
    obs = [AcquisitionObservation(13.55, empty, "A"), AcquisitionObservation(4.6, empty, "B")]
    base = [{"Ca": {"x": 100.0, "rel": 0.02}, "Fe": {"x": 200.0, "rel": 0.02}},
            {"Ca": {"x": 120.0, "rel": 0.02}, "Si": {"x": 80.0, "rel": 0.02}}]   # Ca overlap
    M = 3.5
    mult = [base[0], {k: {"x": v["x"] * M, "rel": v["rel"]} for k, v in base[1].items()}]
    s0 = _solve_joint_log(by_sym, base, obs, 0, ["A", "B"], "Ca", RULES)
    s1 = _solve_joint_log(by_sym, mult, obs, 0, ["A", "B"], "Ca", RULES)
    # ratios unchanged
    for a, bb in (("Ca", "Fe"), ("Fe", "Si"), ("Ca", "Si")):
        r0 = math.exp(s0["lnC"][a] - s0["lnC"][bb])
        r1 = math.exp(s1["lnC"][a] - s1["lnC"][bb])
        assert r0 == pytest.approx(r1, rel=1e-6)
    # the acquisition-B scale absorbs the multiplier (ratio of scales == M)
    assert s1["acq_scales"]["B"]["scale"] / s0["acq_scales"]["B"]["scale"] == pytest.approx(M, rel=1e-6)


def test_pair_scale_conflict_is_anchor_invariant():
    # the auditor's exact case: Ca,K = (100,100) in A and (200,252) in B, 8% relative. The conflict
    # decision must be IDENTICAL whether A or B is the anchor (it was anchor-dependent before).
    from axiomm.analysis.quant.multienergy import _CONFLICT_FLOOR, _CONFLICT_Z, _pair_scale
    xA = {"Ca": {"x": 100.0, "rel": 0.08}, "K": {"x": 100.0, "rel": 0.08}}
    xB = {"Ca": {"x": 200.0, "rel": 0.08}, "K": {"x": 252.0, "rel": 0.08}}
    ab = _pair_scale(xA, xB)
    ba = _pair_scale(xB, xA)
    assert ab[1] == pytest.approx(ba[1], rel=1e-9)          # same relative sigma
    assert ab[4] == pytest.approx(ba[4], rel=1e-9)          # same reduced chi-square (anchor-invariant)
    conflict_ab = ab[4] > _CONFLICT_Z ** 2 and ab[3] > _CONFLICT_FLOOR
    conflict_ba = ba[4] > _CONFLICT_Z ** 2 and ba[3] > _CONFLICT_FLOOR
    assert conflict_ab == conflict_ba                       # the decision does not depend on the anchor


def test_pair_scale_flags_high_snr_disagreement_both_directions():
    # the SAME 26% disagreement at 2% precision is a genuine conflict, symmetrically.
    from axiomm.analysis.quant.multienergy import _CONFLICT_Z, _pair_scale
    xA = {"Ca": {"x": 100.0, "rel": 0.02}, "K": {"x": 100.0, "rel": 0.02}}
    xB = {"Ca": {"x": 200.0, "rel": 0.02}, "K": {"x": 252.0, "rel": 0.02}}
    for xj, xk in ((xA, xB), (xB, xA)):
        _s, _r, _n, disp, rc = _pair_scale(xj, xk)
        assert rc > _CONFLICT_Z ** 2 and disp > 0.03        # flagged in both directions


def test_known_response_overlap_cross_check_flags_disagreement():
    # measured exposure (relative_response) AND an overlap line present; when the overlap implies a
    # different scale than the measured exposure, the cross-check flags disagreement.
    from axiomm.analysis.quant.multienergy import AcquisitionObservation as AO
    from axiomm.analysis.quant.multienergy import _edge
    # x values with tight (2%) uncertainty so the disagreement is significant
    xraw = [{"Ca": {"x": 100.0, "rel": 0.02}}, {"Ca": {"x": 300.0, "rel": 0.02}}]  # overlap scale 3.0
    empty = PeakMeasurementSet(measurements=())
    agree = [AO(13.55, empty, "a", relative_response=1.0, relative_response_rel_sigma=0.02),
             AO(4.6, empty, "b", relative_response=3.0, relative_response_rel_sigma=0.02)]   # matches 3.0
    disagree = [AO(13.55, empty, "a", relative_response=1.0, relative_response_rel_sigma=0.02),
                AO(4.6, empty, "b", relative_response=2.0, relative_response_rel_sigma=0.02)]  # 2.0 != 3.0
    e_ok = _edge(agree, xraw, 0, 1)
    e_bad = _edge(disagree, xraw, 0, 1)
    assert e_ok["basis"] == "known_response" and e_ok.get("response_cross_check") != "disagree"
    assert e_bad["basis"] == "known_response" and e_bad["scale"] == 2.0          # measured exposure used
    assert e_bad.get("response_cross_check") == "disagree"                       # but disagreement flagged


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
    # the conflict is attributed to the specific element whose two acquisitions disagree (K)
    assert r.element_status["K"] == "conflicted"
    assert any(d.code == "joint_element_conflicted" for d in r.diagnostics)
    assert r.ratio_status["K/Ca"].startswith("not_reportable")


def _mono(sym_nets, exc, label, resp=1.0, resp_sigma=0.10):
    import math
    ms = tuple(PeakMeasurement(s, REF[s].line_energy_kev, n, n, 0.0, 1, True,
                               net_sigma=math.sqrt(n), detection="detected")
               for s, n in sym_nets.items())
    return AcquisitionObservation(exc, PeakMeasurementSet(measurements=ms), label,
                                  relative_response=resp, relative_response_rel_sigma=resp_sigma)


def test_monitor_readings_independent_each_used_once():
    # N>=3 INDEPENDENT 10% monitor readings with NO overlap: the B/A scale uncertainty is sqrt(2)*10%,
    # and adding a third acquisition must NOT shrink it (each monitor reading informs its own
    # acquisition once; it was being double-counted via all-pairs difference constraints -> 11.55%).
    import math
    A = _mono({"Ca": 1.0e4, "Fe": 1.0e4}, 13.55, "A")      # reference (most cations)
    B = _mono({"Si": 1.0e4}, 4.6, "B")
    C = _mono({"Ti": 1.0e4}, 8.0, "C")
    r2 = quantify_joint([A, B], ELS, reference="Ca", rules=RULES)
    r3 = quantify_joint([A, B, C], ELS, reference="Ca", rules=RULES)
    s2 = r2.acquisition_scales["B"]["rel_sigma"]
    s3 = r3.acquisition_scales["B"]["rel_sigma"]
    assert s2 == pytest.approx(math.sqrt(2) * 0.10, rel=0.02)
    assert s3 == pytest.approx(s2, rel=1e-6)                # the third acquisition does not change B/A
    # and a third independent reading does not sharpen C relative to A either
    assert r3.acquisition_scales["C"]["rel_sigma"] == pytest.approx(math.sqrt(2) * 0.10, rel=0.02)


def test_quantify_joint_anchor_invariant_under_genuine_anchor_change():
    # Flip which acquisition is auto-chosen as the reference (same excitation + cation count -> the
    # choice falls to the label), on identical physics linked by the Ca overlap. The final ratio
    # VALUES, their uncertainties and the statuses must not depend on the anchor.
    a_lines = _fwd(["Ca", "Fe"], 13.55, 1.0)
    b_lines = _fwd(["Ca", "Si"], 13.55, 1.5)               # a real cross-energy scale a_B/a_A = 1.5
    cfg1 = [AcquisitionObservation(13.55, a_lines, "aaa"),
            AcquisitionObservation(13.55, b_lines, "bbb")]  # ref = "aaa"
    cfg2 = [AcquisitionObservation(13.55, a_lines, "zzz"),
            AcquisitionObservation(13.55, b_lines, "bbb")]  # ref = "bbb"
    r1 = quantify_joint(cfg1, ELS, reference="Ca", rules=RULES)
    r2 = quantify_joint(cfg2, ELS, reference="Ca", rules=RULES)
    assert r1.reference_acquisition != r2.reference_acquisition   # a genuine change of anchor
    for ratio in ("Ca/Fe", "Fe/Si", "Ca/Si"):
        assert r1.ratio_value[ratio] == pytest.approx(r2.ratio_value[ratio], rel=1e-6)
        assert r1.ratio_rel_sigma[ratio] == pytest.approx(r2.ratio_rel_sigma[ratio], rel=1e-6)
        assert r1.ratio_status[ratio] == r2.ratio_status[ratio]


def test_disputed_scale_withholds_cross_ratios_preserves_within():
    # A declared B/A of 2.0 versus an overlap-inferred 3.0: the disputed cross-energy scale must
    # WITHHOLD the cross-energy ratios that depend on it (Fe in A, Si in B) while preserving the
    # within-acquisition ratios, whose scale cancels (Ca/Fe in A; Ca/Si in B).
    a = _fwd(["Ca", "Fe", "Ti"], 13.55, 1.0)             # 3 cations -> the reference acquisition
    b = _fwd(["Ca", "Si"], 4.6, 3.0)                     # the Ca overlap implies a_B/a_A = 3.0
    obsA = AcquisitionObservation(13.55, a, "A", relative_response=1.0, relative_response_rel_sigma=0.02)
    obsB = AcquisitionObservation(4.6, b, "B", relative_response=2.0, relative_response_rel_sigma=0.02)
    r = quantify_joint([obsA, obsB], ELS, reference="Ca", rules=RULES)
    assert r.reference_acquisition == "A"
    assert r.acquisition_scales["B"].get("response_cross_check") == "disagree"
    assert any(d.code == "cross_energy_scale_inconsistent" for d in r.diagnostics)
    # cross-energy ratios depending on the disputed scale are NOT determined
    assert r.ratio_status["Fe/Si"] != "determined"
    # within-acquisition ratios survive and recover the truth (scale cancels)
    truth_cafe = (_ELMF["Ca"] / ATW["Ca"]) / (_ELMF["Fe"] / ATW["Fe"])
    truth_casi = (_ELMF["Ca"] / ATW["Ca"]) / (_ELMF["Si"] / ATW["Si"])
    assert r.ratio_status["Ca/Fe"] == "determined"
    assert r.ratio_value["Ca/Fe"] == pytest.approx(truth_cafe, rel=0.1)
    assert r.ratio_status["Ca/Si"] == "determined"
    assert r.ratio_value["Ca/Si"] == pytest.approx(truth_casi, rel=0.1)


def test_zero_area_line_does_not_bridge_acquisitions():
    # A line the fit discarded (net 0) cannot link two acquisitions: B shares only Ca with the
    # reference, but its Ca is zero, so B is unlinked and its unique Si is cross-indeterminate.
    a = _fwd(["Ca", "Fe", "Ti"], 13.55, 1.0)             # 3 cations -> the reference acquisition
    b_full = _fwd(["Ca", "Si"], 4.6, 1.0)
    bad = tuple(PeakMeasurement(m.label, m.center_kev, 0.0 if m.label == "Ca" else m.net, m.gross,
                                m.background, m.n_channels, m.in_range, net_sigma=m.net_sigma,
                                detection="detected")
                for m in b_full.measurements)
    obsA = AcquisitionObservation(13.55, a, "A")
    obsB = AcquisitionObservation(4.6, PeakMeasurementSet(measurements=bad), "B")
    r = quantify_joint([obsA, obsB], ELS, reference="Ca", rules=RULES)
    assert r.reference_acquisition == "A"
    assert r.element_status["Si"] == "cross_indeterminate"
    assert r.ratio_status["Fe/Si"] != "determined"


def test_disputed_pair_withheld_regardless_of_reference(monkeypatch):
    # B and C have a DECLARED response ratio of 2 but a Ca-overlap ratio of 3, so their relative scale
    # is disputed; A is linked by monitor readings only (no overlap with either). Fe (in B) / Si (in C)
    # must CROSS the disputed B-C link, so it must be WITHHELD no matter which acquisition is chosen as
    # the reference. The decision depends on the evidence for the ratio, not on the gauge: previously the
    # dispute was only tested against the reference, so Fe/Si flipped to determined once A was the anchor.
    import axiomm.analysis.quant.multienergy as me
    a = _fwd(["Ti"], 8.0, 1.0)                              # monitor-only; shares no line with B or C
    b = _fwd(["Ca", "Fe"], 13.55, 1.0)                     # Ca overlaps C; Fe unique
    c = _fwd(["Ca", "Si"], 4.6, 3.0)                       # Ca overlap implies a_C/a_B = 3.0
    obsA = AcquisitionObservation(8.0, a, "A", relative_response=1.0, relative_response_rel_sigma=0.02)
    obsB = AcquisitionObservation(13.55, b, "B", relative_response=1.0, relative_response_rel_sigma=0.02)
    obsC = AcquisitionObservation(4.6, c, "C", relative_response=2.0, relative_response_rel_sigma=0.02)
    obs = [obsA, obsB, obsC]                                # monitor says a_C/a_B = 2.0, overlap says 3.0
    truth_cafe = (_ELMF["Ca"] / ATW["Ca"]) / (_ELMF["Fe"] / ATW["Fe"])
    truth_casi = (_ELMF["Ca"] / ATW["Ca"]) / (_ELMF["Si"] / ATW["Si"])
    for ref_idx, lab in ((0, "A"), (1, "B"), (2, "C")):
        monkeypatch.setattr(me, "_choose_reference_acquisition", lambda _o, _r=ref_idx: _r)
        r = me.quantify_joint(obs, ELS, reference="Ca", rules=RULES)
        assert r.reference_acquisition == lab, lab
        assert r.ratio_status["Fe/Si"].startswith("not_reportable"), (lab, r.ratio_status["Fe/Si"])
        assert any(d.code == "cross_energy_scale_inconsistent" for d in r.diagnostics), lab
        # within-acquisition ratios (scale cancels) survive and recover the truth under EVERY anchor
        assert r.ratio_status["Ca/Fe"] == "determined", lab
        assert r.ratio_value["Ca/Fe"] == pytest.approx(truth_cafe, rel=0.1), lab
        assert r.ratio_status["Ca/Si"] == "determined", lab
        assert r.ratio_value["Ca/Si"] == pytest.approx(truth_casi, rel=0.1), lab


def test_within_acquisition_fallback_is_reproducible_and_exports_source(monkeypatch):
    # A DISPUTED B-C scale with Ti/Fe measurable WITHIN each acquisition (its scale cancels), but the
    # two acquisitions disagree on it: B has net Ti/Fe = 20/200, C has 66/600. Holding B as the
    # reference, the previous fallback took ``within_js[0]`` — the FIRST acquisition in INPUT ORDER —
    # so reversing the input flipped the determined Ti/Fe (0.100 <-> 0.110). The fallback must instead
    # pick by a reproducible EVIDENCE rule (smallest combined relative uncertainty, deterministic
    # excitation/label tiebreak) and EXPORT which acquisition supplied the ratio.
    import math as _m

    import axiomm.analysis.quant.multienergy as me

    def _acq(label, fe_net, ti_net, resp):
        # Poisson-like sigma (sqrt of counts): more counts -> smaller relative uncertainty. Both
        # acquisitions share the SAME excitation so the per-energy sensitivities cancel between them
        # and the within-ratios differ purely by the injected net ratios.
        ms = (PeakMeasurement("Fe", REF["Fe"].line_energy_kev, fe_net, fe_net, 0.0, 13, True,
                              net_sigma=_m.sqrt(fe_net), detection="detected"),
              PeakMeasurement("Ti", REF["Ti"].line_energy_kev, ti_net, ti_net, 0.0, 13, True,
                              net_sigma=_m.sqrt(ti_net), detection="detected"))
        return AcquisitionObservation(13.55, PeakMeasurementSet(measurements=ms), label,
                                      relative_response=resp, relative_response_rel_sigma=0.02)

    # Monitor says a_C/a_B = 2.0; the overlap (Fe=600/200=3.0, Ti=66/20=3.3) disagrees -> B-C disputed.
    # C carries ~3x the counts, so its within-ratio is the better-measured evidence.
    B = _acq("B", 200.0, 20.0, 1.0)
    C = _acq("C", 600.0, 66.0, 2.0)

    out = {}
    for order in (("B", "C"), ("C", "B")):
        obs = [B if o == "B" else C for o in order]
        b_idx = order.index("B")
        monkeypatch.setattr(me, "_choose_reference_acquisition", lambda _o, _r=b_idx: _r)
        r = me.quantify_joint(obs, ELS, reference="Fe", rules=RULES)
        assert r.reference_acquisition == "B", order
        assert r.acquisition_scales["C"].get("response_cross_check") == "disagree", order
        assert r.ratio_status["Ti/Fe"] == "determined", order
        out[order] = (r.ratio_value["Ti/Fe"], r.ratio_source.get("Ti/Fe"))

    (v_bc, src_bc), (v_cb, src_cb) = out[("B", "C")], out[("C", "B")]
    # REPRODUCIBLE: identical determined Ti/Fe and identical exported source under input reversal.
    assert v_bc == pytest.approx(v_cb), (v_bc, v_cb)
    assert src_bc == src_cb, (src_bc, src_cb)
    # the evidence rule selects the better-measured acquisition (C: more counts -> smaller rel sigma),
    # NOT whichever happened to be listed first.
    assert src_bc == "C", (src_bc, src_cb)


# --- configurable reported ratios (public quantify_joint `ratios=` option) ---------------------

_SEVEN = ["Ca/Fe", "Ca/Ti", "Fe/Si", "K/Ca", "Ti/Fe", "Ca/Si", "K/Si"]


def test_quantify_joint_default_reports_the_historical_seven():
    # Omitting `ratios` reports exactly the historical seven, with the SAME status and value as
    # declaring them explicitly (so the RM1 benchmark can name them without changing any result).
    # The only difference is the uncertainty container shape, covered by the legacy-shape test below.
    obs = AcquisitionObservation(13.55, _fwd(["Si", "K", "Ca", "Ti", "Fe"], 13.55, 1.0), "only")
    r_omitted = quantify_joint([obs], ELS, reference="Ca", rules=RULES)
    r_explicit = quantify_joint([obs], ELS, reference="Ca", rules=RULES, ratios=_SEVEN)
    assert set(r_omitted.ratio_status) == set(_SEVEN)
    assert r_omitted.ratio_status == r_explicit.ratio_status
    assert r_omitted.ratio_value == r_explicit.ratio_value


def test_quantify_joint_single_acquisition_omitted_ratios_preserve_legacy_rel_sigma_shape():
    # Base-commit compatibility: on a SINGLE acquisition, omitting `ratios` must keep the historical
    # EMPTY ratio_rel_sigma ({}), not a {ratio: None} dict. Explicitly requesting ratios instead gives
    # one uncertainty entry per ratio, None where the single-energy path has no covariance.
    obs = AcquisitionObservation(13.55, _fwd(["Si", "K", "Ca", "Ti", "Fe"], 13.55, 1.0), "only")
    r_omitted = quantify_joint([obs], ELS, reference="Ca", rules=RULES)
    assert r_omitted.ratio_rel_sigma == {}                   # legacy shape: empty, not {r: None}
    assert set(r_omitted.ratio_status) == set(_SEVEN)        # status/value still cover the seven
    r_explicit = quantify_joint([obs], ELS, reference="Ca", rules=RULES, ratios=_SEVEN)
    assert set(r_explicit.ratio_rel_sigma) == set(_SEVEN)    # one entry per requested ratio
    assert all(v is None for v in r_explicit.ratio_rel_sigma.values())


def test_quantify_joint_custom_ratios_single_acquisition():
    # N=1 (single-acquisition path). A ratio OUTSIDE the RM1 panel (Fe/Ca, the reciprocal of a panel
    # entry) is computed with value + status; a requested ratio whose element is absent (Mn) must be
    # kept VISIBLE as unavailable, never dropped. Each requested ratio carries all three fields.
    obs = AcquisitionObservation(13.55, _fwd(["Si", "K", "Ca", "Ti", "Fe"], 13.55, 1.0), "only")
    r = quantify_joint([obs], ELS, reference="Ca", rules=RULES, ratios=["Fe/Ca", "Mn/Fe"])
    assert set(r.ratio_status) == {"Fe/Ca", "Mn/Fe"}
    assert set(r.ratio_value) == {"Fe/Ca", "Mn/Fe"}
    assert set(r.ratio_rel_sigma) == {"Fe/Ca", "Mn/Fe"}        # uncertainty present for each
    # outside-panel ratio determined and correct
    assert r.ratio_status["Fe/Ca"] == "determined"
    truth_feca = (_ELMF["Fe"] / ATW["Fe"]) / (_ELMF["Ca"] / ATW["Ca"])
    assert r.ratio_value["Fe/Ca"] == pytest.approx(truth_feca, rel=0.1)
    assert r.ratio_rel_sigma["Fe/Ca"] is None                 # single-energy: no ratio covariance
    # requested-but-unavailable ratio is kept visible with its reason
    assert r.ratio_value["Mn/Fe"] is None
    assert "indeterminate" in r.ratio_status["Mn/Fe"]
    # a custom list REPLACES the default seven
    assert "Ca/Fe" not in r.ratio_status


def test_quantify_joint_custom_ratios_joint_withholds_disputed():
    # N>=2 (joint path). A disputed cross-energy scale must WITHHOLD a requested ratio that depends on
    # it (Fe in A / Si in B) while an outside-panel ratio whose elements share one acquisition (Ti/Ca,
    # scale-free within A) is still determined; an absent element (Mn) stays visible.
    a = _fwd(["Ca", "Fe", "Ti"], 13.55, 1.0)             # reference acquisition (3 cations)
    b = _fwd(["Ca", "Si"], 4.6, 3.0)                     # Ca overlap implies a_B/a_A = 3.0
    obsA = AcquisitionObservation(13.55, a, "A", relative_response=1.0, relative_response_rel_sigma=0.02)
    obsB = AcquisitionObservation(4.6, b, "B", relative_response=2.0, relative_response_rel_sigma=0.02)
    r = quantify_joint([obsA, obsB], ELS, reference="Ca", rules=RULES, ratios=["Fe/Si", "Ti/Ca", "Mn/Fe"])
    assert set(r.ratio_status) == {"Fe/Si", "Ti/Ca", "Mn/Fe"}
    # the withheld cross-energy ratio is kept visible with its reason
    assert r.ratio_status["Fe/Si"].startswith("not_reportable")
    assert r.ratio_status["Fe/Si"] != "determined"
    # outside-panel ratio determined via the scale-free within-acquisition path
    assert r.ratio_status["Ti/Ca"] == "determined"
    truth_tica = (_ELMF["Ti"] / ATW["Ti"]) / (_ELMF["Ca"] / ATW["Ca"])
    assert r.ratio_value["Ti/Ca"] == pytest.approx(truth_tica, rel=0.1)
    # absent element kept visible, not dropped
    assert "Mn/Fe" in r.ratio_status and r.ratio_value["Mn/Fe"] is None
    assert "Ca/Fe" not in r.ratio_status


def test_quantify_joint_ratios_are_normalised_and_deduped():
    obs = AcquisitionObservation(13.55, _fwd(["Si", "K", "Ca", "Ti", "Fe"], 13.55, 1.0), "only")
    r = quantify_joint([obs], ELS, reference="Ca", rules=RULES, ratios=[" Fe / Ca ", "Fe/Ca"])
    assert list(r.ratio_status) == ["Fe/Ca"]                  # whitespace stripped, duplicate dropped


def test_quantify_joint_rejects_malformed_ratios():
    obs = AcquisitionObservation(13.55, _fwd(["Si", "K", "Ca", "Ti", "Fe"], 13.55, 1.0), "only")
    for bad in (["FeSi"], ["Fe/"], ["Fe/Si/Ca"], ["Fe/Xx"], [""], "Fe/Si", []):
        with pytest.raises(PayloadValidationError):
            quantify_joint([obs], ELS, reference="Ca", rules=RULES, ratios=bad)
