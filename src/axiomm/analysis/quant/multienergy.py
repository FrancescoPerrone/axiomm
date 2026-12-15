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
from dataclasses import dataclass, field

import numpy as np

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

#: The default molar cation ratios reported when a caller does not pass ``ratios`` to
#: :func:`quantify_joint`. Kept for backward compatibility (the historical seven); callers who want a
#: different set pass their own list and the RM1 benchmark now declares these seven explicitly.
_RATIOS = ["Ca/Fe", "Ca/Ti", "Fe/Si", "K/Ca", "Ti/Fe", "Ca/Si", "K/Si"]


def _resolve_ratios(ratios, xl):
    """Validate and normalise a requested ratio list. ``None`` -> the default seven. Each entry must
    be a string ``'A/B'`` naming two REAL element symbols (an element absent from the sample is kept
    and simply reported as unavailable; a symbol xraylib does not recognise is a typo and rejected).
    Whitespace is stripped and duplicates are dropped, preserving order."""
    if ratios is None:
        return list(_RATIOS)
    if isinstance(ratios, str) or not hasattr(ratios, "__iter__"):
        raise PayloadValidationError(
            f"ratios must be a sequence of 'A/B' strings or None; got {ratios!r}.")
    out: list[str] = []
    for r in ratios:
        if not isinstance(r, str) or r.count("/") != 1:
            raise PayloadValidationError(
                f"each ratio must be a string 'A/B' with exactly one '/'; got {r!r}.")
        a, b = (part.strip() for part in r.split("/"))
        if not a or not b:
            raise PayloadValidationError(f"ratio {r!r} must name two elements as 'A/B'.")
        for sym in (a, b):
            try:
                z = xl.SymbolToAtomicNumber(sym)
            except (ValueError, RuntimeError):
                z = 0                                         # xraylib rejects unknown symbols
            if z <= 0:
                raise PayloadValidationError(
                    f"ratio {r!r} names an unknown element symbol {sym!r}.")
        norm = f"{a}/{b}"
        if norm not in out:
            out.append(norm)
    if not out:
        raise PayloadValidationError("ratios must contain at least one 'A/B' ratio.")
    return out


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
    ratio_source: dict          # "Ca/Fe" -> acquisition label a within-acq fallback took it from (else absent)
    physics: dict               # requested vs applied (mode, secondary order, ...)
    converged: bool
    n_acquisitions: int
    reference_acquisition: str
    #: Acquisition label -> its excitation energy (keV). Records which acquisitions and energies the
    #: joint inference used, so the saved result is self-identifying (survives save/load).
    acquisition_energies: dict = field(default_factory=dict)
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


def _as_joint_result(q, info, reference, label, ratios=_RATIOS, *, rel_sigma_per_ratio=False):
    """Wrap a single-energy (QuantResult, info) as a JointQuantResult (N=1 equivalence). ``ratios`` is
    the resolved list to report (value + status each). The single-energy path carries no ratio
    covariance: when ``rel_sigma_per_ratio`` is False (``ratios`` omitted) the result keeps the base
    commit's EMPTY ``ratio_rel_sigma`` for backward compatibility; when True (``ratios`` explicitly
    requested) every requested ratio gets an entry, ``None`` where the uncertainty is unavailable."""
    cc = (q.provenance.params.get("composition_correction", {}) if q.provenance else {})
    wt = dict(q.wt_percent_element)
    status = {s: "single_acquisition" for s in wt}
    for x in cc.get("excluded_not_detected", []):
        status[x["symbol"]] = "not_detected"
    rstat, rval = {}, {}
    mol = {s: wt[s] / _AW(s) for s in wt if wt.get(s, 0) > 0}
    for r in ratios:
        a, b = r.split("/")
        v = (mol[a] / mol[b]) if a in mol and mol.get(b, 0) > 0 else None
        rval[r] = v
        rstat[r] = "determined" if v is not None else "indeterminate (not detected)"
    rrel = {r: None for r in ratios} if rel_sigma_per_ratio else {}   # legacy shape when omitted
    prov = AnalysisProvenance(tool="quant", backend="joint_multienergy",
                              params={"n_acquisitions": 1, "reduces_to": "single_energy_corrected",
                                      "composition_correction": cc})
    return JointQuantResult(
        wt_percent_element=wt, wt_percent_oxide=dict(q.wt_percent_oxide), reference_element=reference,
        element_status=status, element_rel_sigma={}, acquisition_scales={
            label: {"scale": 1.0, "rel_sigma": 0.0, "basis": "reference", "linked": True, "path": [label]}},
        ratio_status=rstat, ratio_value=rval, ratio_rel_sigma=rrel, ratio_source={},
        physics={"requested_mode": "matrix_corrected"},     # overwritten by the caller with full detail
        converged=bool(info.get("converged", True)), n_acquisitions=1, reference_acquisition=label,
        provenance=prov, diagnostics=list(getattr(q, "diagnostics", []) or []))


