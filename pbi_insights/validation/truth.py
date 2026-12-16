"""The truth: each insight's numbers from Power BI Desktop, through the Power BI modeling MCP server
(PBI_CHECK_MCP_CMD / PBI_CHECK_MCP_ARGS, a stdio JSON-RPC server; no client library needed).

Per insight and variant: EVALUATE SUMMARIZECOLUMNS(<grouping columns>, <visual / page / report filters>,
"<measure>", [<measure>], ...). SUMMARIZECOLUMNS drops the rows where every measure is blank: what the visual shows.
"""
from __future__ import annotations

import json
import logging
import os
import queue
import shlex
import subprocess
import threading
from datetime import datetime
from pathlib import Path

from ..analyze.ir import Agg, Bin, Col, Fn, InList, IsNull, Lit, Null, Un, walk
from .compare import NotRun

log = logging.getLogger(__name__)
NOT_CONNECTED = "Not run: Power BI Desktop not connected"
MAX_ROWS = 100000


# ---- DAX ------------------------------------------------------------------------------------------------------
def dax_col(t: str, c: str) -> str:
    return "'" + t.replace("'", "''") + "'[" + c.replace("]", "]]") + "]"


def dax_lit(v) -> str:
    if v is None:
        return "BLANK()"
    if isinstance(v, bool):
        return "TRUE()" if v else "FALSE()"
    if isinstance(v, (int, float)):
        return repr(v)
    s = str(v)
    try:                                         # a date / datetime value of the variant (ISO text from the truth)
        d = datetime.fromisoformat(s)
        if len(s) >= 10 and s[4] == "-" and s[7] == "-":
            return f"DATE({d.year}, {d.month}, {d.day}) + TIME({d.hour}, {d.minute}, {d.second})"
    except ValueError:
        pass
    return '"' + s.replace('"', '""') + '"'


CMP = {"=": "=", "==": "=", "!=": "<>", "<>": "<>", "<": "<", ">": ">", "<=": "<=", ">=": ">="}


def dax_cond(n) -> str:
    if isinstance(n, Col):
        return dax_col(n.table, n.column)
    if isinstance(n, Lit):
        return dax_lit(n.value)
    if isinstance(n, Null):
        return "BLANK()"
    if isinstance(n, Bin):
        if n.op in ("AND", "OR"):
            return f"({dax_cond(n.left)} {'&&' if n.op == 'AND' else '||'} {dax_cond(n.right)})"
        if n.op in CMP:
            return f"({dax_cond(n.left)} {CMP[n.op]} {dax_cond(n.right)})"
    if isinstance(n, InList):
        return f"({dax_cond(n.x)} IN {{{', '.join(dax_cond(v) for v in n.values)}}})"
    if isinstance(n, IsNull):
        return f"ISBLANK({dax_cond(n.x)})"
    if isinstance(n, Un) and n.op == "NOT":
        return f"NOT({dax_cond(n.x)})"
    if isinstance(n, Fn):
        if n.name == "TIMESTAMP_LIT" and isinstance(n.args[0], Lit):
            return dax_lit(str(n.args[0].value).replace(" ", "T"))
        if n.name in ("LIKE_CONTAINS", "LIKE_STARTS", "LIKE_ENDS"):
            x, v = dax_cond(n.args[0]), dax_cond(n.args[1])
            return {"LIKE_CONTAINS": f"CONTAINSSTRING({x}, {v})", "LIKE_STARTS": f"(LEFT({x}, LEN({v})) = {v})",
                    "LIKE_ENDS": f"(RIGHT({x}, LEN({v})) = {v})"}[n.name]
    raise NotRun(f"filter not translated to DAX ({type(n).__name__})")


def dax_filter(f) -> str:
    cols = sorted({(c.table, c.column) for c in walk(f.ir) if isinstance(c, Col)})
    if not cols or len({t for t, _ in cols}) > 1:
        raise NotRun(f"filter not translated to DAX ({f.text})")
    return f"FILTER(ALL({', '.join(dax_col(t, c) for t, c in cols)}), {dax_cond(f.ir)})"


IMPLICIT = {"SUM": "SUM", "AVG": "AVERAGE", "MIN": "MIN", "MAX": "MAX", "COUNT": "COUNTA"}


