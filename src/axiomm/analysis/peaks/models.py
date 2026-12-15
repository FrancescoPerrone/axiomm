"""Peak-measurement result payloads (composition, not inheritance)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from axiomm.analysis.errors import PayloadValidationError
from axiomm.analysis.models import AnalysisProvenance, Diagnostic


def _is_int(value: object) -> bool:
    """True for a real integer, rejecting bool (``True`` is not a count)."""
    return isinstance(value, int) and not isinstance(value, bool)


#: How the evidence for one line was graded, from its fitted net and its uncertainty.
#: ``detected`` — net is significant at the configured critical level (usable chemistry);
#: ``below_detection`` — a small positive net below the critical level: an UPPER LIMIT /
#:     insufficient evidence, NEVER a measured positive and NEVER a measured absence;
#: ``measured_zero`` — net <= 0: looked and saw nothing;
#: ``unavailable`` — the line could not be measured (out of range, too few channels);
#: ``unknown`` — evidence was not graded (no uncertainty available, e.g. the frozen
#:     net-intensity extractor or a hand-built measurement); consumers must treat it as
#:     ungraded, not as detected.
DETECTION_STATUSES: frozenset[str] = frozenset(
    {"detected", "below_detection", "measured_zero", "unavailable", "unknown"})

#: A FIT DIAGNOSTIC from the window goodness of fit — NOT a guarantee that the area is accurate or
#: that ``net_sigma`` covers the true area. A model can fit a window well (residual ~ counting noise)
#: and still return a biased area, because a smooth systematic the window cannot resolve (an
#: unmodelled satellite or continuum curvature under the line, a calibration offset) leaves little
#: residual signature. So the regime bounds what the RESIDUAL reveals, not what the area is worth.
#: ``counting_limited`` — the window residual is consistent with counting statistics (reduced chi^2
#:     at or below the configured threshold): the fit reveals NO unmodelled structure. This does NOT
#:     certify the area; it only says ``net_sigma`` is not contradicted by the residual.
#: ``model_limited`` — the residual shows structure beyond counting noise (reduced chi^2 above the
#:     threshold: line-shape, overlap, background or calibration mismatch): ``net_sigma`` certainly
#:     UNDERSTATES the total area uncertainty; prefer ``net_sigma_expanded`` as a (still partial) floor.
#: ``undetermined`` — no uncertainty or no goodness-of-fit was assessed (the frozen net-intensity
#:     extractor, a hand-built measurement, or a line that could not be fitted).
UNCERTAINTY_REGIMES: frozenset[str] = frozenset(
    {"counting_limited", "model_limited", "undetermined"})


@dataclass(frozen=True)
class PeakMeasurement:
    """Net intensity of one line, plus the facts behind it.

    The retained facts (``gross``, ``background``, ``n_channels``) are the
    inputs a future statistical LOD/LOQ will consume, so their integrity is
    checked here rather than assumed: ``gross`` and ``background`` must be
    finite and non-negative, ``n_channels`` a non-negative integer,
    ``center_kev`` finite, and ``net`` finite (``net`` may be negative when
    background is over-subtracted).

    ``net_sigma`` is the 1-sigma uncertainty on ``net`` (counting statistics
    propagated through the extractor), or ``None`` when the extractor does not
    report one. ``detection`` grades the evidence (see :data:`DETECTION_STATUSES`);
    it defaults to ``"unknown"`` so an extractor that does not assess significance
    (and every existing/hand-built measurement) is explicitly ungraded rather than
    silently treated as detected. The raw fitted ``net`` is ALWAYS preserved
    regardless of the grade — the grade qualifies the evidence, it does not edit it.
    """

    label: str
    center_kev: float
    net: float
    gross: float
    background: float   # per-channel background under the peak
    n_channels: int     # channels in the peak window
    in_range: bool      # was the line inside the axis span
    #: 1-sigma COUNTING-statistics uncertainty on ``net``, IN THE SAME UNITS AS ``net`` and on
    #: ``net``'s own basis (Poisson for a raw-count spectrum; the corrected-mean counting variance
    #: ``Sum_r a_r^2 lambda_r / M^2`` propagated through the fit for an aggregated / normalised
    #: intensity), or ``None``. It is the random run-to-run scatter of the REPORTED intensity ONLY: it
    #: does NOT include line-shape, background, overlap or calibration (model) uncertainty, nor the
    #: uncertainty of the monitor/detector correction factors themselves, so it is a LOWER BOUND on
    #: the total area uncertainty. Because it is on ``net``'s own basis, ``net_sigma / net`` is a valid
    #: relative uncertainty; a consumer must NEVER pair it with a net on a different (e.g. raw-count)
    #: basis. The raw-count evidence that graded ``detection`` lives in ``detection_significance``.
    net_sigma: float | None = None
    detection: str = "unknown"       # evidence grade; one of DETECTION_STATUSES
    #: The raw-count detection evidence, kept EXPLICITLY SEPARATE from ``net_sigma``: the
    #: counting-significance ``net/net_sigma`` of the raw summed photons over the valid pixels that
    #: produced the ``detection`` grade (so detection uses the full sqrt(M) counting information of the
    #: aggregated pixels), or ``None`` when detection was graded on the reported spectrum directly
    #: (a single raw-count spectrum) or not graded on a counting basis. This is NOT the uncertainty of
    #: the reported ``net`` — it is the evidence behind the grade, in raw-count significance units.
    detection_significance: float | None = None
    #: Reduced chi^2 of the fit over the peak window (model vs data, per-channel Poisson variance),
    #: or ``None``. A FIT DIAGNOSTIC: ~1 means the residual is consistent with counting noise; well
    #: above 1 means the window shows unmodelled structure. A value near 1 does NOT prove the area is
    #: unbiased — a smooth systematic the window cannot resolve leaves the residual flat. Not a second
    #: area.
    fit_reduced_chi2: float | None = None
    #: Expanded 1-sigma area uncertainty: ``net_sigma * sqrt(max(fit_reduced_chi2, 1))`` — the standard
    #: least-squares covariance rescaling, computed per fit from its OWN residual (not a blanket
    #: multiplier, not a specimen-specific correction). It inflates ``net_sigma`` for the misfit the
    #: window CAN see (visible line-shape / background / overlap structure); it does NOT capture a bias
    #: from a model that fits well yet is wrong, nor calibration. It is a partial floor on the total
    #: uncertainty, NOT a calibrated total. ``None`` when no uncertainty/goodness-of-fit exists; never
    #: below ``net_sigma``.
    net_sigma_expanded: float | None = None
    #: Which uncertainty the interval can vouch for (see :data:`UNCERTAINTY_REGIMES`); defaults to
    #: ``"undetermined"`` so an unassessed measurement is explicitly ungraded, not silently trusted.
    uncertainty_regime: str = "undetermined"

    def __post_init__(self) -> None:
        if not self.label:
            raise PayloadValidationError("PeakMeasurement.label must be non-empty.")
        for name in ("center_kev", "net", "gross", "background"):
            v = getattr(self, name)
            if not (isinstance(v, (int, float)) and math.isfinite(float(v))):
                raise PayloadValidationError(
                    f"PeakMeasurement.{name} must be finite; got {v!r} for {self.label!r}."
                )
        if self.gross < 0:
            raise PayloadValidationError(
                f"PeakMeasurement.gross must be >= 0; got {self.gross!r} for {self.label!r}."
            )
        if self.background < 0:
            raise PayloadValidationError(
                f"PeakMeasurement.background must be >= 0; got {self.background!r} for {self.label!r}."
            )
        if not _is_int(self.n_channels) or self.n_channels < 0:
            raise PayloadValidationError(
                f"PeakMeasurement.n_channels must be a non-negative integer; "
                f"got {self.n_channels!r} for {self.label!r}."
            )
        if self.net_sigma is not None and not (
                isinstance(self.net_sigma, (int, float))
                and math.isfinite(float(self.net_sigma)) and self.net_sigma >= 0):
            raise PayloadValidationError(
                f"PeakMeasurement.net_sigma must be a non-negative finite number or None; "
                f"got {self.net_sigma!r} for {self.label!r}."
            )
        if self.detection not in DETECTION_STATUSES:
            raise PayloadValidationError(
                f"PeakMeasurement.detection must be one of {sorted(DETECTION_STATUSES)}; "
                f"got {self.detection!r} for {self.label!r}."
            )
        if self.detection_significance is not None and not (
                isinstance(self.detection_significance, (int, float))
                and math.isfinite(float(self.detection_significance))
                and self.detection_significance >= 0):
            raise PayloadValidationError(
                f"PeakMeasurement.detection_significance must be a non-negative finite number or "
                f"None; got {self.detection_significance!r} for {self.label!r}."
            )
        if self.fit_reduced_chi2 is not None and not (
                isinstance(self.fit_reduced_chi2, (int, float))
                and math.isfinite(float(self.fit_reduced_chi2)) and self.fit_reduced_chi2 >= 0):
            raise PayloadValidationError(
                f"PeakMeasurement.fit_reduced_chi2 must be a non-negative finite number or None; "
                f"got {self.fit_reduced_chi2!r} for {self.label!r}."
            )
        if self.net_sigma_expanded is not None and not (
                isinstance(self.net_sigma_expanded, (int, float))
                and math.isfinite(float(self.net_sigma_expanded)) and self.net_sigma_expanded >= 0):
            raise PayloadValidationError(
                f"PeakMeasurement.net_sigma_expanded must be a non-negative finite number or None; "
                f"got {self.net_sigma_expanded!r} for {self.label!r}."
            )
        # The expanded interval is an INFLATION of the counting interval: it can never be narrower.
        if (self.net_sigma_expanded is not None and self.net_sigma is not None
                and self.net_sigma_expanded < self.net_sigma - 1e-9):
            raise PayloadValidationError(
                f"PeakMeasurement.net_sigma_expanded ({self.net_sigma_expanded!r}) must be >= "
                f"net_sigma ({self.net_sigma!r}) for {self.label!r}."
            )
        if self.uncertainty_regime not in UNCERTAINTY_REGIMES:
            raise PayloadValidationError(
                f"PeakMeasurement.uncertainty_regime must be one of {sorted(UNCERTAINTY_REGIMES)}; "
                f"got {self.uncertainty_regime!r} for {self.label!r}."
            )


@dataclass
class PeakMeasurementSet:
    """All line measurements for one spectrum."""

    measurements: tuple[PeakMeasurement, ...]
    provenance: AnalysisProvenance | None = None
    diagnostics: list[Diagnostic] = field(default_factory=list)
    cluster_id: int | None = None   # identity when this set is one cluster's mean

    def __post_init__(self) -> None:
        labels = [m.label for m in self.measurements]
        dupes = sorted({lab for lab in labels if labels.count(lab) > 1})
        if dupes:
            raise PayloadValidationError(
                f"duplicate PeakMeasurement labels are not allowed: {dupes}."
            )
        if self.cluster_id is not None and not _is_int(self.cluster_id):
            raise PayloadValidationError(
                f"PeakMeasurementSet.cluster_id must be an integer or None; got {self.cluster_id!r}."
            )

    def net_by_label(self) -> dict[str, float]:
        """Convenience map ``label -> net`` (used by S3c)."""
        return {m.label: m.net for m in self.measurements}


__all__ = ["DETECTION_STATUSES", "UNCERTAINTY_REGIMES", "PeakMeasurement", "PeakMeasurementSet"]
