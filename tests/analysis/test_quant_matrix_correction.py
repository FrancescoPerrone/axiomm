"""Tests for the opt-in matrix/detector-corrected ("complete") sensitivity mode.

The frozen uncorrected path is covered elsewhere; these cover the new module only.
xraylib is required for the physics, so the runtime tests skip without it.
"""
from __future__ import annotations

import pytest

from axiomm.analysis.errors import PayloadValidationError
from axiomm.analysis.mineralogy.reference import ElementRef
from axiomm.analysis.peaks.models import PeakMeasurement, PeakMeasurementSet
from axiomm.analysis.quant import CompositionRules, compute_k_factors, quantify

xraylib = pytest.importorskip("xraylib")
from axiomm.analysis.quant import effective_k_factors, quantify_matrix_corrected

EXC = 13.55
# Si, Ca, Fe cations + F (ultra-low energy, must be guarded) + O for oxide conversion
SI = ElementRef("Si", 1.740, 28.085, 14, ("SiO2", 1, 2), "Ka")
CA = ElementRef("Ca", 3.692, 40.078, 20, ("CaO", 1, 1), "Ka")
FE = ElementRef("Fe", 6.404, 55.845, 26, ("FeO", 1, 1), "Ka")
F = ElementRef("F", 0.677, 18.998, 9, ("F", 1, 0), "Ka")
OXY = ElementRef("O", 0.525, 15.999, 8, None, "Ka")


def _peaks(nets):
    return PeakMeasurementSet(measurements=tuple(
        PeakMeasurement(s, e, float(n), float(n), 0.0, 13, True) for s, e, n in nets))


def test_default_mode_is_uncorrected():
    assert CompositionRules().kfactor_mode == "theoretical_uncorrected"


@pytest.mark.parametrize("bad", [
    {"kfactor_mode": "nonsense"}, {"incidence_deg": 0.0}, {"takeoff_deg": 120.0},
    {"detector_window_um": -1.0}, {"sample_thickness_mg_cm2": 0.0}, {"iterations": 0}])
def test_composition_rules_validation(bad):
    with pytest.raises(PayloadValidationError):
        CompositionRules(**bad)


def test_effective_k_factors_absorption_lowers_low_energy_sensitivity():
    # with a silicate matrix, the EFFECTIVE sensitivity of Si (low E, heavily absorbed)
    # must be suppressed relative to its production sensitivity, pushing k_Si up.
    rules = CompositionRules(kfactor_mode="matrix_corrected", reference_element="Fe")
    mf = {14: 0.25, 20: 0.07, 26: 0.10, 8: 0.58}  # ~silicate-ish mass fractions by Z
    base = compute_k_factors([SI, CA, FE], excitation_kev=EXC, reference="Fe")
    eff = effective_k_factors([SI, CA, FE], excitation_kev=EXC, reference="Fe",
                              mass_fractions_by_z=mf, rules=rules)
    # Si effective sensitivity < Si production sensitivity (absorption + detector eff < 1)
    assert eff.sensitivities["Si"] < base.sensitivities["Si"]
    # detector efficiency and matrix absorption both reduce low-energy sensitivity more
    assert eff.k_factors["Si"] > base.k_factors["Si"]        # Si boosted more after correction
    assert eff.provenance.backend == "kfactors_matrix_corrected"


def test_matrix_corrected_guards_ultra_low_energy_lines():
    rules = CompositionRules(kfactor_mode="matrix_corrected", reference_element="Ca",
                             min_corrected_line_kev=1.0)
    peaks = _peaks([("Si", 1.740, 500.0), ("Ca", 3.692, 2000.0),
                    ("Fe", 6.404, 30000.0), ("F", 0.677, 50.0)])
    q, _k, info = quantify_matrix_corrected(peaks, [SI, CA, FE, F, OXY],
                                           excitation_kev=EXC, reference="Ca", rules=rules)
    # F (0.677 keV) is excluded; it must NOT dominate the composition
    assert any(x["symbol"] == "F" for x in info["excluded_low_energy"])
    assert "F" not in info["corrected_elements"]
    assert q.wt_percent_element.get("F", 0.0) == 0.0


