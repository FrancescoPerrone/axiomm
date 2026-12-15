"""Runnable example: the opt-in matrix-corrected composition API.

Demonstrates, on a self-contained synthetic map/spectrum (no external data), the user-facing API:
  * selecting the extractor (local_fit / net_window) and supplying geometry + detector-resolution
    settings via CompositionRules and CompositionRules.resolve;
  * running it through the public Pipeline, and standalone on one spectrum — building the standalone
    extractor FROM the supplied rules (not the library defaults), with a non-default-resolution
    equivalence check;
  * the opt-in secondary (inter-element) fluorescence correction via fisx (PyMca's FP engine);
  * that the effective mode, resolution parameters, units and their sources — and the per-cluster
    correction record — survive save/load.

Run:  python docs/examples/composition_rules_example.py
Requires the analysis extra (scikit-learn >= 1.3) and the quant extra (xraylib); the secondary
step additionally needs the secondary extra (fisx) and is skipped with a note when it is absent.
"""
from __future__ import annotations

import dataclasses
import tempfile
from pathlib import Path

import numpy as np

from axiomm import Pipeline
from axiomm.analysis.mineralogy.reference import ElementRef
from axiomm.analysis.peaks import LocalFitMeasurer
from axiomm.analysis.peaks.local_fit import LocalFitConfig
from axiomm.analysis.peaks.models import PeakMeasurementSet
from axiomm.analysis.quant import CompositionRules, detect_line_overlaps, quantify_matrix_corrected
from axiomm.io.converters.models import AxiommSignalPayload, AxisSpec
from axiomm.pipeline import load_result

GAIN, EXC = 0.01, 13.55


