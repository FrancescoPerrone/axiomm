"""Constrained local-fit peak backend: fixed-centre, fixed-width Gaussian on a local
linear background.

Motivation. The net-intensity backend integrates a **fixed** energy window around each
line. Detector resolution grows with energy, so a fixed window captures a larger *fraction*
of a narrow low-energy line than of a wide high-energy line, biasing the ratio of lines at
different energies (e.g. Si Ka / Fe Ka). Against independent synthetic truth the fixed window
inflates Si/Fe by tens of percent; a constrained local fit removes that bias because it
recovers the **full** Gaussian area regardless of window width, while a local linear
background and a narrow fit window keep it robust to a sloping continuum and to neighbours.

This backend is opt-in. The default pipeline continues to use :class:`NetIntensityMeasurer`;
the matrix-corrected composition path selects this backend because the window-fraction bias
is a leading term in its residual error (it is a *semi-quantitative accuracy* path).

The Gaussian width is a detector-resolution model ``sigma(E) = sqrt(noise^2 + fano*eps*E)``
with ``eps`` the Si electron-hole pair energy (keV). Its parameters are configuration, not
baked constants.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from axiomm.analysis.errors import PayloadValidationError
from axiomm.analysis.models import AnalysisProvenance, Diagnostic
from axiomm.analysis.peaks.energy import resolve_energy_axis
from axiomm.analysis.peaks.models import PeakMeasurement, PeakMeasurementSet

_EPS_SI_KEV = 3.85e-3  # mean energy per electron-hole pair in Si (keV)


def _grade(net: float, net_sigma: float, z: float) -> str:
    """Grade one line's evidence from its net and 1-sigma uncertainty (Currie critical level)."""
    if net <= 0.0:
        return "measured_zero"
    if net_sigma <= 0.0:                       # degenerate (no usable uncertainty) but positive net
        return "detected"
    return "detected" if net >= z * net_sigma else "below_detection"


@dataclass(frozen=True)
class LocalFitConfig:
    """Detector-resolution model and fit window for the constrained local fit.

    ``noise_kev`` and ``fano`` set ``sigma(E) = sqrt(noise^2 + fano*eps*E)``; ``window_sigma``
    is the half-window in units of sigma(E). Defaults are typical silicon-drift-detector
    values and are adjustable (parameter autonomy).
    """

    noise_kev: float = 0.05
    fano: float = 0.114
    eps_kev: float = _EPS_SI_KEV
    window_sigma: float = 2.5
    #: Currie critical level, in units of the net's 1-sigma uncertainty, above which a line is
    #: graded ``detected``. A positive net below ``detection_z`` sigma is graded ``below_detection``
    #: (an upper limit), never a measured positive. 3.0 is a conventional 3-sigma detection
    #: criterion (one-sided alpha ~ 1.3e-3). This is a per-line criterion; when many lines are
    #: screened together a larger value guards against multiplicity. The grade NEVER edits the
    #: reported net — it only qualifies the evidence.
    detection_z: float = 3.0

    def __post_init__(self) -> None:
        if self.noise_kev < 0:
            raise PayloadValidationError(f"noise_kev must be >= 0; got {self.noise_kev!r}.")
        if self.fano <= 0:
            raise PayloadValidationError(f"fano must be > 0; got {self.fano!r}.")
        if self.eps_kev <= 0:
            raise PayloadValidationError(f"eps_kev must be > 0; got {self.eps_kev!r}.")
        if self.window_sigma <= 0:
            raise PayloadValidationError(f"window_sigma must be > 0; got {self.window_sigma!r}.")
        if self.detection_z < 0:
            raise PayloadValidationError(f"detection_z must be >= 0; got {self.detection_z!r}.")

    def sigma(self, e_kev: float) -> float:
        return math.sqrt(self.noise_kev ** 2 + self.fano * self.eps_kev * max(e_kev, 0.1))