def test_matrix_corrected_reference_must_survive_guard():
    rules = CompositionRules(kfactor_mode="matrix_corrected", reference_element="F",
                             min_corrected_line_kev=1.0)
    peaks = _peaks([("Si", 1.740, 500.0), ("F", 0.677, 50.0)])
    with pytest.raises(PayloadValidationError):
        quantify_matrix_corrected(peaks, [SI, F, OXY], excitation_kev=EXC, reference="F", rules=rules)


def test_matrix_corrected_changes_ratios_vs_uncorrected():
    # same peaks, same reference: the correction must move the Fe/Si ratio toward Si
    peaks = _peaks([("Si", 1.740, 500.0), ("Ca", 3.692, 2000.0), ("Fe", 6.404, 30000.0)])
    k0 = compute_k_factors([SI, CA, FE], excitation_kev=EXC, reference="Ca")
    q0 = quantify(peaks, k0, [SI, CA, FE, OXY])
    rules = CompositionRules(kfactor_mode="matrix_corrected", reference_element="Ca")
    qC, _kC, info = quantify_matrix_corrected(peaks, [SI, CA, FE, OXY],
                                             excitation_kev=EXC, reference="Ca", rules=rules)
    # corrected Si wt% is higher (absorption/efficiency boosts the suppressed low-E line)
    assert qC.wt_percent_element["Si"] > q0.wt_percent_element["Si"]
    assert info["mode"] == "matrix_corrected"


def test_secondary_fluorescence_reduces_enhanced_element_and_credits_fisx():
    # Fe Ka (6.40 keV) is above the Ca K-edge (4.04), so it secondarily enhances Ca; correcting for
    # it must LOWER the derived Ca relative to Fe, record the fisx backend, and be off by default.
    pytest.importorskip("fisx")
    peaks = _peaks([("Si", 1.740, 2000.0), ("Ca", 3.692, 8000.0), ("Fe", 6.404, 60000.0)])
    els = [SI, CA, FE, OXY]
    q_off, _k, i_off = quantify_matrix_corrected(
        peaks, els, excitation_kev=EXC, reference="Fe",
        rules=CompositionRules(kfactor_mode="matrix_corrected", reference_element="Fe"))
    q_on, _k2, i_on = quantify_matrix_corrected(
        peaks, els, excitation_kev=EXC, reference="Fe",
        rules=CompositionRules(kfactor_mode="matrix_corrected", reference_element="Fe",
                               secondary_fluorescence=True))
    ca_fe_off = q_off.wt_percent_element["Ca"] / q_off.wt_percent_element["Fe"]
    ca_fe_on = q_on.wt_percent_element["Ca"] / q_on.wt_percent_element["Fe"]
    assert ca_fe_on < ca_fe_off                                      # enhancement removed -> Ca down
    assert i_on["secondary_fluorescence"]["enhancement_factors"]["Ca"] > 1.0
    assert "fisx" in i_on["secondary_fluorescence"]["backend"]
    assert "secondary_fluorescence" not in i_off                    # off by default
    assert CompositionRules().secondary_fluorescence is False


def test_secondary_fluorescence_rejects_unsupported_domain():
    # The initial implementation is Ka-only and thick-sample-only; an L-line element or a finite
    # sample thickness must be rejected BEFORE quantification, not silently approximated.
    pytest.importorskip("fisx")
    peaks = _peaks([("Si", 1.740, 2000.0), ("Ca", 3.692, 8000.0), ("Fe", 6.404, 60000.0)])
    ba = ElementRef("Ba", 4.466, 137.327, 56, ("BaO", 1, 1), "La")   # L-line
    with pytest.raises(PayloadValidationError, match="K-alpha"):
        quantify_matrix_corrected(
            _peaks([("Ba", 4.466, 5000.0), ("Fe", 6.404, 60000.0)]), [ba, FE, OXY],
            excitation_kev=EXC, reference="Fe",
            rules=CompositionRules(kfactor_mode="matrix_corrected", reference_element="Fe",
                                   secondary_fluorescence=True))
    with pytest.raises(PayloadValidationError, match="thick-sample"):
        quantify_matrix_corrected(
            peaks, [SI, CA, FE, OXY], excitation_kev=EXC, reference="Fe",
            rules=CompositionRules(kfactor_mode="matrix_corrected", reference_element="Fe",
                                   secondary_fluorescence=True, sample_thickness_mg_cm2=50.0))


