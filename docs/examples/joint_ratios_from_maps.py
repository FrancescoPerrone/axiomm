"""Runnable example: from N co-registered energy maps to the ratios they support.

A mineral mapper starts here: "I have N co-registered maps of the same region, each acquired at a
known beam energy. Which element ratios can I report, with what uncertainty, and why are the others
withheld?" This example exercises the INSTALLED public API end to end, on small self-contained
illustrative spectra (no external data, no tuning to an expected composition):

    maps + their beam energies  ->  per-map line measurements  ->  joint inference  ->  saved result

Each map's beam energy in keV is specified ONCE, when the map is placed in the group, and stays
paired with that map all the way to the saved result:

  * ``MultiEnergyMapGroup`` holds ``EnergyMap(excitation_kev, payload)`` — the energy/map pairing;
  * the constrained extractor (``LocalFitMeasurer``) turns each map's representative spectrum into a
    ``PeakMeasurementSet`` (per line: net, 1-sigma, detection grade AND the uncertainty regime);
  * each is wrapped as an ``AcquisitionObservation(excitation_kev=<that map's energy>, ...)`` — the
    energy travels with the measurement;
  * ``quantify_joint`` links the acquisitions (here by shared lines) and reports which ratios are
    determined, with relative 1-sigma, and which are withheld and why;
  * ``write_joint`` / ``read_joint`` persist a SELF-IDENTIFYING result: it records the acquisitions
    and the energies the inference used.

If a reader has already read a VERIFIED excitation energy from the file, reuse it and make any
conflict with a user-supplied value visible (shown below as an explicit check). The path preserves
N-energy support — two maps are shown; three or more work identically (the group just has more
``EnergyMap`` entries).

Run:  python docs/examples/joint_ratios_from_maps.py
Requires the quant extra (xraylib).
"""
from __future__ import annotations

import math
import tempfile

import numpy as np

from axiomm.analysis.fusion.models import EnergyMap, MultiEnergyMapGroup
from axiomm.analysis.mineralogy.reference import ElementRef
from axiomm.analysis.peaks.local_fit import LocalFitConfig, LocalFitMeasurer
from axiomm.analysis.quant import (
    AcquisitionObservation,
    CompositionRules,
    quantify_joint,
    read_joint,
    write_joint,
)
from axiomm.io.converters.models import AxiommSignalPayload, AxisSpec

# --- illustrative reference lines (symbol, Ka keV, atomic weight, Z, oxide, emission) -------------
REF = {
    "Si": ElementRef("Si", 1.740, 28.085, 14, ("SiO2", 1, 2), "Ka"),
    "K": ElementRef("K", 3.314, 39.098, 19, ("K2O", 2, 1), "Ka"),
    "Ca": ElementRef("Ca", 3.690, 40.078, 20, ("CaO", 1, 1), "Ka"),
    "Ti": ElementRef("Ti", 4.511, 47.867, 22, ("TiO2", 1, 2), "Ka"),
    "Fe": ElementRef("Fe", 6.404, 55.845, 26, ("FeO", 1, 1), "Ka"),
    "O": ElementRef("O", 0.525, 15.999, 8, None, "Ka"),
}
GAIN, NCH, NY, NX = 0.01, 2048, 4, 4
_ENERGY = GAIN * np.arange(NCH)
_CFG = LocalFitConfig()


def _map_payload(areas, *, reader_excitation_kev=None):
    """A minimal co-registered map: an (NY, NX, NCH) cube (flat floor + a Gaussian per element) wrapped
    as the neutral AxiommSignalPayload the converter emits, with two navigation axes and one keV
    signal axis. ``reader_excitation_kev`` (optional) stands for an energy the reader verified from
    the file, carried in metadata."""
    y1d = 5.0 + np.zeros(NCH)
    for sym, area in areas.items():
        c = REF[sym].line_energy_kev
        s = _CFG.sigma(c)
        y1d = y1d + area * GAIN / (s * math.sqrt(2 * math.pi)) * np.exp(-0.5 * ((_ENERGY - c) / s) ** 2)
    rng = np.random.default_rng(abs(hash(tuple(sorted(areas)))) % (2**32))
    cube = rng.poisson(np.broadcast_to(y1d, (NY, NX, NCH))).astype(float)
    axes = (AxisSpec("y", "navigation", NY, index_in_array=0),
            AxisSpec("x", "navigation", NX, index_in_array=1),
            AxisSpec("energy", "signal", NCH, units="keV", scale=GAIN, offset=0.0, index_in_array=2))
    meta = {} if reader_excitation_kev is None else {"excitation_kev": reader_excitation_kev}
    return AxiommSignalPayload(data=cube, axes=axes, signal_kind="signal1d", metadata=meta)


class _Ax:
    """Minimal energy-axis payload (scale/offset in keV) the extractor accepts."""
    def __init__(self, n=NCH, scale=GAIN, offset=0.0, units="keV"):
        self.size, self.scale, self.offset, self.units = n, scale, offset, units


def _region_spectrum(payload):
    """The map's representative spectrum: sum the cube over its NAVIGATION axes (by index_in_array,
    never tuple position — see the HyperSpy axis-order gotcha in CLAUDE.md), leaving the signal axis."""
    nav = tuple(ax.index_in_array for ax in payload.axes if ax.role == "navigation")
    return np.asarray(payload.data, float).sum(axis=nav)


