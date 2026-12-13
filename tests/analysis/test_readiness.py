"""Regressions for the public acquisition-readiness assessment.

Covers a supported case, insufficient evidence, a registration mismatch, and a
detected-below-edge excitation inconsistency, plus serialisation and the rule that
caller settings never disable the physics/evidence validity checks.
"""
from __future__ import annotations

import json

import pytest

xraylib = pytest.importorskip("xraylib")  # readiness line-eligibility uses xraylib edge/line energies

from axiomm.analysis.errors import PayloadValidationError
from axiomm.analysis.mineralogy.reference import ElementRef
from axiomm.analysis.peaks.models import PeakMeasurement, PeakMeasurementSet
from axiomm.analysis.quant.multienergy import AcquisitionObservation
from axiomm.analysis.readiness import (
    CalibrationRecord,
    RegistrationEvidence,
    assess_readiness,
)


def _ref(symbol, line_kev, emission, z):
    """A caller-supplied line definition in the existing ElementRef representation."""
    return ElementRef(symbol=symbol, line_energy_kev=line_kev, atomic_weight=1.0,
                      atomic_number=z, oxide_form=None, emission_line=emission)


def _ef_cal():
    return [CalibrationRecord("energy_scale", "recorded"), CalibrationRecord("resolution", "derived")]

# Kalpha line energies (keV) for the supplied lines
KA = {"Si": 1.740, "Ca": 3.692, "Fe": 6.404, "Ti": 4.511, "K": 3.314}


def _pm(label, net, net_sigma, detection, center=None):
    center = KA[label] if center is None else center
    gross = max(net, 0.0) + 10.0
    return PeakMeasurement(label=label, center_kev=center, net=float(net), gross=float(gross),
                           background=1.0, n_channels=25, in_range=True,
                           net_sigma=(None if net_sigma is None else float(net_sigma)),
                           detection=detection)


def _pset(measurements):
    return PeakMeasurementSet(measurements=tuple(measurements))


def _obs(excitation, measurements, *, label="", relative_response=None, rr_sigma=None):
    return AcquisitionObservation(excitation_kev=excitation, peaks=_pset(measurements),
                                  label=label, relative_response=relative_response,
                                  relative_response_rel_sigma=rr_sigma)


def _full_calibration():
    return [
        CalibrationRecord("energy_scale", "recorded", detail="0.01 keV/ch"),
        CalibrationRecord("resolution", "derived", detail="calibrated SDD sigma(E)"),
        CalibrationRecord("detector_stack", "recorded", detail="Be/air/active-layer"),
        CalibrationRecord("incident_geometry", "recorded", detail="45/45"),
        CalibrationRecord("matrix", "recorded", detail="reference glass"),
    ]


# --------------------------------------------------------------- supported case

def test_joint_fully_supported_with_usable_shared_line():
    low = _obs(2.9, [_pm("Si", 1.0e6, 1600, "detected")], label="low", relative_response=1.0, rr_sigma=0.01)
    high = _obs(13.55, [_pm("Si", 3.6e4, 300, "detected")], label="high", relative_response=0.5, rr_sigma=0.01)
    reg = RegistrationEvidence(verified=True, common_valid_pixels=255, total_pixels=255,
                               detail="grid verified; full common support")
    rep = assess_readiness([low, high], lines={"Si": KA["Si"]},
                           operation="joint_quantification",
                           calibration=_full_calibration(), registration=reg)
    assert "raw_line_fit" in rep.supported_calculations
    assert "corrected_quantification" in rep.supported_calculations
    assert "joint_quantification" in rep.supported_calculations
    # Si links both acquisitions and is robust (both strong)
    si = [s for s in rep.shared_lines if s.label == "Si"]
    assert len(si) == 1 and si[0].usable and si[0].robust
    assert set(si[0].linked_acquisitions) == {"low", "high"}
    # single-line link is surfaced as a limitation even though the op is supported
    assert any("single shared line" in m for m in rep.limitations)
    assert not any(a.excitation_inconsistencies for a in rep.per_acquisition)


def test_uncertainty_regime_surfaced_in_line_report():
    """The report carries each line's uncertainty regime (reporting only — withholding unchanged)."""
    m = PeakMeasurement(label="Si", center_kev=KA["Si"], net=1.0e6, gross=1.0e6 + 10,
                        background=1.0, n_channels=25, in_range=True, net_sigma=1600.0,
                        detection="detected", fit_reduced_chi2=2.6, net_sigma_expanded=2580.0,
                        uncertainty_regime="model_limited")
    acq = _obs(13.55, [m], label="only")
    rep = assess_readiness([acq], lines={"Si": KA["Si"]}, operation="line_fit",
                           calibration=_full_calibration())
    line = rep.per_acquisition[0].lines[0]
    assert line.uncertainty_regime == "model_limited"
    assert rep.to_dict()["per_acquisition"][0]["lines"][0]["uncertainty_regime"] == "model_limited"
    assert "uncertainty_regime" in rep.to_dict()["ui_fields"]["lines"]
    # it is reporting only: the line is still detected/usable
    assert line.detection == "detected" and line.usable