_AWG = {}


def _AW(sym):
    return _AWG.get(sym, 1.0)


def link_adjacency(present, has_response):
    """Undirected acquisition link graph, shared by the joint solver and the readiness preflight.

    Acquisition ``j`` and ``k`` are linked when they share a *present* line (an overlap) OR both
    declare a response. ``present`` is a sequence of sets (per-acquisition linking lines — detected
    cations in the solver, detected+eligible lines in the preflight); ``has_response`` a sequence of
    bools. Returns ``{j: {neighbour indices}}``. One definition keeps the connectivity rule identical
    on both sides, so readiness cannot claim a link the solver would not propagate scale along.
    """
    n = len(present)
    adj = {j: set() for j in range(n)}
    for j in range(n):
        for k in range(n):
            if j != k and (present[j] & present[k] or (has_response[j] and has_response[k])):
                adj[j].add(k)
    return adj


def reachable_component(adj, root):
    """The connected component containing ``root``, plus the ``parent`` map (the link path)."""
    comp, frontier, parent = {root}, [root], {}
    while frontier:
        cur = frontier.pop()
        for k in adj[cur]:
            if k not in comp:
                comp.add(k)
                parent[k] = cur
                frontier.append(k)
    return comp, parent


def link_components(adj):
    """All connected components of ``adj`` as frozensets, each listed once (ordered by least member).

    Transitivity is inherent: a chain j–m–k puts j, m and k in one component even if j and k do not
    link directly.
    """
    seen: set = set()
    comps: list = []
    for start in sorted(adj):
        if start in seen:
            continue
        comp, _ = reachable_component(adj, start)
        seen |= comp
        comps.append(frozenset(comp))
    return comps


