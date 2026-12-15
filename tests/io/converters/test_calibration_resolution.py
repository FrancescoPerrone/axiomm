"""Tests for the calibration resolution ladder (Phase 4, Chunk 16).

Chunk 16 plumbs the resolution-ladder helpers into both
:class:`XRMMapH5Reader` and :class:`GenericHDF5MapReader`. Behaviour
in legacy mode is byte-identical to pre-Chunk-16; the only addition
is per-value provenance on ``payload.resolved_calibration`` and two
new info diagnostics (``calibration_resolved_from_preset``,
``calibration_resolved_from_metadata``, plus
``calibration_inferred`` and ``calibration_unresolved_strict_failure``
declared for later wiring).

The 2026-06-12 metadata audit on the inherited APS 13-ID-E dataset
(``melts/data/metadata_audit_report.md``) confirms that integer ROI
limits at ``/xrmmap/config/rois/limits`` are channel indices and the
historic ``roi_limit_scale=0.01`` matches ``mca_calib/slope`` — so
the Chunk-16 ROI-unit inference returns ``"channel_index"`` (with
provenance ``INFERRED``), not the misleading ``"centi_keV"`` that an
earlier helper draft used.
"""

from __future__ import annotations

import numpy as np
import pytest

from axiomm.io.converters import (
    XRMMAP_H5_SCHEMA,
    CalibrationSource,
    CalibrationUnresolvedError,
    ConversionMode,
    GenericHDF5MapReader,
    HDF5MapCalibration,
    XRMMapH5Calibration,
    XRMMapH5Reader,
)
from axiomm.io.converters.readers.hdf5_helpers import (
    resolve_energy_scale,
    resolve_navigation_scale_calibration,
    resolve_roi_limit_interpretation,
)

# ---------------------------------------------------------------------------
# Module-level helpers — tested directly per the modularity rule
# ---------------------------------------------------------------------------

def test_resolve_energy_scale_marks_user_config_when_user_value_set():
    rv = resolve_energy_scale(
        user_value=0.005, preset_value=0.01, mode=ConversionMode.LEGACY,
    )
    assert rv.value == pytest.approx(0.005)
    assert rv.source is CalibrationSource.USER_CONFIG


def test_resolve_energy_scale_falls_back_to_preset_in_legacy_mode():
    rv = resolve_energy_scale(
        user_value=None, preset_value=40.96 / 4096,
        mode=ConversionMode.LEGACY,
    )
    assert rv.value == pytest.approx(0.01)
    assert rv.source is CalibrationSource.LEGACY_PRESET


def test_resolve_energy_scale_marks_unknown_in_strict_mode():
    rv = resolve_energy_scale(
        user_value=None, preset_value=0.01, mode=ConversionMode.STRICT,
    )
    assert rv.value is None
    assert rv.source is CalibrationSource.UNKNOWN


def test_resolve_energy_scale_user_wins_over_preset_even_in_strict():
    rv = resolve_energy_scale(
        user_value=0.005, preset_value=0.01, mode=ConversionMode.STRICT,
    )
    assert rv.value == pytest.approx(0.005)
    assert rv.source is CalibrationSource.USER_CONFIG


def test_resolve_roi_limit_interpretation_returns_user_config_when_set():
    rv = resolve_roi_limit_interpretation(
        user_units="channel_index", preset_units=None,
        mode=ConversionMode.GENERIC,
    )
    assert rv.value == "channel_index"
    assert rv.source is CalibrationSource.USER_CONFIG


def test_resolve_roi_limit_interpretation_falls_back_to_preset():
    """Per the audit, the legacy preset carries channel_index."""
    rv = resolve_roi_limit_interpretation(
        user_units=None, preset_units="channel_index",
        mode=ConversionMode.LEGACY,
    )
    assert rv.value == "channel_index"
    assert rv.source is CalibrationSource.LEGACY_PRESET


