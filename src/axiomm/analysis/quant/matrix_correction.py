"""Matrix- and detector-corrected ("complete") sensitivities for semi-quant composition.

The frozen :func:`compute_k_factors` uses a *production-only* sensitivity
``S = CS_FluorLine_Kissel`` — it omits detector efficiency and matrix (self-)absorption,
which suppress low-energy lines severely (a documented limitation shown by the GSD-1G
glass diagnostic). This module adds an **opt-in** "complete" sensitivity

    S_eff(i) = S_prod(i) * eff_detector(E_i) * A_matrix(E_i)

and the corresponding effective k-factors ``k_eff_{i,ref} = S_eff(ref)/S_eff(i)``. The
matrix absorption factor depends on composition, so :func:`quantify_matrix_corrected`
**iterates** the existing (frozen) :func:`quantify` with refined effective k-factors.

What this models: primary fluorescence, thick/finite-sample emission-absorption, and a
configurable detector stack (window + air + active layer). What it does **not** model:
secondary (inter-element) fluorescence, and — critically — it depends on geometry and
detector parameters that are **not in the acquisition metadata** and must be supplied as
configuration (defaults are declared, not measured). It is therefore a *semi-quantitative*
correction whose accuracy is bounded by those assumptions; it is not a validated,
standards-anchored quantification. The frozen uncorrected path is unchanged and remains
the default.
"""
from __future__ import annotations

import dataclasses
import math
from dataclasses import asdict, dataclass

from axiomm.analysis.errors import AnalysisDependencyError, PayloadValidationError
from axiomm.analysis.models import AnalysisProvenance
from axiomm.analysis.quant.cliff_lorimer import quantify
from axiomm.analysis.quant.kfactors import _import_xraylib, compute_k_factors
from axiomm.analysis.quant.models import KFactorSet

# air composition by mass fraction (dry, near sea level)
_AIR = {7: 0.7552, 8: 0.2318, 18: 0.0130}
_RHO = {"Be": 1.848, "Si": 2.330, "air": 1.205e-3}   # g/cm^3

# the instrument settings whose origin we track (acquisition metadata vs user-supplied vs
# assumption). These are the physical/extraction inputs the correction depends on and that are
# NOT in XRM-map acquisition metadata, so their source matters for interpretation.
_GEOMETRY_FIELDS = (
    "incidence_deg", "takeoff_deg", "detector_air_mm",
    "detector_window_element", "detector_window_um",
    "detector_active_element", "detector_active_mm", "sample_thickness_mg_cm2",
)
# detector-resolution model + extraction mode are tracked the same way (the resolution model is a
# calibration input the local-fit extractor depends on; the mode selects the extractor).
_RESOLUTION_FIELDS = ("resolution_noise_kev", "resolution_fano", "peak_fit_window_sigma",
                      "detection_z")
_MODE_FIELDS = ("peak_extraction",)
_TRACKED_SETTINGS = _GEOMETRY_FIELDS + _RESOLUTION_FIELDS + _MODE_FIELDS
#: unit (or kind) of every tracked setting, so the provenance carries units through save/load.
_SETTING_UNITS = {
    "incidence_deg": "deg", "takeoff_deg": "deg", "detector_air_mm": "mm",
    "detector_window_element": "element", "detector_window_um": "um",
    "detector_active_element": "element", "detector_active_mm": "mm",
    "sample_thickness_mg_cm2": "mg/cm^2", "resolution_noise_kev": "keV",
    "resolution_fano": "dimensionless", "peak_fit_window_sigma": "sigma_units",
    "detection_z": "sigma", "peak_extraction": "mode",
}
_SOURCE_LABELS = ("user", "metadata", "assumption")


