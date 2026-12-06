"""Joint multi-energy composition inference (prototype).

The single-energy corrected path quantifies ONE acquisition. This module infers ONE shared cation
composition from N co-registered acquisitions that differ in excitation energy (and may differ in
coverage, detector response and exposure). It consumes the already-extracted, graded per-line
estimates and their uncertainties (a :class:`PeakMeasurementSet` per acquisition), so the
contribution of *joint inference* is measured independently of any new spectral fitter.

Model.  ``I[j,i] = a[j] * C[i] * S[j,i] + noise``: one shared composition ``C``, a per-acquisition
unknown scale ``a[j]`` (flux x live-time x solid angle), and the effective sensitivity ``S[j,i]`` from
the single-energy machinery (SAME production/detector/matrix/secondary physics, iterated with the
matrix). The scale is the crux of identifiability. Acquisitions are linked to the reference scale
through a graph whose edges are either a known ``relative_response`` or a line DETECTED in both of a
pair (an overlap); the scale propagates transitively along the graph (a chain links through the
middle). Acquisitions outside the reference's connected component are ``unlinked`` and any element
seen only there is ``cross_indeterminate`` — reported as such, never forced onto the shared
composition. Conflicting overlap evidence downgrades the status of what it compromises.

Uncertainty.  Each line's ``net_sigma`` and the response-scale uncertainty are propagated into the
per-element estimate and into the reported ratios. A quantity that is identifiable in principle but
whose combined evidence is not significant (Currie level on the combined estimate) is
``identifiable_not_reportable`` — distinct from ``cross_indeterminate`` and from ``not_detected``.

N=1 delegates to the single-energy corrected path, so one acquisition reproduces it EXACTLY
(exclusions, convergence, secondary, reportability). The reference acquisition is chosen
deterministically, so the result is invariant to acquisition order.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field

from axiomm.analysis.errors import AnalysisDependencyError, PayloadValidationError
from axiomm.analysis.models import AnalysisProvenance, Diagnostic
from axiomm.analysis.peaks.models import PeakMeasurement, PeakMeasurementSet
from axiomm.analysis.quant.cliff_lorimer import quantify
from axiomm.analysis.quant.kfactors import _import_xraylib
from axiomm.analysis.quant.matrix_correction import (
    CompositionRules,
    _mass_fractions_by_z,
    _secondary_enhancement,
    _validate_secondary_domain,
    effective_k_factors,
    quantify_matrix_corrected,
)
from axiomm.analysis.quant.models import KFactorSet

_RATIOS = ["Ca/Fe", "Ca/Ti", "Fe/Si", "K/Ca", "Ti/Fe", "Ca/Si", "K/Si"]
# a disagreement is a CONFLICT only when it is statistically SIGNIFICANT and MATERIAL. Significance is
# measured by the reduced chi-square of the per-line (log-)scale estimates about their weighted mean,
# which is ANCHOR-INVARIANT (ln(1/a) residuals equal -ln(a) residuals); a conflict needs reduced
# chi-square above _CONFLICT_Z**2 AND a relative spread above a small floor. So a given percentage
# disagreement is tolerated at low SNR and flagged at high SNR, and the decision never depends on
# which acquisition is the reference.
_CONFLICT_Z = 3.0
_CONFLICT_FLOOR = 0.03


@dataclass(frozen=True)
class AcquisitionObservation:
    """One acquisition's extracted line evidence at a single excitation energy."""

    excitation_kev: float
    peaks: PeakMeasurementSet
    label: str = ""
    # Known response (flux x live-time x solid-angle) on a COMMON external scale (e.g. a flux
    # monitor), in arbitrary but consistent units shared across acquisitions. Only the RATIO between
    # acquisitions matters, so this is anchor-stable: two acquisitions that both declare it are linked
    # by r_k/r_j regardless of which is auto-chosen as the reference. None = unknown.
    relative_response: float | None = None
    # 1-sigma RELATIVE uncertainty on the measured response (e.g. monitor precision); propagated into
    # the scale when the response links acquisitions. None/0 = treated as exact.
    relative_response_rel_sigma: float | None = None

    def __post_init__(self):
        if not (self.excitation_kev > 0 and math.isfinite(self.excitation_kev)):
            raise PayloadValidationError(
                f"excitation_kev must be finite and > 0; got {self.excitation_kev!r}.")
        if self.relative_response is not None and not (
                self.relative_response > 0 and math.isfinite(self.relative_response)):
            raise PayloadValidationError(
                f"relative_response must be finite and > 0 or None; got {self.relative_response!r}.")
        if self.relative_response_rel_sigma is not None and not (
                self.relative_response_rel_sigma >= 0 and math.isfinite(self.relative_response_rel_sigma)):
            raise PayloadValidationError(
                f"relative_response_rel_sigma must be >= 0 or None; got {self.relative_response_rel_sigma!r}.")


