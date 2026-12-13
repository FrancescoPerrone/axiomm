# Capability-to-UI checklist

Each user-facing capability records its public API entry point, configuration fields, result/status
fields, intended future UI representation, and a concrete verification criterion. UI work is a
**separate milestone** — this file only records what the UI must eventually expose. The API
capability is implemented and tested in the package now.

Status legend: **API** = implemented + tested in the package; **UI** = deferred to the UI milestone.

---

## 1. Peak evidence grading (detection / uncertainty)
- **API entry point:** `axiomm.analysis.peaks.LocalFitMeasurer` (produces graded
  `PeakMeasurement`s); grade helper internal.
- **Config fields:** `LocalFitConfig.detection_z` (critical level in sigma; default 3.0; units:
  multiples of the net's 1-sigma). Also `noise_kev`, `fano`, `eps_kev`, `window_sigma`,
  `chi2_regime_threshold` (window reduced-χ² boundary for the uncertainty regime; default 2.0).
- **Result / status fields:** `PeakMeasurement.net_sigma` (1-sigma COUNTING uncertainty on net) and
  `PeakMeasurement.detection` ∈ `DETECTION_STATUSES` = {detected, below_detection, measured_zero,
  unavailable, unknown}. Provenance: `detection_z`, `detection_criterion`.
- **Verification criterion:** on a spectrum with a line that has no injected peak, that line's
  `detection` is `below_detection`/`measured_zero` (never `detected`) and its raw `net` is
  unchanged by the grade. (`tests/analysis/test_local_fit.py::test_local_fit_grades_evidence_and_reports_uncertainty`.)

## 1a2. Cluster-aggregation counting basis (QI01/QI02 repair)
- **API entry points:** `axiomm.analysis.clustering.compute_cluster_counting_basis(result, raw_source,
  *, valid_mask, correction_factors)` → `ClusterCountingBasis(photon_sums, counting_variance,
  pixel_counts, correction_factors_uniform, …)`; `LocalFitMeasurer.measure(..., channel_variance=)`;
  `measure_peaks/measure_cluster_means(..., channel_variance=)`. Wired in the corrected pipeline quant
  path and the fused counting screen.
- **What each quantity means (state wherever shown):**
  - **Detection** is graded on the RAW SUMMED photons `Σ_r X_r` over the cluster's valid pixels
    (Poisson), so aggregating M pixels raises detection significance by √M (previously graded on the
    per-pixel mean, which discarded that √M — a conservative under-detection).
    `PeakMeasurement.detection_significance` carries that raw-count `net/net_sigma` EXPLICITLY, kept
    separate from `net_sigma`.
  - **`net_sigma`** is the 1-sigma of the REPORTED (normalised / corrected-mean) `net` on its OWN
    basis: the counting variance `Σ_r a_r² λ_r / M²` (estimated `λ_r = X_r`) propagated through the
    fit, where `a_r` is the known per-pixel correction factor (`median/divisor`). So `net_sigma/net`
    is a valid relative uncertainty and is never a raw-count sigma divided by a normalised net.
  - **Excluded, kept identifiable:** `net_sigma` does NOT include the uncertainty of the correction
    factors `a_r` themselves (monitor/detector); when those have a known uncertainty it must be
    carried separately, not folded in. A shared monitor cancels in a within-acquisition ratio; a
    cross-acquisition ratio carries the monitor cross-calibration.
- **Direct-spectrum behaviour unchanged:** with no aggregation / no `channel_variance`, the extractor
  is byte-identical (Poisson-on-value); the public single-spectrum API and saved files are unaffected.
- **Verification criterion:** a sum and a correctly-represented mean of the same photons give the same
  area and counting significance after unit conversion; significance grows as √M as independent pixels
  are added; `counting_variance = Σ_r a_r² X_r / M²` for unequal `a_r`.
  (`tests/analysis/test_clustering_means.py::test_counting_basis_*`,
  `tests/analysis/test_local_fit.py::test_channel_variance_*`, the installed demo
  `docs/examples/cluster_counting_basis.py`.)

## 1b. Area-uncertainty regime (counting vs model-limited)
- **API entry point:** `LocalFitMeasurer.measure(...)` populates it on every fitted `PeakMeasurement`;
  surfaced in the readiness report per line (`LineReadiness.uncertainty_regime`,
  `READINESS_UI_FIELDS["lines"]`) and persisted by the peaks v2 JSON adapter.
- **Config fields:** `LocalFitConfig.chi2_regime_threshold` (serialisable; recorded in provenance
  with `uncertainty_regime_criterion`).
- **Result / status fields:** `PeakMeasurement.fit_reduced_chi2` (window goodness of fit),
  `PeakMeasurement.net_sigma_expanded` (= `net_sigma·√(max(reduced_chi2,1))`, never below
  `net_sigma`), `PeakMeasurement.uncertainty_regime` ∈ `UNCERTAINTY_REGIMES` = {counting_limited,
  model_limited, undetermined}. `net_sigma` stays counting-only, so detection, ratios and withholding
  are unchanged — this is an added uncertainty read-out, not a re-weighting.
- **What each uncertainty includes (state wherever it is shown):** `net_sigma` = counting statistics
  ONLY (random scatter); it excludes line-shape, background, overlap and calibration, so it is a LOWER
  BOUND on the total area uncertainty. `net_sigma_expanded` inflates it for the misfit the window can
  SEE; it still omits a bias from a well-fitting-but-wrong model and calibration, so it is a partial
  floor, not a calibrated total. `uncertainty_regime` is a FIT DIAGNOSTIC, not an accuracy verdict —
  `counting_limited` means only that the residual is consistent with counting noise (a well-fitting
  model can still be biased, e.g. the sulfur counterexample in the audit).
- **Intended UI representation (deferred):** the per-line net ± σ chip shows the **counting** σ by
  default, labelled as counting-only (not a total-uncertainty interval); when the regime is
  `model_limited`, mark the interval as a floor (e.g. a "⚠ model-limited" tag or a hatched extension
  out to `net_sigma_expanded`) with the window reduced-χ² on hover. `counting_limited` renders as a
  plain counting interval WITHOUT implying the area is accurate; `undetermined` carries no interval
  claim. A propagated ratio uncertainty (e.g. "±0.1%") is likewise counting-only and must be labelled
  so when model uncertainty is unquantified.
- **Verification criterion:** a clean Gaussian + counting noise is `counting_limited` with
  `net_sigma_expanded ≈ net_sigma`; a peak with an unmodelled low-energy tail at high counts is
  `model_limited` with `fit_reduced_chi2 > threshold` and `net_sigma_expanded > net_sigma`.
  (`tests/analysis/test_local_fit.py::test_reports_uncertainty_regime_and_expanded_sigma`,
  `::test_model_limited_regime_flagged_when_shape_mismatches`.)

## 2. Weak-evidence screen before matrix reconstruction
- **API entry point:** `axiomm.analysis.quant.quantify_matrix_corrected` (consumes the grade);
  via `Pipeline(composition_rules=CompositionRules(kfactor_mode="matrix_corrected", ...))`.
- **Config fields:** none to enable it (a validity check that always applies to graded input);
  the critical level is `LocalFitConfig.detection_z` (capability 1).
- **Result / status fields:** `info["excluded_not_detected"]` (per excluded line: symbol, net,
  net_sigma, detection) and the per-cluster provenance `composition_correction.excluded_not_detected`.
- **Intended UI representation (deferred):** an "excluded from matrix (not detected)" list in the
  composition panel, distinct from the low-energy-guard exclusions, each with its net ± 1σ.
- **Verification criterion:** a below-detection cation does not appear in `wt_percent_element` or
  the matrix and is listed in `excluded_not_detected`; ungraded input is unchanged.
  (`tests/analysis/test_quant_matrix_correction.py::test_below_detection_cation_is_excluded_from_matrix_not_quantified`,
  `::test_ungraded_peaks_are_not_screened_backward_compatible`.)

## 3. Declared matrix prior (known-but-unmeasured major constituents)
- **API entry point:** `CompositionRules.matrix_prior` + `matrix_prior_source`, consumed by
  `quantify_matrix_corrected` and the public `Pipeline`.
- **Config fields:** `matrix_prior` ({oxide formula: wt%}, sum < 100), `matrix_prior_source`
  (required provenance string; e.g. "EPMA" or a reference table).
- **Result / status fields:** `info["matrix_prior"]` and provenance
  `composition_correction.matrix_prior` = {declared, source, supplied_elements,
  ignored_because_detected, ignored_unknown_oxide}; survives save/load.
- **Intended UI representation (deferred):** a "declared matrix info" editor (oxide + wt% + source),
  with supplied vs ignored entries shown; declared constituents visibly flagged as absorption-only
  (not reported as measured composition).
- **Verification criterion:** a declared oxide for an undetected element appears in
  `supplied_elements` and changes the corrected ratios; a declared oxide for a detected element is
  in `ignored_because_detected`; the config + provenance round-trip through save/load.
  (`tests/analysis/test_quant_matrix_correction.py::test_matrix_prior_supplies_undetected_major_and_ignores_detected`,
  `tests/pipeline/test_fusion_pipeline.py::test_matrix_prior_round_trips_through_pipeline_and_provenance`.)

## 4. Count-space detector-resolution calibration
- **API entry point:** `axiomm.analysis.peaks.calibrate_detector_resolution(spectrum, energy_axis,
  line_energies, *, min_snr=8.0, ...)` → `ResolutionCalibration` (`.to_config()` → `LocalFitConfig`).
- **Config fields:** `min_snr`, `window_sigma_guess`, `eps_kev` (inputs).
- **Result / status fields:** `noise_kev`, `fano` with `noise_kev_sigma`/`fano_sigma`,
  `n_lines_used`, `per_line` (label, energy, sigma_obs, snr, used), provenance (count-space basis,
  reference composition NOT used).
- **Intended UI representation (deferred):** a "calibrate resolution from this spectrum" action
  showing observed vs modelled widths per line and the recovered noise/fano ± uncertainty, with a
  one-click "use this resolution" that writes it into the extractor config.
- **Verification criterion:** on a spectrum built with a known (noise, fano), the recovered model's
  sigma(E) matches the injected model within tolerance using peak widths only; < 2 usable lines
  raises. (`tests/analysis/test_local_fit.py::test_calibrate_detector_resolution_recovers_known_model_count_space`,
  `::test_calibrate_detector_resolution_needs_two_lines`.)

## 5. Evidence through the normal workflow (count basis, config, persistence, per-cluster failure)
- **API entry point:** `Pipeline(composition_rules=CompositionRules(..., detection_z=…))`;
  `calibrate_detector_resolution` for the resolution input.
- **Config fields:** `CompositionRules.detection_z` (sigma; default 3.0; tracked in settings
  provenance with units; round-trips through config save/load).
- **Result / status fields:** the detection grade is computed on the RAW (counting-basis) cluster
  means and transferred onto the normalized quant peaks; `composition_correction.line_evidence`
  (net, net_sigma, detection per line) persists through save/load; a cluster whose reference is not
  detected returns an explicit unavailable composition with a `composition_reference_unusable`
  diagnostic (downgraded out of reportable) while other clusters are quantified.
- **Intended UI representation (deferred):** a resolution-input control (default / calibrated from
  this spectrum); a per-cluster state badge including "reference unavailable"; per-line evidence
  surfaced from the persisted `line_evidence`.
- **Verification criterion:** `detection_z` round-trips and a stricter level excludes ≥ as many
  lines; a map with one Ca-free cluster yields an unavailable result for it and quantifies the rest
  without raising; `line_evidence` (incl. net_sigma for detected lines) survives save/load.
  (`tests/pipeline/test_fusion_pipeline.py::test_detection_z_flows_from_rules_through_pipeline`,
  `::test_undetected_reference_in_one_cluster_does_not_crash_the_map`,
  `::test_matrix_prior_round_trips_through_pipeline_and_provenance`.)

## 6. Joint multi-energy composition inference (prototype)
- **API entry point:** `axiomm.analysis.quant.quantify_joint(observations, elements, *, reference,
  rules)` with `AcquisitionObservation(excitation_kev, peaks, label, relative_response)` → `JointQuantResult`.
- **Config fields:** per-acquisition `relative_response` (+ optional `relative_response_rel_sigma`) —
  response on a common external scale, anchor-stable; otherwise reuses `CompositionRules` (incl.
  `secondary_fluorescence`, `detection_z`). Scale uncertainty + conflict are anchor-invariant
  (log-space + reduced-χ²); when a measured response and an overlap both link a pair the measured
  exposure is used and the overlap is cross-checked (`response_cross_check`).
- **Result / status fields:** `element_status` (joint / single_acquisition / cross_indeterminate /
  conflicted / identifiable_not_reportable / not_detected), `element_rel_sigma`, `acquisition_scales`
  (scale + basis: reference/known_response/overlap/overlap_chain/unlinked + path), `ratio_status`,
  `ratio_value`, `ratio_rel_sigma`, `physics` (requested vs applied, fluorescence order), provenance.
- **Intended UI representation (deferred):** a multi-acquisition composition view — per-element status
  badge, per-acquisition scale + how it was linked, ratios with their uncertainty, and
  indeterminate/conflicted ratios marked (not hidden); a cross-energy-consistency indicator.
- **Verification criterion:** transitive-chain linking, anchor/order stability, known-response-without-
  overlap, disconnected → cross_indeterminate, significance-scaled conflict, ratio-uncertainty
  propagation, secondary-in-joint, and N=1 = single-energy exactly (incl. exclusions).
  (`tests/analysis/test_multienergy.py`, 13 tests.) Not yet ready for a quantitative multi-energy
  accuracy claim — gated on a cross-energy-consistent sensitivity model.

## 7. Acquisition-readiness assessment (operation-dependent preflight)
- **API entry point:** `axiomm.analysis.readiness.assess_readiness(observations, *, lines, operation,
  calibration=(), registration=None, detection_z=3.0, robust_snr=10.0)` → `ReadinessReport`. Consumes
  the same `AcquisitionObservation` + `PeakMeasurementSet` the quant path uses; reuses the xraylib
  edge lookup and `fusion.verify_registration` (via `RegistrationEvidence.from_group`).
- **Config fields:** `operation` ∈ {`line_fit`, `corrected_quantification`, `joint_quantification`};
  caller-supplied `lines` (`{symbol: keV}` for a K-alpha line, or `{symbol: ElementRef}` /
  any object carrying `line_energy_kev` + `emission_line` to make the family explicit — `Ka`→K edge,
  `La`→L3 edge; unsupported families are rejected); `CalibrationRecord(name, status∈{recorded,
  derived, assumed, missing})`; `RegistrationEvidence(verified, common_valid_pixels, total_pixels)`;
  `detection_z` (only grades *ungraded* measurements — never disables a validity check); `robust_snr`.
- **Result / status fields:** `ReadinessReport.supported_calculations`, `limitations` (each a reason
  string), `per_acquisition[].{detected_eligible, excitation_inconsistencies, lines[]}`,
  `shared_lines[].{linked_acquisitions, usable, robust, evidence}`, `registration`, `connectivity`
  (`JointConnectivity.{components, linked, isolated, indeterminate_pairs}` — joint only),
  `calibration`, `provenance`, `diagnostics`. Every `LineReadiness` carries `emission_line`,
  `excitation_eligible`, `edge_kev` (the shell-correct edge), `detection`,
  `net`/`net_sigma`/`net_over_sigma`, `inconsistency` (`detected_below_edge`), `reason`.
  Serialise with `to_dict()`.
- **Intended UI representation (deferred):** a readiness panel keyed to `READINESS_UI_FIELDS` — a
  per-operation header with a green/amber verdict; a per-acquisition line table (family + edge?
  eligible? detected? net ± σ) with below-edge lines flagged amber as an *excitation inconsistency*
  (candidate causes listed, none asserted); a shared-line linker view (which lines link which
  acquisitions, usable/robust); a **connectivity graph** for joint ops (linked components, isolated
  acquisitions, indeterminate cross-energy pairs); a registration + common-valid-support bar; a
  calibration provenance list (recorded/derived/assumed/missing); and a "supported calculations vs
  limitations" split where a corrected/joint op shows its exposed calibration gaps rather than hiding
  them.
- **Verification criterion:** a supported case exposes `joint_quantification`; insufficient evidence
  (no eligible line detected) withholds `raw_line_fit`; a registration mismatch withholds
  `joint_quantification` but keeps `corrected_quantification`; a below-edge detection is flagged
  `detected_below_edge` and survives a permissive `detection_z`; a valid L-line is *not* flagged
  below its (K) edge; zero common valid support makes `joint_quantification` unavailable while
  unknown support stays explicitly unverified; a disconnected acquisition is reported `isolated`
  with its cross-energy pairs `indeterminate`; a transitive A–B–C chain reports one linked component.
  (`tests/analysis/test_readiness.py`; runnable `docs/examples/readiness_example.py`.)

---

## Remaining instrument-information requirements (not software)
- **13-IDE incidence/takeoff geometry convention** and the actual **detector window/air/active-layer
  values** are still declared *assumptions* (recorded via `CompositionRules.resolve(...)` provenance),
  not acquisition metadata. They remain the open acquisition-record request; until supplied, the
  corrected composition's absolute accuracy is conditional on them.
