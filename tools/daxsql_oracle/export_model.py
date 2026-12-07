"""Export a .pbix to what dax-sql needs: model.bim (TMSL) + one parquet file per table (the rows saved in the .pbix).

Usage: python export_model.py <file.pbix> <out_dir>
Model metadata comes from the app's own reader (pbi_insights.extract.model), the rows from pbixray, so the
oracle answers on exactly the rows Power BI Desktop would answer on.
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import duckdb

TYPES = {"Whole number": "int64", "Decimal number": "double", "Fixed decimal number": "decimal",
         "Date/time": "dateTime", "Date": "dateTime", "Time": "dateTime", "Text": "string",
         "True/false": "boolean", "Binary": "binary"}


def safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]+", "_", name)


def qualify(dax: str, home: str, home_cols: set, measures: set) -> str:
    """Power BI reads a bare [Column] in a measure of its home table as 'home'[Column]; dax-sql wants it written."""
    out, i, n = [], 0, len(dax)
    while i < n:
        ch = dax[i]
        if ch == '"':                                   # string literal: copy as-is
            j = i + 1
            while j < n and not (dax[j] == '"' and (j + 1 >= n or dax[j + 1] != '"')):
                j += 2 if dax[j] == '"' else 1
            out.append(dax[i:j + 1]); i = j + 1; continue
        if ch == "[":
            j = dax.find("]", i)
            while j != -1 and j + 1 < n and dax[j + 1] == "]":
                j = dax.find("]", j + 2)
            if j == -1:
                out.append(dax[i:]); break
            name = dax[i + 1:j].replace("]]", "]")
            prev = "".join(out).rstrip()[-1:] if out else ""
            qualified = prev in ("'",) or (prev and (prev.isalnum() or prev == "_"))
            if not qualified and name in home_cols and name not in measures:
                out.append("'" + home.replace("'", "''") + "'" + dax[i:j + 1])
            else:
                out.append(dax[i:j + 1])
            i = j + 1; continue
        out.append(ch); i += 1
    return "".join(out)


def export(pbix: Path, out: Path) -> dict:
    from pbixray import PBIXRay
    from pbi_insights.extract.model import from_vertipaq, normalize_model
    out.mkdir(parents=True, exist_ok=True)
    model = normalize_model(from_vertipaq(pbix))
    pbx = PBIXRay(str(pbix))
    con = duckdb.connect()
    stored: dict[str, set] = {}
    for t in model["tables"]:
        try:
            df = pbx.get_table(t["name"])
        except Exception as ex:  # noqa: BLE001
            print(f"no rows for {t['name']}: {type(ex).__name__}", file=sys.stderr)
            continue
        con.register("df", df)
        target = (out / (safe(t["name"]) + ".parquet")).resolve().as_posix().replace("'", "''")
        con.execute(f"COPY df TO '{target}' (FORMAT parquet)")
        con.unregister("df")
        stored[t["name"]] = set(df.columns)

    tables = []
    all_measures = {m["name"] for m in model["measures"]}
    cols_of = {}
    for c in model["columns"]:
        cols_of.setdefault(c["table"], set()).add(c["column"])
    for t in model["tables"]:
        cols, have = [], stored.get(t["name"], set())
        for c in model["columns"]:
            if c["table"] != t["name"] or c["column"].startswith("RowNumber-"):
                continue
            dt = TYPES.get(c["data_type"], "string")
            if dt == "binary":
                continue
            col = {"name": c["column"], "dataType": dt}
            if c["column"] in have:                        # stored values (data or calculated): read them as data
                col["sourceColumn"] = c["column"]
            elif c.get("dax"):                             # not stored: let dax-sql compute it
                col.update(type="calculated", expression=qualify(c["dax"], t["name"], cols_of.get(t["name"], set()), all_measures))
            else:
                continue
            if c.get("sort_by"):
                col["sortByColumn"] = c["sort_by"]
            cols.append(col)
        meas = [{"name": m["name"], "expression": qualify(m["dax"] or "BLANK()", t["name"], cols_of.get(t["name"], set()), all_measures)} for m in model["measures"]
                if m["table"] == t["name"]]
        tables.append({"name": t["name"], "columns": cols, "measures": meas,
                       "partitions": [{"name": t["name"], "mode": "import",
                                       "source": {"type": "entity", "entityName": safe(t["name"])}}]})
    rels = []
    for n, r in enumerate(model["relationships"]):
        rel = {"name": f"r{n}", "fromTable": r["from_table"], "fromColumn": r["from_column"],
               "toTable": r["to_table"], "toColumn": r["to_column"]}
        if not r.get("active", True):
            rel["isActive"] = False
        if str(r.get("cross_filter", "")).lower().startswith("both"):
            rel["crossFilteringBehavior"] = "bothDirections"
        if r.get("from_cardinality") == "one":
            rel["fromCardinality"] = "one"
        if r.get("to_cardinality") == "many":
            rel["toCardinality"] = "many"
        rels.append(rel)
    bim = {"name": pbix.stem, "compatibilityLevel": 1567, "model": {"tables": tables, "relationships": rels}}
    (out / "model.bim").write_text(json.dumps(bim, indent=1), encoding="utf-8")
    return {"tables": len(tables), "with_rows": len(stored)}


if __name__ == "__main__":
    print(export(Path(sys.argv[1]), Path(sys.argv[2])))
