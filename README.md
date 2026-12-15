<p align="left">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="identy/AXIOMM_Design/axiomm_wave_lockup_dark.svg">
    <img src="identy/AXIOMM_Design/axiomm_wave_lockup.svg" alt="AXIOMM" width="360">
  </picture>
</p>

<p align="left">
  <a href="https://github.com/FrancescoPerrone/axiomm/actions/workflows/ci.yml"><img src="https://github.com/FrancescoPerrone/axiomm/actions/workflows/ci.yml/badge.svg?branch=v1-composition-rules" alt="CI (v1-composition-rules)"></a>
  <img src="https://img.shields.io/badge/python-3.10%2B-blue" alt="Python 3.10+">
  <img src="https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-informational" alt="License: PolyForm Noncommercial 1.0.0">
  <img src="https://img.shields.io/badge/status-pre--alpha-orange" alt="Status: pre-alpha">
  <img src="https://img.shields.io/badge/uncertainty-counting--basis-6f42c1" alt="Counting-basis uncertainty">
  <img src="https://img.shields.io/badge/lint-ruff-261230" alt="Linted with ruff">
</p>

**AXIOMM** — *Automated X-ray Intelligence for Organising Mineral Mapping* — is a
Python package for spectroscopy. It targets workflows that begin with
high-dimensional X-ray spectroscopy data acquired as spatial maps (one
energy spectrum per point on the sample) and produce analysis-ready,
provenance-tracked signal objects suitable for downstream quantitative
work.

> ⚠️ **Status: pre-alpha.** Public API may change without notice. A
> full description of AXIOMM — its analyses, workflows, and
> user-facing APIs — will be added by the author as the package
> matures.