def test_resolve_roi_limit_interpretation_returns_unknown_in_strict_mode():
    """Strict mode refuses preset fallback."""
    rv = resolve_roi_limit_interpretation(
        user_units=None, preset_units="channel_index",
        mode=ConversionMode.STRICT,
    )
    assert rv.value == "unknown"
    assert rv.source is CalibrationSource.UNKNOWN


def test_resolve_navigation_scale_marks_source_metadata_when_environ_has_beam_size():
    rv, _ = resolve_navigation_scale_calibration(
        {"Experiment.Beam_Size__Nominal": "2 um"},
        beam_size_key="Experiment.Beam_Size__Nominal",
        user_pixel_size_um=None,
        user_field_width_um=None,
        preset_legacy_field_width_um=500.0,
        xdim=10,
        mode=ConversionMode.LEGACY,
    )
    assert rv.value == pytest.approx(2.0)
    assert rv.source is CalibrationSource.SOURCE_METADATA


def test_resolve_navigation_scale_marks_legacy_preset_when_fallback_applies():
    rv, _ = resolve_navigation_scale_calibration(
        {},
        beam_size_key="Experiment.Beam_Size__Nominal",
        user_pixel_size_um=None,
        user_field_width_um=None,
        preset_legacy_field_width_um=500.0,
        xdim=10,
        mode=ConversionMode.LEGACY,
    )
    assert rv.value == pytest.approx(50.0)
    assert rv.source is CalibrationSource.LEGACY_PRESET


def test_resolve_navigation_scale_user_pixel_size_takes_priority_over_preset():
    rv, _ = resolve_navigation_scale_calibration(
        {},
        beam_size_key="Experiment.Beam_Size__Nominal",
        user_pixel_size_um=2.5,
        user_field_width_um=None,
        preset_legacy_field_width_um=500.0,
        xdim=10,
        mode=ConversionMode.LEGACY,
    )
    assert rv.value == pytest.approx(2.5)
    assert rv.source is CalibrationSource.USER_CONFIG


def test_resolve_navigation_scale_user_field_width_takes_priority_over_preset():
    rv, _ = resolve_navigation_scale_calibration(
        {},
        beam_size_key="Experiment.Beam_Size__Nominal",
        user_pixel_size_um=None,
        user_field_width_um=300.0,
        preset_legacy_field_width_um=500.0,
        xdim=10,
        mode=ConversionMode.LEGACY,
    )
    assert rv.value == pytest.approx(30.0)
    assert rv.source is CalibrationSource.USER_CONFIG


def test_resolve_navigation_scale_marks_unknown_when_no_fallback():
    rv, _ = resolve_navigation_scale_calibration(
        {},
        beam_size_key="Experiment.Beam_Size__Nominal",
        user_pixel_size_um=None,
        user_field_width_um=None,
        preset_legacy_field_width_um=None,
        xdim=10,
        mode=ConversionMode.LEGACY,
    )
    assert rv.value == 1.0
    assert rv.source is CalibrationSource.UNKNOWN


def test_resolve_navigation_scale_skips_preset_in_strict_mode():
    """Strict mode never falls back to preset; UNKNOWN even when preset set."""
    rv, _ = resolve_navigation_scale_calibration(
        {},
        beam_size_key="Experiment.Beam_Size__Nominal",
        user_pixel_size_um=None,
        user_field_width_um=None,
        preset_legacy_field_width_um=500.0,
        xdim=10,
        mode=ConversionMode.STRICT,
    )
    assert rv.source is CalibrationSource.UNKNOWN


# ---------------------------------------------------------------------------
# XRMMapH5Reader — mode parameter + resolved_calibration on payload
# ---------------------------------------------------------------------------

def test_xrmmap_reader_default_mode_is_generic():
    """Phase 4, Chunk 18: default flipped from LEGACY to GENERIC."""
    reader = XRMMapH5Reader()
    assert reader.mode is ConversionMode.GENERIC


def test_xrmmap_reader_accepts_mode_kw_only():
    reader = XRMMapH5Reader(mode=ConversionMode.STRICT)
    assert reader.mode is ConversionMode.STRICT


