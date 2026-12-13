"""The cluster-counting-basis example runs end to end (QI01/QI02 demonstration).

The example asserts its own invariants internally (sum vs mean consistency, sqrt(M) significance
gain, unit invariance, saved-output round-trip), so executing it is the test.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

_EXAMPLE = Path(__file__).resolve().parents[2] / "docs" / "examples" / "cluster_counting_basis.py"


def test_example_runs(capsys):
    spec = importlib.util.spec_from_file_location("cluster_counting_basis", _EXAMPLE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.main()
    out = capsys.readouterr().out
    assert "detection_significance" in out
    assert "sqrt(M)" in out