@dataclass
class JointQuantResult:
    """Shared composition inferred jointly from N acquisitions, with identifiability + uncertainty."""

    wt_percent_element: dict
    wt_percent_oxide: dict
    reference_element: str
    element_status: dict        # sym -> joint|single_acquisition|cross_indeterminate|conflicted|
    #                                    identifiable_not_reportable|not_detected
    element_rel_sigma: dict     # sym -> relative 1-sigma on the combined estimate (or None)
    acquisition_scales: dict    # label -> {scale, rel_sigma, basis, linked, path}
    ratio_status: dict          # "Ca/Fe" -> determined | indeterminate(reason) | not_reportable
    ratio_value: dict           # "Ca/Fe" -> molar cation ratio (or None)
    ratio_rel_sigma: dict       # "Ca/Fe" -> relative 1-sigma on the ratio (or None)
    physics: dict               # requested vs applied (mode, secondary order, ...)
    converged: bool
    n_acquisitions: int
    reference_acquisition: str
    provenance: AnalysisProvenance | None = None
    diagnostics: list = field(default_factory=list)


def _detected(ps) -> dict:
    out = {}
    for m in ps.measurements:
        if m.label == "O":
            continue
        if m.detection in ("detected", "unknown"):
            out[m.label] = m
    return out


def _identity_kfactors(symbols, reference):
    return KFactorSet(k_factors={s: 1.0 for s in symbols}, sensitivities={s: 1.0 for s in symbols},
                      reference_element=reference, excitation_kev=0.0,
                      provenance=AnalysisProvenance(tool="quant", backend="joint_identity", params={}))


def _choose_reference_acquisition(observations):
    """Deterministic, order-independent: most detected cations; ties by excitation then label."""
    scored = [(-len(_detected(obs.peaks)), obs.excitation_kev, obs.label or str(i), i)
              for i, obs in enumerate(observations)]
    scored.sort()
    return scored[0][3]


def _as_joint_result(q, info, reference, label):
    """Wrap a single-energy (QuantResult, info) as a JointQuantResult (N=1 equivalence)."""
    cc = (q.provenance.params.get("composition_correction", {}) if q.provenance else {})
    wt = dict(q.wt_percent_element)
    status = {s: "single_acquisition" for s in wt}
    for x in cc.get("excluded_not_detected", []):
        status[x["symbol"]] = "not_detected"
    ratios, rval = {}, {}
    mol = {s: wt[s] / _AW(s) for s in wt if wt.get(s, 0) > 0}
    for r in _RATIOS:
        a, b = r.split("/")
        v = (mol[a] / mol[b]) if a in mol and mol.get(b, 0) > 0 else None
        rval[r] = v
        ratios[r] = "determined" if v is not None else "indeterminate (not detected)"
    prov = AnalysisProvenance(tool="quant", backend="joint_multienergy",
                              params={"n_acquisitions": 1, "reduces_to": "single_energy_corrected",
                                      "composition_correction": cc})
    return JointQuantResult(
        wt_percent_element=wt, wt_percent_oxide=dict(q.wt_percent_oxide), reference_element=reference,
        element_status=status, element_rel_sigma={}, acquisition_scales={
            label: {"scale": 1.0, "rel_sigma": 0.0, "basis": "reference", "linked": True, "path": [label]}},
        ratio_status=ratios, ratio_value=rval, ratio_rel_sigma={},
        physics={"requested_mode": "matrix_corrected"},     # overwritten by the caller with full detail
        converged=bool(info.get("converged", True)), n_acquisitions=1, reference_acquisition=label,
        provenance=prov, diagnostics=list(getattr(q, "diagnostics", []) or []))


_AWG = {}


def _AW(sym):
    return _AWG.get(sym, 1.0)