# --------------------------------------------------------------- insufficient evidence

def test_line_fit_unsupported_when_no_eligible_line_detected():
    # Si present but measured_zero -> nothing detected -> raw line fit cannot run
    acq = _obs(13.55, [_pm("Si", 0.0, None, "measured_zero")], label="only")
    rep = assess_readiness([acq], lines={"Si": KA["Si"]}, operation="line_fit",
                           calibration=[CalibrationRecord("energy_scale", "recorded"),
                                        CalibrationRecord("resolution", "assumed")])
    assert "raw_line_fit" not in rep.supported_calculations
    assert any("no excitation-eligible line is detected" in m for m in rep.limitations)


def test_missing_detector_stack_blocks_corrected_but_not_line_fit():
    # line_fit needs no detector stack; corrected quant must EXPOSE the missing stack
    acq = _obs(13.55, [_pm("Si", 5.0e4, 400, "detected"), _pm("Ca", 6.0e5, 1000, "detected")],
               label="g")
    cal = [CalibrationRecord("energy_scale", "recorded"),
           CalibrationRecord("resolution", "derived")]  # no stack/geometry/matrix
    # line_fit: supported
    rep_lf = assess_readiness([acq], lines={"Si": KA["Si"], "Ca": KA["Ca"]},
                              operation="line_fit", calibration=cal)
    assert "raw_line_fit" in rep_lf.supported_calculations
    # corrected: runs but exposes the missing stack as a limitation
    rep_c = assess_readiness([acq], lines={"Si": KA["Si"], "Ca": KA["Ca"]},
                             operation="corrected_quantification", calibration=cal)
    assert "corrected_quantification" in rep_c.supported_calculations
    assert any("detector_stack is MISSING" in m for m in rep_c.limitations)
    assert any("incident_geometry is MISSING" in m for m in rep_c.limitations)


# --------------------------------------------------------------- registration mismatch

def test_joint_unsupported_on_registration_mismatch():
    low = _obs(2.9, [_pm("Si", 1.0e6, 1600, "detected")], label="low")
    high = _obs(13.55, [_pm("Si", 3.6e4, 300, "detected")], label="high")
    reg = RegistrationEvidence(verified=False, detail="navigation grid MISMATCH")
    rep = assess_readiness([low, high], lines={"Si": KA["Si"]},
                           operation="joint_quantification",
                           calibration=_full_calibration(), registration=reg)
    assert "corrected_quantification" in rep.supported_calculations
    assert "joint_quantification" not in rep.supported_calculations
    assert any("registration is not verified" in m for m in rep.limitations)


def test_joint_unsupported_when_no_registration_supplied():
    low = _obs(2.9, [_pm("Si", 1.0e6, 1600, "detected")], label="low")
    high = _obs(13.55, [_pm("Si", 3.6e4, 300, "detected")], label="high")
    rep = assess_readiness([low, high], lines={"Si": KA["Si"]},
                           operation="joint_quantification",
                           calibration=_full_calibration(), registration=None)
    assert "joint_quantification" not in rep.supported_calculations
    assert any("no registration evidence supplied" in m for m in rep.limitations)


# --------------------------------------------------------------- excitation inconsistency

def test_detected_below_edge_flagged_as_excitation_inconsistency():
    # Fe (K-edge 7.112 keV) cannot be fluoresced at 2.9 keV, yet it is detected here
    low = _obs(2.9, [_pm("Si", 1.0e6, 1600, "detected"), _pm("Fe", 6.7e4, 420, "detected")],
               label="low")
    rep = assess_readiness([low], lines={"Si": KA["Si"], "Fe": KA["Fe"]},
                           operation="line_fit",
                           calibration=[CalibrationRecord("energy_scale", "recorded"),
                                        CalibrationRecord("resolution", "derived")])
    acq = rep.per_acquisition[0]
    assert acq.excitation_inconsistencies == ("Fe",)
    fe = next(ln for ln in acq.lines if ln.label == "Fe")
    assert fe.inconsistency == "detected_below_edge"
    assert not fe.excitation_eligible and fe.detection == "detected"
    # a diagnostic is raised, and it NAMES candidate causes without assigning one
    incon = [d for d in rep.diagnostics if d.code == "excitation_inconsistency"]
    assert incon and "harmonic" in incon[0].message and "pile-up" in incon[0].message
    assert "investigate" in incon[0].message.lower()
    # Si (eligible + detected) is still fine for the line fit
    assert "raw_line_fit" in rep.supported_calculations