def _graded_peaks(rows):
    """PeakMeasurementSet with explicit detection grades (rows: sym, energy, net, sigma, grade)."""
    return PeakMeasurementSet(measurements=tuple(
        PeakMeasurement(s, e, float(n), float(n), 0.0, 13, True, net_sigma=sg, detection=d)
        for s, e, n, sg, d in rows))


def test_below_detection_cation_is_excluded_from_matrix_not_quantified():
    # A sub-significant positive fit (noise) must NOT enter the matrix or the composition: it is
    # recorded as excluded_not_detected, never as a measured constituent. Detected lines are kept.
    peaks = _graded_peaks([
        ("Si", 1.740, 2000.0, 100.0, "detected"),
        ("Ca", 3.692, 8000.0, 90.0, "detected"),
        ("Fe", 6.404, 60000.0, 250.0, "detected"),
        ("Ti", 4.511, 40.0, 50.0, "below_detection"),     # noise-level positive
    ])
    ti = ElementRef("Ti", 4.511, 47.867, 22, ("TiO2", 1, 2), "Ka")
    q, _k, info = quantify_matrix_corrected(
        peaks, [SI, CA, FE, ti, OXY], excitation_kev=EXC, reference="Fe",
        rules=CompositionRules(kfactor_mode="matrix_corrected", reference_element="Fe"))
    assert "Ti" not in q.wt_percent_element                       # not quantified
    assert "TiO2" not in q.wt_percent_oxide                       # no false oxide in the matrix
    assert any(x["symbol"] == "Ti" and x["detection"] == "below_detection"
               for x in info["excluded_not_detected"])
    assert {"Si", "Ca", "Fe"} <= set(q.wt_percent_element)        # detected cations kept


def test_ungraded_peaks_are_not_screened_backward_compatible():
    # detection defaults to "unknown" (frozen net-window extractor / hand-built sets); those are
    # NOT screened, so the corrected path is unchanged for ungraded input.
    graded = _graded_peaks([
        ("Si", 1.740, 2000.0, 10.0, "detected"), ("Ca", 3.692, 8000.0, 10.0, "detected"),
        ("Fe", 6.404, 60000.0, 10.0, "detected"), ("Ti", 4.511, 40.0, 50.0, "below_detection")])
    ungraded = _peaks([("Si", 1.740, 2000.0), ("Ca", 3.692, 8000.0),
                       ("Fe", 6.404, 60000.0), ("Ti", 4.511, 40.0)])
    ti = ElementRef("Ti", 4.511, 47.867, 22, ("TiO2", 1, 2), "Ka")
    els = [SI, CA, FE, ti, OXY]
    rules = CompositionRules(kfactor_mode="matrix_corrected", reference_element="Fe")
    q_u, _k, info_u = quantify_matrix_corrected(ungraded, els, excitation_kev=EXC, reference="Fe", rules=rules)
    assert "Ti" in q_u.wt_percent_element                         # ungraded Ti is quantified (as before)
    assert info_u["excluded_not_detected"] == []
    q_g, _k2, _info_g = quantify_matrix_corrected(graded, els, excitation_kev=EXC, reference="Fe", rules=rules)
    assert "Ti" not in q_g.wt_percent_element                     # graded below_detection Ti screened


