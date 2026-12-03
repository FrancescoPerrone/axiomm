"""Joint multi-energy composition inference (prototype).

The single-energy corrected path quantifies ONE acquisition. This module infers ONE shared cation
composition from N co-registered acquisitions that differ in excitation energy (and may differ in
coverage, detector response and exposure). It consumes the already-extracted per-line estimates and
their uncertainties (a :class:`PeakMeasurementSet` per acquisition, as produced by the local-fit
extractor), so the contribution of *joint inference* is measured independently of any new spectral
fitter.

Model.  For acquisition ``j`` and line ``i`` the measured net is modelled as
``I[j,i] = a[j] * C[i] * S[j,i] + noise`` where ``C[i]`` is the shared cation amount, ``S[j,i]`` the
effective sensitivity of line ``i`` at acquisition ``j`` (production at that excitation x detector
efficiency x matrix absorption, from :func:`effective_k_factors`, iterated with the matrix), and
``a[j]`` an unknown per-acquisition scale (flux x live-time x solid angle). The scale is the crux of
identifiability: with an independent unknown ``a[j]`` per acquisition, the cross-energy ratio of two
elements seen in *different* acquisitions is NOT determined by composition alone. The prototype
therefore links acquisitions to a reference scale only when the evidence allows, and otherwise
reports the affected quantities as indeterminate rather than forcing a shared composition:

* ``relative_response`` given for an acquisition  -> scale known (``basis="known_response"``);
* a line DETECTED in both that acquisition and the reference (an overlap) fixes the scale ratio
  (``basis="overlap"``);
* neither                                          -> the acquisition is ``unlinked`` and any element
  seen only there is ``cross_indeterminate``.

Estimator.  Per element, the reference-scale estimate ``x[i] = (I[j,i]/S[j,i]) / a[j]`` is combined
across the linked acquisitions that detect it by inverse-variance weighting (variance propagated from
``net_sigma``); the combined ``x`` is turned into element/oxide wt% by the frozen Cliff-Lorimer
oxide stoichiometry (so this reuses, not reinvents, the normalisation). The matrix is iterated
self-consistently, exactly as the single-energy path. N=1 reduces to the single-energy corrected
result under equivalent settings, and the result is invariant to acquisition order.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from axiomm.analysis.errors import AnalysisDependencyError, PayloadValidationError
from axiomm.analysis.models import AnalysisProvenance, Diagnostic
from axiomm.analysis.peaks.models import PeakMeasurement, PeakMeasurementSet
from axiomm.analysis.quant.cliff_lorimer import quantify
from axiomm.analysis.quant.kfactors import _import_xraylib
from axiomm.analysis.quant.matrix_correction import (
    CompositionRules,
    _mass_fractions_by_z,
    effective_k_factors,
)
from axiomm.analysis.quant.models import KFactorSet

_NONDETECTED = {"below_detection", "measured_zero", "unavailable"}


@dataclass(frozen=True)
class AcquisitionObservation:
    """One acquisition's extracted line evidence at a single excitation energy.

    ``peaks`` carries the per-line net, ``net_sigma`` and ``detection`` grade (from the local-fit
    extractor). ``relative_response`` is the acquisition's scale relative to the reference acquisition
    when it is independently known (e.g. from a flux monitor / standards), else ``None``.
    """

    excitation_kev: float
    peaks: PeakMeasurementSet
    label: str = ""
    relative_response: float | None = None

    def __post_init__(self):
        if not (self.excitation_kev > 0 and math.isfinite(self.excitation_kev)):
            raise PayloadValidationError(
                f"excitation_kev must be finite and > 0; got {self.excitation_kev!r}.")
        if self.relative_response is not None and not (
                self.relative_response > 0 and math.isfinite(self.relative_response)):
            raise PayloadValidationError(
                f"relative_response must be finite and > 0 or None; got {self.relative_response!r}.")


@dataclass
class JointQuantResult:
    """Shared composition inferred jointly from N acquisitions, with identifiability status."""

    wt_percent_element: dict
    wt_percent_oxide: dict
    reference_element: str
    element_status: dict        # sym -> joint | single_acquisition | cross_indeterminate | not_detected
    acquisition_scales: dict    # label -> {scale, basis, linked}
    ratio_status: dict          # "Ca/Fe" -> determined | indeterminate(reason)
    converged: bool
    n_acquisitions: int
    reference_acquisition: str
    provenance: AnalysisProvenance | None = None
    diagnostics: list = field(default_factory=list)


def _detected(ps) -> dict:
    """{symbol: PeakMeasurement} for lines graded detected (or ungraded 'unknown' = not screened)."""
    out = {}
    for m in ps.measurements:
        if m.label == "O":
            continue
        if m.detection == "detected" or m.detection == "unknown":
            out[m.label] = m
    return out


def _sensitivities(cations, excitation_kev, reference_sym, mf, rules, xl):
    """Absolute effective sensitivities S_eff[i] at one excitation for the current matrix."""
    refs = [e for e in cations]
    ref = reference_sym if reference_sym in {e.symbol for e in refs} else refs[0].symbol
    kf = effective_k_factors(refs, excitation_kev=excitation_kev, reference=ref,
                             mass_fractions_by_z=mf, rules=rules)
    return dict(kf.sensitivities)


def _identity_kfactors(symbols, reference):
    """A KFactorSet with unit k-factors, so quantify() turns combined x[i] straight into wt% via the
    frozen oxide stoichiometry (C_i proportional to x_i)."""
    return KFactorSet(k_factors={s: 1.0 for s in symbols}, sensitivities={s: 1.0 for s in symbols},
                      reference_element=reference, excitation_kev=0.0,
                      provenance=AnalysisProvenance(tool="quant", backend="joint_identity", params={}))


def _choose_reference_acquisition(observations):
    """Deterministic, order-independent: the acquisition detecting the most cations; ties broken by
    excitation energy then label."""
    scored = []
    for idx, obs in enumerate(observations):
        n_det = len(_detected(obs.peaks))
        scored.append((-n_det, obs.excitation_kev, obs.label or str(idx), idx))
    scored.sort()
    return scored[0][3]


def quantify_joint(observations, elements, *, reference, rules: CompositionRules):
    """Infer one shared composition from N acquisitions. See the module docstring for the model.

    ``observations`` is a list of :class:`AcquisitionObservation` (one per excitation). ``elements``
    are the cation + O element refs (as for the single-energy path). Returns a
    :class:`JointQuantResult`.
    """
    if _import_xraylib() is None:  # pragma: no cover
        raise AnalysisDependencyError("xraylib is required for joint quantification.")
    xl = _import_xraylib()
    if not observations:
        raise PayloadValidationError("quantify_joint needs at least one acquisition.")
    cations = [e for e in elements if e.symbol != "O"]
    by_sym = {e.symbol: e for e in cations}
    o_ref = [e for e in elements if e.symbol == "O"]
    ref_idx = _choose_reference_acquisition(observations)
    ref_obs = observations[ref_idx]
    ref_label = ref_obs.label or f"acq{ref_idx}"

    # detected lines + their net/sigma per acquisition (ref-first for determinism)
    det = [(_detected(obs.peaks)) for obs in observations]
    labels = [obs.label or f"acq{i}" for i, obs in enumerate(observations)]

    # iteration-0 matrix from the reference acquisition's detected cations (identity sensitivities)
    def compose(x_by_sym):
        syms = [s for s in x_by_sym if s in by_sym]
        if reference in syms:
            ref_sym = reference
        elif syms:
            ref_sym = syms[0]
        else:
            raise PayloadValidationError(
                "joint inference found no usable (detected, linked) cation to quantify.")
        qels = [by_sym[s] for s in syms] + list(o_ref)
        peaks = PeakMeasurementSet(measurements=tuple(
            PeakMeasurement(s, by_sym[s].line_energy_kev, float(max(x_by_sym[s], 0.0)),
                            float(max(x_by_sym[s], 0.0)), 0.0, 1, True) for s in syms))
        q = quantify(peaks, _identity_kfactors(syms, ref_sym), qels)
        return q

    # seed x from the reference acquisition alone (uncorrected: x = net, S=1)
    x_seed = {s: det[ref_idx][s].net for s in det[ref_idx]}
    if not x_seed:
        raise PayloadValidationError(
            f"the reference acquisition {ref_label!r} detected no cation; cannot anchor joint inference.")
    q = compose(x_seed)

    delta = float("inf")
    scales = {}
    elem_status = {}
    combined_x = {}
    per_elem_dispersion = {}
    for _it in range(rules.iterations):
        mf = _mass_fractions_by_z(q.wt_percent_oxide, elements, xl)
        # effective sensitivities per acquisition for the current matrix
        S = []
        for j, obs in enumerate(observations):
            cj = [by_sym[s] for s in det[j] if s in by_sym]
            S.append(_sensitivities(cj, obs.excitation_kev, reference, mf, rules, xl) if cj else {})
        # reference-scale estimates x[j][i] = (I/S) ; a[ref]=1
        xraw = []
        for j in range(len(observations)):
            xj = {}
            for s, m in det[j].items():
                if s in by_sym and S[j].get(s, 0) > 0:
                    xj[s] = {"x": m.net / S[j][s],
                             "var": ((m.net_sigma or 0.0) / S[j][s]) ** 2 if m.net_sigma else None}
            xraw.append(xj)
        # link each acquisition's scale a[j] to the reference
        scales = {ref_label: {"scale": 1.0, "basis": "reference", "linked": True}}
        for j, obs in enumerate(observations):
            if j == ref_idx:
                continue
            lab = labels[j]
            if obs.relative_response is not None:
                scales[lab] = {"scale": float(obs.relative_response), "basis": "known_response",
                               "linked": True}
                continue
            shared = [s for s in xraw[j] if s in xraw[ref_idx]]
            if shared:
                # a[j] = x[j,i0]/x[ref,i0] for a shared element (C_i0 common), inverse-variance mean
                num, wsum, vals = 0.0, 0.0, []
                for s in shared:
                    xr = xraw[ref_idx][s]["x"]
                    if xr > 0:
                        a = xraw[j][s]["x"] / xr
                        w = 1.0 / (xraw[j][s]["var"] or 1.0)
                        num += a * w
                        wsum += w
                        vals.append(a)
                a_j = (num / wsum) if wsum > 0 else (sum(vals) / len(vals))
                disp = (max(vals) / min(vals) - 1.0) if len(vals) > 1 and min(vals) > 0 else 0.0
                scales[lab] = {"scale": float(a_j), "basis": "overlap", "linked": True,
                               "n_shared_lines": len(shared), "scale_dispersion": round(disp, 4)}
            else:
                scales[lab] = {"scale": None, "basis": "unlinked", "linked": False}

        # combine per element over LINKED acquisitions that detect it
        combined_x, elem_status, per_elem_dispersion = {}, {}, {}
        unlinked_only = {}
        for s in by_sym:
            contribs = []  # (x_on_ref_scale, weight)
            seen_unlinked = False
            for j in range(len(observations)):
                if s not in xraw[j]:
                    continue
                sc = scales[labels[j]]
                if not sc["linked"] or not sc["scale"]:
                    seen_unlinked = True
                    continue
                xref = xraw[j][s]["x"] / sc["scale"]
                w = 1.0 / (xraw[j][s]["var"] / sc["scale"] ** 2) if xraw[j][s]["var"] else 1.0
                contribs.append((xref, w, j))
            if contribs:
                wsum = sum(w for _x, w, _j in contribs)
                combined_x[s] = sum(x * w for x, w, _j in contribs) / wsum
                n_acq = len(contribs)
                elem_status[s] = "joint" if n_acq >= 2 else "single_acquisition"
                if n_acq >= 2:
                    xs = [x for x, _w, _j in contribs]
                    per_elem_dispersion[s] = round(max(xs) / min(xs) - 1.0, 4) if min(xs) > 0 else None
            elif seen_unlinked:
                elem_status[s] = "cross_indeterminate"
                unlinked_only[s] = True
            # else: not detected anywhere -> omitted (reported not_detected below)

        q_new = compose(combined_x) if combined_x else q
        prev, cur = dict(q.wt_percent_element), dict(q_new.wt_percent_element)
        delta = max((abs(cur.get(s, 0.0) - prev.get(s, 0.0)) for s in set(prev) | set(cur)),
                    default=0.0)
        q = q_new
        if delta <= rules.tol:
            break

    # elements never detected anywhere
    for e in cations:
        elem_status.setdefault(e.symbol, "not_detected")

    # ratio identifiability: indeterminate if either element is cross_indeterminate or missing
    ratio_status = {}
    for a, b in (("Ca", "Fe"), ("Ca", "Ti"), ("Fe", "Si"), ("K", "Ca"), ("Ti", "Fe"),
                 ("Ca", "Si"), ("K", "Si")):
        sa, sb = elem_status.get(a), elem_status.get(b)
        det_ok = {"joint", "single_acquisition"}
        if sa in det_ok and sb in det_ok:
            ratio_status[f"{a}/{b}"] = "determined"
        else:
            bad = [s for s, st in ((a, sa), (b, sb)) if st not in det_ok]
            ratio_status[f"{a}/{b}"] = f"indeterminate ({', '.join(bad)}: {sa if a in bad else ''}{sb if b in bad else ''})"

    diagnostics = []
    for lab, sc in scales.items():
        if not sc["linked"]:
            diagnostics.append(Diagnostic(
                "warning", "acquisition_unlinked",
                f"acquisition {lab!r} shares no detected line with the reference and has no known "
                "relative response; elements seen only there are cross-indeterminate (not forced "
                "onto the shared composition)."))
        elif sc.get("scale_dispersion", 0.0) and sc["scale_dispersion"] > 0.1:
            diagnostics.append(Diagnostic(
                "warning", "cross_energy_scale_inconsistent",
                f"acquisition {lab!r} overlap lines disagree on the scale by "
                f"{sc['scale_dispersion']*100:.0f}% — the acquisitions may not share one composition "
                "or one scale (conflicting evidence)."))
    for s, disp in per_elem_dispersion.items():
        if disp is not None and disp > 0.15:
            diagnostics.append(Diagnostic(
                "warning", "cross_energy_element_inconsistent",
                f"element {s!r} differs by {disp*100:.0f}% between acquisitions after scaling; its "
                "joint estimate averages conflicting evidence."))

    prov = AnalysisProvenance(
        tool="quant", backend="joint_multienergy",
        params={"model": "I[j,i]=a[j] C[i] S[j,i]; shared composition, per-acquisition scale; "
                "inverse-variance combination of reference-scaled line estimates; matrix iterated",
                "n_acquisitions": len(observations), "reference_acquisition": ref_label,
                "excitations_kev": [obs.excitation_kev for obs in observations],
                "acquisition_scales": scales, "element_status": elem_status,
                "ratio_status": ratio_status, "converged": bool(delta <= rules.tol),
                "assumptions": "one shared composition; linear response; scale identifiable only via "
                "known response or an overlap line; unlinked acquisitions' unique elements are "
                "reported indeterminate, never forced"})
    return JointQuantResult(
        wt_percent_element=dict(q.wt_percent_element), wt_percent_oxide=dict(q.wt_percent_oxide),
        reference_element=reference, element_status=elem_status, acquisition_scales=scales,
        ratio_status=ratio_status, converged=bool(delta <= rules.tol),
        n_acquisitions=len(observations), reference_acquisition=ref_label,
        provenance=prov, diagnostics=diagnostics)


__all__ = ["AcquisitionObservation", "JointQuantResult", "quantify_joint"]