def quantify_joint(observations, elements, *, reference, rules: CompositionRules):
    """Infer one shared composition from N acquisitions. See the module docstring."""
    if _import_xraylib() is None:  # pragma: no cover
        raise AnalysisDependencyError("xraylib is required for joint quantification.")
    xl = _import_xraylib()
    if not observations:
        raise PayloadValidationError("quantify_joint needs at least one acquisition.")
    cations = [e for e in elements if e.symbol != "O"]
    by_sym = {e.symbol: e for e in cations}
    o_ref = [e for e in elements if e.symbol == "O"]
    global _AWG
    _AWG = {e.symbol: e.atomic_weight for e in elements}
    secondary = bool(getattr(rules, "secondary_fluorescence", False))
    if secondary:
        _validate_secondary_domain(rules, cations)          # explicit reject of unsupported combos

    # N=1 -> delegate to the single-energy corrected path for EXACT equivalence
    if len(observations) == 1:
        obs = observations[0]
        q, _k, info = quantify_matrix_corrected(obs.peaks, elements, excitation_kev=obs.excitation_kev,
                                                reference=reference, rules=rules)
        res = _as_joint_result(q, info, reference, obs.label or "acq0")
        res.physics = {"requested_mode": "matrix_corrected", "secondary_requested": secondary,
                       "secondary_applied": (info.get("secondary_fluorescence", {}) or {}).get("applied", False)
                       if secondary else False, "fluorescence_order": 2 if secondary else 0}
        return res

    labels = [obs.label or f"acq{i}" for i, obs in enumerate(observations)]
    ref_idx = _choose_reference_acquisition(observations)
    ref_label = labels[ref_idx]
    det = [_detected(obs.peaks) for obs in observations]
    if not det[ref_idx]:
        raise PayloadValidationError(
            f"the reference acquisition {ref_label!r} detected no cation; cannot anchor joint inference.")

    def compose(x_by_sym):
        syms = [s for s in x_by_sym if s in by_sym and x_by_sym[s] is not None]
        ref_sym = reference if reference in syms else (syms[0] if syms else None)
        if ref_sym is None:
            raise PayloadValidationError("joint inference found no usable cation to quantify.")
        qels = [by_sym[s] for s in syms] + list(o_ref)
        peaks = PeakMeasurementSet(measurements=tuple(
            PeakMeasurement(s, by_sym[s].line_energy_kev, float(max(x_by_sym[s], 0.0)),
                            float(max(x_by_sym[s], 0.0)), 0.0, 1, True) for s in syms))
        return quantify(peaks, _identity_kfactors(syms, ref_sym), qels)

    # seed matrix from the reference acquisition alone
    q = compose({s: det[ref_idx][s].net for s in det[ref_idx]})
    applied_secondary = False
    delta = float("inf")
    scales, elem_status, elem_rel, combined = {}, {}, {}, {}
    for _it in range(rules.iterations):
        mf = _mass_fractions_by_z(q.wt_percent_oxide, elements, xl)
        # effective sensitivities per acquisition (+ secondary enhancement, SAME physics as 1-energy)
        S, enh_status = [], []
        for j, obs in enumerate(observations):
            cj = [by_sym[s] for s in det[j] if s in by_sym]
            if not cj:
                S.append({})
                enh_status.append({})
                continue
            refj = reference if reference in {e.symbol for e in cj} else cj[0].symbol
            s_eff = dict(effective_k_factors(cj, excitation_kev=obs.excitation_kev, reference=refj,
                                             mass_fractions_by_z=mf, rules=rules).sensitivities)
            est = {}
            if secondary:
                fac, st = _secondary_enhancement(mf, obs.excitation_kev, rules, cj, xl)
                if "unavailable" not in st.values():
                    s_eff = {s: s_eff[s] * (fac.get(s) or 1.0) for s in s_eff}
                    applied_secondary = True
                est = st
            S.append(s_eff)
            enh_status.append(est)
        # reference-scale line estimates x[j][i] = net/S with relative variance from net_sigma
        xraw = []
        for j in range(len(observations)):
            xj = {}
            for s, m in det[j].items():
                if s in by_sym and S[j].get(s, 0) > 0:
                    x = m.net / S[j][s]
                    rel = ((m.net_sigma or 0.0) / m.net) if (m.net_sigma and m.net > 0) else None
                    xj[s] = {"x": x, "rel": rel}
            xraw.append(xj)

        scales = _link_scales(observations, labels, ref_idx, xraw)
        combined, elem_status, elem_rel, _conflicts = _combine(by_sym, xraw, scales, labels,
                                                               rules, observations, S)
        q_new = compose(combined) if combined else q
        prev, cur = dict(q.wt_percent_element), dict(q_new.wt_percent_element)
        delta = max((abs(cur.get(s, 0.0) - prev.get(s, 0.0)) for s in set(prev) | set(cur)),
                    default=0.0)
        q = q_new
        if delta <= rules.tol:
            break

    for e in cations:
        elem_status.setdefault(e.symbol, "not_detected")

    # ratios + propagated uncertainty + status
    wt = dict(q.wt_percent_element)
    mol = {s: wt[s] / _AW(s) for s in wt if wt.get(s, 0) > 0}
    reportable = {"joint", "single_acquisition"}
    rstat, rval, rrel = {}, {}, {}
    for r in _RATIOS:
        a, b = r.split("/")
        sa, sb = elem_status.get(a), elem_status.get(b)
        if a in mol and mol.get(b, 0) > 0:
            rval[r] = mol[a] / mol[b]
            ra, rb = elem_rel.get(a), elem_rel.get(b)
            rrel[r] = (math.sqrt((ra or 0) ** 2 + (rb or 0) ** 2) if (ra is not None or rb is not None)
                       else None)
        else:
            rval[r] = None
        if sa in reportable and sb in reportable:
            rstat[r] = "determined"
        elif "conflicted" in (sa, sb):
            rstat[r] = f"not_reportable (conflicted: {a if sa=='conflicted' else b})"
        elif "identifiable_not_reportable" in (sa, sb):
            rstat[r] = "identifiable_not_reportable"
        else:
            bad = [s for s, st in ((a, sa), (b, sb)) if st not in reportable]
            rstat[r] = f"indeterminate ({', '.join(f'{s}:{elem_status.get(s)}' for s in bad)})"

    diagnostics = _diagnostics(scales, elem_status)
    physics = {"requested_mode": "matrix_corrected", "secondary_requested": secondary,
               "secondary_applied": applied_secondary,
               "fluorescence_order": 2 if applied_secondary else 0,
               "sensitivity_model": "effective_k_factors (production x detector x matrix"
               + (" x secondary" if applied_secondary else "") + "), iterated — matched to single-energy"}
    prov = AnalysisProvenance(
        tool="quant", backend="joint_multienergy",
        params={"model": "I[j,i]=a[j] C[i] S[j,i]; graph-linked scale; inverse-variance combination; "
                "matrix iterated; uncertainty propagated from lines and scale",
                "n_acquisitions": len(observations), "reference_acquisition": ref_label,
                "excitations_kev": [obs.excitation_kev for obs in observations],
                "acquisition_scales": scales, "element_status": elem_status,
                "element_rel_sigma": elem_rel, "ratio_status": rstat, "ratio_rel_sigma": rrel,
                "physics": physics, "converged": bool(delta <= rules.tol)})
    return JointQuantResult(
        wt_percent_element=wt, wt_percent_oxide=dict(q.wt_percent_oxide), reference_element=reference,
        element_status=elem_status, element_rel_sigma=elem_rel, acquisition_scales=scales,
        ratio_status=rstat, ratio_value=rval, ratio_rel_sigma=rrel, physics=physics,
        converged=bool(delta <= rules.tol), n_acquisitions=len(observations),
        reference_acquisition=ref_label, provenance=prov, diagnostics=diagnostics)


