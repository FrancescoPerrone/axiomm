"""Tests for peaks file adapters (Stage two, S3b)."""

from __future__ import annotations

import json

import pytest

from axiomm.analysis.errors import OutputExistsError
from axiomm.analysis.models import AnalysisProvenance, Diagnostic
from axiomm.analysis.peaks.io import SCHEMA_VERSION, read_peaks, write_peaks
from axiomm.analysis.peaks.models import PeakMeasurement, PeakMeasurementSet


def _pset():
    return PeakMeasurementSet(
        measurements=(
            PeakMeasurement("Si", 1.74, 100.0, 130.0, 10.0, 3, True),
            PeakMeasurement("K", 3.31, 0.0, 0.0, 0.0, 0, False),
        ),
        provenance=AnalysisProvenance(tool="peaks", backend="net_intensity",
                                      params={"half_width_kev": 0.06}),
        diagnostics=[Diagnostic("info", "line_out_of_range", "x")],
    )


def test_roundtrip(tmp_path):
    write_peaks(_pset(), tmp_path, "sample")
    back = read_peaks(tmp_path, "sample")
    assert back.net_by_label() == {"Si": 100.0, "K": 0.0}
    assert back.measurements[1].in_range is False
    assert back.provenance.backend == "net_intensity"
    assert back.diagnostics[0].code == "line_out_of_range"


def test_schema_version_recorded(tmp_path):
    write_peaks(_pset(), tmp_path, "sample")
    doc = json.loads((tmp_path / "sample_peaks.json").read_text())
    assert doc["schema_version"] == SCHEMA_VERSION


def test_roundtrip_preserves_uncertainty_regime_fields(tmp_path):
    pset = PeakMeasurementSet(
        measurements=(
            PeakMeasurement("Fe", 6.404, 5000.0, 6000.0, 20.0, 9, True, net_sigma=80.0,
                            detection="detected", detection_significance=42.5,
                            fit_reduced_chi2=2.6,
                            net_sigma_expanded=129.0, uncertainty_regime="model_limited"),
        ),
        provenance=AnalysisProvenance(tool="peaks", backend="local_fit"),
    )
    write_peaks(pset, tmp_path, "u")
    m = read_peaks(tmp_path, "u").measurements[0]
    assert m.net_sigma == 80.0
    assert m.detection == "detected"
    assert m.detection_significance == 42.5
    assert m.fit_reduced_chi2 == 2.6
    assert m.net_sigma_expanded == 129.0
    assert m.uncertainty_regime == "model_limited"


def test_reads_v1_file_without_new_fields(tmp_path):
    """A v1 document (no net_sigma / regime keys) still loads, defaulting to unassessed."""
    doc = {"schema_version": 1, "provenance": None, "diagnostics": [],
           "measurements": [{"label": "Si", "center_kev": 1.74, "net": 100.0, "gross": 130.0,
                             "background": 10.0, "n_channels": 3, "in_range": True}]}
    (tmp_path / "old_peaks.json").write_text(json.dumps(doc))
    m = read_peaks(tmp_path, "old").measurements[0]
    assert m.net_sigma is None
    assert m.detection == "unknown"
    assert m.uncertainty_regime == "undetermined"


def test_refuses_silent_overwrite(tmp_path):
    write_peaks(_pset(), tmp_path, "sample")
    with pytest.raises(OutputExistsError):
        write_peaks(_pset(), tmp_path, "sample")
    write_peaks(_pset(), tmp_path, "sample", overwrite=True)
