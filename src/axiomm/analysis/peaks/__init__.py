"""Peak-identification tools (stage two, S3b).

A general spectroscopy primitive: net intensity per line energy, pluggable
behind the :class:`PeakMeasurer` protocol. Backends are *configured*, so —
like clusterers — the ``peak_measurers`` registry resolves a name to the
backend **class**; the caller constructs it with its typed config. The
flanking-window ``net_intensity`` backend is the first; smoothing,
Beer-Lambert, and interactive backends plug in behind the same contract.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING

import numpy as np

from axiomm.analysis.peaks.base import PeakMeasurer
from axiomm.analysis.peaks.calibration import ResolutionCalibration, calibrate_detector_resolution
from axiomm.analysis.peaks.energy import resolve_energy_axis
from axiomm.analysis.peaks.local_fit import LocalFitConfig, LocalFitMeasurer
from axiomm.analysis.peaks.models import PeakMeasurement, PeakMeasurementSet
from axiomm.analysis.peaks.net_intensity import NetIntensityMeasurer, PeakWindowConfig
from axiomm.analysis.registry import Registry

if TYPE_CHECKING:
    from axiomm.analysis.clustering.models import ClusterMeanSpectra
    from axiomm.io.converters.models import AxisSpec

#: Registry mapping a stable name to a peak-measurer **class**.
peak_measurers: Registry = Registry("peak measurer")
peak_measurers.register("net_intensity", lambda: NetIntensityMeasurer)
peak_measurers.register("local_fit", lambda: LocalFitMeasurer)


def get_peak_measurer(name: str):
    """Return the peak-measurer **class** registered under ``name``."""
    return peak_measurers.get(name)


def measure_cluster_means(
    means: ClusterMeanSpectra,
    energy_axis: AxisSpec,
    line_energies: Mapping[str, float],
    *,
    measurer: PeakMeasurer,
    channel_variance=None,
) -> tuple[PeakMeasurementSet, ...]:
    """Measure peaks for each cluster mean, stamping the cluster id.

    ``channel_variance`` (optional) is a per-cluster per-channel variance array aligned row-for-row to
    ``means.means`` (same ``cluster_ids`` order). When given and the measurer's ``measure`` accepts a
    ``channel_variance`` keyword, each cluster's row is passed so ``net_sigma`` is the standard
    uncertainty of the aggregated intensity on its own basis (not Poisson-on-value). Measurers without
    that keyword (the frozen net-intensity backend) ignore it.
    """
    import inspect

    matrix = np.asarray(means.means)
    ids = np.asarray(means.cluster_ids)
    supports_cv = (channel_variance is not None
                   and "channel_variance" in inspect.signature(measurer.measure).parameters)
    cv = np.asarray(channel_variance) if channel_variance is not None else None
    results = []
    for i in range(matrix.shape[0]):
        if supports_cv:
            measured = measurer.measure(matrix[i], energy_axis, line_energies,
                                        channel_variance=cv[i])
        else:
            measured = measurer.measure(matrix[i], energy_axis, line_energies)
        measured.cluster_id = int(ids[i])
        results.append(measured)
    return tuple(results)


def measure_peaks(means, energy_axis, reference=None, *, lines=None, measurer=None,
                  channel_variance=None):
    """Measure per-cluster peaks, deriving the line list from a reference.

    The sensible-default wrapper over :func:`measure_cluster_means`: when ``lines``
    is not given, the ``reference``'s in-range cations (structural elements such as
    O excluded) supply the line energies — so callers do not hand-build the map —
    and a :class:`NetIntensityMeasurer` is used unless one is passed. ``channel_variance``
    (optional) is forwarded to :func:`measure_cluster_means`.
    """
    if lines is None:
        if reference is None:
            from axiomm.analysis.errors import PayloadValidationError
            raise PayloadValidationError(
                "measure_peaks needs a reference (to derive lines) or an explicit "
                "line_energies mapping.")
        # Select lines on the SAME keV grid the integration uses (unit-aware: an eV axis,
        # or a non-zero offset, must not be read as keV here while integration converts it).
        from axiomm.analysis.peaks.energy import resolve_energy_axis
        grid = resolve_energy_axis(energy_axis, int(energy_axis.size))
        lines = reference.line_energies(reference.cations_in_range(float(grid[0]), float(grid[-1])))
    return measure_cluster_means(means, energy_axis, lines,
                                 measurer=measurer or NetIntensityMeasurer(),
                                 channel_variance=channel_variance)


__all__ = [
    "LocalFitConfig",
    "LocalFitMeasurer",
    "NetIntensityMeasurer",
    "PeakMeasurement",
    "PeakMeasurementSet",
    "PeakMeasurer",
    "PeakWindowConfig",
    "ResolutionCalibration",
    "calibrate_detector_resolution",
    "get_peak_measurer",
    "measure_cluster_means",
    "measure_peaks",
    "peak_measurers",
    "resolve_energy_axis",
]