def _combine_log(values, rels):
    """Inverse-variance weighted mean in LOG space. Returns (point, rel_sigma, reduced_chi2) where
    point = exp(weighted mean of ln), rel_sigma is its 1-sigma relative uncertainty, and reduced_chi2
    measures how far the inputs scatter beyond their own uncertainty. All anchor/scale invariant:
    taking reciprocals negates the log residuals, leaving rel_sigma and reduced_chi2 unchanged."""
    lav, w = [], []
    for v, rel in zip(values, rels, strict=False):
        if v <= 0:
            continue
        lav.append(math.log(v))
        sig = rel if (rel and rel > 0) else 1e-6
        w.append(1.0 / sig ** 2)
    if not lav:
        return None, None, 0.0
    wsum = sum(w)
    mu = sum(x * wi for x, wi in zip(lav, w, strict=False)) / wsum
    rel_sigma = math.sqrt(1.0 / wsum)
    dof = max(len(lav) - 1, 1)
    red_chi2 = sum(wi * (x - mu) ** 2 for x, wi in zip(lav, w, strict=False)) / dof
    return math.exp(mu), rel_sigma, red_chi2


def _pair_scale(xj, xk):
    """Scale a[k]/a[j] from the lines shared (detected) by acquisitions j,k, combined in log space
    (anchor-invariant). Returns (scale, rel_sigma, n_shared, dispersion, reduced_chi2)."""
    shared = [s for s in xj if s in xk and xj[s]["x"] > 0 and xk[s]["x"] > 0]
    if not shared:
        return None
    a = [xk[s]["x"] / xj[s]["x"] for s in shared]
    rels = [math.sqrt((xj[s]["rel"] or 0) ** 2 + (xk[s]["rel"] or 0) ** 2) for s in shared]
    scale, rel_sigma, red_chi2 = _combine_log(a, rels)
    disp = (max(a) / min(a) - 1.0) if len(a) > 1 and min(a) > 0 else 0.0
    return scale, rel_sigma, len(shared), disp, red_chi2


