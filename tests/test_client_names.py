"""tools/check_client_names.py: the names are a private list plus folder names of local source paths, never the
model's table / column / measure names (generic words such as Total Sales)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))

import check_client_names as cn  # noqa: E402

B = chr(92)      # a backslash, as Power Query writes Windows paths


def test_folder_names_of_local_paths():
    m = 'Csv.Document(File.Contents("C:' + B + B.join(["Users", "jdoe", "OneDrive - Acme Corp", "Clients", "Globex",
                                                        "Sales", "data.csv"]) + '"))'
    assert cn.path_folders(m) == {"jdoe", "Acme Corp", "Globex", "Sales"}     # Sales is dropped later (generic)
    unc = 'Folder.Files("' + B * 2 + B.join(["srv01", "share", "Initech", "reports"]) + '")'
    assert cn.path_folders(unc) == {"srv01", "Initech"}
    assert cn.path_folders('Sql.Database("server", "db")') == set()          # no local path


def test_private_list(tmp_path, monkeypatch):
    f = tmp_path / "client_names.txt"
    f.write_text("# clients\nGlobex\n\n  Initech  \n", encoding="utf-8")
    monkeypatch.setattr(cn, "PRIVATE_LIST", f)
    assert cn.private_names() == {"Globex", "Initech"}
    monkeypatch.setattr(cn, "PRIVATE_LIST", tmp_path / "missing.txt")
    assert cn.private_names() == set()