def test_matrix_prior_requires_source_and_valid_values():
    # declared matrix information must carry a provenance source and be a sane wt% map
    with pytest.raises(PayloadValidationError, match="matrix_prior_source"):
        CompositionRules(kfactor_mode="matrix_corrected", matrix_prior={"Al2O3": 13.4})
    with pytest.raises(PayloadValidationError, match="sum to < 100"):
        CompositionRules(kfactor_mode="matrix_corrected", matrix_prior={"Al2O3": 60.0, "MgO": 50.0},
                         matrix_prior_source="x")
    with pytest.raises(PayloadValidationError, match="without matrix_prior"):
        CompositionRules(kfactor_mode="matrix_corrected", matrix_prior_source="orphan")
    # valid
    r = CompositionRules(kfactor_mode="matrix_corrected", matrix_prior={"Al2O3": 13.4},
                         matrix_prior_source="EPMA")
    assert r.matrix_prior == {"Al2O3": 13.4} and r.matrix_prior_source == "EPMA"


def test_matrix_prior_supplies_undetected_major_and_ignores_detected():
    # Al is genuinely present but below_detection here; declaring it (with source) puts it in the
    # absorption matrix and changes the corrected ratios, while a prior entry for a DETECTED element
    # (Ca) is ignored (the measurement wins).
    al = ElementRef("Al", 1.486, 26.982, 13, ("Al2O3", 2, 3), "Ka")
    peaks = _graded_peaks([
        ("Si", 1.740, 2000.0, 100.0, "detected"),
        ("Ca", 3.692, 8000.0, 90.0, "detected"),
        ("Fe", 6.404, 60000.0, 250.0, "detected"),
        ("Al", 1.486, 30.0, 60.0, "below_detection")])
    els = [SI, CA, FE, al, OXY]
    base = dict(kfactor_mode="matrix_corrected", reference_element="Fe")
    q0, _k0, _i0 = quantify_matrix_corrected(peaks, els, excitation_kev=EXC, reference="Fe",
                                             rules=CompositionRules(**base))
    q1, _k1, info1 = quantify_matrix_corrected(
        peaks, els, excitation_kev=EXC, reference="Fe",
        rules=CompositionRules(matrix_prior={"Al2O3": 14.0, "CaO": 5.0},
                               matrix_prior_source="EPMA (declared)", **base))
    mp = info1["matrix_prior"]
    assert mp["supplied_elements"] == ["Al"]                      # Al supplied (undetected)
    assert "CaO" in mp["ignored_because_detected"]                # Ca is detected -> declared value ignored
    assert mp["source"] == "EPMA (declared)"
    # the declared Al matrix changes the corrected Ca/Fe (absorption differs with Al2O3 present)
    assert q0.wt_percent_element["Ca"] / q0.wt_percent_element["Fe"] != pytest.approx(
        q1.wt_percent_element["Ca"] / q1.wt_percent_element["Fe"], rel=1e-6)
    assert "Al" not in q1.wt_percent_element                      # prior informs absorption, not composition


def test_undetected_reference_is_rejected():
    peaks = _graded_peaks([
        ("Si", 1.740, 2000.0, 100.0, "detected"),
        ("Ca", 3.692, 30.0, 60.0, "below_detection"),            # reference not detected
        ("Fe", 6.404, 60000.0, 250.0, "detected")])
    with pytest.raises(PayloadValidationError, match="not detected"):
        quantify_matrix_corrected(peaks, [SI, CA, FE, OXY], excitation_kev=EXC, reference="Ca",
                                  rules=CompositionRules(kfactor_mode="matrix_corrected",
                                                         reference_element="Ca"))


def test_secondary_fluorescence_empty_matrix_is_established_unity_not_failure():
    # The valid unity limiting case: an empty matrix has nothing to self-enhance from, so every
    # factor is a PHYSICALLY ESTABLISHED 1.0 with status "computed" — distinct from an "unavailable"
    # failure, which must never be reported as a successful unity correction.
    pytest.importorskip("fisx")
    from axiomm.analysis.quant.matrix_correction import _import_xraylib, _secondary_enhancement
    rules = CompositionRules(kfactor_mode="matrix_corrected", reference_element="Fe",
                             secondary_fluorescence=True)
    factors, statuses = _secondary_enhancement({}, EXC, rules, [SI, CA, FE], _import_xraylib())
    assert factors == {"Si": 1.0, "Ca": 1.0, "Fe": 1.0}
    assert set(statuses.values()) == {"absent"}       # absent from the matrix, not a failure