@dataclass(frozen=True)
class CompositionRules:
    """User-adjustable composition / k-factor rules.

    ``kfactor_mode``:
      * ``"theoretical_uncorrected"`` (default) — the frozen production-only k-factors.
      * ``"matrix_corrected"`` — the complete sensitivity in this module.

    The remaining fields configure the matrix_corrected mode. Geometry and detector
    parameters are **instrument assumptions** (not in XRM metadata); change them to match
    the real beamline/detector. Angles are degrees from the sample surface.
    """
    kfactor_mode: str = "theoretical_uncorrected"
    reference_element: str = "Si"
    incidence_deg: float = 45.0
    takeoff_deg: float = 45.0
    detector_window_element: str = "Be"
    detector_window_um: float = 8.0
    detector_air_mm: float = 10.0
    detector_active_element: str = "Si"
    detector_active_mm: float = 0.45
    sample_thickness_mg_cm2: float | None = None     # None = infinitely thick
    min_corrected_line_kev: float = 1.0              # exclude lines below this (not reliably correctable)
    max_correction_factor: float = 1.0e3            # cap 1/(eff*A); above => not reliably correctable
    iterations: int = 25                            # cap; the self-consistent loop typically converges in ~10
    tol: float = 1e-4
    # peak extraction for the corrected composition. "local_fit" (default) fits a fixed-centre,
    # fixed-sigma(E) Gaussian on a local linear background, removing the fixed-window fraction bias
    # that inflates low-energy lines; "net_window" is the legacy flanking-window net.
    peak_extraction: str = "local_fit"
    resolution_noise_kev: float = 0.05              # detector sigma(E)=sqrt(noise^2 + fano*eps*E)
    resolution_fano: float = 0.114
    peak_fit_window_sigma: float = 2.5              # local-fit half-window in units of sigma(E)
    detection_z: float = 3.0                        # Currie critical level (sigma) for the evidence grade
    # opt-in secondary (inter-element) fluorescence correction. A higher-energy line above a lower
    # element's absorption edge enhances it (e.g. Fe Ka enhances Ca and Ti); neither the production
    # k-factor nor the primary-absorption term models this, so both over-estimate the enhanced
    # elements. When True, the per-line enhancement factor (total/primary) is computed by the fisx
    # fundamental-parameters engine (PyMca's engine; credited in provenance) for the current matrix +
    # geometry + excitation, and folded into the effective k-factors. Default off (extra dependency).
    secondary_fluorescence: bool = False
    # Declared matrix information for independently-known but NOT-measured major constituents
    # (e.g. Al2O3/Na2O/MgO whose lines are weak or outside the window). A mapping {oxide formula:
    # wt%} that is placed in the absorption matrix at the stated wt%, with the measured (detected)
    # composition scaled to fill the remainder. This is the explicit, provenance-carrying way to
    # supply matrix information the spectrum cannot: it is NEVER a default and NEVER inserts
    # specimen chemistry silently — matrix_prior_source (its origin, e.g. "EPMA" or a reference
    # table) is required when it is set, and entries for an element that IS detected are ignored
    # (the measurement wins). Declared constituents inform absorption only; they are not reported
    # as measured composition.
    matrix_prior: dict | None = None
    matrix_prior_source: str | None = None
    # per-setting origin for the geometry fields: {field: "user"|"metadata"|"assumption"}.
    # None => every geometry field is an assumption (the honest default). Built by resolve().
    sources: dict | None = None

    def __post_init__(self):
        if self.kfactor_mode not in ("theoretical_uncorrected", "matrix_corrected"):
            raise PayloadValidationError(
                f"kfactor_mode must be 'theoretical_uncorrected' or 'matrix_corrected'; "
                f"got {self.kfactor_mode!r}.")
        for name in ("incidence_deg", "takeoff_deg"):
            v = getattr(self, name)
            if not (0.0 < float(v) <= 90.0):
                raise PayloadValidationError(
                    f"{name} must be in (0, 90] degrees from the sample surface; got {v!r}.")
        for name in ("detector_window_um", "detector_air_mm", "detector_active_mm"):
            if float(getattr(self, name)) < 0.0:
                raise PayloadValidationError(f"{name} must be >= 0; got {getattr(self, name)!r}.")
        if self.sample_thickness_mg_cm2 is not None and float(self.sample_thickness_mg_cm2) <= 0:
            raise PayloadValidationError("sample_thickness_mg_cm2 must be > 0 or None (infinite).")
        if int(self.iterations) < 1:
            raise PayloadValidationError("iterations must be >= 1.")
        if self.peak_extraction not in ("local_fit", "net_window"):
            raise PayloadValidationError(
                f"peak_extraction must be 'local_fit' or 'net_window'; got {self.peak_extraction!r}.")
        if float(self.peak_fit_window_sigma) <= 0:
            raise PayloadValidationError("peak_fit_window_sigma must be > 0.")
        if float(self.detection_z) < 0:
            raise PayloadValidationError("detection_z must be >= 0.")
        if self.matrix_prior is not None:
            if not isinstance(self.matrix_prior, dict) or not self.matrix_prior:
                raise PayloadValidationError(
                    "matrix_prior must be a non-empty dict {oxide formula: wt%} or None.")
            bad = {k: v for k, v in self.matrix_prior.items()
                   if not (isinstance(v, (int, float)) and math.isfinite(float(v)) and float(v) >= 0)}
            if bad:
                raise PayloadValidationError(
                    f"matrix_prior values must be finite wt% >= 0; got {bad}.")
            if sum(float(v) for v in self.matrix_prior.values()) >= 100.0:
                raise PayloadValidationError("matrix_prior wt% must sum to < 100.")
            if not (self.matrix_prior_source and str(self.matrix_prior_source).strip()):
                raise PayloadValidationError(
                    "matrix_prior_source (its provenance, e.g. 'EPMA' or a reference table) is "
                    "required when matrix_prior is set — declared matrix information is never "
                    "inserted without a recorded origin.")
            object.__setattr__(self, "matrix_prior", {str(k): float(v)
                                                      for k, v in self.matrix_prior.items()})
        elif self.matrix_prior_source is not None:
            raise PayloadValidationError(
                "matrix_prior_source was given without matrix_prior.")
        if self.sources is not None:
            if not isinstance(self.sources, dict):
                raise PayloadValidationError("sources must be a dict {setting: origin} or None.")
            bad_f = set(self.sources) - set(_TRACKED_SETTINGS)
            if bad_f:
                raise PayloadValidationError(
                    f"sources has unknown setting(s) {sorted(bad_f)}; "
                    f"valid: {list(_TRACKED_SETTINGS)}.")
            bad_v = {k: v for k, v in self.sources.items() if v not in _SOURCE_LABELS}
            if bad_v:
                raise PayloadValidationError(
                    f"sources origins must be one of {_SOURCE_LABELS}; got {bad_v}.")
            # normalize to a plain dict copy (frozen dataclass: use object.__setattr__)
            object.__setattr__(self, "sources", dict(self.sources))

    @property
    def source_map(self) -> dict:
        """Effective origin of every tracked setting ('assumption' if untracked)."""
        s = dict(self.sources or {})
        return {f: s.get(f, "assumption") for f in _TRACKED_SETTINGS}

    def geometry_provenance(self) -> dict:
        """{setting: {'value', 'unit', 'source'}} for every tracked geometry, detector-resolution
        and extraction-mode setting — carried through save/load and reporting."""
        sm = self.source_map
        return {f: {"value": getattr(self, f), "unit": _SETTING_UNITS[f], "source": sm[f]}
                for f in _TRACKED_SETTINGS}

    #: alias (the provenance now spans geometry + resolution + mode, not geometry alone)
    settings_provenance = geometry_provenance

    @classmethod
    def resolve(cls, *, user=None, metadata=None, **base):
        """Build rules with explicit setting provenance.

        Precedence (documented): an explicit ``user`` value overrides an acquisition
        ``metadata`` value, which overrides the assumption (the dataclass default). ``user``
        and ``metadata`` are dicts of ``{setting: value}`` over the tracked geometry,
        detector-resolution and extraction-mode settings; ``base`` sets the remaining fields
        (``kfactor_mode``, ``reference_element``, ``iterations`` …). Each tracked setting's
        effective origin is recorded in ``sources``.
        """
        user = dict(user or {})
        metadata = dict(metadata or {})
        unknown = (set(user) | set(metadata)) - set(_TRACKED_SETTINGS)
        if unknown:
            raise PayloadValidationError(
                f"unknown setting(s) {sorted(unknown)}; valid: {list(_TRACKED_SETTINGS)}.")
        values, sources = {}, {}
        for fld in _TRACKED_SETTINGS:
            if fld in user:
                values[fld] = user[fld]
                sources[fld] = "user"
            elif fld in metadata:
                values[fld] = metadata[fld]
                sources[fld] = "metadata"
            else:
                sources[fld] = "assumption"           # leave at the dataclass default
        return cls(**base, **values, sources=sources)