class LocalFitMeasurer:
    """Constrained local-fit net areas (fixed centre + fixed sigma(E) + local linear background)."""

    name = "local_fit"

    def __init__(self, config: LocalFitConfig | None = None) -> None:
        self.config = config or LocalFitConfig()

    def measure(self, spectrum, energy_axis, line_energies) -> PeakMeasurementSet:
        spec = np.asarray(spectrum, dtype=float)
        if spec.ndim != 1:
            raise PayloadValidationError(f"spectrum must be 1-D; got shape {spec.shape}.")
        if not np.all(np.isfinite(spec)):
            raise PayloadValidationError("spectrum contains non-finite values.")

        energy = resolve_energy_axis(energy_axis, spec.size)
        cfg = self.config
        e_lo, e_hi = float(energy[0]), float(energy[-1])
        bin_kev = float(np.median(np.diff(energy))) if energy.size > 1 else 1.0
        bin_kev = bin_kev if bin_kev > 0 else 1.0
        measurements: list[PeakMeasurement] = []
        diagnostics: list[Diagnostic] = []

        for label, raw_center in line_energies.items():
            center = float(raw_center)
            if center < e_lo or center > e_hi:
                diagnostics.append(Diagnostic(
                    "info", "line_out_of_range",
                    f"line {label!r} at {center} keV is outside the axis span "
                    f"[{e_lo:.3f}, {e_hi:.3f}]."))
                measurements.append(PeakMeasurement(label, center, 0.0, 0.0, 0.0, 0, False,
                                                    net_sigma=None, detection="unavailable"))
                continue

            sig = cfg.sigma(center)
            w = cfg.window_sigma * sig
            mask = (energy >= center - w) & (energy <= center + w)
            n_peak = int(mask.sum())
            if n_peak < 4:
                # too few channels to fit the 3-parameter local model: explicit UNAVAILABLE /
                # insufficient-evidence status (in_range=False), NOT a measured zero.
                diagnostics.append(Diagnostic(
                    "info", "insufficient_channels",
                    f"line {label!r} at {center} keV has only {n_peak} channels in its fit window "
                    f"(< 4 needed); reported as unavailable, not measured-zero."))
                measurements.append(PeakMeasurement(label, center, 0.0, 0.0, 0.0, n_peak, False,
                                                    net_sigma=None, detection="unavailable"))
                continue

            x = energy[mask]
            y = spec[mask]
            g = np.exp(-0.5 * ((x - center) / sig) ** 2)
            design = np.column_stack([g, (x - center), np.ones_like(x)])
            coef, *_ = np.linalg.lstsq(design, y, rcond=None)
            amp = float(coef[0])
            # reported per-channel background at the centre (informational; the net comes from amp).
            # The local linear fit's offset can dip slightly below zero; clamp for the >=0 field.
            bg_at_center = max(float(coef[2]), 0.0)
            # Integrate the fitted Gaussian over the SAME +/-window_sigma window (not to infinity):
            # this captures a constant fraction erf(window_sigma/sqrt2) of the line for EVERY energy,
            # so cation ratios are unbiased, and the net stays <= the windowed gross (coherent).
            frac = math.erf(cfg.window_sigma / math.sqrt(2.0))
            scale = sig * math.sqrt(2.0 * math.pi) * frac / bin_kev
            net_raw = amp * scale
            net = max(net_raw, 0.0)
            gross = float(np.sum(y))
            net = min(net, gross)                      # guard coherence against noise edge cases
            # Counting-statistics uncertainty on the amplitude: Var(amp) = sum_i w_i^2 Var(y_i) for
            # the (unweighted) linear estimator w = first row of pinv(design), with Poisson per-channel
            # variance Var(y_i) ~ max(model_i, 1). net_sigma scales amp's sigma by the same factor.
            pinv_row = np.linalg.pinv(design)[0]
            model = design @ coef
            amp_var = float(np.sum(pinv_row ** 2 * np.maximum(model, 1.0)))
            net_sigma = max(math.sqrt(max(amp_var, 0.0)) * scale, 0.0)
            detection = _grade(net, net_sigma, cfg.detection_z)
            measurements.append(PeakMeasurement(label, center, net, gross, bg_at_center, n_peak, True,
                                                net_sigma=net_sigma, detection=detection))

        provenance = AnalysisProvenance(
            tool="peaks", backend=self.name,
            params={"noise_kev": cfg.noise_kev, "fano": cfg.fano, "eps_kev": cfg.eps_kev,
                    "window_sigma": cfg.window_sigma, "detection_z": cfg.detection_z,
                    "detection_criterion": "Currie critical level: net >= detection_z * net_sigma "
                    "(counting statistics) => detected; a smaller positive net => below_detection "
                    "(upper limit); net <= 0 => measured_zero",
                    "model": "fixed-centre fixed-sigma gaussian + local linear background"})
        return PeakMeasurementSet(measurements=tuple(measurements), provenance=provenance,
                                  diagnostics=diagnostics)


__all__ = ["LocalFitConfig", "LocalFitMeasurer"]
