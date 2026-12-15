"""Acquisition-readiness assessment (public preflight for the quant operations).

Before a caller runs a line fit, a matrix-corrected quantification, or a joint
multi-energy quantification, they need to know whether their *supplied* lines and
*recorded* calibration actually support that operation on the acquisitions they
have. This module answers that, **reusing the representations the quant path
already consumes** — it adds no new spectral fitter and no new physics:

* excitation  — the existing physical-data lookup (xraylib absorption edges, as in
  :mod:`axiomm.analysis.fusion.selection`) decides which supplied lines are
  *excitation-eligible* at each acquisition's energy. The edge SHELL follows the line's
  emission family (K edge for a ``Ka`` line, L3 edge for a ``La`` line), reusing the
  ``emission_line`` representation on :class:`~axiomm.analysis.mineralogy.reference.ElementRef`
  — so an L-line is never falsely diagnosed as below its (much higher) K edge;
* measurement — each acquisition is an :class:`~axiomm.analysis.quant.multienergy.AcquisitionObservation`
  carrying a :class:`~axiomm.analysis.peaks.models.PeakMeasurementSet`, so the
  *detected* lines and their evidence (net, net_sigma, grade) come straight from
  the extractor;
* registration — :func:`axiomm.analysis.fusion.registration.verify_registration`
  supplies the navigation-grid check; the caller adds common-valid-support facts;
* calibration — the caller declares each input as recorded / derived / assumed /
  missing (:class:`CalibrationRecord`).

Readiness is **operation-dependent**. A missing detector stack does not stop a raw
line-fit diagnostic, but a corrected quantification must *expose* that gap as a
limitation rather than silently assume it. The physics-based checks (excitation
eligibility, the detected-but-below-edge inconsistency) are always applied and are
NOT disabled by caller settings such as the detection threshold.

The result is a structured, serialisable :class:`ReadinessReport` — every verdict
carries a reason and the whole report carries provenance — suitable for a future
readiness UI (see :data:`READINESS_UI_FIELDS`).
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from axiomm.analysis.errors import PayloadValidationError
from axiomm.analysis.models import AnalysisProvenance, Diagnostic
from axiomm.analysis.quant.kfactors import _import_xraylib
from axiomm.analysis.quant.multienergy import (
    AcquisitionObservation,
    link_adjacency,
    link_components,
)

#: The three operations readiness can be requested for, in increasing calibration demand.
OPERATIONS: tuple[str, ...] = ("line_fit", "corrected_quantification", "joint_quantification")

#: Calibration-input names each operation *needs*. ``energy_scale`` and ``resolution`` gate the
#: line fit itself; the detector stack, incident geometry and matrix are needed to turn net areas
#: into a corrected composition; the joint path additionally needs registration + a cross-energy
#: link (handled from the observations, not a calibration record). A name absent from a record set
#: (or recorded as ``missing``) is a gap; ``assumed`` satisfies the requirement but is surfaced as a
#: limitation. ``line_fit`` deliberately does NOT require the detector stack.
_REQUIRED_CALIBRATION: dict[str, tuple[str, ...]] = {
    "line_fit": ("energy_scale", "resolution"),
    "corrected_quantification": ("energy_scale", "resolution", "detector_stack",
                                 "incident_geometry", "matrix"),
    "joint_quantification": ("energy_scale", "resolution", "detector_stack",
                             "incident_geometry", "matrix"),
}

_CALIBRATION_STATUSES: frozenset[str] = frozenset({"recorded", "derived", "assumed", "missing"})

#: Characteristic lines this version can place an absorption edge for, matching the quant path's
#: supported families (:data:`axiomm.analysis.quant.kfactors._LINE_ATTR`). ``Ka`` is gated by the
#: K edge, ``La`` by the L3 edge (the same rule as
#: :func:`axiomm.analysis.fusion.selection.element_edge_kev`). A line outside this domain is rejected
#: with a clear error rather than silently checked against the wrong (K) edge — which would otherwise
#: produce a FALSE below-edge diagnosis for a perfectly valid L-line measurement.
_SUPPORTED_EMISSION_LINES: tuple[str, ...] = ("Ka", "La")
_EMISSION_SHELL: dict[str, str] = {"Ka": "K", "La": "L3"}

#: The fields a future readiness UI renders, grouped by panel. Recorded here (not in the UI) so the
#: report and the UI cannot drift: the UI consumes :meth:`ReadinessReport.to_dict` keys named here.
READINESS_UI_FIELDS: dict[str, tuple[str, ...]] = {
    "header": ("operation", "n_acquisitions", "overall"),
    "per_acquisition": ("label", "excitation_kev", "detected_eligible", "excitation_inconsistencies"),
    "lines": ("label", "line_kev", "emission_line", "excitation_eligible", "edge_kev", "detection",
              "net", "net_sigma", "net_over_sigma", "uncertainty_regime", "inconsistency", "reason"),
    "shared_lines": ("label", "line_kev", "linked_acquisitions", "usable", "robust", "reason"),
    "registration": ("verified", "common_valid_pixels", "total_pixels", "detail"),
    "calibration": ("name", "status", "detail"),
    "connectivity": ("components", "linked", "isolated", "indeterminate_pairs", "detail"),
    "verdict": ("supported_calculations", "limitations"),
}


# --------------------------------------------------------------------------- inputs

@dataclass(frozen=True)
class CalibrationRecord:
    """One calibration input and how the caller obtained it.

    ``status`` is one of ``recorded`` (measured/logged for this acquisition), ``derived`` (computed
    from recorded data, e.g. a resolution calibration), ``assumed`` (a declared assumption, not
    established — surfaced as a limitation), or ``missing`` (needed but absent).
    """

    name: str
    status: str
    value: Any = None
    detail: str = ""

    def __post_init__(self) -> None:
        if not self.name:
            raise PayloadValidationError("CalibrationRecord.name must be non-empty.")
        if self.status not in _CALIBRATION_STATUSES:
            raise PayloadValidationError(
                f"CalibrationRecord.status must be one of {sorted(_CALIBRATION_STATUSES)}; "
                f"got {self.status!r} for {self.name!r}.")

    @property
    def satisfied(self) -> bool:
        """Does this input count as present for an operation (recorded/derived/assumed)?"""
        return self.status in ("recorded", "derived", "assumed")


@dataclass(frozen=True)
class RegistrationEvidence:
    """Whether the acquisitions are co-registered and share valid support.

    ``verified`` is navigation-grid agreement (necessary, not sufficient — see
    :func:`axiomm.analysis.fusion.registration.verify_registration`). ``common_valid_pixels`` /
    ``total_pixels`` describe the common valid mask the caller intends to compare over. The caller
    can build this from a :class:`~axiomm.analysis.fusion.models.MultiEnergyMapGroup` via
    :meth:`from_group`.
    """

    verified: bool
    common_valid_pixels: int | None = None
    total_pixels: int | None = None
    detail: str = ""
    diagnostics: tuple[Diagnostic, ...] = ()

    def __post_init__(self) -> None:
        for n in ("common_valid_pixels", "total_pixels"):
            v = getattr(self, n)
            if v is not None and (not isinstance(v, int) or isinstance(v, bool) or v < 0):
                raise PayloadValidationError(
                    f"RegistrationEvidence.{n} must be a non-negative int or None; got {v!r}.")
        if (self.common_valid_pixels is not None and self.total_pixels is not None
                and self.common_valid_pixels > self.total_pixels):
            raise PayloadValidationError(
                "RegistrationEvidence.common_valid_pixels cannot exceed total_pixels.")
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))

    @property
    def common_valid_fraction(self) -> float | None:
        if self.common_valid_pixels is None or not self.total_pixels:
            return None
        return self.common_valid_pixels / self.total_pixels

    @classmethod
    def from_group(cls, group, *, valid_masks=None, strict: bool = False,
                   scale_rtol: float = 1e-3, offset_atol: float = 1e-3) -> RegistrationEvidence:
        """Build registration evidence from a ``MultiEnergyMapGroup``.

        Reuses :func:`verify_registration` for the navigation-grid check. ``valid_masks`` is an
        optional sequence of per-acquisition boolean arrays (True = usable pixel); their logical AND
        gives the common valid support. ``strict=False`` turns a grid mismatch into a warning
        diagnostic (``verified=False``) rather than raising.
        """
        from axiomm.analysis.errors import RegistrationError
        from axiomm.analysis.fusion.registration import verify_registration
        try:
            diags = tuple(verify_registration(group.maps, scale_rtol=scale_rtol,
                                              offset_atol=offset_atol, strict=strict))
            verified = not any(d.code == "navigation_grid_mismatch" for d in diags)
        except RegistrationError as exc:
            diags = (Diagnostic("error", "navigation_grid_mismatch", str(exc)),)
            verified = False
        cvp = tot = None
        detail = "navigation grid " + ("verified" if verified else "MISMATCH") + " (metadata only)"
        if valid_masks is not None:
            import numpy as np
            masks = [np.asarray(m, dtype=bool) for m in valid_masks]
            if masks:
                common = masks[0]
                for m in masks[1:]:
                    common = common & m
                cvp, tot = int(common.sum()), int(common.size)
                detail += f"; common valid support {cvp}/{tot} pixels"
        return cls(verified=verified, common_valid_pixels=cvp, total_pixels=tot,
                   detail=detail, diagnostics=diags)


# --------------------------------------------------------------------------- outputs

@dataclass(frozen=True)
class LineReadiness:
    """Readiness of one supplied line in one acquisition."""

    label: str
    line_kev: float
    excitation_kev: float
    edge_kev: float | None
    emission_line: str                  # "Ka"/"La" — the characteristic line; selects the edge shell
    excitation_eligible: bool
    detection: str                      # the PeakMeasurement grade (or "not_measured")
    net: float | None
    net_sigma: float | None
    net_over_sigma: float | None
    usable: bool                        # eligible AND detected (net usable for this line)
    inconsistency: str | None           # "detected_below_edge" when detected yet not eligible
    reason: str
    #: PeakMeasurement.uncertainty_regime for this line's fit — a FIT DIAGNOSTIC (reporting only; does
    #: NOT change eligibility, detection or withholding). "model_limited" means the window residual
    #: shows structure, so the quoted net_sigma understates the total area uncertainty. "counting_limited"
    #: means the residual is consistent with counting noise; it does NOT certify the area (a well-fitting
    #: model can still be biased). "undetermined" when not measured/assessed.
    uncertainty_regime: str = "undetermined"


@dataclass(frozen=True)
class AcquisitionReadiness:
    label: str
    excitation_kev: float
    lines: tuple[LineReadiness, ...]
    detected_eligible: tuple[str, ...]
    excitation_inconsistencies: tuple[str, ...]


@dataclass(frozen=True)
class JointConnectivity:
    """How the supplied acquisitions connect for a joint (cross-energy) inference.

    Two acquisitions are *linked* when they share a usable line (an overlap) or both declare a
    ``relative_response`` — the SAME rule the joint solver uses for scale propagation
    (:func:`axiomm.analysis.quant.multienergy.link_components`). The scale propagates transitively
    along links, so a chain A–B–C connects A to C through B. A link between A and B does NOT
    establish a cross-energy quantity for an acquisition C that no chain reaches: those stay
    ``indeterminate``. ``components`` are the connected groups (acquisition labels); ``linked`` is
    True only when every acquisition lies in one component; ``isolated`` are acquisitions alone in
    their component; ``indeterminate_pairs`` are acquisition pairs in different components (their
    cross-energy quantities cannot be fixed).
    """

    components: tuple[tuple[str, ...], ...]
    linked: bool
    isolated: tuple[str, ...]
    indeterminate_pairs: tuple[tuple[str, str], ...]
    detail: str


@dataclass(frozen=True)
class SharedLineReadiness:
    """A supplied line that could link two or more acquisitions."""

    label: str
    line_kev: float
    linked_acquisitions: tuple[str, ...]
    usable: bool                        # eligible AND detected in every linked acquisition
    robust: bool                        # min net/sigma across linked acquisitions >= robust_snr
    evidence: dict                      # label -> {net, net_sigma, net_over_sigma, detection, eligible}
    reason: str


@dataclass
class ReadinessReport:
    """Operation-dependent readiness, with reasons and provenance (serialisable)."""

    operation: str
    n_acquisitions: int
    per_acquisition: tuple[AcquisitionReadiness, ...]
    shared_lines: tuple[SharedLineReadiness, ...]
    registration: RegistrationEvidence | None
    calibration: tuple[CalibrationRecord, ...]
    supported_calculations: tuple[str, ...]
    limitations: tuple[str, ...]
    connectivity: JointConnectivity | None = None
    provenance: AnalysisProvenance | None = None
    diagnostics: list = field(default_factory=list)

    def to_dict(self) -> dict:
        """A JSON-friendly dict (no numpy scalars, no dataclass instances)."""
        def line(ln: LineReadiness) -> dict:
            return {"label": ln.label, "line_kev": ln.line_kev, "excitation_kev": ln.excitation_kev,
                    "edge_kev": ln.edge_kev, "emission_line": ln.emission_line,
                    "excitation_eligible": ln.excitation_eligible,
                    "detection": ln.detection, "net": ln.net, "net_sigma": ln.net_sigma,
                    "net_over_sigma": ln.net_over_sigma, "usable": ln.usable,
                    "uncertainty_regime": ln.uncertainty_regime,
                    "inconsistency": ln.inconsistency, "reason": ln.reason}
        reg = None
        if self.registration is not None:
            r = self.registration
            reg = {"verified": r.verified, "common_valid_pixels": r.common_valid_pixels,
                   "total_pixels": r.total_pixels,
                   "common_valid_fraction": r.common_valid_fraction, "detail": r.detail,
                   "diagnostics": _diags_to_list(r.diagnostics)}
        return {
            "kind": "readiness_report",
            "operation": self.operation,
            "n_acquisitions": self.n_acquisitions,
            "per_acquisition": [
                {"label": a.label, "excitation_kev": a.excitation_kev,
                 "detected_eligible": list(a.detected_eligible),
                 "excitation_inconsistencies": list(a.excitation_inconsistencies),
                 "lines": [line(ln) for ln in a.lines]}
                for a in self.per_acquisition],
            "shared_lines": [
                {"label": s.label, "line_kev": s.line_kev,
                 "linked_acquisitions": list(s.linked_acquisitions), "usable": s.usable,
                 "robust": s.robust, "evidence": s.evidence, "reason": s.reason}
                for s in self.shared_lines],
            "registration": reg,
            "connectivity": (None if self.connectivity is None else {
                "components": [list(c) for c in self.connectivity.components],
                "linked": self.connectivity.linked,
                "isolated": list(self.connectivity.isolated),
                "indeterminate_pairs": [list(p) for p in self.connectivity.indeterminate_pairs],
                "detail": self.connectivity.detail}),
            "calibration": [{"name": c.name, "status": c.status, "value": c.value,
                             "detail": c.detail} for c in self.calibration],
            "supported_calculations": list(self.supported_calculations),
            "limitations": list(self.limitations),
            "ui_fields": {k: list(v) for k, v in READINESS_UI_FIELDS.items()},
            "provenance": _prov_to_dict(self.provenance),
            "diagnostics": _diags_to_list(self.diagnostics),
        }


def _prov_to_dict(prov):
    if prov is None:
        return None
    return {"tool": prov.tool, "backend": prov.backend, "tool_version": prov.tool_version,
            "params": dict(prov.params)}


def _diags_to_list(diagnostics):
    return [{"severity": d.severity, "code": d.code, "message": d.message,
             "context": dict(d.context)} for d in diagnostics]


# --------------------------------------------------------------------------- engine

def _edge_kev(xl, symbol: str, shell: str = "K") -> float:
    """K (or L3) absorption edge of ``symbol`` in keV, via the existing xraylib lookup.

    An unrecognised symbol is a caller error (a typo), rejected — matching ``quantify_joint``.
    """
    try:
        z = xl.SymbolToAtomicNumber(symbol)
    except (ValueError, RuntimeError):
        z = 0
    if z <= 0:
        raise PayloadValidationError(f"readiness: unknown element symbol {symbol!r}.")
    s = xl.K_SHELL if shell.upper().startswith("K") else xl.L3_SHELL
    return float(xl.EdgeEnergy(int(z), s))


def _line_spec(label: str, value) -> tuple[float, str]:
    """Normalise a supplied line definition to ``(line_energy_keV, emission_line)``.

    Reuses the existing line/reference representation to make the physics explicit rather than
    assuming a K line: a value carrying ``line_energy_kev`` + ``emission_line`` (e.g. an
    :class:`axiomm.analysis.mineralogy.reference.ElementRef`) supplies both, so an L-line is checked
    against its L3 edge, not the K edge. A bare keV number is the backward-compatible shorthand for a
    K-alpha line. The emission family must be in :data:`_SUPPORTED_EMISSION_LINES`; anything else is
    rejected with a clear error (this version places only K/L3 edges), so a valid-but-unsupported
    request fails loudly instead of being silently mis-diagnosed against the wrong edge.
    """
    if isinstance(value, bool):
        raise PayloadValidationError(f"line {label!r} energy must be a finite keV > 0; got {value!r}.")
    if isinstance(value, (int, float)):
        return float(value), "Ka"
    line_kev = getattr(value, "line_energy_kev", None)
    emission = getattr(value, "emission_line", None)
    if line_kev is None or emission is None:
        raise PayloadValidationError(
            f"line {label!r}: value must be a keV number (a K-alpha line) or carry "
            f"line_energy_kev + emission_line (e.g. an ElementRef); got {type(value).__name__}.")
    return float(line_kev), str(emission)


def _graded_detection(m, detection_z: float) -> str:
    """Reuse the measurement's grade; grade an ungraded ('unknown') one from net/sigma.

    This preserves the extractor's own grade when present and only fills in an ungraded
    measurement; it never overrides a measured ``below_detection``/``measured_zero`` by lowering
    the threshold — the physics/evidence verdicts are not caller-tunable away.
    """
    if m.detection != "unknown":
        return m.detection
    if m.net is None or m.net <= 0:
        return "measured_zero"
    if not m.net_sigma or m.net_sigma <= 0:
        return "detected"
    return "detected" if m.net >= detection_z * m.net_sigma else "below_detection"


def _peak_by_label(ps, label: str):
    for m in ps.measurements:
        if m.label == label:
            return m
    return None


def assess_readiness(observations: Sequence[AcquisitionObservation], *,
                     lines: Mapping[str, float], operation: str,
                     calibration: Sequence[CalibrationRecord] = (),
                     registration: RegistrationEvidence | None = None,
                     detection_z: float = 3.0, robust_snr: float = 10.0) -> ReadinessReport:
    """Assess whether ``observations`` + ``calibration`` support ``operation`` for ``lines``.

    ``observations`` are the same :class:`AcquisitionObservation` objects ``quantify_joint`` consumes
    (one per acquisition: excitation energy + a ``PeakMeasurementSet`` + optional
    ``relative_response``). ``lines`` maps ``element_symbol`` to the caller's line definition: either
    a bare ``line_energy_keV`` number (the backward-compatible shorthand for a K-alpha line, gauged
    against the K edge) or an object carrying ``line_energy_kev`` + ``emission_line`` (e.g. an
    :class:`~axiomm.analysis.mineralogy.reference.ElementRef`), whose family selects the edge shell
    (``Ka`` -> K, ``La`` -> L3). Only :data:`_SUPPORTED_EMISSION_LINES` are accepted; any other family
    is rejected rather than silently checked against the wrong edge.
    ``operation`` is one of :data:`OPERATIONS`. ``calibration`` declares each input's provenance.
    ``registration`` carries the co-registration + common-valid-support evidence (required for the
    joint operation). ``detection_z`` only grades *ungraded* measurements; ``robust_snr`` is the
    net/sigma a shared line must clear in every linked acquisition to be ``robust``.

    Returns a :class:`ReadinessReport`. The physics checks (eligibility, the detected-below-edge
    inconsistency) are always applied regardless of ``detection_z``.
    """
    if operation not in OPERATIONS:
        raise PayloadValidationError(
            f"operation must be one of {list(OPERATIONS)}; got {operation!r}.")
    obs = list(observations)
    if not obs:
        raise PayloadValidationError("assess_readiness needs at least one acquisition.")
    if not lines:
        raise PayloadValidationError("assess_readiness needs at least one supplied line.")
    for c in calibration:
        if not isinstance(c, CalibrationRecord):
            raise PayloadValidationError(
                f"calibration entries must be CalibrationRecord; got {type(c).__name__}.")

    # Normalise each supplied line to (energy, emission family) and pick the matching edge SHELL, so
    # eligibility is physically explicit (an L-line is gauged against its L3 edge, never the K edge).
    specs: dict[str, tuple[float, str]] = {}
    for lab, value in lines.items():
        line_e, emission = _line_spec(lab, value)
        if not (math.isfinite(line_e) and line_e > 0):
            raise PayloadValidationError(
                f"line {lab!r} energy must be a finite keV > 0; got {line_e!r}.")
        if emission not in _SUPPORTED_EMISSION_LINES:
            raise PayloadValidationError(
                f"line {lab!r} emission_line {emission!r} is unsupported; this version places edges "
                f"only for {list(_SUPPORTED_EMISSION_LINES)} (K/L3 shells). Supply a supported line or "
                "extend the edge domain.")
        specs[lab] = (line_e, emission)

    xl = _import_xraylib()
    edges = {lab: _edge_kev(xl, lab, _EMISSION_SHELL[specs[lab][1]]) for lab in lines}
    diagnostics: list[Diagnostic] = []

    # ---- per-acquisition line readiness --------------------------------------------------
    per_acq: list[AcquisitionReadiness] = []
    labels = [o.label or f"acq{i}" for i, o in enumerate(obs)]
    for i, o in enumerate(obs):
        lab = labels[i]
        lr: list[LineReadiness] = []
        detected_eligible: list[str] = []
        inconsistencies: list[str] = []
        for line_lab, (line_e, emission) in specs.items():
            edge = edges[line_lab]
            edge_name = f"{_EMISSION_SHELL[emission]}-edge"
            eligible = o.excitation_kev > edge
            m = _peak_by_label(o.peaks, line_lab)
            if m is None:
                lr.append(LineReadiness(line_lab, float(line_e), o.excitation_kev, edge, emission,
                                        eligible, "not_measured", None, None, None, False, None,
                                        reason=("not in this acquisition's measurement set"
                                                + ("" if eligible else "; also below the excitation edge"))))
                continue
            grade = _graded_detection(m, detection_z)
            net = float(m.net) if m.net is not None else None
            nsig = float(m.net_sigma) if m.net_sigma is not None else None
            snr = (net / nsig) if (net is not None and nsig and nsig > 0) else None
            is_detected = grade == "detected"
            inconsistency = None
            if is_detected and not eligible:
                inconsistency = "detected_below_edge"
                inconsistencies.append(line_lab)
                reason = (f"DETECTED yet NOT excitation-eligible: {line_lab} {emission} {edge_name} "
                          f"{edge:.3f} keV is above the {o.excitation_kev:g} keV excitation, so the beam "
                          "cannot fluoresce it — an excitation inconsistency (cause to be investigated, "
                          "not assumed)")
            elif is_detected and eligible:
                detected_eligible.append(line_lab)
                reason = f"excitation-eligible ({emission} {edge_name} {edge:.3f} keV) and detected ({grade})"
            elif eligible:
                reason = f"excitation-eligible ({emission} {edge_name} {edge:.3f} keV) but {grade}"
            else:
                reason = (f"not excitation-eligible ({emission} {edge_name} {edge:.3f} keV > "
                          f"{o.excitation_kev:g} keV) and {grade}")
            lr.append(LineReadiness(line_lab, float(line_e), o.excitation_kev, edge, emission, eligible,
                                    grade, net, nsig, (round(snr, 3) if snr is not None else None),
                                    (is_detected and eligible), inconsistency, reason,
                                    uncertainty_regime=getattr(m, "uncertainty_regime", "undetermined")))
        if inconsistencies:
            diagnostics.append(Diagnostic(
                "warning", "excitation_inconsistency",
                f"acquisition {lab!r}: {inconsistencies} are detected below their absorption edges at "
                f"{o.excitation_kev:g} keV. A below-edge detection cannot be direct fluorescence; "
                "candidate causes to investigate (not assigned here): monochromator harmonic "
                "contamination, detector pile-up / sum peaks, a mis-assigned line, or sample/holder "
                "contamination. Investigate with the available evidence before trusting this "
                "acquisition's complementary-energy assumption.",
                {"lines": inconsistencies, "excitation_kev": o.excitation_kev}))
        per_acq.append(AcquisitionReadiness(lab, o.excitation_kev, tuple(lr),
                                            tuple(detected_eligible), tuple(inconsistencies)))

    # ---- shared lines that can link acquisitions -----------------------------------------
    shared: list[SharedLineReadiness] = []
    for line_lab, (line_e, _emission) in specs.items():
        ev: dict[str, dict] = {}
        linked: list[str] = []
        usable_each: list[bool] = []
        snrs: list[float] = []
        for a in per_acq:
            lrow = next((x for x in a.lines if x.label == line_lab), None)
            if lrow is None:
                continue
            is_det = lrow.detection == "detected"
            ev[a.label] = {"net": lrow.net, "net_sigma": lrow.net_sigma,
                           "net_over_sigma": lrow.net_over_sigma, "detection": lrow.detection,
                           "eligible": lrow.excitation_eligible}
            if is_det and lrow.excitation_eligible:
                linked.append(a.label)
                usable_each.append(True)
                snrs.append(lrow.net_over_sigma if lrow.net_over_sigma is not None else 0.0)
        if len(linked) >= 2:
            usable = all(usable_each)
            robust = usable and min(snrs) >= robust_snr
            reason = (f"excitation-eligible and detected in {linked}"
                      + ("" if robust else f"; weakest net/sigma {min(snrs):.2f} < robust floor {robust_snr:g}"
                         if snrs else ""))
            shared.append(SharedLineReadiness(line_lab, float(line_e), tuple(linked), usable,
                                              robust, ev, reason))

    # ---- calibration coverage for the requested operation --------------------------------
    cal = tuple(calibration)
    by_name = {c.name: c for c in cal}
    required = _REQUIRED_CALIBRATION[operation]
    missing = [n for n in required if n not in by_name or by_name[n].status == "missing"]
    assumed = [n for n in required if n in by_name and by_name[n].status == "assumed"]

    # ---- operation-dependent supported calculations + limitations ------------------------
    supported: list[str] = []
    limitations: list[str] = []
    connectivity: JointConnectivity | None = None
    any_detected_eligible = any(a.detected_eligible for a in per_acq)
    has_energy_scale = "energy_scale" in by_name and by_name["energy_scale"].satisfied
    has_resolution = "resolution" in by_name and by_name["resolution"].satisfied

    # raw line fit: energy scale + resolution + at least one detected line; detector stack NOT needed
    if has_energy_scale and has_resolution and any_detected_eligible:
        supported.append("raw_line_fit")
    else:
        why = []
        if not has_energy_scale:
            why.append("no energy_scale")
        if not has_resolution:
            why.append("no resolution")
        if not any_detected_eligible:
            why.append("no excitation-eligible line is detected in any acquisition")
        limitations.append("raw_line_fit not supported: " + ", ".join(why))

    if operation in ("corrected_quantification", "joint_quantification"):
        if "raw_line_fit" in supported:
            supported.append("corrected_quantification")
            # corrected quant must EXPOSE its calibration gaps rather than hide them
            for n in missing:
                if n in ("detector_stack", "incident_geometry", "matrix"):
                    limitations.append(
                        f"corrected_quantification runs but {n} is MISSING: the correction uses a "
                        "fallback/assumption for it and the result's accuracy is not established")
            for n in assumed:
                limitations.append(
                    f"corrected_quantification: {n} is ASSUMED (declared, not recorded) — a stated "
                    "limitation on the corrected result")
        else:
            limitations.append("corrected_quantification not supported: raw_line_fit is unavailable")

    if operation == "joint_quantification":
        n_acq = len(obs)
        usable_shared = [s.label for s in shared if s.usable]

        # Connectivity across ALL acquisitions, with the SAME link rule the joint solver propagates
        # scale along (a usable shared line OR a declared response). A link between A and B cannot
        # establish a cross-energy quantity for an acquisition no chain reaches.
        present_sets = [{ln.label for ln in a.lines
                         if ln.detection == "detected" and ln.excitation_eligible} for a in per_acq]
        has_resp = [o.relative_response is not None for o in obs]
        comps_idx = link_components(link_adjacency(present_sets, has_resp))
        comp_order = sorted(comps_idx, key=min)
        components = tuple(tuple(labels[i] for i in sorted(c)) for c in comp_order)
        isolated = tuple(labels[next(iter(c))] for c in comp_order if len(c) == 1)
        comp_of = {i: ci for ci, c in enumerate(comp_order) for i in c}
        indeterminate_pairs = tuple(
            (labels[i], labels[j]) for i in range(n_acq) for j in range(i + 1, n_acq)
            if comp_of[i] != comp_of[j])
        fully_linked = len(comp_order) <= 1
        has_cross_link = any(len(c) >= 2 for c in comp_order)
        connectivity = JointConnectivity(
            components=components, linked=fully_linked, isolated=isolated,
            indeterminate_pairs=indeterminate_pairs,
            detail=("all acquisitions connected into one component"
                    if fully_linked else
                    f"{len(comp_order)} disconnected components {list(components)}; cross-energy "
                    "quantities between components are indeterminate"))

        # Common valid support: zero known support makes the joint calc UNAVAILABLE; unknown support
        # (grid verified but the common valid mask not established) stays explicitly UNVERIFIED.
        support_known = registration is not None and registration.common_valid_pixels is not None
        support_zero = support_known and registration.common_valid_pixels == 0

        if n_acq < 2:
            limitations.append("joint_quantification not supported: needs >= 2 acquisitions")
        elif "corrected_quantification" not in supported:
            limitations.append("joint_quantification not supported: corrected_quantification is unavailable")
        elif registration is None or not registration.verified:
            limitations.append(
                "joint_quantification not supported: registration is not verified"
                + (" (no registration evidence supplied)" if registration is None else ""))
        elif support_zero:
            limitations.append(
                "joint_quantification not supported: ZERO common valid support — the acquisitions "
                "share no valid pixel to compare, so the requested joint calculation is unavailable")
        elif not support_known:
            limitations.append(
                "joint_quantification not supported: common valid support is UNVERIFIED — the "
                "navigation grid is verified but the shared valid mask is not established; supply "
                "RegistrationEvidence.common_valid_pixels/total_pixels")
        elif not has_cross_link:
            limitations.append(
                "joint_quantification cross-energy scale is INDETERMINATE: no usable shared line links "
                "the acquisitions and fewer than two declare a relative_response — the per-acquisition "
                "scale cannot be fixed")
        else:
            supported.append("joint_quantification")
            if not usable_shared:
                limitations.append(
                    "joint_quantification links via relative_response only (no usable shared line); "
                    "the cross-energy scale rests on the declared response and its uncertainty")
            elif len(usable_shared) == 1:
                limitations.append(
                    f"joint_quantification links via a single shared line {usable_shared} — the "
                    "cross-energy scale rests on one line; any cross-energy ratio stays exploratory "
                    "until a second independent link is available")
            if not fully_linked:
                limitations.append(
                    "joint_quantification: the acquisitions are not all connected (components "
                    f"{[list(c) for c in components]}); cross-energy quantities between unlinked "
                    f"acquisitions are INDETERMINATE ({['/'.join(p) for p in indeterminate_pairs]}). "
                    "Within-component and within-acquisition results are unaffected.")
            if (registration.common_valid_fraction is not None
                    and registration.common_valid_fraction < 1.0):
                limitations.append(
                    f"common valid support is {registration.common_valid_fraction:.1%} of the grid; "
                    "the comparison is limited to the common valid mask")

    # excitation inconsistencies are a cross-cutting limitation for every operation
    incon = sorted({inc for a in per_acq for inc in a.excitation_inconsistencies})
    if incon:
        limitations.append(
            f"excitation inconsistency: {incon} detected below their edges in at least one "
            "acquisition — investigate the cause before relying on that acquisition")

    prov = AnalysisProvenance(
        tool="readiness", backend="acquisition_readiness",
        params={"operation": operation, "n_acquisitions": len(obs),
                "lines": {k: {"line_kev": e, "emission_line": em} for k, (e, em) in specs.items()},
                "detection_z": detection_z, "robust_snr": robust_snr,
                "xraylib_backend": "xraylib",
                "required_calibration": list(required),
                "missing_calibration": missing, "assumed_calibration": assumed})

    return ReadinessReport(
        operation=operation, n_acquisitions=len(obs), per_acquisition=tuple(per_acq),
        shared_lines=tuple(shared), registration=registration, calibration=cal,
        supported_calculations=tuple(supported), limitations=tuple(limitations),
        connectivity=connectivity, provenance=prov, diagnostics=diagnostics)


__all__ = [
    "OPERATIONS",
    "READINESS_UI_FIELDS",
    "AcquisitionReadiness",
    "CalibrationRecord",
    "JointConnectivity",
    "LineReadiness",
    "ReadinessReport",
    "RegistrationEvidence",
    "SharedLineReadiness",
    "assess_readiness",
]
