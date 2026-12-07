"""tools/corpus.py with several worker processes (spawned on Windows): each worker rebuilds run_one by its module
name, so corpus must be imported as a real module (sys.path + `import corpus`, as tests/corpus/test_corpus.py does).
Two synthetic files, two workers: both run, none comes back as a "process" crash (a pickling error)."""
from __future__ import annotations

import sys
from pathlib import Path

from conftest import write_pbit

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tools"))
import corpus  # noqa: E402


def test_two_workers_run_every_file(tmp_path):
    files = [write_pbit(tmp_path / "first.pbit"), write_pbit(tmp_path / "second.pbit")]
    results = corpus._run_all(files, workers=2, check_data=False)
    assert [(r["file"], r["status"], r["crash"]) for r in results] == \
        [("first.pbit", "runs", None), ("second.pbit", "runs", None)]
    assert all(r["plan"] for r in results)