def _mu(xl, z_or_frac, e_kev):
    """Mass attenuation (cm^2/g): element Z (int) or {Z: massfrac} mixture."""
    if isinstance(z_or_frac, dict):
        return sum(w * xl.CS_Total(z, e_kev) for z, w in z_or_frac.items())
    return xl.CS_Total(z_or_frac, e_kev)


def _detector_efficiency(xl, e_kev, rules: CompositionRules) -> float:
    """Window + air transmission times active-layer absorption at emission energy E."""
    z_win = xl.SymbolToAtomicNumber(rules.detector_window_element)
    t_win = rules.detector_window_um * 1e-4                       # um -> cm
    t_air = rules.detector_air_mm * 1e-1                          # mm -> cm
    z_act = xl.SymbolToAtomicNumber(rules.detector_active_element)
    t_act = rules.detector_active_mm * 1e-1                       # mm -> cm
    trans_win = math.exp(-_mu(xl, z_win, e_kev) * _RHO.get(rules.detector_window_element, 1.85) * t_win)
    trans_air = math.exp(-_mu(xl, _AIR, e_kev) * _RHO["air"] * t_air)
    absorb_act = 1.0 - math.exp(-_mu(xl, z_act, e_kev) * _RHO.get(rules.detector_active_element, 2.33) * t_act)
    return float(trans_win * trans_air * absorb_act)