def test_xrmmap_reader_attaches_resolved_calibration(synthetic_xrmmap_h5):
    """All three calibration entries land on the payload with the
    expected provenance — default mode (GENERIC) still consults the
    preset, just at warning severity."""
    payload = XRMMapH5Reader().read(synthetic_xrmmap_h5("ok.h5"))
    rc = payload.resolved_calibration
    assert set(rc) == {"energy_scale", "energy_offset", "navigation_scale",
                       "roi_limit_units"}
    assert rc["energy_scale"].source is CalibrationSource.LEGACY_PRESET
    # energy_offset comes from the legacy preset (0.0) in default GENERIC mode.
    assert rc["energy_offset"].source is CalibrationSource.LEGACY_PRESET
    assert rc["energy_offset"].value == 0.0
    # Synthetic fixture's environ table has Experiment.Beam_Size__Nominal,
    # so the navigation scale comes from source metadata.
    assert rc["navigation_scale"].source is CalibrationSource.SOURCE_METADATA
    # Chunk 18: roi_limit_units now comes from the preset directly,
    # not from numeric inference.
    assert rc["roi_limit_units"].source is CalibrationSource.LEGACY_PRESET
    assert rc["roi_limit_units"].value == "channel_index"


def test_xrmmap_reader_user_calibration_overrides_preset(synthetic_xrmmap_h5):
    """Explicit XRMMapH5Calibration values are stamped USER_CONFIG and
    take priority over the legacy preset."""
    reader = XRMMapH5Reader(
        calibration=XRMMapH5Calibration(energy_scale=0.005),
    )
    payload = reader.read(synthetic_xrmmap_h5("user_cal.h5"))
    rc = payload.resolved_calibration
    assert rc["energy_scale"].source is CalibrationSource.USER_CONFIG
    assert rc["energy_scale"].value == pytest.approx(0.005)


def test_xrmmap_reader_emits_preset_and_metadata_diagnostics(synthetic_xrmmap_h5):
    payload = XRMMapH5Reader().read(synthetic_xrmmap_h5("ok.h5"))
    codes = {d.code for d in payload.diagnostics}
    assert "calibration_resolved_from_preset" in codes
    assert "calibration_resolved_from_metadata" in codes


def test_xrmmap_reader_marks_navigation_legacy_preset_when_environ_missing(
    synthetic_xrmmap_h5,
):
    """Without the environ table, navigation scale falls back to the
    legacy preset's fallback_field_width_um (500 µm / xdim)."""
    path = synthetic_xrmmap_h5("noenv.h5", include_environ=False)
    payload = XRMMapH5Reader().read(path)
    rc = payload.resolved_calibration
    assert rc["navigation_scale"].source is CalibrationSource.LEGACY_PRESET


def test_xrmmap_reader_resolved_calibration_propagates_to_manifest(
    synthetic_xrmmap_h5, tmp_path,
):
    """The new resolved_calibration must flow into the manifest sidecar
    via the additive "calibration" subkey added in Chunk 15."""
    from axiomm.io.converters.writers.manifest import build_manifest_dict
    payload = XRMMapH5Reader().read(synthetic_xrmmap_h5("ok.h5"))
    manifest = build_manifest_dict(
        input_path=tmp_path / "in.h5",
        output_path=tmp_path / "out.hspy",
        reader_name="xrmmap_h5",
        writer_name="hspy",
        payload=payload,
    )
    cal = manifest["axiomm_metadata"]["calibration"]
    assert set(cal) == {"energy_scale", "energy_offset", "navigation_scale",
                        "roi_limit_units"}
    assert cal["energy_scale"]["source"] == "legacy_preset"
    assert cal["energy_offset"]["source"] == "legacy_preset"
    assert cal["roi_limit_units"]["source"] == "legacy_preset"


# ---------------------------------------------------------------------------
# GenericHDF5MapReader — same shape of plumbing
# ---------------------------------------------------------------------------

