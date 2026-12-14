"""The mass/mole units contract of the joint quantifier.

``quantify_joint`` inverts a MASS-basis forward model: for each line it forms ``x = net / seff`` with
``seff`` the per-mass effective sensitivity (``effective_k_factors``), treats ``x`` as an elemental
MASS, and converts to a molar cation ratio by dividing each element's mass by its atomic weight
(``multienergy.py``: ``mol = wt / atomic_weight``). A caller (or a benchmark generator) that injects
line areas proportional to MOLAR amounts times a per-mass sensitivity — ``area = n_i * seff_i``,
omitting the atomic weight — therefore gets the molar ratios back corrupted by the atomic-weight ratio
of the elements involved. These tests pin that contract so a refactor cannot silently drop the
mass->mole conversion, and document that the omitted-atomic-weight convention (not the solver) was the
source of the large ratio errors seen when a molar-basis benchmark fed this solver.

Fixture: Ca, Ti, Fe excited at 7.5 keV (just above the Fe K-edge at 7.11 keV), so all three lines sit
near their absorption edges and strongly constrain the matrix — a well-anchored case where the inverse
is well-posed. Atomic weights are deliberately unequal (Ca 40.08, Ti 47.87, Fe 55.85).
"""
from __future__ import annotations

import pytest

xraylib = pytest.importorskip("xraylib")  # effective_k_factors needs a physics backend

from axiomm.analysis.mineralogy.reference import ElementRef
from axiomm.analysis.peaks.models import PeakMeasurement, PeakMeasurementSet
from axiomm.analysis.quant import CompositionRules, quantify_joint
from axiomm.analysis.quant.matrix_correction import effective_k_factors
from axiomm.analysis.quant.multienergy import AcquisitionObservation

ELEMENTS = {
    "Ca": ElementRef("Ca", 3.690, 40.078, 20, ("CaO", 1, 1), "Ka"),
    "Ti": ElementRef("Ti", 4.509, 47.867, 22, ("TiO2", 1, 2), "Ka"),
    "Fe": ElementRef("Fe", 6.400, 55.845, 26, ("FeO", 1, 1), "Ka"),
}
O_REF = ElementRef("O", 0.525, 15.999, 8, None, "Ka")
TRUE_N = {"Ca": 0.50, "Ti": 0.30, "Fe": 0.80}          # molar cation amounts (the truth)
AW = {s: ELEMENTS[s].atomic_weight for s in ELEMENTS}
REFERENCE = "Fe"
RATIOS = ("Ca/Fe", "Ti/Fe", "Ca/Ti")
TRUTH = {"Ca/Fe": 0.50 / 0.80, "Ti/Fe": 0.30 / 0.80, "Ca/Ti": 0.50 / 0.30}


def _true_mass_fractions_by_z():
    mass, o = {}, 0.0
    for sym, n in TRUE_N.items():
        e = ELEMENTS[sym]
        mass[e.atomic_number] = mass.get(e.atomic_number, 0.0) + n * e.atomic_weight
        o += n * (e.oxide_form[2] / e.oxide_form[1])
    mass[8] = o * 15.999
    tot = sum(mass.values())
    return {z: m / tot for z, m in mass.items()}


def _seff(kev):
    rules = CompositionRules(kfactor_mode="theoretical_uncorrected", reference_element=REFERENCE)
    mf = _true_mass_fractions_by_z()
    return dict(effective_k_factors(list(ELEMENTS.values()), excitation_kev=kev, reference=REFERENCE,
                                    mass_fractions_by_z=mf, rules=rules).sensitivities)


def _areas(kev, mass_basis):
    """Exact, noise-free line areas at one excitation. mass_basis True -> area = n*aw*seff (the
    contract); False -> area = n*seff (atomic weight omitted)."""
    seff = _seff(kev)
    return {s: TRUE_N[s] * (AW[s] if mass_basis else 1.0) * seff[s] for s in ELEMENTS}, seff