def _absorption_factor(xl, e_emit, e_exc, mass_by_z, rules: CompositionRules) -> float:
    """Thick/finite-sample emission-absorption factor A (relative units)."""
    sin_in = math.sin(math.radians(rules.incidence_deg))
    sin_out = math.sin(math.radians(rules.takeoff_deg))
    chi = _mu(xl, mass_by_z, e_exc) / sin_in + _mu(xl, mass_by_z, e_emit) / sin_out   # cm^2/g
    if rules.sample_thickness_mg_cm2 is None:
        return 1.0 / chi
    rt = (rules.sample_thickness_mg_cm2 * 1e-3)                    # mg/cm^2 -> g/cm^2
    return (1.0 - math.exp(-chi * rt)) / chi


_FISX_ELEMENTS = None

# --- secondary-fluorescence correction: supported domain -------------------------------------
# This initial implementation is deliberately bounded and the bound is ENFORCED (not silently
# applied outside it): K-alpha emission only (KL2+KL3), thick/infinite sample only. An L-line or
# a finite sample thickness is rejected before quantification rather than mis-corrected. The
# reference matrix density below is representative of a silicate glass; it does not enter the
# enhancement, which is a ratio of production contributions at a single line (see below).
_SECONDARY_FAMILY = "Ka"
_SECONDARY_KA_TRANSITIONS = ("KL2", "KL3")
_SECONDARY_REF_DENSITY = 2.8                     # g/cm^3, representative silicate (ratio-invariant)
# fisx secondary=2 includes up to TERTIARY inter-element excitation; the enhancement sums the
# primary/secondary/tertiary PRODUCTION contributions (NOT the 'rate' field, which fisx multiplies
# by detector 'efficiency'); the ratio is therefore detector/solid-angle independent and must not
# be folded into the separate detector-efficiency correction.
_SECONDARY_FISX_ORDER = 2
_SECONDARY_CONTRIBUTIONS = ("primary", "secondary", "tertiary")

_MATRIX_PHYSICAL_MODEL = (
    "S_eff = S_prod * detector_eff(E) * matrix_A(E); "
    "primary fluorescence + emission-absorption; NO secondary fluorescence")
_SECONDARY_PHYSICAL_MODEL = (
    "S_eff = S_prod * detector_eff(E) * matrix_A(E) * secondary_enh; "
    "primary fluorescence + emission-absorption + inter-element secondary fluorescence (fisx)")


def _fisx_elements():
    """The fisx fundamental-parameters element library (PyMca's engine), initialised once."""
    global _FISX_ELEMENTS
    if _FISX_ELEMENTS is None:
        try:
            from fisx import DataDir, Elements
        except ImportError as exc:  # pragma: no cover - import guarded by the opt-in flag
            raise AnalysisDependencyError(
                "fisx is required for secondary_fluorescence (it is PyMca's fundamental-parameters "
                "engine); install it (e.g. `pip install fisx`).") from exc
        el = Elements(DataDir.FISX_DATA_DIR)
        el.initializeAsPyMca()
        _FISX_ELEMENTS = el
    return _FISX_ELEMENTS


def _validate_secondary_domain(rules: CompositionRules, k_elems) -> None:
    """Reject secondary-fluorescence requests outside the supported Ka-only / thick-sample domain.

    Raised BEFORE quantification so an unsupported combination fails explicitly rather than being
    silently approximated by the Ka/thick-sample model.
    """
    bad = sorted(e.symbol for e in k_elems if getattr(e, "emission_line", "Ka") != _SECONDARY_FAMILY)
    if bad:
        raise PayloadValidationError(
            f"secondary_fluorescence is implemented for K-alpha ({_SECONDARY_FAMILY}) emission "
            f"only; element(s) {bad} use a non-Ka line. Disable secondary_fluorescence, or "
            f"restrict the corrected elements to Ka lines.")
    if rules.sample_thickness_mg_cm2 is not None:
        raise PayloadValidationError(
            "secondary_fluorescence is implemented for the thick-sample (infinite-thickness) limit "
            "only; sample_thickness_mg_cm2 is finite. Disable secondary_fluorescence, or set "
            "sample_thickness_mg_cm2=None (thick).")


def _secondary_meta() -> dict:
    """The fixed convention record for the secondary enhancement (recorded in provenance)."""
    import fisx as _fisx
    return {
        "backend": f"fisx {getattr(_fisx, '__version__', '?')} (PyMca fundamental-parameters engine)",
        "emission_family": _SECONDARY_FAMILY,
        "transitions": list(_SECONDARY_KA_TRANSITIONS),
        "excitation_contributions": "+".join(_SECONDARY_CONTRIBUTIONS)
                                    + f" (fisx secondary={_SECONDARY_FISX_ORDER}, up to tertiary)",
        "convention": "enhancement = sum(primary+secondary+tertiary)/sum(primary) over KL2,KL3; "
                      "production contributions only — the detector 'efficiency' factor in fisx "
                      "'rate' is excluded so it is not double-counted with the detector correction",
        "sample": "thick (infinite) limit; density representative, ratio-invariant",
    }