def test_generic_reader_default_mode_is_generic():
    """Phase 4, Chunk 18: default flipped from LEGACY to GENERIC."""
    reader = GenericHDF5MapReader(schema=XRMMAP_H5_SCHEMA)
    assert reader.mode is ConversionMode.GENERIC


def test_generic_reader_accepts_mode_kw_only():
    reader = GenericHDF5MapReader(
        schema=XRMMAP_H5_SCHEMA, mode=ConversionMode.DIAGNOSTIC,
    )
    assert reader.mode is ConversionMode.DIAGNOSTIC


def test_generic_reader_attaches_resolved_calibration(synthetic_xrmmap_h5):
    """Generic reader configured with the XRM-Map schema treats every
    explicitly-passed HDF5MapCalibration field as USER_CONFIG (the
    generic reader has no named preset of its own — Chunks 17–18)."""
    reader = GenericHDF5MapReader(
        schema=XRMMAP_H5_SCHEMA,
        calibration=HDF5MapCalibration(
            energy_scale=0.01,
            roi_limit_units="channel_index",
            legacy_field_width_um=500.0,
        ),
    )
    payload = reader.read(synthetic_xrmmap_h5("ok.h5"))
    rc = payload.resolved_calibration
    assert set(rc) == {"energy_scale", "navigation_scale", "roi_limit_units"}
    assert rc["energy_scale"].source is CalibrationSource.USER_CONFIG
    assert rc["roi_limit_units"].source is CalibrationSource.USER_CONFIG
    assert rc["roi_limit_units"].value == "channel_index"


def test_generic_reader_strict_mode_raises_on_unresolved(synthetic_xrmmap_h5):
    """Strict mode raises CalibrationUnresolvedError when the user
    supplies no roi_limit_units and the generic reader has no preset
    to fall back to."""
    reader = GenericHDF5MapReader(
        schema=XRMMAP_H5_SCHEMA,
        mode=ConversionMode.STRICT,
    )
    with pytest.raises(
        CalibrationUnresolvedError, match="roi_limit_units|energy_scale",
    ):
        reader.read(synthetic_xrmmap_h5("ok.h5"))


# ---------------------------------------------------------------------------
# CalibrationUnresolvedError — declared but not yet raised
# ---------------------------------------------------------------------------

def test_calibration_unresolved_error_is_in_public_api():
    """Exception is exposed at the package top-level so Chunk-17 code
    and external callers can both reference the same class."""
    assert issubclass(CalibrationUnresolvedError, Exception)


def test_calibration_unresolved_error_inherits_axiomm_base():
    from axiomm.io.converters import AxiommConverterError
    assert issubclass(CalibrationUnresolvedError, AxiommConverterError)


# ---------------------------------------------------------------------------
# Energy offset: ROI channel-index intercept (F1) + strict policy (F2)
# ---------------------------------------------------------------------------

def test_channel_index_roi_bounds_include_energy_offset(synthetic_xrmmap_h5):
    """channel_index ROI [640, 670] at scale 0.01, offset -0.4838 → energies
    640*0.01 - 0.4838 = 5.9162 and 670*0.01 - 0.4838 = 6.2162."""
    payload = XRMMapH5Reader(
        calibration=XRMMapH5Calibration(
            energy_scale=0.01, energy_offset=-0.4838, roi_limit_units="channel_index",
        ),
    ).read(synthetic_xrmmap_h5("roi_off.h5", rois=[("Fe Ka", 640, 670)]))
    roi = payload.original_metadata["rois"][0]
    assert roi["start"] == pytest.approx(5.9162)
    assert roi["end"] == pytest.approx(6.2162)


def test_kev_roi_bounds_do_not_receive_energy_offset(synthetic_xrmmap_h5):
    """keV limits are already energies — the MCA intercept must NOT be added."""
    payload = XRMMapH5Reader(
        calibration=XRMMapH5Calibration(
            energy_scale=0.01, energy_offset=-0.4838, roi_limit_units="keV",
        ),
    ).read(synthetic_xrmmap_h5("roi_kev.h5", rois=[("band", 6, 7)]))
    roi = payload.original_metadata["rois"][0]
    assert (roi["start"], roi["end"]) == pytest.approx((6.0, 7.0))