def test_secondary_fluorescence_absent_element_does_not_suppress_correction():
    # An element present in k_elems but ABSENT from the current matrix estimate (zero concentration)
    # carries no signal; its enhancement is an immaterial unity ("absent") and must NOT block the
    # correction for the elements that ARE present (regression: it previously made it a no-op).
    pytest.importorskip("fisx")
    from axiomm.analysis.quant.matrix_correction import _import_xraylib, _secondary_enhancement
    ti = ElementRef("Ti", 4.511, 47.867, 22, ("TiO2", 1, 2), "Ka")
    rules = CompositionRules(kfactor_mode="matrix_corrected", reference_element="Fe",
                             secondary_fluorescence=True)
    mf = {14: 0.25, 20: 0.07, 26: 0.10, 8: 0.58}          # Si, Ca, Fe, O present; Ti (Z=22) absent
    factors, statuses = _secondary_enhancement(mf, EXC, rules, [SI, CA, FE, ti], _import_xraylib())
    assert statuses["Ti"] == "absent" and factors["Ti"] == 1.0
    assert statuses["Si"] == "computed" and statuses["Ca"] == "computed"
    assert "unavailable" not in statuses.values()         # absence is not a failure


def test_secondary_fluorescence_convention_and_ordering_recorded():
    # On a real matrix Fe (the highest K line) is enhanced least and Ca most, all "computed"; and
    # the recorded convention names the Ka transitions, the primary+secondary+tertiary contributions
    # and the exclusion of the detector 'efficiency' factor.
    pytest.importorskip("fisx")
    peaks = _peaks([("Si", 1.740, 2000.0), ("Ca", 3.692, 8000.0), ("Fe", 6.404, 60000.0)])
    _q, _k, info = quantify_matrix_corrected(
        peaks, [SI, CA, FE, OXY], excitation_kev=EXC, reference="Fe",
        rules=CompositionRules(kfactor_mode="matrix_corrected", reference_element="Fe",
                               secondary_fluorescence=True))
    sec = info["secondary_fluorescence"]
    assert sec["applied"] is True and sec["status"] == "computed"
    assert set(sec["enhancement_status"].values()) == {"computed"}
    assert sec["enhancement_factors"]["Ca"] > sec["enhancement_factors"]["Fe"]   # Ca enhanced most
    assert sec["enhancement_factors"]["Fe"] == pytest.approx(1.0, abs=0.05)      # highest line ~ unity
    assert sec["transitions"] == ["KL2", "KL3"] and sec["emission_family"] == "Ka"
    assert "tertiary" in sec["excitation_contributions"]
    assert "efficiency" in sec["convention"]


def test_secondary_unavailable_is_not_applied_as_silent_unity(monkeypatch):
    # A per-line fisx calculation that comes back "unavailable" must NOT be substituted by unity:
    # the correction is left UNAPPLIED, flagged incomplete, and the composition equals the
    # secondary-OFF composition (no silent correction).
    pytest.importorskip("fisx")                       # the secondary-ON meta record imports fisx
    import axiomm.analysis.quant.matrix_correction as mc
    peaks = _peaks([("Si", 1.740, 2000.0), ("Ca", 3.692, 8000.0), ("Fe", 6.404, 60000.0)])
    els = [SI, CA, FE, OXY]
    base_rules = dict(kfactor_mode="matrix_corrected", reference_element="Fe")
    q_off, _k, _i = quantify_matrix_corrected(
        peaks, els, excitation_kev=EXC, reference="Fe", rules=CompositionRules(**base_rules))

    def _one_unavailable(mf, exc, rules, k_elems, xl):
        factors = {e.symbol: (2.0 if e.symbol == "Ca" else 1.0) for e in k_elems}
        factors["Si"] = None                                   # one line could not be computed
        statuses = {e.symbol: ("unavailable" if e.symbol == "Si" else "computed") for e in k_elems}
        return factors, statuses

    monkeypatch.setattr(mc, "_secondary_enhancement", _one_unavailable)
    q_on, _k2, info = quantify_matrix_corrected(
        peaks, els, excitation_kev=EXC, reference="Fe",
        rules=CompositionRules(secondary_fluorescence=True, **base_rules))
    sec = info["secondary_fluorescence"]
    assert sec["applied"] is False and sec["status"] == "unavailable"
    assert sec["enhancement_status"]["Si"] == "unavailable"
    assert info["correction_incomplete"] is True
    # unapplied -> composition identical to the secondary-OFF run (NOT a unity-corrected variant)
    assert q_on.wt_percent_element["Ca"] == pytest.approx(q_off.wt_percent_element["Ca"], rel=1e-9)