def _secondary_enhancement(mass_fractions_by_z, excitation_kev, rules, k_elems, xl):
    """Per-line Ka secondary-fluorescence enhancement via fisx, for the given matrix + geometry +
    excitation.

    Returns ``(factors, statuses)``:

    * ``factors[sym]`` — the enhancement (>= 1.0) when computable, else ``None``.
    * ``statuses[sym]`` — ``"computed"`` (a physically established value, including a genuine
      unity when no higher-energy line excites the element), or ``"unavailable"`` (fisx returned
      no usable transitions or a non-positive primary rate for this line).

    A backend/library failure raises ``AnalysisDependencyError``; it is never converted into a
    successful unity correction. No detector is set, so the production-contribution ratio is
    independent of detector efficiency.
    """
    from fisx import XRF, Material
    el = _fisx_elements()
    comp = {}
    for z, frac in mass_fractions_by_z.items():
        if frac and frac > 0:
            comp[xl.AtomicNumberToSymbol(int(z))] = float(frac)
    present = set(comp)
    if not present:
        # No matrix species at all: every element is absent, so every enhancement is a genuine
        # unity (nothing to self-enhance) — "absent", not a swallowed failure.
        return ({e.symbol: 1.0 for e in k_elems},
                {e.symbol: "absent" for e in k_elems})
    tot = sum(comp.values())
    comp = {s: f / tot for s, f in comp.items()}
    name = "AXIOMM_SEC_MATRIX"
    mat = Material(name, _SECONDARY_REF_DENSITY, 1.0)
    mat.setComposition(comp)
    el.addMaterial(mat, errorOnReplace=0)
    xrf = XRF()
    xrf.setBeam(float(excitation_kev))
    xrf.setGeometry(float(rules.incidence_deg), float(rules.takeoff_deg))
    xrf.setSample([[name, _SECONDARY_REF_DENSITY, 1.0]])
    # NB: no setDetector — the enhancement is a ratio of production contributions and must stay
    # free of detector efficiency (which the separate detector correction already applies).
    # Only elements PRESENT in the matrix are requested from fisx; an element absent from the
    # current matrix estimate carries ~zero concentration and signal, so its enhancement is an
    # immaterial, physically established unity ("absent") — it must NOT suppress the correction.
    present_elems = [e for e in k_elems if e.symbol in present]
    fl = {}
    if present_elems:
        try:
            fl = xrf.getMultilayerFluorescence([f"{e.symbol} K" for e in present_elems], el,
                                               secondary=_SECONDARY_FISX_ORDER, useMassFractions=1)
        except Exception as exc:                              # pragma: no cover - backend failure
            raise AnalysisDependencyError(
                f"fisx secondary-fluorescence calculation failed: {exc}") from exc
    factors, statuses = {}, {}
    for e in k_elems:
        if e.symbol not in present:
            factors[e.symbol], statuses[e.symbol] = 1.0, "absent"   # immaterial, established unity
            continue
        entry = fl.get(f"{e.symbol} K")
        # fisx keys the result by line, then by LAYER INDEX (a dict {0: {...}} for a single layer,
        # or a list); index 0 is our one sample layer.
        try:
            layer = entry[0]
        except (KeyError, IndexError, TypeError):
            layer = None
        trans = [t for t in _SECONDARY_KA_TRANSITIONS if layer and t in layer]
        if not trans:
            factors[e.symbol], statuses[e.symbol] = None, "unavailable"   # present but failed
            continue
        prim = sum(float(layer[t].get("primary") or 0.0) for t in trans)
        total = sum(sum(float(layer[t].get(c) or 0.0) for c in _SECONDARY_CONTRIBUTIONS)
                    for t in trans)
        if prim <= 0:
            factors[e.symbol], statuses[e.symbol] = None, "unavailable"
            continue
        factors[e.symbol], statuses[e.symbol] = (total / prim), "computed"
    return factors, statuses


def _resolve_matrix_prior(rules, orig_elements, detected_syms):
    """Validate the declared matrix prior against the element refs. Returns ``(prior_oxide, meta)``
    where ``prior_oxide`` is ``{oxide: wt%}`` for UNDETECTED elements only (a detected element's own
    measurement wins) whose oxide is a known form, and ``meta`` records provenance."""
    if not getattr(rules, "matrix_prior", None):
        return {}, None
    oxide_to_sym = {e.oxide_form[0]: e.symbol for e in orig_elements if e.oxide_form}
    used, ignored_detected, unknown = {}, [], []
    for ox, wt in rules.matrix_prior.items():
        sym = oxide_to_sym.get(ox)
        if sym is None:
            unknown.append(ox)
        elif sym in detected_syms:
            ignored_detected.append(ox)          # the measurement supersedes the declared value
        else:
            used[ox] = float(wt)
    meta = {"declared": dict(rules.matrix_prior), "source": rules.matrix_prior_source,
            "applied_oxides": dict(used), "supplied_elements": sorted(oxide_to_sym[o] for o in used),
            "ignored_because_detected": sorted(ignored_detected),
            "ignored_unknown_oxide": sorted(unknown)}
    return used, meta