def test_strict_mode_requires_explicit_energy_offset(synthetic_xrmmap_h5):
    """F2: strict mode refuses an assumed/preset offset, naming energy_offset
    (consistent with energy_scale's strict contract)."""
    reader = XRMMapH5Reader(
        calibration=XRMMapH5Calibration(
            energy_scale=0.01, roi_limit_units="channel_index",
        ),
        mode=ConversionMode.STRICT,
    )
    with pytest.raises(CalibrationUnresolvedError, match="energy_offset"):
        reader.read(synthetic_xrmmap_h5("strict_no_off.h5"))


def test_strict_mode_accepts_explicit_energy_offset(synthetic_xrmmap_h5):
    reader = XRMMapH5Reader(
        calibration=XRMMapH5Calibration(
            energy_scale=0.01, energy_offset=0.0, roi_limit_units="channel_index",
            # Strict refuses the synthetic file's nominal beam size, so supply
            # an explicit raster pitch for the navigation scale.
            pixel_size_um=2.0,
        ),
        mode=ConversionMode.STRICT,
    )
    payload = reader.read(synthetic_xrmmap_h5("strict_ok.h5"))
    assert payload.resolved_calibration["energy_offset"].source is CalibrationSource.USER_CONFIG
    assert payload.resolved_calibration["navigation_scale"].source is CalibrationSource.USER_CONFIG


# ---------------------------------------------------------------------------
# Navigation-scale scientific-safety diagnostics (metadata-review audit)
# ---------------------------------------------------------------------------

def test_navigation_scale_from_beam_size_warns_it_is_nominal():
    """A beam-size environ value is a nominal spot size, not confirmed scan
    pitch — resolving the nav scale from it must emit a warning."""
    rv, diags = resolve_navigation_scale_calibration(
        {"Experiment.Beam_Size__Nominal": "2 um"},
        beam_size_key="Experiment.Beam_Size__Nominal",
        user_pixel_size_um=None,
        user_field_width_um=None,
        preset_legacy_field_width_um=500.0,
        xdim=10,
        mode=ConversionMode.LEGACY,
    )
    assert rv.source is CalibrationSource.SOURCE_METADATA
    assert any(
        d.code == "navigation_scale_from_nominal_beam_size" and d.severity == "warning"
        for d in diags
    )


def test_explicit_pixel_size_outranks_nominal_beam_size():
    """Option A (U02.01): an explicit user pixel_size_um wins over the file's
    nominal beam_size — explicit user geometry beats a nominal spot size that is
    not a confirmed raster pitch. No nominal-beam warning fires when the user's
    value is used."""
    rv, diags = resolve_navigation_scale_calibration(
        {"Experiment.Beam_Size__Nominal": "2 um"},
        beam_size_key="Experiment.Beam_Size__Nominal",
        user_pixel_size_um=1.5,   # explicit pitch supplied — this wins
        user_field_width_um=None,
        preset_legacy_field_width_um=500.0,
        xdim=10,
        mode=ConversionMode.LEGACY,
    )
    assert rv.source is CalibrationSource.USER_CONFIG
    assert rv.value == pytest.approx(1.5)
    assert not any(
        d.code == "navigation_scale_from_nominal_beam_size" for d in diags
    )


def test_strict_mode_refuses_nominal_beam_size():
    """Strict mode requires explicit geometry or raster-pitch metadata; a nominal
    beam size is refused (UNKNOWN) with an explanatory diagnostic."""
    rv, diags = resolve_navigation_scale_calibration(
        {"Experiment.Beam_Size__Nominal": "2 um"},
        beam_size_key="Experiment.Beam_Size__Nominal",
        user_pixel_size_um=None,
        user_field_width_um=None,
        preset_legacy_field_width_um=500.0,
        xdim=10,
        mode=ConversionMode.STRICT,
    )
    assert rv.source is CalibrationSource.UNKNOWN
    assert any(
        d.code == "navigation_scale_nominal_beam_size_refused_in_strict"
        for d in diags
    )


