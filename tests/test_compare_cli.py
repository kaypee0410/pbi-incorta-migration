"""tools/compare_cli.py: sample files are named by their numbered ID only; no word of a file name reaches the output."""
from __future__ import annotations

import re
import subprocess
import sys

from conftest import ROOT, write_pbit

NAME = "Quarterly Zebrafinch Ledgerwood Mossback.pbit"
WORDS = re.findall(r"[A-Za-z]+", NAME.removesuffix(".pbit"))


def _run(*args) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(ROOT / "tools" / "compare_cli.py"), *args], cwd=ROOT,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=600)


def _leaks(text: str) -> list[str]:
    return [w for w in WORDS if w.lower() in text.lower()]


def test_resolve_by_numbered_id(tmp_path):
    sys.path.insert(0, str(ROOT / "tools"))
    from compare_cli import resolve
    write_pbit(tmp_path / NAME)
    write_pbit(tmp_path / "another.pbit")
    assert resolve(2, tmp_path) == tmp_path / NAME            # the order of corpus.py: sorted by name
    assert resolve(9, tmp_path) is None


def test_compare_names_no_file(tmp_path):
    write_pbit(tmp_path / NAME)
    res = _run("--file", "1", "--samples", str(tmp_path), "--main", str(ROOT))
    out = res.stdout + res.stderr
    assert res.returncode == 0, out
    assert not _leaks(out), _leaks(out)
    lines = [ln for ln in res.stdout.splitlines() if ln.strip()]
    assert lines and all(ln.startswith("file 1: ") for ln in lines)
    assert not [ln for ln in lines if ln.endswith(": different")]             # HEAD against itself
    for item in ("zip members", ".sql SHA-256", "Incorta Workbook cells", "PDF content streams"):
        assert any(item in ln for ln in lines), item


def test_missing_id_and_failed_run_print_no_name(tmp_path):
    write_pbit(tmp_path / NAME)
    res = _run("--file", "7", "--samples", str(tmp_path), "--main", str(ROOT))
    assert res.returncode == 2 and not _leaks(res.stdout + res.stderr)
    assert "file 7: no such file" in res.stdout
    (tmp_path / NAME).write_bytes(b"not a power bi file")        # the CLI fails on it: its message holds the path
    res = _run("--file", "1", "--samples", str(tmp_path), "--main", str(ROOT))
    assert res.returncode == 1 and not _leaks(res.stdout + res.stderr)
    assert "file 1: CLI exit main" in res.stdout