def test_composition_correction_provenance_block_and_physical_model():
    # Item 4: every corrected QuantResult carries a machine-readable correction record, and the
    # physical_model reflects secondary fluorescence ONLY when it was actually applied.
    pytest.importorskip("fisx")
    peaks = _peaks([("Si", 1.740, 2000.0), ("Ca", 3.692, 8000.0), ("Fe", 6.404, 60000.0)])
    els = [SI, CA, FE, OXY]
    q_off, _k, _i = quantify_matrix_corrected(
        peaks, els, excitation_kev=EXC, reference="Fe",
        rules=CompositionRules(kfactor_mode="matrix_corrected", reference_element="Fe"))
    rec_off = q_off.provenance.params["composition_correction"]
    assert rec_off["applied_mode"] == "matrix_corrected" and rec_off["secondary_requested"] is False
    assert set(rec_off["effective_sensitivities"]) >= {"Si", "Ca", "Fe"}
    assert rec_off["instrument_assumptions"]["incidence_deg"]["unit"] == "deg"
    assert "NO secondary fluorescence" in q_off.provenance.params["physical_model"]

    q_on, _k2, _i2 = quantify_matrix_corrected(
        peaks, els, excitation_kev=EXC, reference="Fe",
        rules=CompositionRules(kfactor_mode="matrix_corrected", reference_element="Fe",
                               secondary_fluorescence=True))
    rec_on = q_on.provenance.params["composition_correction"]
    assert rec_on["applied_mode"] == "matrix_corrected+secondary_fluorescence"
    assert rec_on["secondary_applied"] is True
    assert rec_on["secondary_fluorescence"]["enhancement_status"]["Ca"] == "computed"
    assert "secondary fluorescence (fisx)" in q_on.provenance.params["physical_model"]


def test_absorption_factor_thin_vs_thick_limits():
    # F7 limiting cases: a thicker sample absorbs at least as much as a thinner one,
    # and a finite thick sample approaches the infinite-thickness factor.
    from axiomm.analysis.quant.matrix_correction import _absorption_factor, _import_xraylib
    xl = _import_xraylib()
    mf = {14: 0.25, 20: 0.07, 26: 0.10, 8: 0.58}
    thin = CompositionRules(kfactor_mode="matrix_corrected", sample_thickness_mg_cm2=0.1)
    thick = CompositionRules(kfactor_mode="matrix_corrected", sample_thickness_mg_cm2=1000.0)
    inf = CompositionRules(kfactor_mode="matrix_corrected", sample_thickness_mg_cm2=None)
    a_thin = _absorption_factor(xl, 1.74, EXC, mf, thin)
    a_thick = _absorption_factor(xl, 1.74, EXC, mf, thick)
    a_inf = _absorption_factor(xl, 1.74, EXC, mf, inf)
    assert 0 < a_thin < a_thick                       # thicker emits more (larger A) up to saturation
    assert a_thick == pytest.approx(a_inf, rel=1e-6)  # 1000 mg/cm^2 ~ infinitely thick here


def test_matrix_corrected_handles_zero_evidence_without_crashing():
    # F7 inadequate evidence: all-zero peaks must not crash; elements read measured_zero.
    rules = CompositionRules(kfactor_mode="matrix_corrected", reference_element="Ca")
    peaks = _peaks([("Si", 1.740, 0.0), ("Ca", 3.692, 0.0), ("Fe", 6.404, 0.0)])
    q, _k, info = quantify_matrix_corrected(peaks, [SI, CA, FE, OXY],
                                            excitation_kev=EXC, reference="Ca", rules=rules)
    assert info["mode"] == "matrix_corrected"
    assert all(q.wt_percent_element.get(e, 0.0) == 0.0 for e in ("Si", "Fe"))


