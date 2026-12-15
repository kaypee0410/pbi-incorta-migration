"""Corpus golden test: the planner's output for every Power BI file in samples/ must equal its golden file in
tests/corpus/_golden/ (written by `python tools/corpus.py golden` before a change; git-ignored, client material).
Crashes are part of the output: a file that crashed must still crash the same way. Skips when samples/ or the golden
folder is empty. No hash seed is fixed: the output must not depend on it (tests/test_stable_output.py).
Rebuild the golden files after a deliberate change: `python tools/corpus.py golden`, once the differences are read."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
# a plain import from tools/: the worker processes (spawned on Windows) rebuild corpus.run_one by its module name, and
# they inherit sys.path; a module loaded under another name (importlib) cannot be pickled to them
sys.path.insert(0, str(REPO / "tools"))
import corpus  # noqa: E402

pytestmark = pytest.mark.corpus
FILES = [f for f in corpus.sample_files() if corpus.golden_path(f.name).is_file()]


@pytest.mark.skipif(not FILES, reason="no samples/*.pbix with a golden file in tests/corpus/_golden/")
@pytest.mark.parametrize("sample", FILES, ids=[f"file{i}" for i in range(1, len(FILES) + 1)])
def test_planner_output_matches_golden(sample):
    result = corpus._run_all([sample], workers=1, check_data=True)[0]
    differences = corpus.compare(result)
    assert not differences, "\n".join(differences)


# the target-neutral layer (pipeline.analyze): written by `python tools/corpus.py golden --layer analysis`
ANALYSIS = [f for f in corpus.sample_files() if (corpus.GOLDEN / "analysis" / f"{f.name}.json").is_file()]


@pytest.mark.skipif(not ANALYSIS, reason="no analysis snapshot in tests/corpus/_golden/analysis/")
@pytest.mark.parametrize("sample", ANALYSIS, ids=[f"file{i}" for i in range(1, len(ANALYSIS) + 1)])
def test_analysis_layer_matches_golden(sample):
    result = corpus._run_all([sample], workers=1, check_data=True, layer="analysis")[0]
    differences = corpus.compare(result, layer="analysis")
    assert not differences, "\n".join(differences)