def _solve_joint_log(by_sym, xraw, observations, ref_idx, labels, reference, rules):
    """Shared-response weighted least-squares in LOG space.

    Unknowns are ln C[i] (per detected cation) and ln a[j] (per acquisition, with the reference's gauge
    fixed to 0). Each detected line gives ``ln x[j,i] = ln a[j] + ln C[i]``; each acquisition with a
    declared response contributes ONE independent reading ``ln a[j] - g = ln(r_j)`` against a shared
    nuisance offset ``g`` (so N independent monitor readings carry N pieces of information, not N(N-1)/2
    redundant pairwise differences). Solving gives ln C and its full
    covariance, so element RATIOS and their uncertainties are GAUGE-INVARIANT (a change of reference
    shifts every ln by a constant that cancels in differences) and a shared response cancels in a
    same-acquisition ratio. Only the reference's connected component is identifiable; elements seen
    only outside it are cross-indeterminate. Returns a dict with the composition, ratios + covariance
    uncertainties, per-acquisition scales (measured and overlap-inferred), status and diagnostics.
    """
    z = float(getattr(rules, "detection_z", 3.0))
    n_acq = len(observations)
    present = [set(xraw[j]) & set(by_sym) for j in range(n_acq)]
    # connectivity: acquisitions linked by a shared element OR a declared-response pair (same rule the
    # readiness preflight reuses, via link_adjacency / reachable_component).
    adj = link_adjacency(present, [bool(obs.relative_response) for obs in observations])
    comp, parent = reachable_component(adj, ref_idx)
    comp_acqs = sorted(comp)
    comp_cats = sorted({s for j in comp_acqs for s in present[j]})
    outside = sorted({s for j in range(n_acq) if j not in comp for s in present[j]} - set(comp_cats))

    cidx = {s: i for i, s in enumerate(comp_cats)}
    free = [j for j in comp_acqs if j != ref_idx]
    aidx = {j: len(comp_cats) + m for m, j in enumerate(free)}
    ncol = len(comp_cats) + len(free)
    # Monitor readings are INDEPENDENT per-acquisition measurements of the response on a common external
    # scale, so each contributes its information ONCE: we add a single shared nuisance offset `g` (the
    # unknown monitor-to-scale constant) and enter each declared reading as one observation
    # ``ln a[j] - g = ln(r_j)``. (Encoding them instead as all-pairs differences ``ln a_j - ln a_k`` was
    # cyclically redundant and spuriously shrank the scale covariance for N >= 3 — e.g. B/A from 14.14%
    # to 11.55% with three independent 10% readings.)
    resp_acqs = [j for j in comp_acqs if observations[j].relative_response]
    gidx = ncol if resp_acqs else None
    if gidx is not None:
        ncol += 1
    rows, ys, ws, obs_tag = [], [], [], []
    for j in comp_acqs:
        for s in present[j]:
            x = xraw[j][s]["x"]
            rel = xraw[j][s]["rel"] or 1e-6
            if x <= 0:
                continue
            r = [0.0] * ncol
            r[cidx[s]] = 1.0
            if j != ref_idx:
                r[aidx[j]] = 1.0
            rows.append(r)
            ys.append(math.log(x))
            ws.append(1.0 / rel ** 2)
            obs_tag.append(("line", j, s))
    for j in resp_acqs:
        rj = observations[j].relative_response
        srj = observations[j].relative_response_rel_sigma or 0.0
        r = [0.0] * ncol
        if j != ref_idx:
            r[aidx[j]] = 1.0
        r[gidx] = -1.0
        rows.append(r)
        ys.append(math.log(rj))
        ws.append(1.0 / (srj ** 2 or 1e-12))
        obs_tag.append(("response", j, j))
    A = np.asarray(rows, float)
    y = np.asarray(ys, float)
    w = np.asarray(ws, float)
    M = A.T @ (A * w[:, None])
    cov = np.linalg.pinv(M)
    u = cov @ (A.T @ (w * y))
    resid = A @ u - y
    dof = max(len(y) - ncol, 1)
    red_chi2 = float(np.sum(w * resid ** 2) / dof)

    lnC = {s: float(u[cidx[s]]) for s in comp_cats}
    combined = {s: math.exp(lnC[s]) for s in comp_cats}

    # A relative scale a_k/a_j is DISPUTED when two INDEPENDENT estimates of it disagree: the MONITOR
    # ratio r_k/r_j (both acquisitions declare a response) and the OVERLAP ratio from the lines j and k
    # share. We test every such PAIR in the component, not only pairs touching the reference, so the
    # verdict is a property of the j-k relationship and does NOT depend on which acquisition is the gauge
    # (previously only ref-incident pairs were tested, so a B-C dispute vanished once A was the anchor
    # and a cross ratio across it flipped from withheld to determined). Both acquisitions of a disputed
    # pair are flagged; the disagreement is a scale property (flagged separately), not an element
    # conflict, so it must not be re-counted as one, and the caller withholds any cross-energy ratio that
    # must cross a disputed link. Within-acquisition ratios, whose scale cancels, are unaffected.
    disputed = set()
    disputed_pairs = set()
    dispute_sigma = {}
    for a_i in range(len(comp_acqs)):
        for b_i in range(a_i + 1, len(comp_acqs)):
            j, k = comp_acqs[a_i], comp_acqs[b_i]
            rj, rk = observations[j].relative_response, observations[k].relative_response
            if not (rj and rk):
                continue
            ov = _pair_scale(xraw[j], xraw[k])                  # overlap estimate of a_k/a_j
            if ov is None:
                continue
            meas = rk / rj                                      # monitor estimate of a_k/a_j
            meas_rel = math.sqrt((observations[j].relative_response_rel_sigma or 0) ** 2
                                 + (observations[k].relative_response_rel_sigma or 0) ** 2)
            d = abs(math.log(ov[0] / meas)) if (ov[0] > 0 and meas > 0) else 0.0
            sig = math.sqrt(meas_rel ** 2 + (ov[1] or 0) ** 2) or 1e-6
            if d > _CONFLICT_Z * sig and d > _CONFLICT_FLOOR:
                disputed.add(j)
                disputed.add(k)
                disputed_pairs.add((j, k))
                dispute_sigma[j] = max(dispute_sigma.get(j, 0.0), d / sig)
                dispute_sigma[k] = max(dispute_sigma.get(k, 0.0), d / sig)

    # per-element conflict: standardized residuals of an element's line observations (anchor-invariant)
    elem_resid = {s: [] for s in comp_cats}
    for (kind, _j, s), rr, wi in zip(obs_tag, resid, w, strict=False):
        if kind == "line":
            elem_resid[s].append(rr * math.sqrt(wi))
    n_in = {s: sum(1 for j in comp_acqs if s in present[j]) for s in comp_cats}
    conflicted = set()
    for s in comp_cats:
        rs = elem_resid[s]
        if n_in[s] >= 2 and rs and not any(s in present[j] and s in present[k] for (j, k) in disputed_pairs):
            # a conflict needs a standardized residual beyond z AND a material spread of the element's
            # per-acquisition estimates on the common scale (both anchor-invariant); a disagreement
            # attributable to a disputed scale (above) is excluded.
            std = max(abs(r) for r in rs)
            lines_x = [xraw[j][s]["x"] / (math.exp(u[aidx[j]]) if j != ref_idx else 1.0)
                       for j in comp_acqs if s in present[j] and xraw[j][s]["x"] > 0]
            rel_spread = (max(lines_x) / min(lines_x) - 1.0) if len(lines_x) > 1 and min(lines_x) > 0 else 0.0
            if std > z and rel_spread > _CONFLICT_FLOOR:
                conflicted.add(s)

    # reference element for ratio gauge (prefer the requested reference)
    ref_sym = reference if reference in cidx else (comp_cats[0] if comp_cats else None)

    def ratio_rel(a, b):
        ia, ib = cidx[a], cidx[b]
        var = cov[ia, ia] + cov[ib, ib] - 2 * cov[ia, ib]
        return math.sqrt(max(var, 0.0))

    # element status
    status = {}
    for s in comp_cats:
        if s in conflicted:
            status[s] = "conflicted"
        elif ref_sym is not None and s != ref_sym:
            rel = ratio_rel(s, ref_sym)
            status[s] = ("identifiable_not_reportable" if (rel > 0 and 1.0 / rel < z)
                         else ("joint" if n_in[s] >= 2 else "single_acquisition"))
        else:
            status[s] = "joint" if n_in[s] >= 2 else "single_acquisition"
    for s in outside:
        status[s] = "cross_indeterminate"

    # per-acquisition scales: combined (from the fit), plus measured and overlap-inferred for exposure
    ref_resp = observations[ref_idx].relative_response
    scales = {}
    for j in comp_acqs:
        lab = labels[j]
        scale = 1.0 if j == ref_idx else math.exp(u[aidx[j]])
        rel = 0.0 if j == ref_idx else math.sqrt(max(cov[aidx[j], aidx[j]], 0.0))
        entry = {"scale": float(scale), "rel_sigma": float(rel), "linked": True,
                 "basis": "reference" if j == ref_idx else None}
        meas = None
        if observations[j].relative_response and ref_resp:
            meas = observations[j].relative_response / ref_resp
            entry["measured_response"] = float(meas)
            entry["measured_response_rel_sigma"] = float(math.sqrt(
                (observations[j].relative_response_rel_sigma or 0) ** 2
                + (observations[ref_idx].relative_response_rel_sigma or 0) ** 2))
        ov = _pair_scale(xraw[ref_idx], xraw[j]) if j != ref_idx else None
        if ov is not None:
            entry["overlap_response"] = float(ov[0])
            entry["overlap_response_rel_sigma"] = float(ov[1] or 0.0)
        if j != ref_idx:
            entry["linked_via"] = labels[parent.get(j, ref_idx)]   # the node this one links through
            if meas is not None:
                entry["basis"] = "known_response"
                if ov is not None:
                    d = abs(math.log(ov[0] / meas))
                    sig = math.sqrt(entry.get("measured_response_rel_sigma", 0) ** 2
                                    + (ov[1] or 0) ** 2) or 1e-6
                    entry["known_vs_overlap_sigma"] = round(d / sig, 2)
            elif j in adj[ref_idx]:
                entry["basis"] = "overlap"
            else:
                entry["basis"] = "overlap_chain"
            if j in disputed:                       # the dispute may be with ANY partner, not just the ref
                entry["response_cross_check"] = "disagree"
                entry.setdefault("known_vs_overlap_sigma", round(dispute_sigma.get(j, 0.0), 2))
        scales[lab] = entry
    for j in range(n_acq):
        scales.setdefault(labels[j], {"scale": None, "rel_sigma": None, "basis": "unlinked",
                                      "linked": False})
    return {"combined": combined, "element_status": status, "acq_scales": scales,
            "cidx": cidx, "cov": cov, "lnC": lnC, "ref_sym": ref_sym, "red_chi2": red_chi2,
            "ratio_rel": ratio_rel, "conflicted": conflicted, "outside": outside,
            "disputed": {labels[j] for j in disputed}}