def test_settings_change_does_not_disable_validity_checks():
    # a wildly permissive detection threshold must not suppress the below-edge physics flag,
    # and must not re-grade an extractor-detected line away
    low = _obs(2.9, [_pm("Fe", 6.7e4, 420, "detected")], label="low")
    rep = assess_readiness([low], lines={"Fe": KA["Fe"]}, operation="line_fit",
                           calibration=[CalibrationRecord("energy_scale", "recorded"),
                                        CalibrationRecord("resolution", "derived")],
                           detection_z=1.0e6)
    acq = rep.per_acquisition[0]
    assert acq.excitation_inconsistencies == ("Fe",)      # physics check survives the setting


# --------------------------------------------------------------- joint connectivity + common support

def test_joint_unavailable_on_zero_common_support():
    # grid verified but the common valid mask is empty -> the joint calc has no pixels to compare
    low = _obs(2.9, [_pm("Si", 1.0e6, 1600, "detected")], label="low")
    high = _obs(13.55, [_pm("Si", 3.6e4, 300, "detected")], label="high")
    reg = RegistrationEvidence(verified=True, common_valid_pixels=0, total_pixels=255)
    rep = assess_readiness([low, high], lines={"Si": KA["Si"]}, operation="joint_quantification",
                           calibration=_full_calibration(), registration=reg)
    assert "joint_quantification" not in rep.supported_calculations
    assert any("ZERO common valid support" in m for m in rep.limitations)
    # corrected / within-acquisition information is preserved
    assert "corrected_quantification" in rep.supported_calculations


def test_joint_unverified_when_common_support_unknown():
    # grid verified, pixel counts not supplied -> support stays explicitly UNVERIFIED, not assumed
    low = _obs(2.9, [_pm("Si", 1.0e6, 1600, "detected")], label="low")
    high = _obs(13.55, [_pm("Si", 3.6e4, 300, "detected")], label="high")
    reg = RegistrationEvidence(verified=True)      # no common_valid_pixels/total_pixels
    rep = assess_readiness([low, high], lines={"Si": KA["Si"]}, operation="joint_quantification",
                           calibration=_full_calibration(), registration=reg)
    assert "joint_quantification" not in rep.supported_calculations
    assert any("common valid support is UNVERIFIED" in m for m in rep.limitations)


def test_joint_disconnected_third_acquisition_is_isolated():
    # A-B share Si; C measures only Ca and links to neither -> C isolated, A/C and B/C indeterminate.
    a = _obs(2.9, [_pm("Si", 1.0e6, 1600, "detected")], label="A")
    b = _obs(13.55, [_pm("Si", 3.6e4, 300, "detected")], label="B")
    c = _obs(13.55, [_pm("Ca", 6.0e5, 1000, "detected")], label="C")
    reg = RegistrationEvidence(verified=True, common_valid_pixels=255, total_pixels=255)
    rep = assess_readiness([a, b, c], lines={"Si": KA["Si"], "Ca": KA["Ca"]},
                           operation="joint_quantification",
                           calibration=_full_calibration(), registration=reg)
    conn = rep.connectivity
    assert conn is not None and conn.linked is False
    assert "C" in conn.isolated
    assert ("A", "C") in conn.indeterminate_pairs and ("B", "C") in conn.indeterminate_pairs
    assert ("A", "B") not in conn.indeterminate_pairs      # the A-B link is intact
    assert any("not all connected" in m and "C" in m for m in rep.limitations)


def test_joint_transitive_chain_is_one_linked_component():
    # A-B share Ca, B-C share Fe; A and C share nothing directly but connect transitively through B.
    a = _obs(13.55, [_pm("Si", 1.0e5, 300, "detected"), _pm("Ca", 6.0e5, 1000, "detected")], label="A")
    b = _obs(10.0, [_pm("Ca", 6.0e5, 1000, "detected"), _pm("Fe", 1.0e6, 1200, "detected")], label="B")
    c = _obs(7.5, [_pm("Fe", 1.0e6, 1200, "detected")], label="C")
    reg = RegistrationEvidence(verified=True, common_valid_pixels=255, total_pixels=255)
    rep = assess_readiness([a, b, c], lines={"Si": KA["Si"], "Ca": KA["Ca"], "Fe": KA["Fe"]},
                           operation="joint_quantification",
                           calibration=_full_calibration(), registration=reg)
    conn = rep.connectivity
    assert conn is not None and conn.linked is True
    assert len(conn.components) == 1 and set(conn.components[0]) == {"A", "B", "C"}
    assert conn.indeterminate_pairs == ()
    assert "joint_quantification" in rep.supported_calculations