def dax_measure(spec, model_measures: set) -> str:
    if spec.name in model_measures:
        return "[" + spec.name.replace("]", "]]") + "]"
    a = spec.ir
    if isinstance(a, Agg) and isinstance(a.arg, Col) and a.pred is None:
        fn = "DISTINCTCOUNT" if a.distinct else IMPLICIT.get(a.func)
        if fn:
            return f"{fn}({dax_col(a.arg.table, a.arg.column)})"
    raise NotRun(f"measure {spec.name} not translated to DAX")


def dax_query(vp: dict, model_measures: set, slicer: dict | None = None) -> str:
    """The insight's SUMMARIZECOLUMNS: its grouping columns, the visual / page / report filters (not the saved slicer
    selections), the variant's slicer value, its measures. A visual Top N filter: the N values of its column by its
    measure under the same filters (TOPN keeps ties; SUMMARIZECOLUMNS drops blank values), applied with TREATAS."""
    flt = [dax_filter(f) for f in vp["filters"] if not str(f.text).startswith("Slicer:")]
    if slicer:
        flt.append(f"TREATAS({{{dax_lit(slicer['value'])}}}, {dax_col(slicer['table'], slicer['column'])})")
    head = ""
    topn = vp.get("topn")
    if topn:
        col = dax_col(topn["table"], topn["column"])
        m = "[" + topn["measure"].replace("]", "]]") + "]"
        inner = ", ".join([col] + flt + [f'"__v", {m}'])
        head = (f"DEFINE\n    VAR __topn = TOPN({int(topn['n'])}, SUMMARIZECOLUMNS({inner}), [__v], "
                f"{'DESC' if topn.get('desc', True) else 'ASC'})\n")
        flt = flt + [f'TREATAS(SELECTCOLUMNS(__topn, "__k", {col}), {col})']
    args = [dax_col(d.table, d.column) for d in vp["dims"]] + flt
    taken = {d.column.lower() for d in vp["dims"]}   # SUMMARIZECOLUMNS: a name label may not repeat a column's name
    for s in vp["measures"]:
        label, n = s.name, 1
        while label.lower() in taken:                # results are read by position: only the label changes
            n += 1
            label = f"{s.name} ({n})"
        taken.add(label.lower())
        args.append('"' + label.replace('"', '""') + '", ' + dax_measure(s, model_measures))
    return head + "EVALUATE\nSUMMARIZECOLUMNS(\n    " + ",\n    ".join(args) + "\n)"


def first_value_query(t: str, c: str) -> str:
    col = dax_col(t, c)
    return f"EVALUATE TOPN(1, FILTER(VALUES({col}), NOT ISBLANK({col})), {col}, ASC)"


