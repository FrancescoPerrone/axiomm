"""The :class:`Pipeline` — AXIOMM's one-call front door.

Runs the trusted stage-two tools in order and returns one
:class:`PipelineResult`. Does as much as the data and settings support, skipping
honestly (with a diagnostic) rather than forcing a result. Heavy backends load
lazily inside :meth:`Pipeline.run`, so ``from axiomm import Pipeline`` is cheap.
"""

from __future__ import annotations

import dataclasses
import inspect
from pathlib import Path

import numpy as np

from axiomm.analysis.clustering import (
    GMMClusterer,
    GMMConfig,
    compute_cluster_counting_basis,
    compute_cluster_means,
)
from axiomm.analysis.clustering.models import ClusterMeanSpectra
from axiomm.analysis.errors import AnalysisDependencyError, PayloadValidationError
from axiomm.analysis.models import Diagnostic
from axiomm.analysis.peaks import measure_peaks
from axiomm.analysis.quant import (
    ReliabilityConfig,
    assess_cluster_reliability,
    compute_k_factors,
    quantify_cluster_means,
)
from axiomm.analysis.quant.overlaps import detect_line_overlaps
from axiomm.pipeline.config import PipelineConfig
from axiomm.pipeline.result import UNRESOLVED, PipelineResult

try:
    from axiomm import __version__ as _AXIOMM_VERSION
except Exception:  # pragma: no cover - version always importable in practice
    _AXIOMM_VERSION = "unknown"


#: Plain-English facade aliases: friendly keyword -> canonical ``PipelineConfig`` field.
#: (``beam_energy`` is handled separately because its value is parsed to keV.)
_FACADE_ALIASES = {
    "clusters": "groups",
    "library": "reference",
    "naming_policy": "classification",
}


def _signal_axis(payload):
    """The payload's signal (energy) axis."""
    return next(a for a in payload.axes if a.role == "signal")


def _signal_range(axis):
    """``(emin, emax)`` keV spanned by a signal axis (unit-aware: an eV axis or a
    non-zero offset is resolved to keV exactly as the peak integration does)."""
    from axiomm.analysis.peaks.energy import resolve_energy_axis
    grid = resolve_energy_axis(axis, int(axis.size))
    return float(grid[0]), float(grid[-1])


def _refine_observation(obs, eligibility):
    """Fill coverage-aware reasons into an ``observation_status`` (B1): an element with no
    measured peak (status ``not_measured`` or absent) takes its eligibility reason
    (``not_excited`` / ``out_of_coverage``); an actually-measured status is left untouched."""
    out = dict(obs)
    for sym, reason in eligibility.items():
        if out.get(sym, "not_measured") == "not_measured":
            out[sym] = reason
    return out


def _downgrade_unconverged_reliability(reliability, unconverged_ids):
    """Downgrade a non-converged corrected cluster from ``reportable_estimate`` to
    ``exploratory_only`` so matching cannot make a confident assignment from it. Converged
    clusters keep their status. Cluster id 0 is handled by an explicit None check, never by
    truthiness (``0`` is a valid id)."""
    import dataclasses as _dc
    ids = set(unconverged_ids)
    out = []
    for r in reliability:
        cid = r.cluster_id
        if (cid is not None and int(cid) in ids and r.cluster_status == "reportable_estimate"):
            out.append(_dc.replace(
                r, cluster_status="exploratory_only",
                reasons=tuple(r.reasons) + ("matrix correction did not converge",)))
        else:
            out.append(r)
    return out


def _pixel_correction_factors(raw_payload):
    """Per-pixel known correction factor ``a_r`` the normalisation applies (``a_r = median/divisor``,
    clamped to 1 for a bad divisor — the inverse of ``_normalize_payload``'s ``scaled``). Returns a
    flat array, or ``None`` when there is no usable ``intensity_norm`` (then the reported intensity is
    the raw cluster mean and ``a_r = 1`` uniformly)."""
    norm = getattr(raw_payload, "intensity_norm", None)
    if norm is None:
        return None
    data = np.asarray(raw_payload.data)
    norm = np.asarray(norm, dtype=np.float64)
    if norm.ndim != 2 or norm.shape != data.shape[:2]:
        return None
    median = np.nanmedian(norm)
    if not np.isfinite(median) or median <= 0:
        return None
    scaled = norm / median
    usable = np.isfinite(scaled) & (scaled > 0)
    a = np.where(usable, 1.0 / np.where(usable, scaled, 1.0), 1.0)
    return a.reshape(-1)


def _applied_correction_factors(raw_payload, normalize):
    """The per-pixel correction factor ``a_r`` the REPORTED cluster-mean intensity actually carries.

    The counting variance must follow the transformation *applied to the reported net*, not a divisor
    that merely exists in metadata. When monitor normalisation ran (``normalize=True``) the reported
    intensity is ``Sum_r a_r X_r / M`` with ``a_r = median/divisor`` (:func:`_pixel_correction_factors`),
    so the variance is ``Sum_r a_r^2 X_r / M^2``. When normalisation did NOT run (``normalize=False``)
    the reported intensity is the raw cluster mean ``Sum_r X_r / M`` — ``a_r = 1`` uniformly (``None``) —
    even if the payload still carries an ``intensity_norm`` that was never applied. Returning the
    normalisation-consistent factors keeps ``net_sigma`` the standard uncertainty of the net as reported."""
    return _pixel_correction_factors(raw_payload) if normalize else None


def _grade_on_counting_basis(reported_sets, sum_graded_sets):
    """Grade detection on the RAW SUMMED photons while keeping the reported intensity's own
    standard uncertainty.

    ``reported_sets`` are measured on the (normalised) cluster means WITH the corrected-mean counting
    variance, so their ``net`` is the reported intensity and ``net_sigma`` is that intensity's 1-sigma
    on its own basis (``net_sigma/net`` valid). ``sum_graded_sets`` are measured on the summed photons
    (Poisson), so their grade carries the full sqrt(M) counting evidence. We take ``detection`` from
    the sum and record its ``net/net_sigma`` as ``detection_significance`` — the raw-count evidence is
    kept EXPLICITLY SEPARATE from the reported ``net_sigma`` (never a raw sigma divided by a
    normalised net). The uncertainty family (net_sigma, expanded, regime, chi2) stays the reported
    fit's, so it remains mutually consistent and in the reported intensity's units."""
    sum_by_cid = {ss.cluster_id: {m.label: m for m in ss.measurements} for ss in sum_graded_sets}
    out = []
    for rs in reported_sets:
        summap = sum_by_cid.get(rs.cluster_id, {})
        new_ms = []
        for m in rs.measurements:
            sg = summap.get(m.label)
            if sg is not None:
                sig = (sg.net / sg.net_sigma) if (sg.net_sigma and sg.net_sigma > 0) else None
                new_ms.append(dataclasses.replace(
                    m, detection=sg.detection, detection_significance=sig))
            else:
                new_ms.append(m)
        out.append(dataclasses.replace(rs, measurements=tuple(new_ms)))
    return tuple(out)