def quantify_joint(observations, elements, *, reference, rules: CompositionRules, ratios=None):
    """Infer one shared composition from N acquisitions. See the module docstring.

    ``ratios`` selects which molar cation ratios to report, as a sequence of ``'A/B'`` strings
    (e.g. ``["Fe/Si", "Mn/Fe"]``). ``None`` (the default) reports the historical seven in
    :data:`_RATIOS`, so existing callers are unaffected. Each requested ratio is returned with a
    value, an uncertainty and a status from the SAME evidence checks used for the defaults; a ratio
    the evidence cannot support (an element not detected, or a disputed cross-energy scale) is kept
    visible with its reason, never dropped."""
    if _import_xraylib() is None:  # pragma: no cover
        raise AnalysisDependencyError("xraylib is required for joint quantification.")
    xl = _import_xraylib()
    if not observations:
        raise PayloadValidationError("quantify_joint needs at least one acquisition.")
    requested = _resolve_ratios(ratios, xl)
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
        res = _as_joint_result(q, info, reference, obs.label or "acq0", ratios=requested,
                               rel_sigma_per_ratio=ratios is not None)
        res.acquisition_energies = {(obs.label or "acq0"): obs.excitation_kev}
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
    sol = None
    for _it in range(rules.iterations):
        mf = _mass_fractions_by_z(q.wt_percent_oxide, elements, xl)
        # effective sensitivities per acquisition (+ secondary enhancement, SAME physics as 1-energy)
        S = []
        for j, obs in enumerate(observations):
            cj = [by_sym[s] for s in det[j] if s in by_sym]
            if not cj:
                S.append({})
                continue
            refj = reference if reference in {e.symbol for e in cj} else cj[0].symbol
            s_eff = dict(effective_k_factors(cj, excitation_kev=obs.excitation_kev, reference=refj,
                                             mass_fractions_by_z=mf, rules=rules).sensitivities)
            if secondary:
                fac, st = _secondary_enhancement(mf, obs.excitation_kev, rules, cj, xl)
                if "unavailable" not in st.values():
                    s_eff = {s: s_eff[s] * (fac.get(s) or 1.0) for s in s_eff}
                    applied_secondary = True
            S.append(s_eff)
        # per-acquisition line estimates x[j][i] = net/S with relative uncertainty from net_sigma
        xraw = []
        for j in range(len(observations)):
            xj = {}
            for s, m in det[j].items():
                # a line the fit discarded (net <= 0) carries no usable intensity: it cannot place the
                # element on the shared scale and must not bridge two acquisitions, so it is dropped here
                # (keeping it out of connectivity, overlap and the WLS alike).
                if s in by_sym and S[j].get(s, 0) > 0 and m.net > 0:
                    rel = ((m.net_sigma or 0.0) / m.net) if (m.net_sigma and m.net > 0) else None
                    xj[s] = {"x": m.net / S[j][s], "rel": rel}
            xraw.append(xj)
        # shared-response log-WLS (anchor-invariant ratios + covariance)
        sol = _solve_joint_log(by_sym, xraw, observations, ref_idx, labels, reference, rules)
        q_new = compose(sol["combined"]) if sol["combined"] else q
        prev, cur = dict(q.wt_percent_element), dict(q_new.wt_percent_element)
        delta = max((abs(cur.get(s, 0.0) - prev.get(s, 0.0)) for s in set(prev) | set(cur)),
                    default=0.0)
        q = q_new
        if delta <= rules.tol:
            break

    elem_status = dict(sol["element_status"])
    for e in cations:
        elem_status.setdefault(e.symbol, "not_detected")
    scales = sol["acq_scales"]
    cidx, ref_sym, ratio_rel = sol["cidx"], sol["ref_sym"], sol["ratio_rel"]

    # ratios from the composed wt% (molar), with GAUGE-INVARIANT uncertainty from the fit covariance
    wt = dict(q.wt_percent_element)
    mol = {s: wt[s] / _AW(s) for s in wt if wt.get(s, 0) > 0}
    reportable = {"joint", "single_acquisition"}
    # when a cross-energy scale is DISPUTED, a ratio measurable WITHIN one acquisition (its scale
    # cancels) is still reportable and is taken scale-free from that acquisition's own lines, while a
    # ratio that must CROSS the disputed link is withheld. Acquisition membership is taken from the
    # final per-line estimates (x > 0 only — a discarded line does not count).
    disputed = sol.get("disputed", set())
    elem_acqs = {}
    for j in range(len(observations)):
        for s in xraw[j]:
            elem_acqs.setdefault(s, []).append(j)

    def _within_rel(j, a, b):
        return math.sqrt((xraw[j][a]["rel"] or 0.0) ** 2 + (xraw[j][b]["rel"] or 0.0) ** 2)

    rstat, rval, rrel, rsrc = {}, {}, {}, {}
    for r in requested:
        a, b = r.split("/")
        sa, sb = elem_status.get(a), elem_status.get(b)
        rval[r] = (mol[a] / mol[b]) if (a in mol and mol.get(b, 0) > 0) else None
        rrel[r] = ratio_rel(a, b) if (a in cidx and b in cidx) else None
        if disputed:
            within_js = [j for j in range(len(observations)) if a in xraw[j] and b in xraw[j]]
            if within_js:
                # scale-free within one acquisition. When the within-ratio is available in more than
                # one acquisition, the fallback must be REPRODUCIBLE — never input order (previously
                # ``within_js[0]``, so reversing the acquisitions flipped a determined ratio whenever
                # every candidate was itself in the disputed pair). Choose by an evidence rule: prefer
                # an acquisition whose cross-energy scale is NOT disputed, then the smallest combined
                # relative uncertainty (best-measured), with a deterministic excitation/label tiebreak.
                j = min(within_js, key=lambda jj: (labels[jj] in disputed, _within_rel(jj, a, b),
                                                   observations[jj].excitation_kev, labels[jj]))
                xa, xb = xraw[j][a]["x"], xraw[j][b]["x"]
                rval[r] = (xa / _AW(a)) / (xb / _AW(b)) if xb > 0 else None
                rrel[r] = _within_rel(j, a, b)
                rstat[r] = "determined" if rval[r] is not None else "indeterminate (not detected)"
                rsrc[r] = labels[j]                 # export the acquisition this scale-free ratio came from
                continue
            spanning = {labels[j] for j in elem_acqs.get(a, []) + elem_acqs.get(b, [])}
            if a in elem_acqs and b in elem_acqs and spanning & disputed:
                rstat[r] = "not_reportable (disputed cross-energy scale)"
                continue
        if sa in reportable and sb in reportable:
            rstat[r] = "determined"
        elif "conflicted" in (sa, sb):
            rstat[r] = f"not_reportable (conflicted: {a if sa=='conflicted' else b})"
        elif "identifiable_not_reportable" in (sa, sb):
            rstat[r] = "identifiable_not_reportable"
        else:
            bad = [s for s, st in ((a, sa), (b, sb)) if st not in reportable]
            rstat[r] = f"indeterminate ({', '.join(f'{s}:{elem_status.get(s)}' for s in bad)})"

    elem_rel = {s: (ratio_rel(s, ref_sym) if (s in cidx and ref_sym and s != ref_sym) else None)
                for s in elem_status}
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
                "ratio_source": rsrc, "physics": physics, "converged": bool(delta <= rules.tol)})
    return JointQuantResult(
        wt_percent_element=wt, wt_percent_oxide=dict(q.wt_percent_oxide), reference_element=reference,
        element_status=elem_status, element_rel_sigma=elem_rel, acquisition_scales=scales,
        ratio_status=rstat, ratio_value=rval, ratio_rel_sigma=rrel, ratio_source=rsrc, physics=physics,
        converged=bool(delta <= rules.tol), n_acquisitions=len(observations),
        reference_acquisition=ref_label,
        acquisition_energies={labels[i]: observations[i].excitation_kev
                              for i in range(len(observations))},
        provenance=prov, diagnostics=diagnostics)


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


def _diagnostics(scales, elem_status):
    diags = []
    for lab, sc in scales.items():
        if not sc["linked"]:
            diags.append(Diagnostic("warning", "acquisition_unlinked",
                         f"acquisition {lab!r} is not linked to the reference scale (no known response "
                         "and no overlap path); elements seen only there are cross-indeterminate."))
        elif sc.get("response_cross_check") == "disagree":
            diags.append(Diagnostic("warning", "cross_energy_scale_inconsistent",
                         f"acquisition {lab!r} measured response and overlap-inferred response disagree "
                         f"({sc.get('known_vs_overlap_sigma')} sigma) — conflicting scale evidence."))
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