# ---- MCP client -----------------------------------------------------------------------------------------------
class McpClient:
    """A stdio MCP client: newline-delimited JSON-RPC 2.0 (initialize, tools/call)."""

    def __init__(self, cmd: str, args: str, timeout: float = 180):
        argv = [cmd] + (shlex.split(args, posix=os.name != "nt") if args else [])
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True, encoding="utf-8", bufsize=1)
        self.timeout, self.next_id, self.lines = timeout, 0, queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()
        self.request("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                                    "clientInfo": {"name": "pbi-reconcile", "version": "1"}})
        self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    def _read(self):
        for line in self.proc.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def _send(self, msg: dict):
        self.proc.stdin.write(json.dumps(msg) + "\n")
        self.proc.stdin.flush()

    def request(self, method: str, params: dict) -> dict:
        self.next_id += 1
        rid = self.next_id
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        while True:
            try:
                line = self.lines.get(timeout=self.timeout)
            except queue.Empty as ex:
                raise TimeoutError(f"no answer to {method}") from ex
            if line is None:
                raise ConnectionError("the MCP server stopped")
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(str(msg["error"].get("message", msg["error"]))[:300])
                return msg.get("result") or {}

    def call(self, tool: str, request: dict) -> dict:
        res = self.request("tools/call", {"name": tool, "arguments": {"request": request}})
        text = "".join(c.get("text", "") for c in res.get("content") or [] if c.get("type") == "text")
        data = json.loads(text) if text.strip().startswith("{") else {"message": text}
        if res.get("isError"):
            raise RuntimeError(str(data.get("message") or text)[:300])
        return data

    def close(self):
        try:
            self.proc.stdin.close()
            self.proc.terminate()
        except Exception:  # noqa: BLE001
            pass


class Desktop:
    """The open Power BI Desktop model of the report (window title = the file's name)."""

    def __init__(self, client, connection: str, instance: dict | None = None, owns: bool = True):
        self.client, self.connection, self.instance, self.owns = client, connection, instance or {}, owns

    @staticmethod
    def find(client, stem: str) -> tuple[dict | None, int]:
        """(the local instance whose window title is the file's name, or None; how many are open)."""
        found = client.call("connection_operations", {"operation": "ListLocalInstances"}).get("data") or []
        inst = [x for x in found if str(x.get("parentWindowTitle", "")).strip().lower() == stem.strip().lower()]
        return (inst[0] if inst else None), len(found)

    @classmethod
    def open(cls, stem: str, client=None) -> tuple["Desktop | None", str]:
        """(Desktop, '') or (None, reason). `client` is any object with call(tool, request) (tests use a fake); a
        client given here stays open when the Desktop closes (the caller owns it)."""
        owns = client is None
        if client is None:
            cmd = os.environ.get("PBI_CHECK_MCP_CMD", "").strip()
            if not cmd:
                return None, "PBI_CHECK_MCP_CMD is not set"
            try:
                client = McpClient(cmd, os.environ.get("PBI_CHECK_MCP_ARGS", ""))
            except Exception as ex:  # noqa: BLE001
                return None, f"the MCP server did not start ({type(ex).__name__})"
        try:
            inst, n = cls.find(client, stem)
            if inst is None:
                return None, f"no Power BI Desktop window titled '{stem}' ({n} open)"
            res = client.call("connection_operations", {"operation": "Connect",
                                                        "connectionString": inst["connectionString"]})
            return cls(client, res.get("data") or "", inst, owns), ""
        except Exception as ex:  # noqa: BLE001
            return None, f"{type(ex).__name__}: {str(ex)[:200]}"

    def query(self, dax: str, timeout: float | None = None) -> tuple[list[str], list[tuple]]:
        """One DAX query; `timeout` seconds (the client's own default when None): longer is NotRun."""
        old = getattr(self.client, "timeout", None)
        if timeout and old is not None:
            self.client.timeout = timeout
        try:
            res = self.client.call("dax_query_operations", {"operation": "Execute", "connectionName": self.connection,
                                                            "query": dax, "resultMode": "Inline", "maxRows": MAX_ROWS})
        except TimeoutError as ex:
            raise NotRun(f"query timeout ({timeout or old:g} s)") from ex
        finally:
            if timeout and old is not None:
                self.client.timeout = old
        data = res.get("data") or {}
        if data.get("isTruncated"):
            raise NotRun(f"more than {MAX_ROWS:,} rows in Power BI")
        cols = [c["name"] for c in data.get("columns") or []]
        return cols, [tuple(r.get(c) for c in cols) for r in data.get("rows") or []]

    def close(self):
        """Disconnect; the MCP client stops too when this Desktop started it."""
        try:
            if self.connection:
                self.client.call("connection_operations", {"operation": "Disconnect",
                                                           "connectionName": self.connection})
        except Exception:  # noqa: BLE001 - closing never fails the run
            pass
        if self.owns and hasattr(self.client, "close"):
            self.client.close()


# ---- truth sources --------------------------------------------------------------------------------------------------
class TruthUnavailable(Exception):
    """No Power BI truth for this run; the message says why (every insight is Not run)."""


def _on_windows() -> bool:
    return os.name == "nt"


class DesktopTruth:
    """The open Power BI Desktop model of the report, asked through the MCP server; the answers are saved as CSV
    under `csv_dir`. `client`: any object with call(tool, request) (tests, the corpus run); without one the server
    starts from PBI_CHECK_MCP_CMD / PBI_CHECK_MCP_ARGS, Windows only."""
    saved = False

    def __init__(self, csv_dir, stem: str, client=None):
        self.csv_dir, self.stem, self.client = Path(csv_dir), stem, client

    def open(self) -> Desktop:
        """The connected Desktop, or TruthUnavailable with the reason."""
        if self.client is None:
            if not _on_windows():
                raise TruthUnavailable("Power BI Desktop runs on Windows only")
            if not os.environ.get("PBI_CHECK_MCP_CMD", "").strip():
                raise TruthUnavailable("PBI_CHECK_MCP_CMD is not set")
        desktop, reason = Desktop.open(self.stem, self.client)
        if desktop is None:
            raise TruthUnavailable(reason)
        return desktop


class SavedTruth:
    """The truth CSVs of an earlier Desktop run (`csv_dir`: <stem>_truth), read without Power BI."""
    saved = True

    def __init__(self, csv_dir):
        self.csv_dir = Path(csv_dir)