# --------------------------------------------------------------- physically explicit line eligibility

def test_l_line_not_falsely_flagged_below_its_l3_edge():
    # Au La (9.713 keV) at 13.55 keV excitation: Au L3-edge ~11.92 keV < 13.55 keV -> ELIGIBLE.
    # A naive K-edge check (Au K-edge ~80.7 keV) would FALSELY call it a below-edge inconsistency.
    au = _ref("Au", 9.713, "La", 79)
    acq = _obs(13.55, [_pm("Au", 5.0e4, 400, "detected", center=9.713)], label="g")
    rep = assess_readiness([acq], lines={"Au": au}, operation="line_fit", calibration=_ef_cal())
    acqr = rep.per_acquisition[0]
    au_line = next(ln for ln in acqr.lines if ln.label == "Au")
    assert au_line.emission_line == "La"
    assert au_line.edge_kev < 13.55 < 80.0            # the L3 edge was used, not the K edge
    assert au_line.excitation_eligible and au_line.inconsistency is None
    assert acqr.excitation_inconsistencies == ()      # NOT falsely flagged
    assert "raw_line_fit" in rep.supported_calculations


def test_l_line_below_its_l3_edge_is_flagged():
    # Au La at 10.0 keV excitation: below the ~11.92 keV L3 edge -> a real excitation inconsistency.
    au = _ref("Au", 9.713, "La", 79)
    acq = _obs(10.0, [_pm("Au", 5.0e4, 400, "detected", center=9.713)], label="g")
    rep = assess_readiness([acq], lines={"Au": au}, operation="line_fit", calibration=_ef_cal())
    assert rep.per_acquisition[0].excitation_inconsistencies == ("Au",)


def test_unsupported_emission_line_is_rejected_clearly():
    # An M-line is outside this version's K/L3 edge domain -> reject, do not mis-check against K.
    u_ma = _ref("U", 3.171, "Ma", 92)
    acq = _obs(13.55, [_pm("U", 1.0e3, 50, "detected", center=3.171)], label="g")
    with pytest.raises(PayloadValidationError):
        assess_readiness([acq], lines={"U": u_ma}, operation="line_fit", calibration=_ef_cal())


def test_bare_kev_value_still_means_k_alpha_k_edge():
    # The backward-compatible float form implies a K-alpha line checked against the K edge.
    low = _obs(2.9, [_pm("Fe", 6.7e4, 420, "detected")], label="low")
    rep = assess_readiness([low], lines={"Fe": KA["Fe"]}, operation="line_fit", calibration=_ef_cal())
    fe = next(ln for ln in rep.per_acquisition[0].lines if ln.label == "Fe")
    assert fe.emission_line == "Ka"
    assert fe.inconsistency == "detected_below_edge"  # Fe K-edge 7.11 keV > 2.9 keV


# --------------------------------------------------------------- serialisation + validation

def test_report_to_dict_is_json_serialisable_with_reasons_and_provenance():
    low = _obs(2.9, [_pm("Si", 1.0e6, 1600, "detected")], label="low", relative_response=1.0)
    high = _obs(13.55, [_pm("Si", 3.6e4, 300, "detected")], label="high", relative_response=0.5)
    reg = RegistrationEvidence(verified=True, common_valid_pixels=200, total_pixels=255)
    rep = assess_readiness([low, high], lines={"Si": KA["Si"]},
                           operation="joint_quantification",
                           calibration=_full_calibration(), registration=reg)
    d = rep.to_dict()
    s = json.dumps(d, allow_nan=False)      # must not raise
    assert json.loads(s)["operation"] == "joint_quantification"
    assert d["provenance"]["tool"] == "readiness"
    assert d["per_acquisition"][0]["lines"][0]["reason"]           # every line carries a reason
    assert d["ui_fields"]["lines"]                                  # future UI fields recorded
    assert d["registration"]["common_valid_fraction"] == pytest.approx(200 / 255)


def test_unknown_symbol_and_bad_operation_are_rejected():
    acq = _obs(13.55, [_pm("Si", 5.0e4, 400, "detected")], label="g")
    with pytest.raises(PayloadValidationError):
        assess_readiness([acq], lines={"Xx": 1.0}, operation="line_fit")
    with pytest.raises(PayloadValidationError):
        assess_readiness([acq], lines={"Si": KA["Si"]}, operation="not_an_op")


def test_calibration_record_rejects_bad_status():
    with pytest.raises(PayloadValidationError):
        CalibrationRecord("energy_scale", "guessed")