def _blend_matrix_oxides(measured_oxide, prior_oxide):
    """Place declared-prior oxides at their stated wt% and scale the measured (detected) oxides to
    fill the remainder, so the absorption matrix carries independently-known unmeasured constituents."""
    if not prior_oxide:
        return dict(measured_oxide)
    p = sum(float(v) for v in prior_oxide.values())
    m = sum(float(v) for v in measured_oxide.values())
    if m <= 0:
        return dict(prior_oxide)
    scale = max(100.0 - p, 0.0) / m
    out = {k: float(v) * scale for k, v in measured_oxide.items()}
    for k, v in prior_oxide.items():
        out[k] = out.get(k, 0.0) + float(v)
    return out


def _mass_fractions_by_z(oxide_wt, elements, xl):
    """Element (incl. O) mass fractions {Z: frac} from oxide wt% and the element refs."""
    by_sym = {e.symbol: e for e in elements}
    mass = {}
    for e in elements:
        of = e.oxide_form
        if of is None or e.symbol not in by_sym:
            continue
        name, n_cat, n_o = of
        wt = float(oxide_wt.get(name, 0.0))
        if wt <= 0:
            continue
        cat_mass = n_cat * e.atomic_weight
        o_mass = n_o * 15.999
        oxmw = cat_mass + o_mass
        mass[e.atomic_number] = mass.get(e.atomic_number, 0.0) + wt * cat_mass / oxmw
        if n_o:
            mass[8] = mass.get(8, 0.0) + wt * o_mass / oxmw
    tot = sum(mass.values())
    return {z: m / tot for z, m in mass.items()} if tot > 0 else {}


def effective_k_factors(elements, *, excitation_kev, reference, mass_fractions_by_z,
                        rules: CompositionRules) -> KFactorSet:
    """One matrix+detector-corrected k-factor set for a given matrix estimate."""
    xl = _import_xraylib()
    base = compute_k_factors(elements, excitation_kev=excitation_kev, reference=reference)
    s_prod = dict(base.sensitivities)
    s_eff = {}
    eff_terms = {}
    for e in elements:
        e_i = e.line_energy_kev
        deff = _detector_efficiency(xl, e_i, rules)
        amat = _absorption_factor(xl, e_i, excitation_kev, mass_fractions_by_z, rules) if mass_fractions_by_z else 1.0
        s_eff[e.symbol] = s_prod[e.symbol] * deff * amat
        eff_terms[e.symbol] = {"S_prod": s_prod[e.symbol], "detector_eff": deff, "matrix_A": amat}
    s_ref = s_eff[reference]
    # cap the effective k-factor so a near-zero effective sensitivity cannot amplify noise
    cap = rules.max_correction_factor
    k = {sym: min(max(s_ref / s, 1.0 / cap), cap) for sym, s in s_eff.items()}
    prov = AnalysisProvenance(
        tool="quant", backend="kfactors_matrix_corrected",
        params={"physical_model": _MATRIX_PHYSICAL_MODEL,
                "assumptions": "geometry + detector parameters are configuration, not metadata",
                "rules": asdict(rules), "excitation_kev": excitation_kev, "reference": reference})
    return KFactorSet(k_factors=k, sensitivities=s_eff, reference_element=reference,
                      excitation_kev=excitation_kev, provenance=prov,
                      diagnostics=list(base.diagnostics))


