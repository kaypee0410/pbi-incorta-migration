"""A stdio MCP server that answers the two Power BI Authoring MCP tools the app's reconcile uses
(connection_operations: ListLocalInstances / Connect / Disconnect; dax_query_operations: Execute) with dax-sql
(DAX -> DuckDB SQL) run on the rows saved in the .pbix. No Power BI Desktop, any OS.

Usage (in .env):  PBI_CHECK_MCP_CMD=python
                  PBI_CHECK_MCP_ARGS=<this file> --folder <folder of .pbix files> --daxsql <dax-sql dir> --cache <dir>
Each .pbix in the folder is listed as an open "instance" titled with its file name, as Power BI Desktop's window is;
Connect loads the one the app asks for (exported once to the cache: model.bim + parquet).
"""
from __future__ import annotations

import argparse
import datetime as dt
import decimal
import json
import subprocess
import sys
from pathlib import Path

import duckdb

HERE = Path(__file__).resolve().parent


def jsonable(v):
    if isinstance(v, (dt.date, dt.datetime, dt.time)):
        return v.isoformat()
    if isinstance(v, decimal.Decimal):
        return float(v)
    return v


class Folder:
    """Every .pbix of a folder, each answered by its own Oracle (started on Connect)."""

    def __init__(self, folder: Path, daxsql: Path, cache: Path):
        self.files = {p.stem: p for p in sorted(folder.glob("*.pbix"))}
        self.daxsql, self.cache, self.open = daxsql, cache, {}

    def call(self, tool: str, req: dict) -> dict:
        op = str(req.get("operation", "")).lower()
        if tool == "connection_operations" and op == "listlocalinstances":
            return {"data": [{"parentWindowTitle": s, "connectionString": f"daxsql://{s}"} for s in self.files]}
        if tool == "connection_operations" and op == "connect":
            stem = str(req.get("connectionString", "")).removeprefix("daxsql://")
            if stem not in self.open:
                self.open[stem] = Oracle(self.files[stem], self.daxsql, self.cache)
            return {"data": stem}
        if tool == "connection_operations":
            return {"data": None}
        oracle = self.open.get(str(req.get("connectionName", "")))
        if oracle is None:
            raise RuntimeError("not connected")
        return oracle.call(tool, req)


class Oracle:
    def __init__(self, pbix: Path, daxsql: Path, cache: Path):
        self.stem = pbix.stem
        self.dir = cache / self.stem
        if not (self.dir / "model.bim").exists():
            for p in (str(HERE), str(Path.cwd()), str(HERE.parent.parent)):  # this folder; the app's root
                if p not in sys.path:
                    sys.path.insert(0, p)
            from export_model import export
            export(pbix, self.dir)
        self.node = subprocess.Popen(["node", str(HERE / "compile.mjs"), str(daxsql), str(self.dir / "model.bim"),
                                      str(self.dir)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                     encoding="utf-8", bufsize=1)
        self.con = duckdb.connect()

    def compile(self, dax: str) -> dict:
        self.node.stdin.write(json.dumps({"dax": dax}) + "\n")
        self.node.stdin.flush()
        return json.loads(self.node.stdout.readline())

    def execute(self, dax: str, max_rows: int) -> dict:
        c = self.compile(dax)
        if "error" in c:
            raise RuntimeError(f"dax-sql {c['code']}: {c['error']}")
        cur = self.con.execute(c["sql"])
        names = [d[0] for d in cur.description]
        rows = cur.fetchmany(max_rows + 1)
        return {"columns": [{"name": n} for n in names], "isTruncated": len(rows) > max_rows,
                "rows": [{n: jsonable(v) for n, v in zip(names, r)} for r in rows[:max_rows]]}

    def call(self, tool: str, req: dict) -> dict:
        op = str(req.get("operation", "")).lower()
        if tool == "connection_operations":
            if op == "listlocalinstances":
                return {"data": [{"parentWindowTitle": self.stem, "connectionString": f"daxsql://{self.stem}"}]}
            if op == "connect":
                return {"data": f"daxsql-{self.stem}"}
            return {"data": None}
        if tool == "dax_query_operations" and op == "execute":
            return {"data": self.execute(req["query"], int(req.get("maxRows") or 100000))}
        raise RuntimeError(f"not supported: {tool} {op}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--folder", required=True, type=Path)
    ap.add_argument("--daxsql", required=True, type=Path)
    ap.add_argument("--cache", default=HERE / "cache", type=Path)
    a = ap.parse_args()
    sys.stdin.reconfigure(encoding="utf-8")         # the app writes UTF-8; Windows would read cp1252
    sys.stdout.reconfigure(encoding="utf-8")
    oracle = None
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        rid, method = msg.get("id"), msg.get("method")
        if rid is None:
            continue
        try:
            if method == "initialize":
                oracle = oracle or Folder(a.folder, a.daxsql, a.cache)
                result = {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                          "serverInfo": {"name": "daxsql-oracle", "version": "0.1"}}
            elif method == "tools/list":
                result = {"tools": [{"name": n, "inputSchema": {"type": "object"}}
                                    for n in ("connection_operations", "dax_query_operations")]}
            elif method == "tools/call":
                p = msg["params"]
                data = oracle.call(p["name"], (p.get("arguments") or {}).get("request") or {})
                result = {"content": [{"type": "text", "text": json.dumps(data)}]}
            else:
                result = {}
        except Exception as ex:  # noqa: BLE001
            result = {"isError": True, "content": [{"type": "text",
                                                    "text": json.dumps({"message": f"{type(ex).__name__}: {ex}"})}]}
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