> 📌 **About this README.** The **converter** (`axiomm.io.converters`)
> turns instrument files into analysis-ready signals; the **analysis
> suite** (`axiomm.analysis.*`, stage two) takes it from there —
> decomposition, clustering, a mineralogy reference, peak
> identification, theoretical k-factors, Cliff-Lorimer quantification, a
> reliability gate, and exploratory mineral matching, all as composable
> tools. `axiomm.Pipeline` (below) ties the analysis chain into one
> call and is the recommended starting point; the individual tools stay
> available for tuning a single stage. A friendly UX layer comes later;
> see the
> [Roadmap](https://github.com/FrancescoPerrone/axiomm/wiki/Roadmap).

> 🔬 **Scientific recalibration in progress (stage two — quantification & mineral
> matching).** Treat this step as **exploratory and under active scientific
> recalibration.** A real-data run surfaced an emission-line overlap artifact
> (Ba Lα ≈ Ti Kα) that corrupted compositions; it has been **fixed** — AXIOMM now
> detects unresolvable line overlaps and the matcher **abstains when a candidate
> cannot explain the observed composition** (full record:
> [`docs/dev/mineral_matching_bug_chain.md`](docs/dev/mineral_matching_bug_chain.md)).
> Nonetheless, quantification remains an **uncorrected theoretical
> sensitivity-ratio estimate** and mineral matches are **candidate rankings, not
> validated identifications.** Some phases are only resolvable with **multi-energy
> acquisition** — a planned, **optional** capability
> ([design](docs/specs/stage_two_multi_energy_fusion_design.md)); single-energy
> analysis stays the default. Validated maps require matrix correction,
> multi-energy fusion, and standards.

## Public API at a glance

Everything you need is one import from the top level. `axiomm.Pipeline` is the
front door; the same stages are available as standalone, composable tools; and
**every quantitative result carries an explicit, inspectable uncertainty and
detection read-out** — computed on the correct counting basis, not bolted on.

```python
from axiomm import (
    Pipeline,                               # one-call front door (recommended start)
    convert_file, AxiommSignalPayload,      # instrument file -> analysis-ready signal
    decompose, cluster, measure_peaks,      # the analysis stages, composable by hand
    compute_k_factors, quantify,            # theoretical k-factors + Cliff-Lorimer
    assess_reliability, match_minerals,     # reliability gate + exploratory matching
    render_report,                          # self-contained, shareable HTML report
)
```

**Uncertainty and detection are first-class.** On the matrix-corrected path the
**local-fit extractor** (`LocalFitMeasurer`) populates these fields on every
`PeakMeasurement`, each on its correct basis:

- **`net`** — the reported line intensity — and **`net_sigma`**, its **estimated
  counting standard uncertainty** on the *reported* basis: a lower bound from counting
  statistics only (it excludes line-shape, background, and calibration) and conditional
  on the correction factors actually applied to the net.
- **`net_sigma_expanded`** and **`uncertainty_regime`** — `net_sigma_expanded` is a
  **residual-scaled fit diagnostic** (the counting σ rescaled by the window's reduced
  χ²); `uncertainty_regime` names whether window misfit, not counting, dominates.
- **`detection`** and **`detection_significance`** — whether the line is detected,
  graded on the **raw summed photons** over a cluster's valid pixels, so aggregating
  *M* pixels contributes its full √*M* of evidence (never the per-pixel mean).
  `detection_significance` is the summed-photon net/σ, kept distinct from `net_sigma`.

A field reads as **unavailable** (`None`) when its input is missing: `net_sigma` when no
per-channel variance is supplied, `detection_significance` when no summed-photon basis is
passed, and the whole family is `None` on the default net-window / uncorrected path, which
is left byte-for-byte unchanged. The **net-intensity (area) estimator is unchanged** by
this repair; but because detection is now graded on the summed photons, a line previously
withheld can be **admitted into the matrix reconstruction**, which can change the inferred
composition.

For cluster-aggregated work the summed-photon counts and the corrected-mean counting
variance are exposed directly, so the extractor reports `net_sigma` on the right basis:

```python
from axiomm.analysis.clustering import compute_cluster_counting_basis
from axiomm.analysis.peaks import measure_peaks, LocalFitMeasurer

basis = compute_cluster_counting_basis(clustering, raw_payload)   # photon_sums + counting_variance per cluster
peaks = measure_peaks(means, energy_axis,                         # third positional arg is `reference`
                      lines=lines,                                # line map passed by keyword
                      measurer=LocalFitMeasurer(),
                      channel_variance=basis.counting_variance)    # net_sigma on the reported basis
```

A verified, end-to-end runnable walk-through is in
[`docs/examples/cluster_counting_basis.py`](docs/examples/cluster_counting_basis.py)
(sum vs corrected-mean consistency, √*M* detection gain, sensitivity/specificity, and
a map-input → saved-output trace).

## Scientific scope

AXIOMM converts and structures X-ray spectroscopy maps. A typical
input is a 3-D dataset $C \in \mathbb{Z}^{x \times y \times n}$ where
$x,y$ index spatial pixels on the sample and $n$ indexes MCA channels
of an energy-dispersive detector. The channel-$i$ energy is
$E_i = E_\text{scale} \cdot i + E_0$, with $E_\text{scale}$ the
detector gain (keV / channel) — configurable per file. Each
$(x, y)$ pixel carries the spectrum $\{C_{xy0}, C_{xy1}, \dots, C_{xy(n-1)}\}$
from which element abundances can be quantified downstream.

The primary input is the **XRM-Map / Larch** HDF5 layout (a 3-D
`(x, y, channel)` counts dataset alongside an `environ` configuration
table and an ROI-limits table). The converter also reads **Bruker
`.bcf`** EDS spectrum images (SEM/STEM) through a small `bruker_bcf`
reader that uses RosettaSciIO/HyperSpy at the edge. The architecture is
pluggable end-to-end — readers, signal builders, and writers are
protocols, not a hard-wired pipeline — so additional instrument formats
and analysis backends drop in alongside the existing ones rather than
replacing them.

## Quick start — the pipeline

The analysis suite is meant to be reached through one object. Give
`axiomm.Pipeline` a map and it runs the whole chain — decomposition,
clustering, mean spectra, and (when you supply a beam energy and a
mineral reference) quantification and mineral matching — and hands back a
single result you can read, plot, and save:

```python
from axiomm import Pipeline

# clusters + mean spectra, no chemistry required
result = Pipeline().run("map.bcf")

# add mineral identification
result = Pipeline(beam_energy="20 keV").run("map.bcf")

print(result.summary())
for row in result.clusters:          # one plain row per mineral group
    print(row)

result.phase_map                     # per-pixel mineral name (when minerals ran)
result.write_report("report.html")   # one self-contained, shareable HTML report
result.save("out/")                  # a self-describing folder you can reload
```

The settings read as plain English — `beam_energy="13.55 keV"`, `clusters=7`,
`library="minerals_default_v2"`, `exclude_elements=["Ba"]`,
`naming_policy="family_aware"` — and every one has a canonical alias that still works
(`beam_energy_kev`, `groups`, `reference`, `classification`), so older scripts are
unaffected.

Each stage is yours to choose. The defaults just work, but `reduction=`,
`clustering=` and `naming_policy=` accept a backend name, a constructed
backend, or a `{"name": ..., **options}` dict — so a pipeline can reflect
the exact choices your analysis calls for. Reduction offers **PCA** and
**UMAP**; clustering offers **GMM** and **HDBSCAN** (density-based, discovers
the count); more plug into the same fields as they land:

```python
Pipeline(reduction="umap", clustering="hdbscan").run("map.bcf")
```

**How a cluster becomes a label is a policy you choose**, separate from the
matching evidence. The default names a specific mineral only when the match is
clear, falls back to the mineral **family** when species discrimination isn't
supported, and leaves a cluster **unresolved** when the evidence is too weak —
so the map reports at the confidence the data earns, not a guess per cluster.
Swap the policy (or its thresholds) without re-running the chemistry:

```python
Pipeline(naming_policy="conservative").run("map.bcf")   # species only, else unresolved
Pipeline(naming_policy="permissive").run("map.bcf")     # always name the best candidate
```

#### Experimental: matrix/detector-corrected composition (opt-in)

By default, composition uses **theoretical, production-only** k-factors: they
model fluorescence *production* but not detector efficiency or matrix
self-absorption, so low-energy lines in an absorbing matrix are systematically
over-weighted. An **opt-in, experimental** mode corrects the effective
sensitivity with a detector-efficiency term and an iterated matrix-absorption
term, exposed as `composition_rules`:

```python
from axiomm import Pipeline
from axiomm.analysis.quant import CompositionRules

rules = CompositionRules(
    kfactor_mode="matrix_corrected",   # default is "theoretical_uncorrected" (unchanged)
    reference_element="Si",
    peak_extraction="local_fit",       # "local_fit" (default) | "net_window" (legacy)
    detector_window_element="Be", detector_window_um=8.0,   # declared, not read from metadata
    detector_air_mm=10.0, incidence_deg=45.0, takeoff_deg=45.0,
    resolution_noise_kev=0.05, resolution_fano=0.114,       # detector sigma(E) model
)
result = Pipeline(beam_energy="13.55 keV", composition_rules=rules).run("map.h5")
```

**Tracking where each setting came from.** Because these settings are not in the
XRM-map metadata, you can record the origin of each — acquisition metadata, an
explicit user value, or a fallback assumption — with `CompositionRules.resolve`.
Precedence is **user → metadata → assumption**. It covers the geometry, the
detector-resolution model, and the extraction mode alike:

```python
rules = CompositionRules.resolve(
    kfactor_mode="matrix_corrected", reference_element="Si",
    metadata={"takeoff_deg": 47.0, "resolution_fano": 0.12},  # recovered beamline records
    user={"detector_air_mm": 4.0, "peak_extraction": "local_fit"},  # explicit choices
)
rules.source_map["takeoff_deg"]          # -> "metadata"
rules.source_map["detector_air_mm"]      # -> "user"
rules.source_map["incidence_deg"]        # -> "assumption" (untouched default)
```

The effective value, **its unit, and its source** for every tracked setting are
recorded in `result.config["composition_geometry_provenance"]` (e.g.
`{"takeoff_deg": {"value": 47.0, "unit": "deg", "source": "metadata"}}`) and survive
`save()` / `load_result()` and the HTML report.

**Standalone (single spectrum, no map).** The same correction runs on one spectrum
through the public quant functions — no pipeline required:

```python
from axiomm.analysis.quant import quantify_matrix_corrected, CompositionRules
from axiomm.analysis.peaks import LocalFitMeasurer
from axiomm.analysis.reference import get_reference

ref = get_reference("minerals_default_v2")
cations = [c for c in ref.cations_in_range(0.0, 40.0) if c != "O"]
lines = {e.symbol: e.line_energy_kev for e in ref.element_refs(cations)}
peaks = LocalFitMeasurer().measure(spectrum, energy_axis, lines)      # local-fit extraction
q, kfac, info = quantify_matrix_corrected(
    peaks, ref.element_refs(cations) + [oxygen_ref], excitation_kev=13.55,
    reference="Ca", rules=CompositionRules(kfactor_mode="matrix_corrected"))
q.wt_percent_element            # corrected element wt%; info["converged"] flags convergence
```

A verified, end-to-end runnable version of these snippets is in
[`docs/examples/composition_rules_example.py`](docs/examples/composition_rules_example.py).

**Scope and current limitations — read before using.**

- **Semi-quantitative, not standards-validated.** On a USGS reference glass it
  sharply reduces cation-ratio error versus the uncorrected mode, but **no
  accuracy claim is made**: a sensitivity study shows the result is **not robust**
  to the assumed geometry/air path (e.g. an Fe/Si signed error swinging from
  roughly −85 % to +142 % across a 0–30 mm air path). Treat it as an exploratory
  estimate pending independent, standards-based validation.
- **The instrument parameters above are declared assumptions, not read from the
  file.** The correction is only as good as they are; supply your beamline's real
  geometry, window and air path.
- **Secondary (inter-element) fluorescence** — opt-in, `secondary_fluorescence=True`.
  A higher-energy line above a lower element's absorption edge enhances it (e.g. Fe Kα
  enhances Ca and Ti); neither the production k-factor nor the primary-absorption term
  models this, so both over-estimate the enhanced elements. When enabled, the per-line
  enhancement is computed by the **fisx** fundamental-parameters engine (PyMca's engine;
  credited in the result provenance) for the current matrix/geometry/excitation and folded
  into the effective k-factors. On GSD-1G it moves the mean cation-ratio error from ~9.2 %
  to ~7.4 %, matching a PyMca FP run with secondary fluorescence enabled. Requires the
  `secondary` extra (`pip install "axiomm[secondary]"`); off by default.