def quantify_matrix_corrected(peaks, elements, *, excitation_kev, reference,
                              rules: CompositionRules):
    """Iterate the frozen quantify() with matrix+detector-corrected effective k-factors.

    Returns ``(QuantResult, KFactorSet, info)``. The k-factor elements exclude O
    (oxygen is derived by oxide stoichiometry); O must be present in ``elements``.
    """
    if _import_xraylib() is None:  # pragma: no cover - import guards upstream
        raise AnalysisDependencyError("xraylib is required for matrix_corrected quantification.")
    xl = _import_xraylib()
    # Evidence grades from the extractor (None if ungraded). A line graded below_detection /
    # measured_zero / unavailable carries NO established chemistry, so it must not enter the
    # self-consistent matrix reconstruction: a sub-significant positive fit (noise) would otherwise
    # become a substantial false constituent that corrupts the OTHER corrected estimates before any
    # downstream reliability decision. This screen applies automatically whenever evidence was graded
    # (it is a validity check, not an opt-in switch); ungraded ("unknown") measurements — the frozen
    # net-window extractor, hand-built sets — are left untouched, so that path is unchanged.
    grade = {m.label: m.detection for m in peaks.measurements}
    sigma_by = {m.label: m.net_sigma for m in peaks.measurements}
    net_by = {m.label: m.net for m in peaks.measurements}
    orig_elements = list(elements)   # full list incl. refs for declared-prior / screened elements
    _NONDETECTED = {"below_detection", "measured_zero", "unavailable"}
    # Low-energy guard: lines below min_corrected_line_kev, or whose effective
    # sensitivity is suppressed beyond max_correction_factor, are NOT reliably
    # correctable (their tiny signal would be amplified into noise). Exclude them
    # from the corrected composition and record why. The reference must survive.
    excluded = []
    kept = []
    for e in elements:
        if e.symbol == "O":
            continue
        g = grade.get(e.symbol, "unknown")
        if e.line_energy_kev < rules.min_corrected_line_kev:
            excluded.append({"symbol": e.symbol, "line_kev": e.line_energy_kev,
                             "reason": f"line < min_corrected_line_kev ({rules.min_corrected_line_kev} keV)"})
        elif g in _NONDETECTED:
            excluded.append({"symbol": e.symbol, "line_kev": e.line_energy_kev,
                             "reason": f"evidence {g} (not detected)", "detection": g,
                             "net": net_by.get(e.symbol), "net_sigma": sigma_by.get(e.symbol)})
        else:
            kept.append(e)
    if reference not in {e.symbol for e in kept}:
        g_ref = grade.get(reference, "unknown")
        why = (f"evidence graded {g_ref!r} (not detected)" if g_ref in _NONDETECTED
               else f"line < {rules.min_corrected_line_kev} keV")
        raise PayloadValidationError(
            f"reference {reference!r} is not usable for the corrected composition ({why}); "
            "choose a detected, higher-energy reference.")
    k_elems = kept
    q_elems = [e for e in elements if e.symbol == "O" or e in kept]
    elements = q_elems
    # Declared matrix information for genuinely-present-but-unmeasured constituents (undetected
    # elements only; a detected element's own measurement wins). Blended into the absorption matrix
    # each iteration — it informs absorption, it is not reported as measured composition.
    detected_syms = {e.symbol for e in kept}
    prior_oxide, prior_meta = _resolve_matrix_prior(rules, orig_elements, detected_syms)
    # iteration 0: frozen uncorrected composition as the starting matrix
    k = compute_k_factors(k_elems, excitation_kev=excitation_kev, reference=reference)
    q = quantify(peaks, k, elements)
    history = []
    delta = float("inf")
    secondary = bool(getattr(rules, "secondary_fluorescence", False))
    if secondary:
        # Reject unsupported combinations BEFORE quantifying, rather than silently approximating
        # them with the Ka-only / thick-sample model.
        _validate_secondary_domain(rules, k_elems)
    sec_factors: dict | None = None
    sec_statuses: dict | None = None
    sec_meta: dict | None = None
    sec_applied = False
    sec_status = "not_requested"
    for it in range(rules.iterations):
        matrix_oxide = _blend_matrix_oxides(q.wt_percent_oxide, prior_oxide)
        mf = _mass_fractions_by_z(matrix_oxide, orig_elements, xl)
        k = effective_k_factors(k_elems, excitation_kev=excitation_kev, reference=reference,
                                mass_fractions_by_z=mf, rules=rules)
        if secondary:
            # fisx per-line enhancement = (primary+secondary+tertiary)/primary over KL2,KL3. Fold it
            # into the k-factors relative to the reference: the measured line is enhanced, so
            # C_i proportional to I_i / (S_i * enh_i), i.e. k_i_eff = k_i * enh_ref / enh_i.
            sec_factors, sec_statuses = _secondary_enhancement(mf, excitation_kev, rules, k_elems, xl)
            sec_meta = _secondary_meta()
            # only a PRESENT element that failed ("unavailable") blocks the correction; an element
            # absent from the matrix ("absent") is an immaterial, established unity.
            incomplete = sorted(s for s, st in sec_statuses.items() if st == "unavailable")
            if incomplete:
                # A per-line calculation was unavailable: do NOT substitute a silent unity. Leave the
                # correction UNAPPLIED, record the failure, and let the caller propagate it into the
                # result status and downstream reliability. The primary-corrected composition stands.
                sec_applied, sec_status = False, "unavailable"
            else:
                e_ref = sec_factors.get(reference) or 1.0
                kf = {s: (v * e_ref / (sec_factors.get(s) or 1.0)) for s, v in k.k_factors.items()}
                se = {s: v * (sec_factors.get(s) or 1.0) for s, v in k.sensitivities.items()}
                prov2 = dataclasses.replace(k.provenance, params={
                    **dict(k.provenance.params),
                    "physical_model": _SECONDARY_PHYSICAL_MODEL,
                    "secondary_fluorescence": {
                        **sec_meta,
                        "enhancement_factors": {s: round(float(v), 6)
                                                for s, v in sec_factors.items()}}})
                k = dataclasses.replace(k, k_factors=kf, sensitivities=se, provenance=prov2)
                sec_applied, sec_status = True, "computed"
        q_new = quantify(peaks, k, elements)
        prev = dict(q.wt_percent_element)
        cur = dict(q_new.wt_percent_element)
        delta = max((abs(cur.get(s, 0.0) - prev.get(s, 0.0)) for s in set(prev) | set(cur)),
                    default=0.0)
        history.append({"iter": it + 1, "max_delta_wt%": round(delta, 6)})
        q = q_new
        if delta <= rules.tol:
            break
    # convergence is judged on the actual (unrounded) final delta, not the stored rounded value
    converged = bool(delta <= rules.tol)
    # the correction is "complete" only when it converged AND any requested secondary step applied
    correction_incomplete = (not converged) or (secondary and not sec_applied)
    info = {"mode": "matrix_corrected", "iterations_run": len(history), "history": history,
            "converged": converged, "final_max_delta_wt%": float(delta),
            "termination": "tolerance" if converged else "iteration_cap",
            "excluded_low_energy": [x for x in excluded if "min_corrected_line_kev" in x["reason"]],
            "excluded_not_detected": [x for x in excluded if x.get("detection")],
            "corrected_elements": [e.symbol for e in k_elems],
            "matrix_prior": prior_meta,
            # per-line evidence for EVERY measured line (detected and not), so the full grade +
            # uncertainty persist through the quant provenance, not only the exclusions.
            "line_evidence": {s: {"net": net_by.get(s), "net_sigma": sigma_by.get(s),
                                  "detection": grade.get(s, "unknown")}
                              for s in grade if s != "O"},
            "correction_incomplete": correction_incomplete}
    if secondary:
        info["secondary_fluorescence"] = {
            "status": sec_status, "applied": sec_applied,
            **(sec_meta or _secondary_meta()),
            "enhancement_factors": {s: (round(float(v), 6) if v is not None else None)
                                    for s, v in (sec_factors or {}).items()},
            "enhancement_status": dict(sec_statuses or {})}
    # Carry the full per-cluster correction record in the QuantResult provenance so it survives
    # save/load, machine-readable export and reporting (not just the pipeline's convergence check).
    q.provenance.params["composition_correction"] = _composition_correction_record(
        rules=rules, k=k, info=info, secondary=secondary, sec_applied=sec_applied,
        sec_status=sec_status, sec_meta=sec_meta, sec_factors=sec_factors,
        sec_statuses=sec_statuses)
    return q, k, info


