"""Corpus golden test: the planner's output for every Power BI file in samples/ must equal its golden file in
tests/corpus/_golden/ (written by `python tools/corpus.py golden` before a change; git-ignored, client material).
Crashes are part of the output: a file that crashed must still crash the same way. Skips when samples/ or the golden
folder is empty. No hash seed is fixed: the output must not depend on it (tests/test_stable_output.py).
Rebuild the golden files after a deliberate change: `python tools/corpus.py golden`, once the differences are read."""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("corpus_tool", REPO / "tools" / "corpus.py")
corpus = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(corpus)

pytestmark = pytest.mark.corpus
FILES = [f for f in corpus.sample_files() if corpus.golden_path(f.name).is_file()]


@pytest.mark.skipif(not FILES, reason="no samples/*.pbix with a golden file in tests/corpus/_golden/")
@pytest.mark.parametrize("sample", FILES, ids=[f.name for f in FILES])
def test_planner_output_matches_golden(sample):
    result = corpus._run_all([sample], workers=1, check_data=True)[0]
    differences = corpus.compare(result)
    assert not differences, "\n".join(differences)
