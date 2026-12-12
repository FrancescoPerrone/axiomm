"""Runnable example: the public acquisition-readiness assessment API.

Demonstrates, on self-contained hand-built evidence (no external data, no fitting), how a caller
asks — for THEIR supplied lines and THEIR calibration records — whether an operation is supported:

  * ``line_fit`` is supported with only an energy scale + resolution, even with no detector stack;
  * ``corrected_quantification`` runs but must EXPOSE a missing detector stack as a limitation;
  * ``joint_quantification`` needs verified registration AND a cross-energy link (a usable shared
    line or a declared relative_response);
  * a line detected below its absorption edge is flagged as an excitation inconsistency (cause left
    for the caller to investigate — not assigned).

The readiness assessment reuses the representations the quant path already consumes
(``AcquisitionObservation`` + ``PeakMeasurementSet``) and the existing xraylib edge lookup; it adds
no fitter and no physics.

Run:  python docs/examples/readiness_example.py
Requires the quant extra (xraylib) for the absorption-edge lookup.
"""
from __future__ import annotations

import json

from axiomm.analysis.peaks.models import PeakMeasurement, PeakMeasurementSet
from axiomm.analysis.quant.multienergy import AcquisitionObservation
from axiomm.analysis.readiness import (
    CalibrationRecord,
    RegistrationEvidence,
    assess_readiness,
)

# --- caller-supplied line definitions (element -> K-alpha energy, keV) --------------------
LINES = {"Si": 1.740, "Ca": 3.692, "Fe": 6.404}


def _pm(label, net, net_sigma, detection, center):
    """One hand-built line measurement (stands in for the extractor's output)."""
    return PeakMeasurement(label=label, center_kev=center, net=net, gross=net + 10.0,
                           background=1.0, n_channels=25, in_range=True,
                           net_sigma=net_sigma, detection=detection)


def _obs(excitation, measurements, *, label, relative_response=None, rr_sigma=None):
    return AcquisitionObservation(
        excitation_kev=excitation,
        peaks=PeakMeasurementSet(measurements=tuple(measurements)),
        label=label, relative_response=relative_response, relative_response_rel_sigma=rr_sigma)


def main() -> int:
    # Two co-registered acquisitions of one region at two excitation energies.
    # Low (2.9 keV): Si strongly detected; Fe ALSO "detected" though its K-edge (7.11 keV) is far
    # above 2.9 keV -> an excitation inconsistency the assessment must flag.
    low = _obs(2.9, [_pm("Si", 1.0e6, 1600, "detected", 1.740),
                     _pm("Fe", 6.7e4, 420, "detected", 6.404)],
               label="low_2.9keV", relative_response=1.0, rr_sigma=0.02)
    # High (13.55 keV): Si weak, Ca and Fe strong (all eligible at 13.55 keV).
    high = _obs(13.55, [_pm("Si", 3.6e4, 320, "detected", 1.740),
                        _pm("Ca", 6.6e5, 1300, "detected", 3.692),
                        _pm("Fe", 1.6e7, 6600, "detected", 6.404)],
                label="high_13.55keV", relative_response=0.5, rr_sigma=0.02)

    recorded = [CalibrationRecord("energy_scale", "recorded", detail="0.01 keV/channel"),
                CalibrationRecord("resolution", "derived", detail="calibrated SDD sigma(E)")]
    full = recorded + [CalibrationRecord("detector_stack", "recorded"),
                       CalibrationRecord("incident_geometry", "recorded"),
                       CalibrationRecord("matrix", "recorded")]
    reg = RegistrationEvidence(verified=True, common_valid_pixels=255, total_pixels=255,
                               detail="navigation grid verified; full common valid support")

    print("=" * 78)
    print("1) line_fit — only energy scale + resolution; no detector stack required")
    rep = assess_readiness([low, high], lines=LINES, operation="line_fit", calibration=recorded)
    print("   supported:", rep.supported_calculations)
    for a in rep.per_acquisition:
        print(f"   {a.label}: detected+eligible={a.detected_eligible} "
              f"inconsistent={a.excitation_inconsistencies}")

    print("=" * 78)
    print("2) corrected_quantification — runs but EXPOSES the missing detector stack")
    rep = assess_readiness([low, high], lines=LINES, operation="corrected_quantification",
                           calibration=recorded)   # stack/geometry/matrix absent
    print("   supported:", rep.supported_calculations)
    for lim in rep.limitations:
        print("   limitation:", lim)

    print("=" * 78)
    print("3) joint_quantification — needs verified registration + a cross-energy link")
    rep = assess_readiness([low, high], lines=LINES, operation="joint_quantification",
                           calibration=full, registration=reg)
    print("   supported:", rep.supported_calculations)
    print("   connectivity: linked=", rep.connectivity.linked,
          "components=", rep.connectivity.components,
          "indeterminate=", rep.connectivity.indeterminate_pairs)
    for s in rep.shared_lines:
        print(f"   shared {s.label}: links {s.linked_acquisitions} usable={s.usable} robust={s.robust}")
    for lim in rep.limitations:
        print("   limitation:", lim)

    print("=" * 78)
    print("4) excitation inconsistency (Fe detected below its edge at 2.9 keV)")
    incon = [d for d in rep.diagnostics if d.code == "excitation_inconsistency"]
    for d in incon:
        print("   diagnostic:", d.message[:120], "...")

    print("=" * 78)
    print("5) the whole report is JSON-serialisable (reasons + provenance + future UI fields)")
    d = rep.to_dict()
    json.dumps(d, allow_nan=False)
    print("   keys:", sorted(d))
    print("   provenance.tool:", d["provenance"]["tool"],
          "| ui panels:", list(d["ui_fields"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
