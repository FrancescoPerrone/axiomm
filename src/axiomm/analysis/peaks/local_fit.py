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

Silicon escape peaks (opt-in). A photon absorbed in the Si detector can lose a Si Ka
fluorescence photon (1.740 keV) that escapes, so a fraction of a parent line at energy E is
recorded at ``E - escape_line_kev``. For Fe Ka (6.404 keV) that satellite falls at 4.664 keV,
inside the Ti Ka fit window, where the single-Gaussian + local-linear model mis-attributes it
and biases the fitted Ti amplitude. When ``escape_correction`` is enabled, a second pass
subtracts, from each line's fit window, an escape component CONSTRAINED by the already-measured
parent line (amplitude = ``escape_fraction`` x the parent's own fitted area), then re-fits.
The escape fraction is a configurable detector response; its relative uncertainty
(``escape_fraction_rel_sigma``) propagates into the corrected line's ``net_sigma``. The
correction is OFF by default, so the shipped extractor is unchanged until a real detector
escape response is established.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass

import numpy as np

from axiomm.analysis.errors import PayloadValidationError
from axiomm.analysis.models import AnalysisProvenance, Diagnostic
from axiomm.analysis.peaks.energy import resolve_energy_axis
from axiomm.analysis.peaks.models import PeakMeasurement, PeakMeasurementSet

_EPS_SI_KEV = 3.85e-3  # mean energy per electron-hole pair in Si (keV)
_SI_KA_KEV = 1.740     # Si Ka fluorescence energy: the default detector escape offset
#: A satellite is subtracted only when its predicted in-window counts are material against the
#: window's counting noise: in_window >= _ESCAPE_MATERIAL_SIGMA * sqrt(sum of per-channel counts).
#: This lets a satellite whose centre is just OUTSIDE the target window still be corrected when its
#: tail reaches materially into the window, and skips negligible tails. Counts-dependent by design
#: (a small escape matters at high dose, is swamped at low dose).
_ESCAPE_MATERIAL_SIGMA = 0.5


def _grade(net: float, net_sigma: float, z: float) -> str:
    """Grade one line's evidence from its net and 1-sigma uncertainty (Currie critical level)."""
    if net <= 0.0:
        return "measured_zero"
    if net_sigma <= 0.0:                       # degenerate (no usable uncertainty) but positive net
        return "detected"
    return "detected" if net >= z * net_sigma else "below_detection"


def _assess_uncertainty(net_sigma, reduced_chi2, threshold):
    """Expanded 1-sigma area uncertainty and FIT-DIAGNOSTIC regime from the window goodness of fit.

    ``net_sigma`` stays the COUNTING-statistics sigma. The expanded sigma is the standard
    least-squares covariance rescaling ``net_sigma * sqrt(max(reduced_chi2, 1))`` — computed per fit
    from its OWN residual, so it is neither a blanket multiplier nor a specimen-specific correction.
    It inflates ``net_sigma`` for residual DISPERSION the window CAN see (line-shape, background,
    overlap) but NOT for a bias left by a model that fits well yet is wrong, nor for calibration. The
    regime is a diagnostic of the residual, NOT a verdict on area accuracy: ``counting_limited`` when
    the residual is consistent with counting noise (reduced_chi2 <= threshold) — the fit reveals no
    unmodelled structure, which does not certify the area — and ``model_limited`` above it, where the
    counting ``net_sigma`` certainly understates the total uncertainty; ``undetermined`` when no sigma
    or no goodness-of-fit is available.

    Returns ``(net_sigma_expanded, regime)``.
    """
    if (net_sigma is None or reduced_chi2 is None
            or not math.isfinite(float(reduced_chi2)) or not math.isfinite(float(net_sigma))):
        return None, "undetermined"
    expanded = float(net_sigma) * math.sqrt(max(float(reduced_chi2), 1.0))
    regime = "model_limited" if float(reduced_chi2) > float(threshold) else "counting_limited"
    return expanded, regime


@dataclass(frozen=True)
class LocalFitConfig:
    """Detector-resolution model and fit window for the constrained local fit.

    ``noise_kev`` and ``fano`` set ``sigma(E) = sqrt(noise^2 + fano*eps*E)``; ``window_sigma``
    is the half-window in units of sigma(E). Defaults are typical silicon-drift-detector
    values and are adjustable (parameter autonomy).

    Silicon-escape correction (all OFF by default): when ``escape_correction`` is True, each
    line's window is corrected for the escape satellites of the OTHER measured lines before the
    net is reported. The escape area of a parent line is predicted from the parent's own measured
    area times the detector's **escape-to-parent area ratio at the parent's photon energy**:
    ``escape_ratio_fn(parent_energy_kev)`` when a calibrated energy-dependent response is supplied,
    else the constant ``escape_fraction``. ``escape_fraction_rel_sigma`` is the response's relative
    1-sigma uncertainty (folded into the corrected ``net_sigma``), and ``escape_line_kev`` the
    detector fluorescence energy subtracted from a parent line's energy to place its escape
    satellite (Si Ka = 1.740 keV). Defaults carry NO element names or fitted coupling — the
    detector response is supplied by the caller.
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
    #: Window reduced-chi^2 above which a fit's uncertainty regime is graded ``model_limited`` (the
    #: residual shows structure beyond counting noise, so the counting ``net_sigma`` understates the
    #: total area uncertainty). At or below it the fit is ``counting_limited``: the residual reveals no
    #: unmodelled structure — this does NOT certify the area, only that ``net_sigma`` is not
    #: contradicted by the residual. 2.0 is a conventional "fit clearly worse than counting noise"
    #: boundary; it is configuration, not a baked constant, and is recorded in provenance. Changing it
    #: only re-labels the regime and rescales nothing — the expanded sigma is continuous in reduced
    #: chi^2 and independent of this threshold.
    chi2_regime_threshold: float = 2.0
    #: Opt-in silicon-escape correction (see class docstring). Default OFF: the shipped
    #: extractor is unchanged until a real detector escape response is established.
    escape_correction: bool = False
    #: Constant escape-to-parent AREA ratio (fraction of a parent line that appears at its escape
    #: energy), used when ``escape_ratio_fn`` is None. Configurable detector response; only applied
    #: when ``escape_correction`` is True. Default 0.0 carries no coupling.
    escape_fraction: float = 0.0
    #: Optional calibrated, energy-dependent escape-to-parent area ratio: ``f(parent_energy_kev) ->
    #: ratio in [0, 1)``. When supplied it OVERRIDES ``escape_fraction`` and is evaluated at each
    #: parent line's photon energy — the detector's calibrated response.
    escape_ratio_fn: Callable[[float], float] | None = None
    #: Relative 1-sigma uncertainty on the escape ratio; propagated into the corrected net's
    #: ``net_sigma`` (combined with the parent line's own relative uncertainty).
    escape_fraction_rel_sigma: float = 0.0
    #: Detector fluorescence energy (keV) subtracted from a parent line to place its escape
    #: satellite. Si Ka = 1.740 keV for a silicon detector.
    escape_line_kev: float = _SI_KA_KEV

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
        if self.chi2_regime_threshold <= 0:
            raise PayloadValidationError(
                f"chi2_regime_threshold must be > 0; got {self.chi2_regime_threshold!r}.")
        if not 0.0 <= self.escape_fraction < 1.0:
            raise PayloadValidationError(
                f"escape_fraction must be in [0, 1); got {self.escape_fraction!r}.")
        if self.escape_ratio_fn is not None and not callable(self.escape_ratio_fn):
            raise PayloadValidationError(
                f"escape_ratio_fn must be callable or None; got {self.escape_ratio_fn!r}.")
        if self.escape_fraction_rel_sigma < 0:
            raise PayloadValidationError(
                f"escape_fraction_rel_sigma must be >= 0; got {self.escape_fraction_rel_sigma!r}.")
        if self.escape_line_kev <= 0:
            raise PayloadValidationError(
                f"escape_line_kev must be > 0; got {self.escape_line_kev!r}.")

    def sigma(self, e_kev: float) -> float:
        return math.sqrt(self.noise_kev ** 2 + self.fano * self.eps_kev * max(e_kev, 0.1))

    def escape_ratio(self, parent_energy_kev: float) -> float:
        """Escape-to-parent area ratio at a parent's photon energy: the calibrated response
        ``escape_ratio_fn`` when supplied, else the constant ``escape_fraction``. The result must
        be a physical fraction in [0, 1)."""
        ratio = (self.escape_ratio_fn(parent_energy_kev) if self.escape_ratio_fn is not None
                 else self.escape_fraction)
        ratio = float(ratio)
        if not (math.isfinite(ratio) and 0.0 <= ratio < 1.0):
            raise PayloadValidationError(
                f"escape ratio at {parent_energy_kev} keV must be finite in [0, 1); got {ratio!r}.")
        return ratio

    def _escape_active(self) -> bool:
        return self.escape_correction and (self.escape_ratio_fn is not None or self.escape_fraction > 0.0)


def _fit_window(x, y, center, sig, window_sigma, bin_kev, *, sat_terms=None, shot_var=None,
                gross_value=None, escape_models=None, escape_cal_rel=0.0):
    """Fit a fixed-centre fixed-sigma Gaussian + local linear background to one window.

    Returns ``(net, gross, bg_at_center, net_sigma, scale)``. ``y`` is the (possibly
    escape-subtracted, SIGNED) counts over the window ``x``. The optional hooks are used only by
    the escape pass and leave the default path byte-identical:

    * ``sat_terms`` — ``[(sat_center_i, sat_sig_i, area_ratio_i), ...]`` physics satellites (e.g. a
      Kbeta line) whose AREA is tied to the main line by ``area_ratio_i``. They enter the SAME fitted
      amplitude as one combined peak-shape column, so an unmodelled satellite can no longer tilt the
      local background or inflate the main net. The reported ``net`` stays the MAIN line's windowed
      area (``amp * scale``); satellites are modelled, not reported. ``None`` (default) is the plain
      single-Gaussian fit, byte-identical to before.

    * ``shot_var`` — per-channel Poisson variance to use for the shot-noise term. The default
      (``None``) uses ``max(model_i, 1)`` as always; the escape pass passes the ORIGINAL count
      expectation so subtracting the deterministic escape does not deflate the reported noise.
    * ``gross_value`` — the gross to report (the escape pass preserves the ORIGINAL measured gross,
      not the sum of the signed residual).
    * ``escape_models`` — ``[(esc_model_i, parent_rel_i), ...]``: each entry is one subtracted
      satellite's full counts model and its PARENT's relative counting-noise. The amplitude
      projections ``p_i = w . esc_model_i`` propagate two uncertainty families through the SAME fit
      weights: the CALIBRATION error is a single common fraction shared by all these satellites, so
      their projections are summed BEFORE squaring — ``escape_cal_rel^2 * (sum_i p_i)^2`` — while the
      parent counting-noise terms stay INDEPENDENT — ``sum_i p_i^2 * parent_rel_i^2``.
    """
    g = np.exp(-0.5 * ((x - center) / sig) ** 2)
    # Peak-shape column: the unit-height main Gaussian, plus any physics satellites tied by AREA
    # ratio. A satellite's unit-height Gaussian is weighted by area_ratio * (sig / sat_sig) so that
    # its AREA (not its height) is area_ratio times the main line's; the fitted amplitude ``amp``
    # therefore stays the MAIN line's peak height and ``net = amp * scale`` is unchanged in meaning.
    peak = g
    if sat_terms:
        for sat_center, sat_sig, area_ratio in sat_terms:
            peak = peak + float(area_ratio) * (sig / float(sat_sig)) * np.exp(
                -0.5 * ((x - float(sat_center)) / float(sat_sig)) ** 2)
    design = np.column_stack([peak, (x - center), np.ones_like(x)])
    coef, *_ = np.linalg.lstsq(design, y, rcond=None)
    amp = float(coef[0])
    # reported per-channel background at the centre (informational; the net comes from amp).
    # The local linear fit's offset can dip slightly below zero; clamp for the >=0 field.
    bg_at_center = max(float(coef[2]), 0.0)
    # Integrate the fitted Gaussian over the SAME +/-window_sigma window (not to infinity):
    # this captures a constant fraction erf(window_sigma/sqrt2) of the line for EVERY energy,
    # so cation ratios are unbiased, and the net stays <= the windowed gross (coherent).
    frac = math.erf(window_sigma / math.sqrt(2.0))
    scale = sig * math.sqrt(2.0 * math.pi) * frac / bin_kev
    net_raw = amp * scale
    net = max(net_raw, 0.0)
    gross = float(np.sum(y)) if gross_value is None else float(gross_value)
    net = min(net, gross)                      # guard coherence against noise edge cases
    # Counting-statistics uncertainty on the amplitude: Var(amp) = sum_i w_i^2 Var(y_i) for
    # the (unweighted) linear estimator w = first row of pinv(design), with Poisson per-channel
    # variance Var(y_i). The default uses max(model_i, 1); the escape pass supplies the original
    # count expectation (shot_var). net_sigma scales amp's sigma by the same factor.
    pinv_row = np.linalg.pinv(design)[0]
    model = design @ coef
    if shot_var is None:
        var_per_channel = np.maximum(model, 1.0)
    else:
        var_per_channel = np.asarray(shot_var, dtype=float)
    amp_var = float(np.sum(pinv_row ** 2 * var_per_channel))
    if escape_models:
        projections = [float(np.dot(pinv_row, em)) for em, _pr in escape_models]
        # CALIBRATION error is one common fraction across these satellites -> sum signed
        # projections, THEN square (fully correlated).
        coherent = math.fsum(projections)
        amp_var += float(escape_cal_rel) ** 2 * coherent ** 2
        # PARENT counting-noise is independent per satellite -> sum squares.
        for proj, (_em, parent_rel) in zip(projections, escape_models, strict=False):
            amp_var += proj ** 2 * float(parent_rel) ** 2
    net_sigma = max(math.sqrt(max(amp_var, 0.0)) * scale, 0.0)
    # Window goodness of fit: reduced chi^2 of the fitted model against the (signed) window counts,
    # using the same per-channel variance as the uncertainty. A supplied per-channel variance (an
    # aggregated spectrum) can be exactly zero where every pixel had zero counts; such a channel
    # carries no counting constraint, so it is excluded from chi^2 (and contributes 0 to amp_var
    # above). The default path's variance is ``max(model, 1) >= 1`` everywhere, so every channel is
    # kept and the result is unchanged. dof = kept channels - 3 fitted params.
    resid = np.asarray(y, dtype=float) - model
    nz = var_per_channel > 0
    dof = max(int(nz.sum()) - design.shape[1], 1)
    reduced_chi2 = float(np.sum((resid[nz] ** 2) / var_per_channel[nz]) / dof) if nz.any() else 0.0
    return net, gross, bg_at_center, net_sigma, scale, reduced_chi2


class LocalFitMeasurer:
    """Constrained local-fit net areas (fixed centre + fixed sigma(E) + local linear background)."""

    name = "local_fit"

    def __init__(self, config: LocalFitConfig | None = None) -> None:
        self.config = config or LocalFitConfig()

    def measure(self, spectrum, energy_axis, line_energies, *,
                satellites=None, channel_variance=None) -> PeakMeasurementSet:
        """Measure net areas for the requested lines.

        ``satellites`` (optional) maps a line label to a sequence of ``(satellite_energy_kev,
        area_ratio)`` pairs — physics companion lines (e.g. a Kbeta) whose AREA is a fixed fraction
        of that line's. When supplied, the fit window is extended to enclose the satellites and they
        are modelled jointly (amplitude tied by ``area_ratio``, width from the same resolution
        model), so a companion line that clips the window edge can no longer tilt the local
        background or bias the reported net. The reported ``net`` is still the MAIN line's windowed
        area; satellites are modelled, not reported. Omitting ``satellites`` (the default) is the
        plain single-Gaussian fit and is byte-identical to before. The ratios/energies are supplied
        by the CALLER (e.g. from xraylib) — the fitter stays element- and physics-agnostic.

        ``channel_variance`` (optional) is a per-channel variance array (same length as ``spectrum``)
        to use for the counting uncertainty instead of the default Poisson ``max(value, 1)``. It is
        how an AGGREGATED spectrum carries the correct counting variance of the quantity it
        represents: for a cluster mean / corrected mean ``Sum_r a_r X_r / M`` the per-channel variance
        is ``Sum_r a_r^2 lambda_r / M^2`` (NOT the value), so passing that array makes ``net_sigma``
        the standard uncertainty of the reported (aggregated) ``net`` rather than treating the
        aggregate as if it were raw counts. ``None`` (default) is the plain Poisson-on-value fit and
        is byte-identical to before. It is not combined with the opt-in escape pass (which supplies
        its own shot variance); supplying both raises.
        """
        spec = np.asarray(spectrum, dtype=float)
        if spec.ndim != 1:
            raise PayloadValidationError(f"spectrum must be 1-D; got shape {spec.shape}.")
        if not np.all(np.isfinite(spec)):
            raise PayloadValidationError("spectrum contains non-finite values.")
        satellites = satellites or {}
        if channel_variance is not None:
            channel_variance = np.asarray(channel_variance, dtype=float)
            if channel_variance.shape != spec.shape:
                raise PayloadValidationError(
                    f"channel_variance shape {channel_variance.shape} must match spectrum "
                    f"shape {spec.shape}.")
            if not np.all(np.isfinite(channel_variance)) or np.any(channel_variance < 0):
                raise PayloadValidationError(
                    "channel_variance must be finite and non-negative.")
            if self.config._escape_active():
                raise PayloadValidationError(
                    "channel_variance cannot be combined with the escape-correction pass "
                    "(which supplies its own per-channel shot variance).")

        energy = resolve_energy_axis(energy_axis, spec.size)
        cfg = self.config
        e_lo, e_hi = float(energy[0]), float(energy[-1])
        bin_kev = float(np.median(np.diff(energy))) if energy.size > 1 else 1.0
        bin_kev = bin_kev if bin_kev > 0 else 1.0
        measurements: list[PeakMeasurement] = []
        diagnostics: list[Diagnostic] = []
        # retained per-line fit state for the optional escape pass (keyed by label)
        fit_state: dict[str, dict] = {}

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
            lo, hi = center - w, center + w
            # resolve satellites for this line and extend the window to enclose them, so a companion
            # line near/just past the main window edge is fully captured and modelled (not left to
            # tilt the local background).
            sat_terms = []
            for sat_e, sat_ratio in satellites.get(label, ()):  # (energy_kev, area_ratio)
                sat_e = float(sat_e)
                sat_sig = cfg.sigma(sat_e)
                sat_terms.append((sat_e, sat_sig, float(sat_ratio)))
                lo = min(lo, sat_e - cfg.window_sigma * sat_sig)
                hi = max(hi, sat_e + cfg.window_sigma * sat_sig)
            mask = (energy >= lo) & (energy <= hi)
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
            win_var = channel_variance[mask] if channel_variance is not None else None
            net, gross, bg_at_center, net_sigma, scale, reduced_chi2 = _fit_window(
                x, y, center, sig, cfg.window_sigma, bin_kev, sat_terms=sat_terms or None,
                shot_var=win_var)
            detection = _grade(net, net_sigma, cfg.detection_z)
            net_sigma_expanded, regime = _assess_uncertainty(
                net_sigma, reduced_chi2, cfg.chi2_regime_threshold)
            measurements.append(PeakMeasurement(
                label, center, net, gross, bg_at_center, n_peak, True,
                net_sigma=net_sigma, detection=detection, fit_reduced_chi2=reduced_chi2,
                net_sigma_expanded=net_sigma_expanded, uncertainty_regime=regime))
            fit_state[label] = {"index": len(measurements) - 1, "center": center, "sig": sig,
                                "mask": mask, "x": x, "scale": scale, "net": net,
                                "net_sigma": net_sigma, "n_peak": n_peak}

        if cfg._escape_active():
            self._apply_escape_correction(spec, energy, bin_kev, cfg, measurements,
                                          fit_state, diagnostics)

        sat_modelled = {str(k): len(tuple(v)) for k, v in satellites.items() if v}
        provenance = AnalysisProvenance(
            tool="peaks", backend=self.name,
            params={"noise_kev": cfg.noise_kev, "fano": cfg.fano, "eps_kev": cfg.eps_kev,
                    "window_sigma": cfg.window_sigma, "detection_z": cfg.detection_z,
                    "satellites_modelled": sat_modelled,
                    "satellite_model": "area-tied physics companion lines (e.g. Kbeta) jointly fitted "
                    "with the main line; reported net is the main line's windowed area" if sat_modelled
                    else "none (plain single-Gaussian fit)",
                    "chi2_regime_threshold": cfg.chi2_regime_threshold,
                    "uncertainty_regime_criterion": "fit diagnostic (not an area-accuracy verdict): "
                    "window reduced chi^2 <= chi2_regime_threshold => counting_limited (residual "
                    "consistent with counting noise; does NOT certify the area); above => model_limited "
                    "(net_sigma understates total area uncertainty; use net_sigma_expanded = "
                    "net_sigma * sqrt(max(reduced_chi2, 1)) as a partial floor). net_sigma stays counting-only.",
                    "escape_correction": cfg.escape_correction,
                    "escape_ratio": ("calibrated_fn" if cfg.escape_ratio_fn is not None
                                     else cfg.escape_fraction),
                    "escape_fraction_rel_sigma": cfg.escape_fraction_rel_sigma,
                    "escape_line_kev": cfg.escape_line_kev,
                    "detection_criterion": "Currie critical level: net >= detection_z * net_sigma "
                    "(counting statistics) => detected; a smaller positive net => below_detection "
                    "(upper limit); net <= 0 => measured_zero",
                    "model": "fixed-centre fixed-sigma gaussian + local linear background"
                    + (" + parent-constrained Si-escape subtraction" if cfg.escape_correction else "")})
        return PeakMeasurementSet(measurements=tuple(measurements), provenance=provenance,
                                  diagnostics=diagnostics)

    def _apply_escape_correction(self, spec, energy, bin_kev, cfg, measurements, fit_state,
                                 diagnostics) -> None:
        """Second pass: for every configured target line, subtract the escape satellites of the
        OTHER measured lines whose satellite materially overlaps the target's fit window, then
        RE-FIT THE SIGNED RESIDUAL (no clipping). Each satellite's area is predicted from the
        parent line's own fitted area times the detector's escape-to-parent ratio AT THE PARENT'S
        ENERGY (``cfg.escape_ratio``).

        Uncertainty (repaired): the shot-noise term uses the ORIGINAL count expectation (the
        pre-subtraction window counts) so subtracting the deterministic escape does not deflate the
        reported noise; the parent-area and calibration uncertainties are propagated through the
        SAME target fit weights (one ``(w . shape)^2 * var_area`` term per satellite). The ORIGINAL
        measured gross is preserved. A generic interference ratio (predicted escape area / target
        line area, same full-area convention) is reported per target, marked unavailable when the
        corrected target is below detection or cannot support it. No element identity is used.
        """
        frac = math.erf(cfg.window_sigma / math.sqrt(2.0))

        def full_area(net: float) -> float:
            return net / frac if frac > 0 else net

        for label, st in fit_state.items():
            center, sig = st["center"], st["sig"]
            mask, x = st["mask"], st["x"]
            y_obs = spec[mask].astype(float)              # ORIGINAL window counts (never mutated)
            shot_var = np.maximum(y_obs, 1.0)             # shot noise from the original count expectation
            window_shot = float(np.sum(shot_var))
            material_floor = _ESCAPE_MATERIAL_SIGMA * math.sqrt(window_shot)

            # escape satellites of every OTHER positive line whose satellite materially overlaps
            # this target's window (centre inside, OR just outside with a material tail reaching in).
            residual = y_obs.copy()
            esc_counts_in_window = 0.0
            esc_area_total = 0.0
            escape_models = []
            applied = []
            for other, ost in fit_state.items():
                if other == label:
                    continue
                parent_net = ost["net"]
                if parent_net <= 0.0:
                    continue
                mu_esc = ost["center"] - cfg.escape_line_kev
                sig_esc = cfg.sigma(mu_esc)
                halfwin = cfg.window_sigma * sig_esc
                if not (x[0] - halfwin <= mu_esc <= x[-1] + halfwin):
                    continue                              # no overlap with the target window at all
                shape = np.exp(-0.5 * ((x - mu_esc) / sig_esc) ** 2) \
                    / (sig_esc * math.sqrt(2.0 * math.pi)) * bin_kev   # counts/channel per unit area
                ratio = cfg.escape_ratio(ost["center"])   # calibrated response at the PARENT energy
                esc_area = ratio * full_area(parent_net)  # predicted full escape area
                in_win = esc_area * float(np.sum(shape))
                if in_win < material_floor:
                    continue                              # immaterial overlap: skip
                esc_model = esc_area * shape              # this satellite's full counts model
                residual = residual - esc_model           # SIGNED residual (no clip)
                esc_counts_in_window += in_win
                esc_area_total += esc_area
                # parent counting-noise (independent per satellite); the calibration error is
                # common to all satellites sharing cfg's escape response and is combined coherently
                # inside _fit_window (sum of signed projections, then square).
                parent_rel = (ost["net_sigma"] / parent_net) if (ost["net_sigma"] and parent_net) else 0.0
                escape_models.append((esc_model, parent_rel))
                applied.append(f"{other}@{mu_esc:.3f}keV(ratio={ratio:g})")
            if not applied:
                continue

            gross_value = float(np.sum(y_obs))            # preserve the ORIGINAL measured gross
            net, gross, bg_at_center, net_sigma, _scale, reduced_chi2 = _fit_window(
                x, residual, center, sig, cfg.window_sigma, bin_kev,
                shot_var=shot_var, gross_value=gross_value, escape_models=escape_models,
                escape_cal_rel=cfg.escape_fraction_rel_sigma)
            detection = _grade(net, net_sigma, cfg.detection_z)
            net_sigma_expanded, regime = _assess_uncertainty(
                net_sigma, reduced_chi2, cfg.chi2_regime_threshold)
            idx = st["index"]
            measurements[idx] = PeakMeasurement(label, center, net, gross, bg_at_center,
                                                st["n_peak"], True, net_sigma=net_sigma,
                                                detection=detection, fit_reduced_chi2=reduced_chi2,
                                                net_sigma_expanded=net_sigma_expanded,
                                                uncertainty_regime=regime)
            # generic interference ratio: predicted escape area / target line area (same full-area
            # convention), UNAVAILABLE when the corrected target is below detection.
            target_area = full_area(net)
            interference = ((esc_area_total / target_area)
                            if (detection == "detected" and target_area > 0) else None)
            interf_str = f"{interference:.4f}" if interference is not None else "unavailable"
            diagnostics.append(Diagnostic(
                "info", "escape_correction_applied",
                f"line {label!r}: subtracted Si-escape satellites of {', '.join(applied)} "
                f"({esc_counts_in_window:.1f} counts); net {st['net']:.1f} -> {net:.1f}; "
                f"interference_ratio(escape_area/target_area)={interf_str}."))


__all__ = ["LocalFitConfig", "LocalFitMeasurer"]