def _edge(observations, xraw, j, k):
    """Scale a[k]/a[j] linking acquisitions j,k, as a dict, or None. A known-response edge (both
    declare a response) uses r_k/r_j and is anchor-stable; a shared-line overlap edge is combined in
    log space. When BOTH are available the measured exposure is used (with its uncertainty) and the
    overlap-inferred scale is retained and cross-checked (flagged if they disagree significantly)."""
    oj, ok = observations[j], observations[k]
    overlap = _pair_scale(xraw[j], xraw[k])              # (scale, rel, n, disp, redchi2) or None
    if oj.relative_response is not None and ok.relative_response is not None and oj.relative_response > 0:
        scale = ok.relative_response / oj.relative_response
        rel = math.sqrt((oj.relative_response_rel_sigma or 0) ** 2 + (ok.relative_response_rel_sigma or 0) ** 2)
        edge = {"scale": scale, "rel_sigma": rel, "basis": "known_response", "disp": 0.0,
                "n_shared": 0, "red_chi2": 0.0}
        if overlap is not None:                          # cross-check measured exposure vs overlap
            o_scale, o_rel, o_n, o_disp, _rc = overlap
            edge["overlap_scale"] = o_scale
            edge["overlap_rel_sigma"] = o_rel
            d = abs(math.log(o_scale / scale)) if (o_scale > 0 and scale > 0) else 0.0
            sig = math.sqrt(rel ** 2 + (o_rel or 0) ** 2) or 1e-6
            edge["known_vs_overlap_sigma"] = round(d / sig, 2)
            if d > _CONFLICT_Z * sig and d > _CONFLICT_FLOOR:
                edge["response_cross_check"] = "disagree"
        return edge
    if overlap is None:
        return None
    o_scale, o_rel, o_n, o_disp, o_rc = overlap
    return {"scale": o_scale, "rel_sigma": o_rel or 0.0, "basis": "overlap", "disp": o_disp or 0.0,
            "n_shared": o_n, "red_chi2": o_rc}


def _link_scales(observations, labels, ref_idx, xraw):
    """Link each acquisition to the reference scale, propagating transitively over the link graph
    (BFS). Edges: a known-response pair (anchor-stable r_k/r_j) or a shared-line overlap. The
    reference is a gauge (a_ref=1); results depend on scale RATIOS, which are anchor-independent."""
    n = len(observations)
    ref_label = labels[ref_idx]
    scales = {ref_label: {"scale": 1.0, "rel_sigma": 0.0, "basis": "reference", "linked": True,
                          "path": [ref_label]}}
    frontier = deque([ref_idx])
    linked_idx = {ref_idx}
    conflicts = {}
    while frontier:
        j = frontier.popleft()
        for k in range(n):
            if k in linked_idx or k == j:
                continue
            e = _edge(observations, xraw, j, k)
            if e is None:
                continue
            a_k = scales[labels[j]]["scale"] * e["scale"]
            rel_tot = math.sqrt(scales[labels[j]]["rel_sigma"] ** 2 + e["rel_sigma"] ** 2)
            entry = {"scale": float(a_k), "rel_sigma": float(rel_tot),
                     "basis": e["basis"] if j == ref_idx else f"{e['basis']}_chain",
                     "linked": True, "path": scales[labels[j]]["path"] + [labels[k]],
                     "linked_via": labels[j]}
            if e["basis"] == "overlap":
                entry["n_shared_lines"] = e["n_shared"]
                entry["scale_dispersion"] = round(e["disp"], 4)
                entry["scale_reduced_chi2"] = round(e["red_chi2"], 3)
                # conflict: anchor-invariant reduced chi-square significant AND spread material
                if e["red_chi2"] > _CONFLICT_Z ** 2 and e["disp"] > _CONFLICT_FLOOR:
                    conflicts[labels[k]] = e["disp"]
            if e.get("response_cross_check") == "disagree":
                entry["response_cross_check"] = "disagree"
                entry["known_vs_overlap_sigma"] = e.get("known_vs_overlap_sigma")
                conflicts[labels[k]] = e.get("disp", 0.0)
            scales[labels[k]] = entry
            linked_idx.add(k)
            frontier.append(k)
    for j in range(n):
        scales.setdefault(labels[j], {"scale": None, "rel_sigma": None, "basis": "unlinked",
                                      "linked": False, "path": None})
    for lab, d in conflicts.items():
        scales[lab]["conflict_dispersion"] = round(d, 4)
    return scales


