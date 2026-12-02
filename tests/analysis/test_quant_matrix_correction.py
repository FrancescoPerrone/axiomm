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