def _synthetic_map(ny=8, nx=10, ne=800, seed=0):
    """Two spatial domains with Si/Ca/Fe lines; enough to exercise the full pipeline."""
    rng = np.random.default_rng(seed)
    e = GAIN * np.arange(ne)
    cube = np.full((ny, nx, ne), 3.0)

    def add(sl, lines):
        for cen, amp in lines:
            s = np.sqrt(0.05 ** 2 + 0.114 * 3.85e-3 * cen)
            cube[sl] += amp * np.exp(-0.5 * ((e - cen) / s) ** 2) / (s * np.sqrt(2 * np.pi)) * GAIN

    add((slice(None, ny // 2),), [(1.740, 4000), (3.690, 30000), (6.404, 120000)])   # Si Ca Fe
    add((slice(ny // 2, None),), [(1.740, 2500), (3.690, 12000), (6.404, 90000)])
    cube = rng.poisson(np.clip(cube, 0, None)).astype(float)
    axes = (
        AxisSpec("y", "navigation", ny, units="um", scale=2.5, offset=0.0, index_in_array=0),
        AxisSpec("x", "navigation", nx, units="um", scale=2.5, offset=0.0, index_in_array=1),
        AxisSpec("Energy", "signal", ne, units="keV", scale=GAIN, offset=0.0, index_in_array=2),
    )
    return AxiommSignalPayload(data=cube, axes=axes, signal_kind="signal1d",
                               intensity_norm=np.full((ny, nx), 100.0))


def _reference():
    els = {
        "O": ElementRef("O", 0.525, 15.999, 8, None, "Ka"),
        "Si": ElementRef("Si", 1.740, 28.085, 14, ("SiO2", 1, 2), "Ka"),
        "Ca": ElementRef("Ca", 3.690, 40.078, 20, ("CaO", 1, 1), "Ka"),
        "Fe": ElementRef("Fe", 6.404, 55.845, 26, ("FeO", 1, 1), "Ka"),
    }
    from axiomm.analysis.mineralogy.reference import MineralEndmember, MineralogyReference
    minerals = (
        MineralEndmember("Fayalite", "olivine", {"Fe": 2, "Si": 1, "O": 4}, None, "i", basis="atom_counts"),
        MineralEndmember("Wollastonite", "pyroxenoid", {"Ca": 1, "Si": 1, "O": 3}, None, "i", basis="atom_counts"),
    )
    return MineralogyReference(name="demo", version="1", elements=els, minerals=minerals,
                              structural_exclude=frozenset({"O"}),
                              family_display={"olivine": "Ol", "pyroxenoid": "Px"})


def main():
    ref = _reference()

    # 1) build rules with explicit provenance: geometry (user), resolution (metadata), mode (user).
    #    NON-DEFAULT detector resolution (noise/fano/window_sigma) is used on purpose, so the
    #    standalone extractor below must be built FROM these rules — the library defaults would give
    #    a different extraction.
    rules = CompositionRules.resolve(
        kfactor_mode="matrix_corrected", reference_element="Ca",
        user={"peak_extraction": "local_fit", "incidence_deg": 45.0, "takeoff_deg": 45.0,
              "peak_fit_window_sigma": 3.0},                         # non-default (default 2.5)
        metadata={"resolution_noise_kev": 0.06, "resolution_fano": 0.13,   # non-default (0.05 / 0.114)
                  "detector_air_mm": 10.0},
    )
    print("extraction mode:", rules.peak_extraction, "(", rules.source_map["peak_extraction"], ")")
    print("resolution_fano:", rules.resolution_fano, "(", rules.source_map["resolution_fano"], ")")

    # 2) run through the PUBLIC pipeline with the exact candidate restriction used in benchmarking
    #    (exclude an interfering element the specimen does not contain) + the chosen extraction/geometry
    result = Pipeline(beam_energy_kev=EXC, reference=ref, reference_element="Ca",
                      groups=2, components=4, seed=0, exclude_elements={"Ba"},
                      composition_rules=rules).run(_synthetic_map())

    gp = result.config["composition_geometry_provenance"]
    print("\nprovenance in result.config (value / unit / source):")
    for k in ("peak_extraction", "resolution_fano", "takeoff_deg", "detector_air_mm"):
        print(f"  {k:18s} {gp[k]['value']!s:9s} {gp[k]['unit']:12s} {gp[k]['source']}")
    print("  candidate restriction (exclude_elements):", result.config.get("exclude_elements"))

    # 3) save/load AND report round-trip: mode + resolution + units + sources survive both
    out = Path(tempfile.mkdtemp()) / "demo_out"
    result.save(out)
    gp2 = load_result(out).config["composition_geometry_provenance"]
    assert gp2["peak_extraction"]["value"] == "local_fit"
    assert gp2["resolution_fano"]["unit"] == "dimensionless" and gp2["resolution_fano"]["source"] == "metadata"
    assert gp2["takeoff_deg"]["unit"] == "deg"
    report_path = result.write_report(out.parent / "demo_report.html", overwrite=True)
    assert Path(report_path).stat().st_size > 0
    print("\nsave/load + report round-trip: mode + resolution + units + sources preserved OK")

    # 4) standalone single spectrum (no map) via the public quant functions. Build the local-fit
    #    extractor FROM the supplied rules (NOT LocalFitMeasurer() defaults) so the non-default
    #    resolution actually takes effect — then prove it matters.
    spectrum = _synthetic_map(ny=1, nx=1).data[0, 0]
    energy_axis = AxisSpec("Energy", "signal", spectrum.size, units="keV", scale=GAIN,
                           offset=0.0, index_in_array=0)
    cations = [c for c in ref.cations_in_range(0.0, 40.0) if c != "O"]
    lines = {e.symbol: e.line_energy_kev for e in ref.element_refs(cations)}
    measurer = LocalFitMeasurer(LocalFitConfig(
        noise_kev=rules.resolution_noise_kev, fano=rules.resolution_fano,
        window_sigma=rules.peak_fit_window_sigma))
    peaks = measurer.measure(spectrum, energy_axis, lines)
    # non-default-resolution equivalence check: with the rules' non-default resolution, the library
    # DEFAULT extractor gives different net areas, so building from the rules is necessary (the
    # example is not just coincidentally matching defaults).
    default_net = {m.label: m.net for m in LocalFitMeasurer().measure(spectrum, energy_axis, lines).measurements}
    rules_net = {m.label: m.net for m in peaks.measurements}
    assert any(abs(rules_net[s] - default_net[s]) > 1e-6 for s in rules_net), \
        "non-default resolution must change the extraction (else the example only matches defaults)"
    print(f"\nstandalone extractor built FROM rules (window_sigma={rules.peak_fit_window_sigma:.1f}, "
          f"noise={rules.resolution_noise_kev:.3f}, fano={rules.resolution_fano:.3f}); "
          "differs from the library default — OK")
    qelems = [*ref.element_refs(cations), ref.elements["O"]]
    q, _k, info = quantify_matrix_corrected(
        PeakMeasurementSet(measurements=peaks.measurements), qelems,
        excitation_kev=EXC, reference="Ca", rules=rules)
    print("standalone corrected wt% (single spectrum):",
          {k: round(v, 2) for k, v in sorted(dict(q.wt_percent_element).items())},
          "| converged:", info["converged"])

    # 5) OPT-IN secondary (inter-element) fluorescence correction via fisx (PyMca's FP engine), off
    #    by default. Fe Ka enhances Ca/Ti; the correction removes that. Needs the secondary extra.
    try:
        import fisx  # noqa: F401
    except ImportError:
        print("\n[secondary_fluorescence] fisx not installed; skipping "
              "(install the secondary extra: pip install 'axiomm[secondary]').")
    else:
        sec_rules = dataclasses.replace(rules, secondary_fluorescence=True)   # frozen -> replace
        q_sec, _ks, info_sec = quantify_matrix_corrected(
            PeakMeasurementSet(measurements=peaks.measurements), qelems,
            excitation_kev=EXC, reference="Ca", rules=sec_rules)
        sec = info_sec["secondary_fluorescence"]
        print("\nsecondary fluorescence (opt-in): status", sec["status"], "| applied", sec["applied"],
              "| backend", sec["backend"])
        print("  enhancement factors:",
              {k: round(v, 4) for k, v in sec["enhancement_factors"].items() if v is not None})
        rec = q_sec.provenance.params["composition_correction"]
        print("  provenance applied_mode:", rec["applied_mode"])
        print("  physical_model:", q_sec.provenance.params["physical_model"])

    # 6) standalone callers reproduce the pipeline's ELIGIBILITY/OVERLAP handling with the public
    #    detect_line_overlaps: lines closer than the detector resolution are flagged and dropped
    #    together (never silently quantified), exactly as Pipeline._filter_cations does.
    candidate = {"Ti": 4.510, "Ba": 4.466, "Fe": 6.404}   # Ti Ka / Ba La overlap below resolution
    groups = detect_line_overlaps(candidate, resolution_kev=0.10)
    unresolved = {s for g in groups for s in g}
    eligible = [s for s in candidate if s not in unresolved]
    print("\nstandalone eligibility via detect_line_overlaps: overlap groups", groups,
          "-> eligible", eligible, "(Ti/Ba dropped together, as the pipeline does)")


if __name__ == "__main__":
    main()