def test_disabling_beam_size_key_lets_explicit_pixel_size_win():
    """The audit's recommended workaround: disable the beam_size lookup
    (beam_size_key=None) so a confirmed pitch is honoured, with no nominal warning."""
    rv, diags = resolve_navigation_scale_calibration(
        {"Experiment.Beam_Size__Nominal": "2 um"},
        beam_size_key=None,
        user_pixel_size_um=1.5,
        user_field_width_um=None,
        preset_legacy_field_width_um=500.0,
        xdim=10,
        mode=ConversionMode.LEGACY,
    )
    assert rv.source is CalibrationSource.USER_CONFIG
    assert rv.value == pytest.approx(1.5)
    assert not any(
        d.code == "navigation_scale_from_nominal_beam_size" for d in diags
    )


def test_field_height_um_supplied_emits_ignored_warning(synthetic_xrmmap_h5):
    """field_height_um is accepted but not consumed — it must not be silently
    ignored; the reader flags it."""
    payload = XRMMapH5Reader(
        calibration=XRMMapH5Calibration(
            energy_scale=0.01, energy_offset=0.0, roi_limit_units="channel_index",
            field_height_um=400.0,
        ),
    ).read(synthetic_xrmmap_h5("field_height.h5"))
    assert any(d.code == "field_height_um_ignored" for d in payload.diagnostics)


# ---------------------------------------------------------------------------
# U02.01 Finding 1: native MCA energy calibration (SOURCE_METADATA)
# ---------------------------------------------------------------------------


def test_stored_energy_grid_resolves_as_source_metadata(synthetic_xrmmap_h5):
    """An affine /xrmmap/mcasum/energy grid is adopted as SOURCE_METADATA and
    outranks the legacy preset; its slope/offset drive the energy axis."""
    n = 16
    grid = -0.25 + 0.0125 * np.arange(n)  # nonzero (negative) intercept
    p = synthetic_xrmmap_h5("egrid.h5", shape=(4, 3, n), energy_grid=grid)
    payload = XRMMapH5Reader().read(p)
    rc = payload.resolved_calibration
    assert rc["energy_scale"].source is CalibrationSource.SOURCE_METADATA
    assert rc["energy_offset"].source is CalibrationSource.SOURCE_METADATA
    assert rc["energy_scale"].value == pytest.approx(0.0125)
    assert rc["energy_offset"].value == pytest.approx(-0.25)
    energy_axis = next(a for a in payload.axes if a.index_in_array == 2)
    assert energy_axis.scale == pytest.approx(0.0125)
    assert energy_axis.offset == pytest.approx(-0.25)


def test_mca_calib_coefficients_resolve_when_no_grid(synthetic_xrmmap_h5):
    """With no stored grid, the mca_calib slope/offset coefficients are used
    as SOURCE_METADATA (nonzero-offset case)."""
    p = synthetic_xrmmap_h5(
        "coeff.h5", shape=(4, 3, 16), mca_slope=0.02, mca_offset=-0.1,
    )
    payload = XRMMapH5Reader().read(p)
    rc = payload.resolved_calibration
    assert rc["energy_scale"].source is CalibrationSource.SOURCE_METADATA
    assert rc["energy_scale"].value == pytest.approx(0.02)
    assert rc["energy_offset"].source is CalibrationSource.SOURCE_METADATA
    assert rc["energy_offset"].value == pytest.approx(-0.1)