def _pset(area_by_sym):
    ms = [PeakMeasurement(s, ELEMENTS[s].line_energy_kev, a, a, 0.0, 20, True,
                          net_sigma=max(a, 1.0) ** 0.5, detection="detected")
          for s, a in area_by_sym.items()]
    return PeakMeasurementSet(measurements=tuple(ms), provenance=None, diagnostics=[])


def _run_joint(kevs, mass_basis):
    rules = CompositionRules(kfactor_mode="theoretical_uncorrected", reference_element=REFERENCE)
    obs = [AcquisitionObservation(excitation_kev=k, peaks=_pset(_areas(k, mass_basis)[0]),
                                  label=f"acq_{k}", relative_response=1.0) for k in kevs]
    return quantify_joint(obs, [*ELEMENTS.values(), O_REF], reference=REFERENCE, rules=rules,
                          ratios=RATIOS)


def test_hand_inversion_recovers_molar_ratios_independently_of_the_solver():
    """Independent of quantify_joint: mass = area/seff, mole = mass/aw recovers the declared molar
    amounts exactly from the mass-basis areas (the forward model is self-consistent)."""
    areas, seff = _areas(7.5, mass_basis=True)
    mole = {s: (areas[s] / seff[s]) / AW[s] for s in ELEMENTS}
    assert mole["Ca"] / mole["Fe"] == pytest.approx(TRUTH["Ca/Fe"], rel=1e-9)
    assert mole["Ti"] / mole["Fe"] == pytest.approx(TRUTH["Ti/Fe"], rel=1e-9)
    assert mole["Ca"] / mole["Ti"] == pytest.approx(TRUTH["Ca/Ti"], rel=1e-9)


def test_single_acquisition_recovers_molar_ratios_and_reports_them():
    """One well-anchored acquisition: the solver recovers every molar ratio from exact mass-basis
    areas to high precision, with determined status and a converged matrix — no inversion error."""
    jr = _run_joint((7.5,), mass_basis=True)
    assert jr.converged
    for r in RATIOS:
        assert jr.ratio_status[r] == "determined", (r, jr.ratio_status[r])
        assert jr.ratio_value[r] == pytest.approx(TRUTH[r], rel=1e-3), (r, jr.ratio_value[r])


def test_multienergy_recovers_molar_ratio_values_from_mass_basis_areas():
    """Two energies (7.5 + 13.55 keV): the joint path's mass->mole conversion recovers every molar
    ratio VALUE from exact mass-basis areas. (Whether each is REPORTED is a separate reportability
    question governed by cross-energy scale verifiability, covered by the multienergy tests; here we
    pin only that the inversion itself is correct in the N>=2 path.)"""
    jr = _run_joint((7.5, 13.55), mass_basis=True)
    assert jr.converged
    for r in RATIOS:
        assert jr.ratio_value[r] == pytest.approx(TRUTH[r], rel=1e-2), (r, jr.ratio_value[r])


def test_molar_basis_areas_corrupt_the_ratios_by_the_atomic_weight():
    """Feeding areas built as n*seff (atomic weight omitted) makes the solver return ratios that are
    wrong against the molar truth by well more than the 5% endpoint tolerance — the error is the units
    convention, not the solver. Ca is lighter than Fe, so the omitted-weight Ca/Fe comes back too high."""
    jr = _run_joint((7.5,), mass_basis=False)
    for r in RATIOS:
        assert abs(jr.ratio_value[r] - TRUTH[r]) / TRUTH[r] > 0.05, (r, jr.ratio_value[r])
    assert jr.ratio_value["Ca/Fe"] > TRUTH["Ca/Fe"]        # aw_Ca < aw_Fe -> inflated


def test_the_historical_0p402_is_the_atomic_weight_scaling():
    """Pure arithmetic, no solver: the delivered benchmark's molar-basis areas made Fe/Si=0.800 come
    back 0.402, which is exactly 0.800 * aw_Si / aw_Fe (the mass->mole conversion applied to a molar-
    basis input)."""
    aw_si, aw_fe = 28.085, 55.845
    assert 0.800 * aw_si / aw_fe == pytest.approx(0.402, abs=1e-3)