def test_resolve_records_setting_source_with_user_over_metadata_over_assumption():
    r = CompositionRules.resolve(
        kfactor_mode="matrix_corrected", reference_element="Si",
        metadata={"takeoff_deg": 47.0, "detector_air_mm": 3.0},
        user={"takeoff_deg": 50.0, "incidence_deg": 60.0})
    assert (r.takeoff_deg, r.source_map["takeoff_deg"]) == (50.0, "user")      # user beats metadata
    assert (r.incidence_deg, r.source_map["incidence_deg"]) == (60.0, "user")
    assert (r.detector_air_mm, r.source_map["detector_air_mm"]) == (3.0, "metadata")
    assert r.source_map["detector_window_um"] == "assumption"                  # untouched -> assumption
    gp = r.geometry_provenance()
    assert gp["takeoff_deg"] == {"value": 50.0, "unit": "deg", "source": "user"}
    assert gp["detector_air_mm"]["source"] == "metadata"
    # resolution + extraction mode are tracked the same way, with units
    rr = CompositionRules.resolve(kfactor_mode="matrix_corrected",
                                  metadata={"resolution_fano": 0.12},
                                  user={"peak_extraction": "net_window"})
    assert rr.source_map["resolution_fano"] == "metadata"
    assert rr.geometry_provenance()["peak_extraction"] == {
        "value": "net_window", "unit": "mode", "source": "user"}
    assert rr.geometry_provenance()["resolution_noise_kev"]["unit"] == "keV"


def test_sources_validation_and_default():
    assert CompositionRules().source_map["incidence_deg"] == "assumption"       # None -> all assumption
    with pytest.raises(PayloadValidationError):
        CompositionRules(sources={"takeoff_deg": "guess"})                      # bad origin label
    with pytest.raises(PayloadValidationError):
        CompositionRules(sources={"not_a_field": "user"})                       # unknown field
    with pytest.raises(PayloadValidationError):
        CompositionRules.resolve(user={"nonsense_deg": 1.0})                    # unknown geometry key


def test_construction_equivalence_direct_dict_resolve():
    # the same effective settings reached three ways produce equal rules + k-factors
    fields = dict(kfactor_mode="matrix_corrected", reference_element="Ca", detector_air_mm=4.0)
    direct = CompositionRules(**fields)
    from axiomm.pipeline.config import PipelineConfig
    viadict = PipelineConfig(composition_rules=dict(fields)).composition_rules
    viaresolve = CompositionRules.resolve(kfactor_mode="matrix_corrected",
                                          reference_element="Ca", user={"detector_air_mm": 4.0})
    for r in (viadict, viaresolve):
        assert r.detector_air_mm == 4.0 and r.reference_element == "Ca"
        assert r.kfactor_mode == "matrix_corrected"
    mf = {14: 0.25, 20: 0.07, 26: 0.10, 8: 0.58}
    k_direct = effective_k_factors([SI, CA, FE], excitation_kev=EXC, reference="Ca",
                                   mass_fractions_by_z=mf, rules=direct)
    k_dict = effective_k_factors([SI, CA, FE], excitation_kev=EXC, reference="Ca",
                                 mass_fractions_by_z=mf, rules=viadict)
    assert k_direct.k_factors == k_dict.k_factors


def test_pipeline_config_accepts_composition_rules():
    from axiomm.pipeline.config import PipelineConfig
    assert PipelineConfig().composition_rules is None                      # frozen default
    cfg = PipelineConfig(composition_rules=CompositionRules(kfactor_mode="matrix_corrected"))
    assert cfg.composition_rules.kfactor_mode == "matrix_corrected"
    cfg2 = PipelineConfig(composition_rules={"kfactor_mode": "matrix_corrected",
                                             "reference_element": "Ca"})
    assert isinstance(cfg2.composition_rules, CompositionRules)            # dict coerced
    with pytest.raises(PayloadValidationError):
        PipelineConfig(composition_rules=123)