def _unquantifiable_cluster(peakset, reference_element, reason):
    """An explicit, usable result for a cluster that cannot be quantified (e.g. its reference line is
    not detected): empty composition with the reason recorded, so a map workflow keeps the cluster
    rather than crashing the whole run."""
    from axiomm.analysis.models import AnalysisProvenance
    from axiomm.analysis.quant.models import QuantResult
    status = {m.label: ("not_measured" if m.detection in ("below_detection", "measured_zero")
                        else "invalid") for m in peakset.measurements}
    prov = AnalysisProvenance(tool="quant", backend="cliff_lorimer", params={
        "composition_correction": {"requested_mode": "matrix_corrected", "applied_mode": "none",
                                   "status": "reference_unusable", "reason": reason}})
    return QuantResult(
        net_intensities={m.label: m.net for m in peakset.measurements},
        wt_percent_element={}, wt_percent_oxide={}, reference_element=reference_element,
        observation_status=status, cluster_id=peakset.cluster_id, provenance=prov,
        diagnostics=[Diagnostic("warning", "composition_reference_unusable", reason)])


class Pipeline:
    """Run the whole analysis with one call: ``Pipeline().run(source)``.

    Settings read as plain English (every name has a canonical alias that also works):
    ``beam_energy="13.55 keV"`` (or ``beam_energy_kev=13.55``), ``clusters=7`` (``groups``),
    ``library="minerals_default_v2"`` (``reference``), ``naming_policy="family_aware"``
    (``classification``), ``exclude_elements=["Ba"]``. Passing a word *and* its alias is an error.
    """

    def __init__(self, config: PipelineConfig | None = None, **kwargs) -> None:
        if config is not None and kwargs:
            raise PayloadValidationError("pass a PipelineConfig or keyword settings, not both.")
        self.config = config or PipelineConfig(**self._resolve_aliases(kwargs))

    @staticmethod
    def _resolve_aliases(kwargs: dict) -> dict:
        """Map plain-English keywords to canonical ``PipelineConfig`` fields, parsing
        ``beam_energy`` to keV. Supplying both a word and its alias is a named error."""
        kwargs = dict(kwargs)
        if "beam_energy" in kwargs:
            if "beam_energy_kev" in kwargs:
                raise PayloadValidationError("pass either 'beam_energy' or 'beam_energy_kev', not both.")
            from axiomm.analysis.units import parse_energy_kev
            kwargs["beam_energy_kev"] = parse_energy_kev(kwargs.pop("beam_energy"))
        for friendly, canonical in _FACADE_ALIASES.items():
            if friendly in kwargs:
                if canonical in kwargs:
                    raise PayloadValidationError(f"pass either {friendly!r} or {canonical!r}, not both.")
                kwargs[canonical] = kwargs.pop(friendly)
        return kwargs

    # -- ingestion -----------------------------------------------------------
    def _read_payload(self, source):
        """A payload passes through; a path is read via the converter's readers."""
        if hasattr(source, "axes") and hasattr(source, "data"):
            return source
        path = Path(source)
        from axiomm.io.converters.registry import readers
        candidates = [r for r in readers if r.can_read(path)]
        if not candidates:
            raise PayloadValidationError(
                f"no reader can read {path.name!r}; known readers: {readers.names()}.")
        if len(candidates) > 1:
            raise PayloadValidationError(
                f"multiple readers accept {path.name!r}: {[c.name for c in candidates]}.")
        return candidates[0].read(path, lazy=False)

    def _normalize_payload(self, payload, diagnostics):
        """Put spectra on a *per incident photon* footing when the reader
        supplied an ``intensity_norm`` divisor (e.g. I0 with dead-time
        correction), dividing every pixel's spectrum by it.

        General: any flux/time-monitored map can carry ``intensity_norm``;
        when it is absent the payload is returned untouched and raw counts are
        used (no crash, no silent assumption). The divisor is median-scaled to
        1 so the normalisation reshapes relative pixel brightness without
        changing the data's overall magnitude, and bad pixels (``NaN``/non-
        positive divisor) keep their raw counts rather than becoming ``NaN``.
        The returned payload carries the normalised cube and clears
        ``intensity_norm`` so the step cannot be applied twice.
        """
        norm = getattr(payload, "intensity_norm", None)
        if norm is None:
            return payload
        data = np.asarray(payload.data, dtype=np.float64)
        norm = np.asarray(norm, dtype=np.float64)
        if norm.ndim != 2 or norm.shape != data.shape[:2]:
            diagnostics.append(Diagnostic(
                "warning", "normalization_skipped",
                f"intensity_norm shape {norm.shape} does not align with the "
                f"navigation grid {data.shape[:2]}; raw counts used."))
            return payload
        median = np.nanmedian(norm)
        if not np.isfinite(median) or median <= 0:
            diagnostics.append(Diagnostic(
                "warning", "normalization_skipped",
                "intensity_norm has no usable (finite, positive) values; raw counts used."))
            return payload
        scaled = norm / median
        # bad pixels (NaN / non-positive) divide by 1.0 -> left as raw counts
        usable = np.isfinite(scaled) & (scaled > 0)
        scaled = np.where(usable, scaled, 1.0)
        normalized = data / scaled[:, :, None]
        n_bad = int((~usable).sum())
        tail = f" ({n_bad} pixel(s) lacked a usable divisor and kept raw counts)." if n_bad else "."
        diagnostics.append(Diagnostic(
            "info", "normalization_applied",
            "spectra normalised per pixel by the incident-flux/dead-time divisor "
            "(intensity_norm), median-scaled to preserve overall magnitude" + tail))
        return dataclasses.replace(payload, data=normalized, intensity_norm=None)

    def _normalize_cross_map(self, payload, diagnostics):
        """Cross-acquisition comparability normalisation for the FUSED QUANT (#3).

        Divides by the **raw** ``intensity_norm`` (I0/dead-time) *without* the per-map
        median rescale that ``_normalize_payload`` applies, so two maps land on one
        per-incident-photon scale and an exposure/monitor difference cancels across
        energies. The cube stays **finite** (an invalid-divisor pixel keeps its raw
        counts, divided by 1); an explicit **validity mask** (navigation-shaped, ``False``
        at invalid pixels) is returned so the cluster means exclude them without writing
        ``NaN`` (which the strict reshape validation rejects). Returns ``(payload_or_None,
        valid_mask_or_None, comparable)``: without a usable ``intensity_norm`` the
        cross-energy scale cannot be established, and the caller withholds the composition.
        """
        norm = getattr(payload, "intensity_norm", None)
        if norm is None:
            return None, None, False
        data = np.asarray(payload.data, dtype=np.float64)
        norm = np.asarray(norm, dtype=np.float64)
        if norm.ndim != 2 or norm.shape != data.shape[:2]:
            diagnostics.append(Diagnostic(
                "warning", "cross_map_normalization_skipped",
                f"intensity_norm shape {norm.shape} does not align with the nav grid "
                f"{data.shape[:2]}; cross-energy comparability cannot be established."))
            return None, None, False
        usable = np.isfinite(norm) & (norm > 0)
        if not usable.any():
            diagnostics.append(Diagnostic(
                "warning", "cross_map_normalization_skipped",
                "intensity_norm has no usable (finite, positive) values; cross-energy "
                "comparability cannot be established."))
            return None, None, False
        div = np.where(usable, norm, 1.0)        # invalid pixels -> /1 (finite); masked out via valid_mask
        normalized = data / div[:, :, None]
        n_bad = int((~usable).sum())
        diagnostics.append(Diagnostic(
            "info", "cross_map_normalization_applied",
            "fused-quant spectra divided by the raw incident-flux/dead-time divisor "
            "(intensity_norm) on a common per-incident-photon scale across energies"
            + (f"; {n_bad} invalid-divisor pixel(s) excluded from the means." if n_bad else ".")))
        return dataclasses.replace(payload, data=normalized, intensity_norm=None), usable, True

    # -- run -----------------------------------------------------------------
    def run(self, source) -> PipelineResult:
        from axiomm.analysis.fusion.models import MultiEnergyMapGroup
        if isinstance(source, MultiEnergyMapGroup):
            return self._run_fused(source)   # S8 multi-energy path (opt-in)
        cfg = self.config
        diagnostics: list[Diagnostic] = []
        payload = raw_payload = self._read_payload(source)
        if cfg.normalize:
            payload = self._normalize_payload(raw_payload, diagnostics)

        # dimensional reduction -> clustering -> cluster mean spectra (pluggable)
        reducer, n_components = self._resolve_reduction(cfg, diagnostics)
        decomp = reducer.decompose(payload, n_components=n_components)
        clusterer = self._resolve_clustering(cfg, diagnostics)
        clustering = clusterer.cluster(decomp)
        means = compute_cluster_means(clustering, payload)
        diagnostics += list(decomp.diagnostics) + list(clustering.diagnostics) + list(means.diagnostics)

        result_kwargs = dict(
            label_map=np.asarray(clustering.label_map), cluster_means=means,
            clustering=clustering, decomposition=decomp, payload=payload,
            config=self._config_dict(), diagnostics=diagnostics,
        )

        reference = self._resolve_reference(cfg.reference)
        if cfg.beam_energy_kev is None or reference is None:
            diagnostics.append(Diagnostic(
                "info", "minerals_skipped",
                "quantification + matching not run: set beam_energy_kev and a "
                "reference to enable them. Clusters and cluster spectra are returned."))
            result_kwargs["provenance"] = self._provenance(cfg, decomp, clustering, reference)
            return PipelineResult(**result_kwargs)

        # peaks -> quantification -> reliability -> mineral matching
        try:
            minerals_bundle = self._quantify_and_match(
                payload, means, reference, cfg, diagnostics,
                raw_payload=raw_payload, clustering=clustering)
        except AnalysisDependencyError as exc:
            diagnostics.append(Diagnostic(
                "warning", "minerals_skipped_dependency",
                f"quantification + matching skipped: {exc}"))
            result_kwargs["provenance"] = self._provenance(cfg, decomp, clustering, reference)
            return PipelineResult(**result_kwargs)

        peaks, quant, reliability, minerals = minerals_bundle
        # classification (S7): turn matching evidence into species/family/unresolved
        # labels under the chosen policy. Evidence (minerals) is left untouched.
        from axiomm.analysis.mineralogy.classify import classify_clusters
        policy = self._resolve_classification(cfg, diagnostics)
        labels = classify_clusters(minerals, reference, policy)
        phase_map = self._build_phase_map(clustering.label_map, labels)
        result_kwargs.update(
            peaks=peaks, quantification=quant, reliability=reliability,
            minerals=minerals, labels=labels, phase_map=phase_map,
            provenance=self._provenance(cfg, decomp, clustering, reference, policy),
        )
        return PipelineResult(**result_kwargs)

    # -- pluggable stage resolution ------------------------------------------
    def _resolve_reduction(self, cfg, diagnostics):
        """Return ``(decomposer, n_components)`` from ``cfg.reduction``.

        ``None`` -> today's seeded PCA. An instance is used as-is (it owns its
        own randomness). A name / ``{"name": ..., **ctor_kwargs}`` dict resolves
        through the S1 ``decomposers`` registry; the pipeline seed is threaded as
        ``random_state`` when the backend accepts it and the caller didn't set it.
        ``n_components`` stays the ``components`` knob unless the dict overrides it.
        """
        spec = cfg.reduction
        n_components = cfg.components
        if spec is None:
            from axiomm.analysis.decomposition.sklearn_pca import SklearnPCADecomposer
            return SklearnPCADecomposer(random_state=cfg.seed), n_components
        if hasattr(spec, "decompose"):
            diagnostics.append(Diagnostic(
                "info", "stage_instance_supplied",
                "reduction supplied as an instance; its own random_state governs "
                "reproducibility (the pipeline seed is not applied to it)."))
            return spec, n_components
        opts = {"name": spec} if isinstance(spec, str) else dict(spec)
        name = opts.pop("name")
        from axiomm.analysis.decomposition import decomposers
        cls = type(decomposers.get(name))  # registry yields instances; take the class
        if "n_components" in opts:
            n_components = opts.pop("n_components")
        if "random_state" not in opts and _accepts(cls, "random_state"):
            opts["random_state"] = cfg.seed
        return cls(**opts), n_components

    def _resolve_clustering(self, cfg, diagnostics):
        """Return a clusterer from ``cfg.clustering``.

        ``None`` -> today's seeded GMM. An instance is used as-is. A name /
        ``{"name": ..., **ctor_kwargs}`` dict resolves through the S2
        ``clusterers`` registry (which yields the class); ``n_clusters`` defaults
        to the ``groups`` knob and GMM backends are seeded from the pipeline seed.
        """
        spec = cfg.clustering
        if spec is None:
            return GMMClusterer(n_clusters=cfg.groups, config=GMMConfig(random_state=cfg.seed))
        if hasattr(spec, "cluster"):
            diagnostics.append(Diagnostic(
                "info", "stage_instance_supplied",
                "clustering supplied as an instance; its own n_clusters and "
                "random_state govern (the pipeline groups/seed are not applied to it)."))
            return spec
        opts = {"name": spec} if isinstance(spec, str) else dict(spec)
        name = opts.pop("name")
        from axiomm.analysis.clustering import clusterers
        cls = clusterers.get(name)  # registry yields the class
        # only fixed-k backends take n_clusters (GMM); density backends (HDBSCAN) don't
        if _accepts(cls, "n_clusters") and "n_clusters" not in opts:
            opts["n_clusters"] = cfg.groups
        if issubclass(cls, GMMClusterer) and "config" not in opts:
            opts["config"] = GMMConfig(random_state=cfg.seed)
        return cls(**opts)

    def _resolve_classification(self, cfg, diagnostics):
        """Return a :class:`ClassificationPolicy` from ``cfg.classification``.

        ``None`` -> the default ``ThresholdPolicy``. An instance is used as-is.
        A name / ``{"name": ..., **opts}`` dict resolves through the S7
        ``classifiers`` registry (a bare name yields the preset instance; a dict
        with extra keys constructs that policy class with the overrides).
        """
        from axiomm.analysis.mineralogy.classify import ThresholdPolicy, classifiers
        spec = cfg.classification
        if spec is None:
            return ThresholdPolicy()
        if hasattr(spec, "classify"):
            diagnostics.append(Diagnostic(
                "info", "stage_instance_supplied",
                "classification supplied as an instance; its own settings govern "
                "the labels (named presets are not applied to it)."))
            return spec
        opts = {"name": spec} if isinstance(spec, str) else dict(spec)
        name = opts.pop("name")
        base = classifiers.get(name)       # the preset instance, carrying its registered settings
        if not opts:
            return base
        # Layer only the explicit overrides ONTO the preset, so e.g.
        # {"name": "conservative", "species_floor": 0.9} keeps conservative's
        # family_floor / allow_family rather than reverting them to class defaults.
        # (Classification presets carry non-default settings, unlike the reduction/
        # clustering registries whose entries sit at their constructor defaults.)
        if not dataclasses.is_dataclass(base):
            raise PayloadValidationError(
                f"classification preset {name!r} does not accept option overrides.")
        try:
            return dataclasses.replace(base, **opts)   # re-runs the policy's validation
        except TypeError as exc:
            raise PayloadValidationError(
                f"invalid option(s) for classification preset {name!r}: {exc}") from exc

    # -- stages --------------------------------------------------------------
    def _cations_for_quant(self, payload, reference, cfg, diagnostics):
        """In-range, honestly-filtered cations + the signal axis (single-energy path)."""
        signal_axis = _signal_axis(payload)
        emin, emax = _signal_range(signal_axis)
        cations = self._filter_cations(
            reference.cations_in_range(emin, emax), reference, cfg, diagnostics,
            where=f"the energy range [{emin:.2f}, {emax:.2f}] keV")
        return cations, signal_axis

    def _filter_cations(self, cations, reference, cfg, diagnostics, *, where):
        """Honest quantification: drop user-excluded interferents, then refuse to
        quantify emission lines the detector cannot resolve (report them, never guess
        which element a blended peak belongs to). ``where`` names the range for errors."""
        cations = list(cations)
        if cfg.exclude_elements:
            dropped = sorted(c for c in cations if c in cfg.exclude_elements)
            cations = [c for c in cations if c not in cfg.exclude_elements]
            if dropped:
                diagnostics.append(Diagnostic(
                    "info", "elements_excluded",
                    f"excluded from quantification by request: {dropped}."))
        for group in detect_line_overlaps(reference.line_energies(cations),
                                          cfg.line_resolution_kev):
            es = reference.line_energies(group)
            diagnostics.append(Diagnostic(
                "warning", "line_overlap",
                "emission lines overlap within "
                f"{cfg.line_resolution_kev} keV and cannot be resolved ("
                + ", ".join(f"{s} {es[s]:.3f} keV" for s in group)
                + "); excluded from the composition — resolve by excluding the "
                "interfering element via exclude_elements."))
            cations = [c for c in cations if c not in group]
        if cfg.reference_element not in cations:
            raise PayloadValidationError(
                f"reference_element {cfg.reference_element!r} is not available for "
                f"quantification: no line in {where}, or it was excluded / lost to a line "
                "overlap; choose a measurable, resolved reference_element.")
        return cations

    def _quant_elements(self, reference, cation_refs):
        """The element refs to quantify: the cations plus O when the reference has it."""
        quant_elements = list(cation_refs)
        if "O" in reference.elements:
            quant_elements.append(reference.elements["O"])
        return quant_elements

    def _resolve_energy_selection(self, cfg):
        """The fusion per-element energy-selection policy: a name, a policy instance, or
        ``None`` (the default ``best_excited``). ``select_energies`` resolves a name."""
        return cfg.energy_selection

    def _quantify_and_match(self, payload, means, reference, cfg, diagnostics,
                            *, raw_payload=None, clustering=None):
        cations, signal_axis = self._cations_for_quant(payload, reference, cfg, diagnostics)
        rules = getattr(cfg, "composition_rules", None)
        corrected = rules is not None and getattr(rules, "kfactor_mode", None) == "matrix_corrected"
        # The corrected (semi-quant accuracy) path uses the constrained local-fit extractor by
        # default: a fixed energy window captures an energy-dependent fraction of each line and
        # biases cation ratios; the local fit removes that. The default/uncorrected path keeps the
        # frozen net-intensity extractor (so its composition is unchanged).
        measurer = None
        if corrected and getattr(rules, "peak_extraction", "net_window") == "local_fit":
            from axiomm.analysis.peaks.local_fit import LocalFitConfig, LocalFitMeasurer
            measurer = LocalFitMeasurer(LocalFitConfig(
                noise_kev=rules.resolution_noise_kev, fano=rules.resolution_fano,
                window_sigma=rules.peak_fit_window_sigma,
                detection_z=getattr(rules, "detection_z", 3.0)))
        # The monitor-normalized cluster means no longer have per-channel variance equal to their
        # counts. When a raw payload is available (corrected/local-fit path), build the counting basis
        # and (1) give the reported-intensity fit its corrected-mean counting variance so net_sigma is
        # the reported net's own 1-sigma, and (2) grade detection on the RAW SUMMED photons (full
        # sqrt(M) counting evidence). The quantified net stays the normalized intensity.
        channel_variance = None
        counting_basis = None
        if corrected and measurer is not None and raw_payload is not None and clustering is not None:
            counting_basis = compute_cluster_counting_basis(
                clustering, raw_payload,
                correction_factors=_applied_correction_factors(raw_payload, cfg.normalize))
            channel_variance = counting_basis.counting_variance
        peaks = measure_peaks(means, signal_axis, reference, measurer=measurer,
                              channel_variance=channel_variance)
        if counting_basis is not None:
            photon_sum_means = ClusterMeanSpectra(
                means=counting_basis.photon_sums, pixel_counts=counting_basis.pixel_counts,
                cluster_ids=counting_basis.cluster_ids, n_clusters=counting_basis.n_clusters)
            sum_graded = measure_peaks(photon_sum_means, _signal_axis(raw_payload), reference,
                                       measurer=measurer)
            peaks = _grade_on_counting_basis(peaks, sum_graded)

        quant_elements = self._quant_elements(reference, reference.element_refs(cations))
        if corrected:
            # Opt-in matrix/detector-corrected composition. The frozen uncorrected
            # path (else branch) is unchanged. Each cluster's peak set is quantified
            # with its own iteratively refined effective k-factors.
            from axiomm.analysis.quant import quantify_matrix_corrected
            quant_list, k, unconverged, sec_unavailable, ref_unusable = [], None, [], [], []
            for ps in peaks:
                _cid = getattr(ps, "cluster_id", None)            # explicit None check: cluster 0 is valid
                _cid = int(_cid) if _cid is not None else -1
                try:
                    qc, k, info = quantify_matrix_corrected(
                        ps, quant_elements, excitation_kev=cfg.beam_energy_kev,
                        reference=cfg.reference_element, rules=rules)
                except PayloadValidationError as exc:
                    # This cluster cannot be quantified (e.g. its reference line is not detected here).
                    # Return an explicit unavailable result for THIS cluster instead of failing the
                    # whole map; a neighbouring cluster with a usable reference is unaffected.
                    quant_list.append(_unquantifiable_cluster(ps, cfg.reference_element, str(exc)))
                    ref_unusable.append((_cid, str(exc)))
                    continue
                quant_list.append(qc)
                if not info.get("converged", True):
                    unconverged.append((_cid, info.get("final_max_delta_wt%")))
                sec = info.get("secondary_fluorescence")
                if sec is not None and not sec.get("applied", True):
                    # secondary fluorescence was requested but a per-line fisx calculation was
                    # unavailable; the correction was NOT applied (no silent unity) — record it.
                    bad = sorted(s for s, st in sec.get("enhancement_status", {}).items()
                                 if st == "unavailable")
                    sec_unavailable.append((_cid, bad))
            quant = tuple(quant_list)
            if k is None:
                k = compute_k_factors(reference.element_refs(cations),
                                      excitation_kev=cfg.beam_energy_kev, reference=cfg.reference_element)
            diagnostics.append(Diagnostic(
                "info", "composition_matrix_corrected",
                f"matrix-corrected composition (opt-in, {len(quant)} clusters); "
                "detector/geometry parameters are declared assumptions, not metadata — "
                "semi-quantitative, not standards-validated."))
            unconverged_ids = ({cid for cid, _ in unconverged} | {cid for cid, _ in sec_unavailable}
                               | {cid for cid, _ in ref_unusable})
            if ref_unusable:
                diagnostics.append(Diagnostic(
                    "warning", "composition_reference_unusable",
                    f"the reference line was not usable for {len(ref_unusable)} cluster(s); those "
                    "clusters return an explicit unavailable composition (exploratory only) and the "
                    "rest of the map is unaffected."))
            if unconverged:
                # Explicit signal: the self-consistent loop did not converge for some clusters.
                # The composition is still returned (as exploratory only), never as a reportable
                # corrected estimate, and cannot drive a confident mineral assignment (below).
                diagnostics.append(Diagnostic(
                    "warning", "composition_correction_not_converged",
                    f"matrix correction did not converge for {len(unconverged)} cluster(s) "
                    f"(max residual wt% {max((d for _, d in unconverged if d is not None), default=float('nan')):.3g}); "
                    "their corrected composition is exploratory only — raise iterations or widen tol."))
            if sec_unavailable:
                # Secondary fluorescence was requested but could not be computed for some clusters;
                # the correction was not applied there. Those clusters are exploratory only (never a
                # reportable corrected estimate), exactly as for non-convergence.
                lines = sorted({s for _, bad in sec_unavailable for s in bad})
                diagnostics.append(Diagnostic(
                    "warning", "secondary_fluorescence_unavailable",
                    f"secondary-fluorescence enhancement could not be computed for "
                    f"{len(sec_unavailable)} cluster(s) (line(s): {', '.join(lines) or 'n/a'}); the "
                    "correction was not applied and their corrected composition is exploratory only."))
        else:
            unconverged_ids = set()
            k = compute_k_factors(reference.element_refs(cations),
                                  excitation_kev=cfg.beam_energy_kev, reference=cfg.reference_element)
            quant = quantify_cluster_means(list(peaks), k, quant_elements, reference_name=reference.name)
        # The net-count floor is a counting-statistics screen — "how many photons were counted" — so
        # grade it on the RAW SUMMED photons over the cluster's valid pixels, NOT the per-pixel raw
        # mean (which ignores sqrt(M)) nor the monitor-normalized quant intensities (whose magnitude
        # no longer reflects counted photons). The weight percents still come from the normalized
        # quant; only the floor's counting basis is the summed photons.
        counting_nets = None
        if raw_payload is not None and clustering is not None:
            cb = counting_basis if counting_basis is not None else compute_cluster_counting_basis(
                clustering, raw_payload,
                correction_factors=_applied_correction_factors(raw_payload, cfg.normalize))
            photon_sum_means = ClusterMeanSpectra(
                means=cb.photon_sums, pixel_counts=cb.pixel_counts,
                cluster_ids=cb.cluster_ids, n_clusters=cb.n_clusters)
            counting_nets = {int(ps.cluster_id): {m.label: m.net for m in ps.measurements}
                             for ps in measure_peaks(photon_sum_means, _signal_axis(raw_payload),
                                                     reference)}
        reliability = assess_cluster_reliability(
            list(quant), means, config=cfg.reliability or ReliabilityConfig(),
            counting_nets=counting_nets)
        # Downstream enforcement of correction failure: a non-converged corrected cluster can never
        # be a 'reportable_estimate' (so matching cannot make a confident assignment from it); it is
        # downgraded to 'exploratory_only', preserving the exploratory composition.
        if unconverged_ids:
            reliability = _downgrade_unconverged_reliability(reliability, unconverged_ids)

        from axiomm.analysis.mineralogy.match import MatchConfig, match_clusters
        minerals = match_clusters(list(quant), reference, reliabilities=list(reliability),
                                  config=cfg.match or MatchConfig())
        diagnostics += list(k.diagnostics)
        return peaks, quant, reliability, minerals

    # -- multi-energy fusion path (S8, opt-in) -------------------------------
    def _run_fused(self, group) -> PipelineResult:
        """Run the analysis over a co-registered multi-energy map group: each
        element is quantified from the energy that best excites it. The
        single-payload path (``run`` above) is untouched."""
        from axiomm.analysis.fusion import verify_registration
        cfg = self.config
        # The opt-in matrix-corrected composition is validated only for the single-energy
        # path. Rather than silently apply the uncorrected quant when the user asked for
        # the correction, fail clearly on the multi-energy/fused path (explicit, not silent).
        rules = getattr(cfg, "composition_rules", None)
        if rules is not None and getattr(rules, "kfactor_mode", None) == "matrix_corrected":
            raise PayloadValidationError(
                "composition_rules kfactor_mode='matrix_corrected' is not supported on the "
                "multi-energy/fused path (it is validated for single-energy only). Run a "
                "single-energy map, or omit composition_rules (uncorrected) for fusion.")
        diagnostics: list[Diagnostic] = []
        diagnostics += verify_registration(group)   # raises RegistrationError on a grid mismatch

        # Normalize each map (I0 / dead-time), then cluster once on the highest-energy
        # map (broadest mid-Z contrast); the shared labels apply to every map.
        ems = sorted(group, key=lambda m: m.excitation_kev)
        payloads = {em.excitation_kev: (self._normalize_payload(em.payload, diagnostics)
                                        if cfg.normalize else em.payload) for em in ems}
        cluster_basis = (f"the {ems[-1].excitation_kev} keV map"
                         if cfg.fusion_clustering == "primary" or len(payloads) == 1
                         else "fused features from all energies")
        diagnostics.append(Diagnostic(
            "info", "fusion_engaged",
            f"multi-energy fusion over {sorted(payloads)} keV; clustering on {cluster_basis}."))
        # Default multi-energy behaviour is the conservative baseline: cluster on the primary
        # (highest-energy) map and apply NO automatic bridge cross-calibration
        # (``fusion_clustering="primary"`` + ``fusion_cross_cal="none"``). The cross-energy
        # comparability guard (#3, below) still puts the fused composition on a per-incident-photon
        # scale. Opting into fused clustering and/or the bridge is EXPERIMENTAL: a single per-energy
        # bridge scalar is a coarse model and fused clustering mixes energies' loadings, so the
        # cross-energy wt% is not guaranteed comparable. Flag that choice loudly (reports + saved
        # provenance), never silently.
        experimental = cfg.fusion_clustering == "fused" or cfg.fusion_cross_cal == "bridge"
        if experimental:
            diagnostics.append(Diagnostic(
                "warning", "fusion_experimental",
                "multi-energy fusion cross-energy composition is EXPERIMENTAL: fused clustering "
                "and/or bridge cross-calibration are active (the conservative default is "
                "primary-map clustering with no bridge), so the fused composition is not "
                "guaranteed to be on a common physical scale. Treat the composition as "
                "exploratory; phase identification is more robust than the cross-energy wt%."))
        primary = payloads[ems[-1].excitation_kev]

        reducer, n_components = self._resolve_reduction(cfg, diagnostics)
        clusterer = self._resolve_clustering(cfg, diagnostics)
        decomp, cluster_features = self._fused_cluster_features(
            payloads, primary, reducer, n_components, cfg, diagnostics)
        clustering = clusterer.cluster(cluster_features)
        means = compute_cluster_means(clustering, primary)
        diagnostics += list(decomp.diagnostics) + list(clustering.diagnostics) + list(means.diagnostics)

        result_kwargs = dict(
            label_map=np.asarray(clustering.label_map), cluster_means=means,
            clustering=clustering, decomposition=decomp, payload=primary,
            config=self._config_dict(), diagnostics=diagnostics,
        )
        reference = self._resolve_reference(cfg.reference)
        if reference is None:
            diagnostics.append(Diagnostic(
                "info", "minerals_skipped",
                "fusion needs a reference to quantify + match; clusters returned."))
            result_kwargs["provenance"] = self._provenance(
                cfg, decomp, clustering, reference, fusion_experimental=experimental)
            return PipelineResult(**result_kwargs)

        # Cross-energy comparability guard (#3): the fused QUANT uses a cross-map
        # normalisation (per-incident-photon, no per-map median) so exposure/monitor
        # differences cancel. Without a usable intensity_norm on every map (or with
        # normalization off) comparability cannot be established -> withhold the fused
        # COMPOSITION, keep clusters + per-acquisition evidence.
        quant_payloads: dict = {}
        quant_masks: dict = {}
        comparable = bool(cfg.normalize)
        for em in ems:
            qp, mask, ok = (self._normalize_cross_map(em.payload, diagnostics)
                            if cfg.normalize else (None, None, False))
            quant_payloads[em.excitation_kev] = qp
            quant_masks[em.excitation_kev] = mask
            comparable = comparable and ok
        if not comparable:
            diagnostics.append(Diagnostic(
                "warning", "fusion_composition_withheld",
                "cross-energy comparability could not be established (a map lacks a usable "
                "intensity_norm, or normalization is off), so fused composition is WITHHELD; "
                "clusters and per-acquisition evidence are returned. Normalise the maps "
                "comparably, or quantify each acquisition single-energy."))
            result_kwargs["provenance"] = self._provenance(
                cfg, decomp, clustering, reference, fusion_experimental=experimental)
            return PipelineResult(**result_kwargs)
        # Per-cluster support guard (#3 robustness): a cluster whose pixels are ALL
        # invalid-divisor in one arm has a NaN mean there, which the peak measurer would
        # reject — aborting the whole run on one dead region. Detect it and WITHHOLD
        # composition (clusters + evidence retained), consistent with the comparability
        # guard, rather than crashing. Retaining the UNAFFECTED clusters while withholding
        # only the affected ones is a deferred refinement (fusion design spec §13).
        labels_flat = np.asarray(clustering.labels).reshape(-1)
        missing = [(em.excitation_kev, int(cid))
                   for em in ems if quant_masks.get(em.excitation_kev) is not None
                   for cid in np.asarray(means.cluster_ids)
                   if (labels_flat == cid).any()
                   and not ((labels_flat == cid)
                            & np.asarray(quant_masks[em.excitation_kev], dtype=bool).reshape(-1)).any()]
        if missing:
            where = ", ".join(f"cluster {c} @ {e} keV" for e, c in missing)
            diagnostics.append(Diagnostic(
                "warning", "fusion_cluster_support_missing",
                f"{where}: a whole cluster has no valid (finite, positive-divisor) pixels in that "
                "map, so its fused composition cannot be measured there; composition is WITHHELD "
                "(clusters and per-acquisition evidence retained) rather than aborting the run. "
                "Supply comparable normalisation for every cluster, or quantify single-energy."))
            result_kwargs["provenance"] = self._provenance(
                cfg, decomp, clustering, reference, fusion_experimental=experimental)
            return PipelineResult(**result_kwargs)
        try:
            bundle = self._quantify_and_match_fused(
                group, quant_payloads, quant_masks, clustering, means, reference, cfg, diagnostics)
        except AnalysisDependencyError as exc:
            diagnostics.append(Diagnostic(
                "warning", "minerals_skipped_dependency",
                f"fused quantification + matching skipped: {exc}"))
            result_kwargs["provenance"] = self._provenance(
                cfg, decomp, clustering, reference, fusion_experimental=experimental)
            return PipelineResult(**result_kwargs)

        peaks, quant, reliability, minerals = bundle
        from axiomm.analysis.mineralogy.classify import classify_clusters
        policy = self._resolve_classification(cfg, diagnostics)
        labels = classify_clusters(minerals, reference, policy)
        phase_map = self._build_phase_map(clustering.label_map, labels)
        result_kwargs.update(
            peaks=peaks, quantification=quant, reliability=reliability,
            minerals=minerals, labels=labels, phase_map=phase_map,
            provenance=self._provenance(cfg, decomp, clustering, reference, policy,
                                        fusion_experimental=experimental),
        )
        return PipelineResult(**result_kwargs)

    def _fused_cluster_features(self, payloads, primary, reducer, n_components, cfg, diagnostics):
        """Return ``(primary_decomposition, features_to_cluster_on)``.

        ``fusion_clustering="primary"`` (the default) clusters on the highest-energy
        map alone — one segmentation, no cross-energy mixing. The opt-in
        ``"fused"`` mode instead clusters on the standardized, concatenated
        per-energy loadings, so a phase distinguished only at a low energy (e.g.
        P-rich apatite) can form its own cluster, at the cost of mixing energies'
        features. The reported decomposition is always the primary map's, for a
        consistent single-energy scree/factors view."""
        primary_decomp = reducer.decompose(primary, n_components=n_components)
        if cfg.fusion_clustering != "fused" or len(payloads) == 1:
            return primary_decomp, primary_decomp
        from types import SimpleNamespace
        blocks = []
        for e in sorted(payloads):
            d = (primary_decomp if payloads[e] is primary
                 else reducer.decompose(payloads[e], n_components=n_components))
            loadings = np.asarray(d.loadings, dtype=float)
            std = loadings.std(axis=0, keepdims=True)
            blocks.append((loadings - loadings.mean(axis=0, keepdims=True)) / np.where(std > 0, std, 1.0))
        features = SimpleNamespace(loadings=np.hstack(blocks), nav_shape=primary_decomp.nav_shape)
        diagnostics.append(Diagnostic(
            "info", "fusion_clustering_fused",
            f"clustered on fused features from {sorted(payloads)} keV "
            f"({features.loadings.shape[1]} combined components) so low-energy-only "
            "phases can separate."))
        return primary_decomp, features

    def _quantify_and_match_fused(self, group, payloads, quant_masks, clustering, primary_means,
                                  reference, cfg, diagnostics):
        from axiomm.analysis.fusion import (
            bridge_cross_calibration,
            fuse_peak_sets,
            fused_k_factors,
            select_energies,
        )
        from axiomm.analysis.fusion.selection import element_edge_kev
        # Eligible cations = union of each map's in-range cations (maps may span
        # different energy ranges / calibrations), then the usual honest filtering.
        ranges = [_signal_range(_signal_axis(p)) for p in payloads.values()]
        union = set().union(*[set(reference.cations_in_range(lo, hi)) for lo, hi in ranges])
        cations = self._filter_cations(
            sorted(union), reference, cfg, diagnostics,
            where=f"any map's range (union {[(round(lo, 2), round(hi, 2)) for lo, hi in ranges]} keV)")
        element_refs = reference.element_refs(cations)

        # Measure every cation on each energy's cluster means, each map on its OWN
        # spectral axis (never the primary's), so differently-calibrated maps integrate
        # at the right channels.
        per_energy_peaks = {
            e: tuple(measure_peaks(
                compute_cluster_means(clustering, payload, valid_mask=quant_masks.get(e)),
                _signal_axis(payload), reference))
            for e, payload in payloads.items()
        }
        # Raw net counts per energy for the COUNTING-STATISTICS screen (#4): reliability's net-count
        # floor and the bridge eligibility are counting screens ("how many photons were counted"), so
        # they read the RAW SUMMED photons over each cluster's valid pixels (full sqrt(M) counting
        # evidence) — not the per-pixel raw mean, nor the monitor-normalized intensities fused into the
        # quant. Same valid masks as the quant means, each map on its own axis.
        raw_by_e = {em.excitation_kev: em.payload for em in group}

        def _summed_photon_peaks(raw_payload, e):
            cb = compute_cluster_counting_basis(
                clustering, raw_payload, valid_mask=quant_masks.get(e),
                correction_factors=_pixel_correction_factors(raw_payload))
            sums = ClusterMeanSpectra(means=cb.photon_sums, pixel_counts=cb.pixel_counts,
                                      cluster_ids=cb.cluster_ids, n_clusters=cb.n_clusters)
            return measure_peaks(sums, _signal_axis(raw_payload), reference)

        per_energy_raw = {
            e: {int(ps.cluster_id): {m.label: m.net for m in ps.measurements}
                for ps in _summed_photon_peaks(raw_by_e[e], e)}
            for e in payloads
        }
        rel_cfg = cfg.reliability or ReliabilityConfig()
        cluster_ids = [int(c) for c in primary_means.cluster_ids]
        # Choose each element's source by JOINT ELIGIBILITY — an acquisition must both excite the
        # element AND cover its line (within that map's spectral window). The policy ranks only
        # among eligible acquisitions, so a preferred-but-uncovered source falls back to the next
        # eligible one rather than discarding a measurable alternative. ``reasons`` names why an
        # element has no source (not_excited vs out_of_coverage).
        range_by_e = {e: _signal_range(_signal_axis(p)) for e, p in payloads.items()}
        source_energy, sel_reasons, sel_diag = select_energies(
            group, element_refs, policy=self._resolve_energy_selection(cfg), coverage=range_by_e)
        diagnostics += sel_diag
        if source_energy.get(cfg.reference_element) is None:
            raise PayloadValidationError(
                f"reference_element {cfg.reference_element!r} has no eligible acquisition in the "
                "group (not excited above its edge, or its line is outside every exciting map's "
                "spectral window); choose a reference measurable by one of the energies.")
        # Bridge-element cross-calibration: elements measurable at >1 energy set a
        # per-energy scale that rebalances the light-vs-mid-Z footing (folded into k).
        scale = bridge_status = None
        if cfg.fusion_cross_cal == "bridge":
            per_energy_net = {
                e: {ps.cluster_id: {m.label: m.net for m in ps.measurements} for ps in psets}
                for e, psets in per_energy_peaks.items()}
            cluster_weights = {int(cid): int(pc) for cid, pc
                               in zip(primary_means.cluster_ids, primary_means.pixel_counts, strict=True)}
            # Reliability-screened eligibility (#4): only (element, energy, cluster) points whose
            # RAW net clears the element's count floor may set the scale — not merely net>0.
            eligible = {(r.symbol, e, cid)
                        for e in payloads for cid in cluster_ids for r in element_refs
                        if per_energy_raw.get(e, {}).get(cid, {}).get(r.symbol, -1.0)
                        >= rel_cfg.floor_for(r.symbol)}
            scale, bridge_status, cc_diag = bridge_cross_calibration(
                per_energy_net, element_refs, list(payloads),
                reference_energy=source_energy[cfg.reference_element], edge_fn=element_edge_kev,
                cluster_weights=cluster_weights, dispersion_limit=cfg.bridge_dispersion_limit,
                on_low_confidence=cfg.bridge_low_confidence, eligible=eligible)
            diagnostics += cc_diag
        fused_peaks = fuse_peak_sets(per_energy_peaks, source_energy)
        source_refs = [r for r in element_refs if source_energy.get(r.symbol) is not None]
        k = fused_k_factors(source_refs, source_energy, reference=cfg.reference_element,
                            scale=scale, cross_energy_status=bridge_status)
        quant_elements = self._quant_elements(reference, source_refs)
        quant = quantify_cluster_means(list(fused_peaks), k, quant_elements, reference_name=reference.name)
        # Coverage-aware source eligibility (B1, corrected): record WHY a reference cation has no
        # composition, using the joint-eligibility reasons from selection — ``not_excited`` (no
        # acquisition excites it) vs ``out_of_coverage`` (excited, but no exciting acquisition
        # covers its line). An element WITH an eligible source is always measured there (its line is
        # in range), so it keeps its measured status (measured_positive / measured_zero) and is not
        # overwritten. A physical/instrument limit must read differently from a measured absence.
        if sel_reasons:
            quant = tuple(dataclasses.replace(
                q, observation_status=_refine_observation(q.observation_status, sel_reasons))
                for q in quant)
        # Source-aware counting basis (#4): grade each element's net-count floor against the RAW
        # counts in the map that actually measured it (its source energy), not always the primary
        # map. The weight percents stay from the fused quant; only the floor's input is source-raw.
        counting_nets = {cid: {} for cid in cluster_ids}
        for r in source_refs:
            raw_e = per_energy_raw.get(source_energy.get(r.symbol), {})
            for cid in cluster_ids:
                net = raw_e.get(cid, {}).get(r.symbol)
                if net is not None:
                    counting_nets[cid][r.symbol] = net
        reliability = assess_cluster_reliability(
            list(quant), primary_means, config=rel_cfg, counting_nets=counting_nets)
        from axiomm.analysis.mineralogy.match import MatchConfig, match_clusters
        minerals = match_clusters(list(quant), reference, reliabilities=list(reliability),
                                  config=cfg.match or MatchConfig())
        diagnostics += list(k.diagnostics)
        return fused_peaks, quant, reliability, minerals

    def _build_phase_map(self, label_map, labels):
        """Per-pixel phase names from the S7 classification labels (UNRESOLVED
        where the policy abstained)."""
        name_by = {int(lab.cluster_id): (UNRESOLVED if lab.level == "unresolved" else lab.name)
                   for lab in labels}
        label_map = np.asarray(label_map)
        phase = np.full(label_map.shape, UNRESOLVED, dtype=object)
        for cid, name in name_by.items():
            phase[label_map == cid] = name
        return phase

    # -- helpers -------------------------------------------------------------
    def _resolve_reference(self, reference):
        if reference is None:
            return None
        if isinstance(reference, str):
            from axiomm.analysis.reference import get_reference
            return get_reference(reference)
        return reference

    def _config_dict(self) -> dict:
        c = self.config
        return {"groups": c.groups, "components": c.components,
                "reduction": _stage_name(c.reduction, "pca"),
                "clustering": _stage_name(c.clustering, "gmm"),
                "reference": c.reference if isinstance(c.reference, str) else getattr(c.reference, "name", "custom"),
                "beam_energy_kev": c.beam_energy_kev,
                "reference_element": c.reference_element, "seed": c.seed,
                "classification": _stage_name(c.classification, "family_aware"),
                # effective settings that change the result — needed to reproduce a run
                "normalize": c.normalize,
                "exclude_elements": sorted(c.exclude_elements),
                "line_resolution_kev": c.line_resolution_kev,
                "fusion_clustering": c.fusion_clustering,
                "fusion_cross_cal": c.fusion_cross_cal,
                "bridge_dispersion_limit": c.bridge_dispersion_limit,
                "bridge_low_confidence": c.bridge_low_confidence,
                "energy_selection": _stage_name(c.energy_selection, "best_excited"),
                # effective composition rules (None = frozen uncorrected default); recorded
                # so a run reproduces and the report/exports carry the correction settings.
                "composition_rules": (dataclasses.asdict(c.composition_rules)
                                      if c.composition_rules is not None else None),
                # readable {setting: {value, source}} for the instrument geometry, so the
                # report/exports show each value's origin (user / metadata / assumption).
                "composition_geometry_provenance": (
                    c.composition_rules.geometry_provenance()
                    if getattr(c.composition_rules, "geometry_provenance", None) else None)}

    def _provenance(self, cfg, decomp, clustering, reference, policy=None,
                    *, fusion_experimental=None) -> dict:
        prov = {
            "tool": "axiomm.pipeline", "software_version": _AXIOMM_VERSION,
            "config": self._config_dict(),
            "decomposition": dict(decomp.provenance.params) if decomp.provenance else {},
            "clustering": dict(clustering.provenance.params) if clustering.provenance else {},
            "classification": policy.params() if policy is not None else None,
            "reference_name": getattr(reference, "name", None),
            "reference_version": getattr(reference, "version", None),
            "beam_energy_kev": cfg.beam_energy_kev,
        }
        if fusion_experimental is not None:
            # carried into saved/exported results so the experimental status travels with them
            prov["fusion_experimental"] = bool(fusion_experimental)
        return prov


def _accepts(cls, param: str) -> bool:
    """Whether ``cls.__init__`` takes a keyword named ``param``."""
    try:
        return param in inspect.signature(cls.__init__).parameters
    except (TypeError, ValueError):  # pragma: no cover - builtins without a signature
        return False


def _stage_name(spec, default: str) -> str:
    """A short, provenance-friendly name for a stage spec."""
    if spec is None:
        return default
    if isinstance(spec, str):
        return spec
    if isinstance(spec, dict):
        return spec.get("name", "custom")
    return type(spec).__name__


def run(source, **kwargs) -> PipelineResult:
    """Convenience: ``axiomm.pipeline.run("map.bcf", beam_energy_kev=20)``."""
    return Pipeline(**kwargs).run(source)


__all__ = ["Pipeline", "run"]
