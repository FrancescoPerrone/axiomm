"""Count-space detector-resolution calibration.

The constrained local fit uses a resolution model ``sigma(E) = sqrt(noise^2 + fano*eps*E)`` whose
``noise`` and ``fano`` are configuration. This module RECOVERS those two parameters from the
spectrum itself — from the observed widths of its own strong lines — using only count-space
evidence. It never looks at reference compositions or cation ratios, so it cannot be tuned to a
composition answer: it answers "what resolution does this spectrum actually show?", which is a
separate question from "which resolution minimises a composition error".

Method (numpy only, no non-linear solver): for each supplied line with enough significance, subtract
a local linear background and measure the peak's second-moment width within a wide window; that is
the observed ``sigma_obs``. A weighted linear regression of ``sigma_obs^2`` on ``E`` recovers
``fano*eps`` (slope) and ``noise^2`` (intercept). Per-line widths, the fit, uncertainties and the
provenance are returned so the calibration is auditable and its applicability visible.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np

from axiomm.analysis.errors import PayloadValidationError
from axiomm.analysis.models import AnalysisProvenance
from axiomm.analysis.peaks.energy import resolve_energy_axis
from axiomm.analysis.peaks.local_fit import _EPS_SI_KEV, LocalFitConfig


@dataclass
class ResolutionCalibration:
    """Recovered detector-resolution model with its supporting evidence."""

    noise_kev: float
    fano: float
    eps_kev: float
    n_lines_used: int
    per_line: list              # [{label, energy_kev, sigma_obs_kev, snr, used}]
    noise_kev_sigma: float | None = None   # 1-sigma on the recovered noise (None if under-determined)
    fano_sigma: float | None = None
    provenance: AnalysisProvenance | None = None
    diagnostics: list = field(default_factory=list)

    def to_config(self, **overrides) -> LocalFitConfig:
        """A LocalFitConfig using the recovered resolution (other fields overridable)."""
        base = {"noise_kev": self.noise_kev, "fano": self.fano, "eps_kev": self.eps_kev}
        base.update(overrides)
        return LocalFitConfig(**base)


def calibrate_detector_resolution(spectrum, energy_axis, line_energies, *, window_sigma_guess=4.0,
                                  min_snr=8.0, eps_kev=_EPS_SI_KEV) -> ResolutionCalibration:
    """Recover ``(noise, fano)`` from the observed widths of strong lines (count-space only).

    ``line_energies`` maps label -> nominal line energy (keV). A line is used only if its
    background-subtracted peak has signal-to-noise >= ``min_snr``. At least two usable lines at
    distinct energies are required to separate ``noise`` from ``fano``; with fewer, a
    ``PayloadValidationError`` is raised (the data do not constrain the model).
    """
    spec = np.asarray(spectrum, dtype=float)
    if spec.ndim != 1:
        raise PayloadValidationError(f"spectrum must be 1-D; got shape {spec.shape}.")
    if not np.all(np.isfinite(spec)):
        raise PayloadValidationError("spectrum contains non-finite values.")
    energy = resolve_energy_axis(energy_axis, spec.size)
    e_lo, e_hi = float(energy[0]), float(energy[-1])

    # a rough width guess for the integration window (SDD-typical), so the window spans the peak
    def guess_sigma(e):
        return math.sqrt(0.05 ** 2 + 0.114 * eps_kev * max(e, 0.1))

    per_line, used_e, used_s2, used_w = [], [], [], []
    for label, raw_c in line_energies.items():
        c = float(raw_c)
        rec = {"label": label, "energy_kev": c, "sigma_obs_kev": None, "snr": None, "used": False}
        if c < e_lo or c > e_hi:
            per_line.append(rec)
            continue
        half = window_sigma_guess * guess_sigma(c)
        mask = (energy >= c - half) & (energy <= c + half)
        if int(mask.sum()) < 5:
            per_line.append(rec)
            continue
        x, y = energy[mask], spec[mask]
        # local linear background from the two window edges (robust, no peak contamination)
        edge = max(1, len(x) // 5)
        xe = np.concatenate([x[:edge], x[-edge:]])
        ye = np.concatenate([y[:edge], y[-edge:]])
        a, b = np.polyfit(xe, ye, 1)
        peak = y - (a * x + b)
        wsum = float(np.sum(np.maximum(peak, 0.0)))
        bg = float(np.sum(a * x + b))
        snr = wsum / math.sqrt(max(wsum + bg, 1.0))             # Poisson S/(sqrt(S+B))
        rec["snr"] = round(snr, 2)
        if wsum <= 0 or snr < min_snr:
            per_line.append(rec)
            continue
        wpos = np.maximum(peak, 0.0)
        ebar = float(np.sum(wpos * x) / np.sum(wpos))
        var = float(np.sum(wpos * (x - ebar) ** 2) / np.sum(wpos))
        sigma_obs = math.sqrt(max(var, 0.0))
        rec["sigma_obs_kev"] = round(sigma_obs, 5)
        rec["used"] = True
        per_line.append(rec)
        used_e.append(c)
        used_s2.append(sigma_obs ** 2)
        used_w.append(snr ** 2)                                 # weight well-measured lines more
    # Require >= 2 lines at DISTINCT energies: two lines at the same energy leave the 2-parameter
    # model (noise, fano) rank-deficient, so reject it rather than return a min-norm artefact.
    n_distinct = len({round(e, 6) for e in used_e})
    if n_distinct < 2:
        raise PayloadValidationError(
            f"resolution calibration needs >= 2 lines with S/N >= {min_snr} at DISTINCT energies; "
            f"got {len(used_e)} line(s) at {n_distinct} distinct energy(ies). Supply stronger lines "
            "at different energies or lower min_snr.")

    # weighted linear regression sigma_obs^2 = noise^2 + (fano*eps) * E
    E = np.asarray(used_e)
    S2 = np.asarray(used_s2)
    W = np.asarray(used_w)
    A = np.column_stack([np.ones_like(E), E])
    # guard against an ill-conditioned design (near-degenerate energy span)
    span = float(E.max() - E.min())
    if span <= 1e-3:
        raise PayloadValidationError(
            f"resolution calibration energy span {span:.4g} keV is too small to separate noise from "
            "fano; supply lines spread across the spectrum.")
    WA = A * W[:, None]
    cov = np.linalg.pinv(A.T @ WA)
    coef = cov @ (WA.T @ S2)
    intercept, slope = float(coef[0]), float(coef[1])
    noise2 = max(intercept, 0.0)
    fano = max(slope / eps_kev, 1e-6)
    # parameter uncertainties from the weighted-fit covariance (propagated to noise, fano)
    var_int, var_slope = float(cov[0, 0]), float(cov[1, 1])
    noise_kev = math.sqrt(noise2)
    noise_sigma = (0.5 * math.sqrt(var_int) / noise_kev) if noise_kev > 0 else None
    fano_sigma = math.sqrt(var_slope) / eps_kev
    prov = AnalysisProvenance(
        tool="peaks", backend="resolution_calibration",
        params={"model": "sigma(E)^2 = noise^2 + fano*eps*E (weighted regression on observed "
                "second-moment widths)", "eps_kev": eps_kev, "min_snr": min_snr,
                "n_lines_used": len(used_e), "n_distinct_energies": n_distinct,
                "energy_span_keV": span, "recovered_noise_kev": noise_kev, "recovered_fano": fano,
                "uncertainty_note": "noise_kev_sigma / fano_sigma are the formal 1-sigma from the "
                "weighted regression covariance; with few lines over a narrow energy span they can be "
                "large (the two parameters are then weakly separated) — read them as the fit's own "
                "confidence, not an independent transfer error.",
                "basis": "count-space peak widths only; reference composition NOT used"})
    return ResolutionCalibration(
        noise_kev=noise_kev, fano=fano, eps_kev=eps_kev, n_lines_used=len(used_e),
        per_line=per_line, noise_kev_sigma=noise_sigma, fano_sigma=fano_sigma, provenance=prov)


__all__ = ["ResolutionCalibration", "calibrate_detector_resolution"]