- **Extraction.** The corrected path uses a constrained **local-fit** extractor by
  default (`peak_extraction="local_fit"`): a fixed-centre, fixed-σ(E) Gaussian on a
  local linear background. A fixed integration window captures an energy-dependent
  *fraction* of each line (detector resolution grows with energy), biasing cation
  ratios of lines at different energies; the local fit removes that. `σ(E)` comes from
  a detector-resolution model (`resolution_noise_kev`, `resolution_fano`); set
  `peak_extraction="net_window"` for the legacy flanking-window net. The default
  (uncorrected) pipeline is unaffected.
- **Low-energy guard.** Lines below `min_corrected_line_kev` (default 1.0 keV) are
  excluded from the correction rather than over-amplified; the chosen reference
  element must survive the guard or the call raises.
- **Single-energy only.** On the multi-energy/**fused** path this mode raises
  rather than silently running uncorrected — run a single-energy map, or omit
  `composition_rules`.
- **The default path is unchanged.** With `composition_rules=None` (the default)
  the composition is byte-identical to the frozen release; the correction never
  engages unless you opt in. The effective rules are recorded in the result's
  config/provenance and survive `save()`/`load_result()`.

The individual tools are one import away too, and building the input takes
one line:

```python
from axiomm import AxiommSignalPayload, decompose, cluster, quantify, render_report
payload = AxiommSignalPayload.from_array(cube, energy_scale=0.02)   # last axis = energy
```

It does as much as the data and settings allow and **skips honestly**:
with no beam energy or reference it stops after clustering; a cluster
whose chemistry falls outside the reference library is reported
`"unresolved"` rather than mislabelled. See
[`examples/pipeline_quickstart.py`](examples/pipeline_quickstart.py) for a
runnable end-to-end demo and [`docs/user/analysis.md`](docs/user/analysis.md)
for the individual tools underneath.

## What's in AXIOMM today

The converter, exposed at `axiomm.io.converters`. It

* reads an XRM-Map HDF5 file and extracts the counts dataset, the
  environ configuration table, and the ROI table (3-D `(n_rois,
  n_variants, 2)` shape included);
* also reads **Bruker `.bcf`** EDS spectrum images (auto-detected via
  `reader="auto"`), mapping axes by their true array index and
  preserving the source metadata and provenance;
* assembles a backend-neutral in-memory **`AxiommSignalPayload`** —
  data, axis specs, source provenance, diagnostics, and a
  three-bucket *observed / inferred / assumed* metadata
  classification per spec §15;
* builds a HyperSpy `Signal1D` from the payload, with axes labelled
  correctly under HyperSpy's reversed `axes_manager` convention (the
  legacy prototype's silent *x / y* swap is fixed — see the wiki
  [Known Issues](https://github.com/FrancescoPerrone/axiomm/wiki/Known-Issues));
* writes the result as a `.hspy` file plus an `<output>.axiomm.json`
  sidecar manifest (schema v2) that records the input/output paths,
  the reader's configuration, the axes summary, every diagnostic,
  and the provenance classification. The manifest mirrors
  `signal.metadata.AXIOMM` so the in-memory and on-disk views agree
  exactly.

### One-call end-to-end example

```python
from axiomm.io.converters import convert_file

result = convert_file(
    input_path="A21_054_map.h5",
    output_path="A21_054_map.hspy",
    reader="xrmmap_h5",   # or "auto" — the registry picks
)

print(result.output_path)        # PosixPath('A21_054_map.hspy')
print(result.manifest_path)      # PosixPath('A21_054_map.hspy.axiomm.json')
for d in result.diagnostics:
    print(f"[{d.severity}] {d.code}: {d.message}")
```

The output `.hspy` loads back through HyperSpy with the full AXIOMM
metadata namespace intact:

```python
import hyperspy.api as hs

signal = hs.load("A21_054_map.hspy")
print(signal.metadata.AXIOMM.converter.reader)   # 'xrmmap_h5'
print(signal.metadata.AXIOMM.source.path)        # original .h5 path
print(signal.axes_manager)                       # x, y in µm; Energy in keV
```

## Tools

Per the AXIOMM convention each tool lives under its own subpackage:

| Tool      | Module                    | Status                                           |
|-----------|---------------------------|--------------------------------------------------|
| Converter | `axiomm.io.converters`    | Phases 0–4 complete. End-to-end Python API, registry + plugin-discovery for third-party readers/writers, calibration resolution ladder with per-value provenance (`source_metadata` → `user_config` → `legacy_preset` → `inferred` → `unknown`). Reads XRM-Map HDF5 and **Bruker `.bcf`** EDS. CLI / notebook helpers still blocked on a UX-layout decision. |
| Analysis suite | `axiomm.analysis.*`  | 🚧 Stage two. `decomposition` (PCA **+ UMAP**), `clustering` (GMM **+ HDBSCAN**), `mineralogy` reference, `peaks`, `quant` (k-factors, Cliff-Lorimer, reliability gate), and exploratory `mineralogy.match` — composable tools, one import away (`from axiomm import decompose, cluster, quantify, …`), also runnable on real EDS data. |
| Pipeline | `axiomm.Pipeline` | ✅ One-call front door composing the whole chain, with pluggable stages and honest abstention. `result.write_report()` produces an interactive, self-contained HTML report (per-stage sections incl. spectra with peak IDs, phase map, and a reduction embedding scatter); `result.workflow_html()` writes an auto-generated workflow figure of the tools used and how they connect. A friendly UX layer is next — see the [Roadmap](https://github.com/FrancescoPerrone/axiomm/wiki/Roadmap) and `docs/user/analysis.md`. |

## Examples

Runnable demonstrations live in [`examples/`](examples/) (see
[`examples/README.md`](examples/README.md)). They are kept in two clearly
separate categories:

- **Synthetic self-consistency demo** (`phase_map_demo.py`) — runs the whole
  analysis pipeline on a synthetic petrographic scene and renders a mineral
  phase map. It checks that the stages fit together and are deterministic; it is
  **not** empirical validation (the observations are generated from the same
  references the pipeline consumes).
- **Real-data exploratory demos** (`bcf_inspect.py`, `bcf_pipeline.py`) — ingest
  a *real* STEM-EDS spectrum image (an open Bruker `.bcf`) via the `bruker_bcf`
  reader and run inspection or the full pipeline on measured data. These are
  real-data *pipeline evidence*, **not** standards-based quantitative validation;
  where the chemistry is outside the mineral reference, matching abstains. The
  datasets and their outputs are kept outside the repository.

Standards validation remains mandatory before any quantitative-accuracy or
validated mineral-identification claim.

### Validation status

The v0.1 pipeline is covered by a **preregistered external differential-validation
programme** (`docs/dev/v0.1_external_validation_preregistration.md`,
`docs/dev/v0.1_acceptance_criteria.md`). Its **synthetic and software-differential
comparisons have been executed and pass**: net line intensities against synthetic
truth (within a locked ±5% margin), behaviour under overlaps / zero / missing lines
with explicit observation states, Cliff–Lorimer arithmetic matching an independent
hand-derived oracle and eXSpy to a tight numerical tolerance, reproducibility
(reruns + save/load), and provenance completeness. The harness and the retained
results live in [`validation/`](validation/).

**Still gated on independent references:** map-level spatial accuracy and
confirmatory phase-level accuracy require independent spatial and phase-reference
evidence that has not yet been documented in the validation record, so **no validated
phase-accuracy or quantitative-accuracy claim is made.**
Multi-energy **fusion composition is experimental** and opt-in (the conservative
default is single-map clustering with no cross-energy bridge); the pipeline records a
`fusion_experimental` flag whenever the fused path is active.

## Installation

AXIOMM requires **Python 3.10+**.

### 1. Clone the repository

```bash
git clone https://github.com/FrancescoPerrone/axiomm.git
cd axiomm
```

### 2. (Recommended) create and activate a virtual environment

```bash
python -m venv .venv
source .venv/bin/activate          # macOS / Linux
# .venv\Scripts\Activate.ps1       # Windows PowerShell
```

### 3. Install AXIOMM with the runtime extras for the converter

For just using the converter:

```bash
python -m pip install -e ".[hdf5,hyperspy]"
```

For development (tests + lints) on top of the converter runtime:

```bash
python -m pip install -e ".[dev,hdf5,hyperspy]"
```

For a full development setup — the common scientific runtime, dev tools, and
the docs builder — plus UMAP:

```bash
python -m pip install -e ".[dev,all,umap,docs]"
```

`[all]` is the **common, pip-reliable scientific runtime** (readers, the
HyperSpy signal builder, scikit-learn, matplotlib). It deliberately does **not**
pull in `[quant]`, `[umap]`, or `[vtk]`, because those are either fragile or
heavy: `xraylib` (`[quant]`) usually needs conda (`conda install -c conda-forge
xraylib`) rather than pip; `umap-learn` (`[umap]`) drags in numba/llvmlite; and
`vtk` (`[vtk]`) is a large, desktop-only viewer. Add whichever of those you need
explicitly.

| Extra        | What it adds                                                       |
|--------------|--------------------------------------------------------------------|
| `[hdf5]`     | `h5py` — required by `XRMMapH5Reader`                              |
| `[hyperspy]` | `hyperspy` — the signal-builder backend (`Signal1D`) and the `.bcf` reader (RosettaSciIO) |
| `[analysis]` | `scikit-learn` — PCA decomposition and GMM / HDBSCAN clustering    |
| `[umap]`     | `umap-learn` — the UMAP decomposition backend (heavy; not in `[all]`) |
| `[quant]`    | `xraylib` — theoretical Cliff-Lorimer k-factors (usually conda-only; not in `[all]`) |
| `[viz]`      | `matplotlib` — plotting for the examples                           |
| `[vtk]`      | `vtk` — optional native desktop 3-D embedding viewer (heavy; not in `[all]`) |
| `[all]`      | The common scientific runtime: `[hdf5,hyperspy,analysis]` + `matplotlib` (see note above — not `quant`/`umap`/`vtk`) |
| `[dev]`      | `pytest`, `pytest-cov`, `ruff` — for running tests and lints       |
| `[docs]`     | Sphinx + furo + sphinx-autoapi + myst-parser — for building the docs |
| `[notebook]` | `ipywidgets`, `jupyter` — for the (planned) notebook helpers       |

### 4. Verify the install

```bash
python -c "from axiomm.io.converters import convert_file; print('AXIOMM converter ready')"
```

If you intend to develop or run the test suite:

```bash
pytest
```

At the promoted development baseline (commit `ab42b60`) the suite ran **1,147 passed,
2 skipped, 4 deselected** locally; CI then runs `ruff check` plus the pytest matrix on
Python 3.10 / 3.11 / 3.12, a dependency-rich xraylib/fisx job, and a Sphinx docs build
(the CI badge above reflects the live result on `v1-composition-rules`, where ongoing
development continues).

## Documentation

- **Wiki**: <https://github.com/FrancescoPerrone/axiomm/wiki> —
  landing pages, architecture, known issues, glossary.
- **Sphinx user guide + API reference**: `docs/`. Build locally with
  `cd docs && make html`. The same Sphinx project is wired to both
  GitHub Pages (`.github/workflows/docs.yml`) and Read the Docs
  (`.readthedocs.yaml`); Pages deployment is opt-in via the
  *Actions → docs → Run workflow* button.
- **Converter specification**:
  `docs/specs/converter_tool_spec.md` — the authoritative design
  document for the converter tool.
- **Analysis tools usage**: `docs/user/analysis.md` — runnable examples
  and expected output for each standalone analysis tool (decomposition,
  clustering, peaks, mineralogy, k-factors, quantification, the
  reliability gate, and exploratory mineral matching).
- **Real-data demonstrations**: `examples/README.md` — the synthetic
  self-consistency demo and the real Bruker `.bcf` EDS demos.

## Licence

**PolyForm Noncommercial 1.0.0.** Free for research, teaching, and
other noncommercial use; commercial use requires a separate licence
— see `LICENSE` and contact the author.

## Author

Francesco Perrone.