def _combine(by_sym, xraw, scales, labels, rules, observations, S):
    """Combine per element over linked acquisitions; propagate line + scale uncertainty; set status
    (joint/single/cross_indeterminate/conflicted/identifiable_not_reportable)."""
    z = float(getattr(rules, "detection_z", 3.0))
    combined, status, rel_out = {}, {}, {}
    for s in by_sym:
        contribs, seen_unlinked, conflicted_link = [], False, False
        for j in range(len(observations)):
            if s not in xraw[j]:
                continue
            sc = scales[labels[j]]
            if not sc["linked"] or not sc["scale"]:
                seen_unlinked = True
                continue
            if sc.get("conflict_dispersion") or sc.get("response_cross_check") == "disagree":
                conflicted_link = True
            xref = xraw[j][s]["x"] / sc["scale"]
            rel = math.sqrt((xraw[j][s]["rel"] or 0) ** 2 + (sc["rel_sigma"] or 0) ** 2)
            contribs.append((xref, rel))
        if contribs:
            n_acq = len(contribs)
            # anchor-invariant log-space combination + reduced chi-square (same test as the scale link)
            xhat, rel_formal, red_chi2 = _combine_log([x for x, _r in contribs],
                                                      [r for _x, r in contribs])
            if xhat is None:
                continue
            combined[s] = xhat
            disp = (max(x for x, _r in contribs) / min(x for x, _r in contribs) - 1.0) \
                if n_acq > 1 and min(x for x, _r in contribs) > 0 else 0.0
            rel = rel_formal
            if rel is not None and n_acq > 1:
                rel = math.sqrt(rel ** 2 + disp ** 2)       # fold the disagreement into the uncertainty
            rel_out[s] = rel
            significant = (n_acq > 1 and red_chi2 > _CONFLICT_Z ** 2 and disp > _CONFLICT_FLOOR)
            if conflicted_link or significant:
                status[s] = "conflicted"
            elif xhat > 0 and rel is not None and rel > 0 and (1.0 / rel) < z:
                status[s] = "identifiable_not_reportable"   # combined evidence below the Currie level
            else:
                status[s] = "joint" if n_acq >= 2 else "single_acquisition"
        elif seen_unlinked:
            status[s] = "cross_indeterminate"
    return combined, status, rel_out, {}


def _diagnostics(scales, elem_status):
    diags = []
    for lab, sc in scales.items():
        if not sc["linked"]:
            diags.append(Diagnostic("warning", "acquisition_unlinked",
                         f"acquisition {lab!r} is not linked to the reference scale (no known response "
                         "and no overlap path); elements seen only there are cross-indeterminate."))
        elif sc.get("conflict_dispersion"):
            diags.append(Diagnostic("warning", "cross_energy_scale_inconsistent",
                         f"acquisition {lab!r} overlap lines disagree on the scale by "
                         f"{sc['conflict_dispersion']*100:.0f}% — conflicting evidence; dependent "
                         "elements are downgraded."))
    conflicted = sorted(s for s, st in elem_status.items() if st == "conflicted")
    if conflicted:
        diags.append(Diagnostic("warning", "joint_element_conflicted",
                     f"elements {conflicted} have conflicting cross-acquisition evidence and are not "
                     "reportable."))
    weak = sorted(s for s, st in elem_status.items() if st == "identifiable_not_reportable")
    if weak:
        diags.append(Diagnostic("info", "joint_identifiable_not_reportable",
                     f"elements {weak} are identifiable but their combined evidence is below the "
                     "reporting (Currie) level."))
    return diags


__all__ = ["AcquisitionObservation", "JointQuantResult", "quantify_joint"]