def _composition_correction_record(*, rules, k, info, secondary, sec_applied, sec_status,
                                   sec_meta, sec_factors, sec_statuses) -> dict:
    """The per-cluster correction provenance block attached to each QuantResult."""
    applied_mode = "matrix_corrected"
    if secondary and sec_applied:
        applied_mode = "matrix_corrected+secondary_fluorescence"
    record = {
        "requested_mode": "matrix_corrected",
        "applied_mode": applied_mode,
        "secondary_requested": bool(secondary),
        "secondary_applied": bool(sec_applied),
        "secondary_status": sec_status,
        "converged": info["converged"],
        "correction_incomplete": info["correction_incomplete"],
        "final_max_delta_wt%": info["final_max_delta_wt%"],
        "iterations_run": info["iterations_run"],
        "corrected_elements": list(info["corrected_elements"]),
        "excluded_not_detected": list(info.get("excluded_not_detected", [])),
        "line_evidence": dict(info.get("line_evidence", {})),
        "matrix_prior": info.get("matrix_prior"),
        "effective_sensitivities": {s: float(v) for s, v in dict(k.sensitivities).items()},
        "effective_k_factors": {s: float(v) for s, v in dict(k.k_factors).items()},
        "instrument_assumptions": rules.geometry_provenance(),
    }
    if secondary:
        record["secondary_fluorescence"] = {
            **(sec_meta or _secondary_meta()),
            "enhancement_factors": {s: (round(float(v), 6) if v is not None else None)
                                    for s, v in (sec_factors or {}).items()},
            "enhancement_status": dict(sec_statuses or {})}
    return record


__all__ = ["CompositionRules", "effective_k_factors", "quantify_matrix_corrected"]