def _observation_from_map(energy_map, lines, measurer, *, label, relative_response=None):
    """Bridge one energy-tagged map to an AcquisitionObservation, keeping the beam energy paired.

    If the reader verified an excitation energy from the file (payload metadata), reuse it and FLAG
    any conflict with the group's energy rather than silently trusting one."""
    file_kev = energy_map.payload.metadata.get("excitation_kev")
    if file_kev is not None and abs(file_kev - energy_map.excitation_kev) > 1e-6:
        print(f"   ! WARNING: map {label!r} group energy {energy_map.excitation_kev} keV disagrees "
              f"with the reader's verified {file_kev} keV — reconcile before trusting the pairing.")
    pset = measurer.measure(_region_spectrum(energy_map.payload), _Ax(), dict(lines))
    # the energy travels WITH the measurement into the observation
    return AcquisitionObservation(excitation_kev=energy_map.excitation_kev, peaks=pset, label=label,
                                  relative_response=relative_response)


def main() -> int:
    print("=" * 80)
    print("1) N co-registered maps, each tagged with its beam energy (keV) — the pairing")
    # low-energy map excites light elements (Si, K, Ca); K is only faintly present here.
    # K is only a trace here (below the detection level), so the K/Si ratio will be WITHHELD with a
    # visible reason rather than reported from noise.
    low = EnergyMap(4.6, _map_payload({"Si": 9.0e5, "Ca": 5.0e5, "K": 8.0e1},
                                      reader_excitation_kev=4.6))
    # high-energy map excites Si, Ca, Ti, Fe (co-registered, same region).
    high = EnergyMap(13.55, _map_payload({"Si": 4.5e5, "Ca": 2.5e5, "Ti": 1.2e5, "Fe": 1.0e6}))
    group = MultiEnergyMapGroup((low, high))
    print(f"   group energies (keV): {list(group.energies())}   (N = {len(group)}; "
          "3+ maps work identically)")

    print("=" * 80)
    print("2) each map -> line measurements -> AcquisitionObservation (energy stays paired)")
    lines = {s: REF[s].line_energy_kev for s in ("Si", "K", "Ca", "Ti", "Fe")}
    measurer = LocalFitMeasurer(_CFG)
    obs_low = _observation_from_map(group.maps[0], lines, measurer, label="low_4.6keV",
                                    relative_response=1.0)
    obs_high = _observation_from_map(group.maps[1], lines, measurer, label="high_13.55keV",
                                     relative_response=2.0)
    for o in (obs_low, obs_high):
        shown = {m.label: (m.detection, m.uncertainty_regime)
                 for m in o.peaks.measurements if m.label in ("Si", "Ca", "K", "Fe")}
        print(f"   {o.label} @ {o.excitation_kev} keV -> (grade, uncertainty_regime): {shown}")

    print("=" * 80)
    print("3) joint inference: which ratios are supported, with uncertainty")
    rules = CompositionRules(kfactor_mode="matrix_corrected", reference_element="Ca")
    elements = [REF[s] for s in ("Si", "K", "Ca", "Ti", "Fe", "O")]
    result = quantify_joint([obs_low, obs_high], elements, reference="Ca", rules=rules,
                            ratios=("Fe/Si", "Ca/Si", "K/Si"))
    print(f"   converged={result.converged}  reference_acquisition={result.reference_acquisition!r}")
    reportable, withheld = [], []
    for r, status in result.ratio_status.items():
        if status == "determined":
            reportable.append((r, result.ratio_value.get(r), result.ratio_rel_sigma.get(r)))
        else:
            withheld.append((r, status))
    print("   REPORTABLE ratios (value, relative 1-sigma — COUNTING statistics only):")
    for r, v, rs in reportable:
        rs_txt = f"±{100 * rs:.1f}%" if rs is not None else "uncertainty: unavailable"
        print(f"     {r:>7} = {v:.4g}   ({rs_txt})")
    print("     NB: the quoted +/- is propagated from counting net_sigma ONLY. It does NOT include")
    print("         line-shape / background / calibration (model) uncertainty, which is unquantified")
    print("         here, so it is a LOWER BOUND on the true ratio uncertainty, not a total. Check")
    print("         each line's uncertainty_regime (above): 'model_limited' means even that is a floor.")
    print("   WITHHELD ratios (with the reason the user can see):")
    for r, why in withheld:
        print(f"     {r:>7} : {why}")

    print("=" * 80)
    print("4) save the result; it identifies the acquisitions and energies used")
    with tempfile.TemporaryDirectory() as d:
        write_joint(result, d, "region")
        back = read_joint(d, "region")
        print(f"   saved acquisition_energies: {back.acquisition_energies}")
        print(f"   saved reference_acquisition: {back.reference_acquisition!r}  "
              f"n_acquisitions: {back.n_acquisitions}")
        assert back.acquisition_energies == {"low_4.6keV": 4.6, "high_13.55keV": 13.55}
        assert back.ratio_status == result.ratio_status
    print("   round trip OK — the saved result is self-identifying.")

    print("=" * 80)
    print("5) one decision a mineral mapper can make from this saved evidence")
    best = min(reportable, key=lambda t: (t[2] if t[2] is not None else 1e9)) if reportable else None
    if best:
        print(f"   -> REPORT {best[0]} = {best[1]:.4g} (±{100*best[2]:.1f}% counting) as the best-"
              "constrained ratio for mapping this region,")
        print("      treating the ± as a lower bound and checking its lines are not model_limited;")
    for r, why in withheld:
        print(f"   -> do NOT map {r}: withheld because {why}. To obtain it, acquire longer or at an "
              "energy that excites that line, then re-run.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