def test_channel_index_roi_uses_metadata_slope_and_offset(synthetic_xrmmap_h5):
    """channel_index ROI bounds are converted with the SAME slope + offset as
    the (metadata-resolved) spectral axis."""
    p = synthetic_xrmmap_h5(
        "roi_md.h5", shape=(4, 3, 16),
        mca_slope=0.01, mca_offset=-0.4838,
        rois=[("Fe Ka", 640, 670)],
    )
    payload = XRMMapH5Reader(
        calibration=XRMMapH5Calibration(roi_limit_units="channel_index"),
    ).read(p)
    roi = payload.original_metadata["rois"][0]
    assert roi["start"] == pytest.approx(640 * 0.01 - 0.4838)
    assert roi["end"] == pytest.approx(670 * 0.01 - 0.4838)


def test_user_energy_scale_overrides_metadata(synthetic_xrmmap_h5):
    """Explicit user energy_scale still wins over native metadata."""
    p = synthetic_xrmmap_h5("over.h5", shape=(4, 3, 16), mca_slope=0.02)
    payload = XRMMapH5Reader(
        calibration=XRMMapH5Calibration(energy_scale=0.005),
    ).read(p)
    rc = payload.resolved_calibration
    assert rc["energy_scale"].source is CalibrationSource.USER_CONFIG
    assert rc["energy_scale"].value == pytest.approx(0.005)


def test_inherited_values_preserved_source_recorded_as_metadata(synthetic_xrmmap_h5):
    """The inherited 13-ID-E calibration (slope 0.01, offset 0) read from the
    stored grid gives numbers identical to the legacy preset, but is recorded
    as SOURCE_METADATA rather than LEGACY_PRESET."""
    n = 4096
    grid = 0.01 * np.arange(n)
    p = synthetic_xrmmap_h5("inherited.h5", shape=(4, 3, n), energy_grid=grid)
    payload = XRMMapH5Reader().read(p)
    rc = payload.resolved_calibration
    assert rc["energy_scale"].value == pytest.approx(40.96 / 4096)
    assert rc["energy_offset"].value == pytest.approx(0.0)
    assert rc["energy_scale"].source is CalibrationSource.SOURCE_METADATA


def test_conflicting_grid_and_coefficients_warn_grid_wins(synthetic_xrmmap_h5):
    """A stored grid that disagrees with the mca_calib coefficients fires a
    conflict warning; the grid (travelling with the summed counts) wins."""
    n = 16
    grid = 0.01 * np.arange(n)
    p = synthetic_xrmmap_h5(
        "conflict.h5", shape=(4, 3, n),
        energy_grid=grid, mca_slope=0.02, mca_offset=0.0,
    )
    payload = XRMMapH5Reader().read(p)
    codes = {d.code for d in payload.diagnostics}
    assert "energy_calibration_conflict" in codes
    assert payload.resolved_calibration["energy_scale"].value == pytest.approx(0.01)


def test_nonaffine_grid_is_rejected_and_falls_back_to_preset(synthetic_xrmmap_h5):
    """A non-uniformly-spaced energy grid cannot be represented by a linear axis;
    it is reported unusable and the ladder falls back to the legacy preset."""
    n = 16
    grid = np.cumsum(np.linspace(0.01, 0.03, n))  # increasing but non-affine
    p = synthetic_xrmmap_h5("nonaffine.h5", shape=(4, 3, n), energy_grid=grid)
    payload = XRMMapH5Reader().read(p)
    codes = {d.code for d in payload.diagnostics}
    assert "energy_grid_nonaffine" in codes
    assert payload.resolved_calibration["energy_scale"].source is CalibrationSource.LEGACY_PRESET


def test_per_detector_slope_is_unsupported_not_guessed(synthetic_xrmmap_h5):
    """A per-detector (length>1) mca_calib slope is reported unsupported rather
    than guessed; the ladder falls back to the preset."""
    p = synthetic_xrmmap_h5(
        "perdet.h5", shape=(4, 3, 16), mca_slope=np.array([0.01, 0.0102, 0.0099, 0.0101]),
    )
    payload = XRMMapH5Reader().read(p)
    codes = {d.code for d in payload.diagnostics}
    assert "mca_calib_unsupported" in codes
    assert payload.resolved_calibration["energy_scale"].source is CalibrationSource.LEGACY_PRESET
