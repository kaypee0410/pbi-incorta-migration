"""Corpus reconcile, unattended: for each Power BI file, one at a time, start Power BI Desktop with it, wait until the
modeling MCP server sees an instance titled with the file's name, ask the truth queries, save the CSVs, close that
Desktop, compare (reconcile/__init__.py) and keep the result per insight for the library evidence.

Settings (environment / .env; Settings.from_env):
    PBI_DESKTOP_EXE                 Power BI Desktop (default: the usual install path, else the Microsoft Store alias)
    PBI_DESKTOP_OPEN_TIMEOUT        seconds to wait for the file to open and answer a query (default 900)
    PBI_DESKTOP_CLOSE_TIMEOUT       seconds to wait for Desktop to close before it is ended (default 60)
    PBI_RECONCILE_MAX_VARIANTS      variants per insight, "none" included (default 4; 0 = all)
    PBI_RECONCILE_QUERY_TIMEOUT     seconds per Power BI query (default 120)
    PBI_RECONCILE_REPORT_MINUTES    minutes of truth queries per report (default 60; 0 = no limit)
Anything a limit skips is "Not run: <reason>", saved next to the CSVs so a later "saved" run says the same.

Resume: a file whose truth run finished (outputs/<stem>_truth/_done.json, or the _variants.json of an earlier
--reconcile run) is not queried again unless refresh=True;
saved=True never starts Desktop and compares again from the saved CSVs.

The Desktop this run starts is the one it closes (its process, else the window titled with the file's name); a file
already open in Desktop before the run is used and left open.
"""
from __future__ import annotations

import json
import os
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import Limits, _safe, run_reconcile
from ..validation.compare import NOT_RUN, kind
from .gaps import gap
from ..incorta.decisions import not_applied_text
from ..validation.truth import Desktop

DONE = "_done.json"
PARTIAL = "_partial"                     # a truth run that has not finished (asked again next time)
READY_QUERY = 'EVALUATE ROW("ready", 1)'


def default_exe() -> str:
    """The usual install path of Power BI Desktop, else the Microsoft Store app alias."""
    for p in (Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Microsoft Power BI Desktop" / "bin"
              / "PBIDesktop.exe",
              Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WindowsApps" / "PBIDesktopStore.exe"):
        if p.is_file():
            return str(p)
    return "PBIDesktop.exe"


def _num(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


@dataclass
class Settings:
    exe: str = ""
    open_timeout: float = 900
    close_timeout: float = 60
    poll: float = 5
    max_variants: int = 4
    query_timeout: float = 120
    report_minutes: float = 60

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(exe=os.environ.get("PBI_DESKTOP_EXE", "").strip() or default_exe(),
                   open_timeout=_num("PBI_DESKTOP_OPEN_TIMEOUT", 900),
                   close_timeout=_num("PBI_DESKTOP_CLOSE_TIMEOUT", 60),
                   max_variants=int(_num("PBI_RECONCILE_MAX_VARIANTS", 4)),
                   query_timeout=_num("PBI_RECONCILE_QUERY_TIMEOUT", 120),
                   report_minutes=_num("PBI_RECONCILE_REPORT_MINUTES", 60))

    def limits(self) -> Limits:
        return Limits(self.max_variants, self.query_timeout, self.report_minutes)


# ---- Power BI Desktop processes ----------------------------------------------------------------------------------
def _run(argv: list[str], timeout: float = 30) -> str:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout).stdout or ""
    except Exception:  # noqa: BLE001 - a missing tool or a hung command is "nothing found"
        return ""


def _alive(pid: int) -> bool:
    return str(pid) in _run(["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"]).replace('"', " ").split()


def _window_pids(stem: str) -> list[int]:
    """PBIDesktop processes whose main window title starts with the file's name."""
    lit = stem.replace("'", "''")
    out = _run(["powershell", "-NoProfile", "-NonInteractive", "-Command",
                "Get-Process PBIDesktop -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowTitle."
                f"StartsWith('{lit}') }} | ForEach-Object {{ $_.Id }}"])
    return [int(x) for x in out.split() if x.isdigit()]


class DesktopLauncher:
    """Starts Power BI Desktop with a file and closes the instance it started (taskkill: the window first, the
    process tree after close_timeout)."""

    def __init__(self, exe: str):
        self.exe = exe

    def start(self, path: Path):
        return subprocess.Popen([self.exe, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    @staticmethod
    def pids(handle, instance: dict | None, stem: str) -> list[int]:
        out = []
        for k, v in sorted((instance or {}).items()):
            if "parent" in k.lower() and k.lower().endswith("processid") and str(v).isdigit():
                out.append(int(v))
        if handle is not None and handle.poll() is None:
            out.append(handle.pid)
        out += _window_pids(stem)
        return list(dict.fromkeys(out))

    def close(self, handle, instance: dict | None, stem: str, timeout: float) -> str:
        pids = self.pids(handle, instance, stem)
        if not pids:
            return "no Power BI Desktop process found to close"
        for pid in pids:
            _run(["taskkill", "/PID", str(pid), "/T"])
        end = time.monotonic() + timeout
        while time.monotonic() < end and any(_alive(p) for p in pids):
            time.sleep(2)
        left = [p for p in pids if _alive(p)]
        for pid in left:
            _run(["taskkill", "/PID", str(pid), "/T", "/F"])
        return "closed" if not left else "ended (did not close in time)"


def wait_ready(client, stem: str, settings: Settings, clock=time.monotonic, sleep=time.sleep) -> dict | None:
    """Poll the MCP server until an instance titled with the file's name answers a query; None after open_timeout."""
    end = clock() + settings.open_timeout
    while True:
        try:
            inst, _ = Desktop.find(client, stem)
            if inst is not None:
                d, _ = Desktop.open(stem, client)
                if d is not None:
                    try:
                        d.query(READY_QUERY, min(settings.query_timeout or 60, 60))
                        return inst
                    finally:
                        d.close()
        except Exception:  # noqa: BLE001 - still loading: ask again
            pass
        if clock() >= end:
            return None
        sleep(settings.poll)


# ---- one file --------------------------------------------------------------------------------------------------
@dataclass
class FileResult:
    report: str
    truth: str = ""                          # "Power BI Desktop" / "saved truth CSVs" / the reason there is none
    minutes: float = 0.0
    desktop: str = ""                        # what happened to the Desktop this run started
    counts: dict = field(default_factory=dict)
    variant_gaps: dict = field(default_factory=dict)
    records: dict = field(default_factory=dict)
    error: str = ""
    decisions_not_applied: list = field(default_factory=list)      # recorded keys that matched no entry
    rule_errors: list = field(default_factory=list)                # rules a guard caught (plan["rule_errors"])


def prepare(path: Path, decisions_dir: Path | str = "decisions") -> dict:
    """The file's analysis and build plan (the corpus settings: the defaults, whatever .env says), with the recorded
    decisions of decisions/incorta/<stem>.json applied as the pipeline applies them (the reconcile accepts what they
    cover)."""
    for k in ("INCORTA_RESULT_SETS", "INCORTA_MULTI_FACT", "TAB_MV_REUSE_MIN", "PERIOD_MV_MAX_ROWS"):
        os.environ.pop(k, None)
    from ..incorta.decisions import apply
    from ..incorta.plan import build_plan
    from ..pipeline import Options, analyze, decisions_file
    data = analyze(path, Options())
    plan = build_plan(data, report_name=path.stem, check_data=False, classify=True)
    apply(plan, decisions_file(decisions_dir, "incorta", path.stem))
    return {"plan": plan, "data": data}


def finished(folder: Path) -> bool:
    """The truth of a file is complete: the corpus run finished it (_done.json), or an earlier --reconcile run saved
    it (_variants.json) and no corpus run stopped half-way."""
    return (folder / DONE).is_file() or ((folder / "_variants.json").is_file() and not (folder / PARTIAL).exists())


def _clear_truth(folder: Path) -> None:
    if folder.is_dir():
        for f in folder.iterdir():
            if f.is_file() and (f.suffix in (".csv", ".notrun") or f.name in ("_variants.json", DONE, PARTIAL)):
                f.unlink()


def reconcile_file(path: Path, out_dir: Path, settings: Settings, client=None, launcher=None, refresh: bool = False,
                   saved: bool = False, prep=prepare, clock=time.monotonic, sleep=time.sleep,
                   say=lambda s: None) -> FileResult:
    """One file: the truth from Desktop (unless saved / already done), the comparison, the evidence records."""
    from ..library.evidence import records
    path, out_dir = Path(path), Path(out_dir)
    res = FileResult(report=path.name)
    t0 = clock()
    try:
        p = prep(path)
        plan, data = p["plan"], p["data"]
        folder = out_dir / f"{_safe(path.stem)}_truth"
        if saved or (finished(folder) and not refresh):
            say(f"{path.name}: compare from the saved truth")
            run_reconcile(plan, data, out_dir, path.stem, mode="saved", frames=p.get("frames"))
        else:
            if refresh:
                _clear_truth(folder)
            unavailable, handle, inst, started = "", None, None, False
            try:
                if client is None:
                    unavailable = "the MCP server is not available (PBI_CHECK_MCP_CMD)"
                else:
                    inst, _ = Desktop.find(client, path.stem)
                    if inst is None:
                        say(f"{path.name}: starting Power BI Desktop")
                        handle, started = launcher.start(path), True
                        inst = wait_ready(client, path.stem, settings, clock, sleep)
                    if inst is None:
                        unavailable = (f"Power BI Desktop did not open {path.name} within "
                                       f"{settings.open_timeout:g} s")
                if unavailable:
                    run_reconcile(plan, data, out_dir, path.stem, mode="desktop", frames=p.get("frames"),
                                  unavailable=unavailable)
                else:
                    say(f"{path.name}: asking Power BI Desktop")
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / PARTIAL).write_text("", encoding="utf-8")
                    run_reconcile(plan, data, out_dir, path.stem, mode="desktop", frames=p.get("frames"),
                                  client=client, limits=settings.limits(), clock=clock)
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / DONE).write_text(json.dumps({"settings": {k: v for k, v in asdict(settings).items()
                                                                        if k != "exe"},
                                                           "counts": plan["summary"].get("reconciled")}, indent=1),
                                               encoding="utf-8")
                    (folder / PARTIAL).unlink()
            finally:
                if started and launcher is not None:
                    res.desktop = launcher.close(handle, inst, path.stem, settings.close_timeout)
        res.truth = str(plan["summary"].get("reconcile_truth") or "")
        res.counts = dict(plan["summary"].get("reconciled") or {})
        vg: dict[str, int] = {}
        for r in plan.get("reconciliation") or []:
            if kind(str(r.get("result") or "")) == NOT_RUN:
                g = gap(r["result"])
                vg[g] = vg.get(g, 0) + 1
        res.variant_gaps = dict(sorted(vg.items()))
        res.records = records(plan)
        res.decisions_not_applied = list(plan.get("decisions_not_applied") or [])
        res.rule_errors = list(plan.get("rule_errors") or [])
        for e in res.rule_errors:
            say(f"{path.name}: {e}")
        for k in res.decisions_not_applied:
            say(f"{path.name}: {not_applied_text(k)}")
    except Exception as ex:  # noqa: BLE001 - one file never stops the corpus
        res.error = f"{type(ex).__name__}: {str(ex).splitlines()[0][:200] if str(ex) else ''}"
    res.minutes = round((clock() - t0) / 60, 1)
    return res


def run_corpus(files: list[Path], out_dir: Path, settings: Settings, client=None, launcher=None, refresh=False,
               saved=False, prep=prepare, clock=time.monotonic, sleep=time.sleep, say=print,
               results_dir: Path | None = None) -> list[FileResult]:
    """Every file, one at a time; each result saved as <results_dir>/<stem>.json as soon as it is known."""
    out = []
    for f in files:
        r = reconcile_file(f, out_dir, settings, client, launcher, refresh, saved, prep, clock, sleep, say)
        say(f"{r.report}: {r.error or ', '.join(f'{k} {v}' for k, v in sorted(r.counts.items()))} "
            f"({r.minutes} min{', Desktop ' + r.desktop if r.desktop else ''})")
        if results_dir is not None:
            results_dir.mkdir(parents=True, exist_ok=True)
            (results_dir / f"{_safe(Path(f).stem)}.json").write_text(json.dumps(asdict(r), indent=1, default=str),
                                                                       encoding="utf-8")
        out.append(r)
    return out


def load_results(results_dir: Path) -> dict[str, FileResult]:
    out = {}
    for p in sorted(Path(results_dir).glob("*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            out[d["report"]] = FileResult(**d)
        except Exception:  # noqa: BLE001 - an unreadable result is a file to run again
            continue
    return out


# ---- the report ------------------------------------------------------------------------------------------------
COLS = ("Match", "Match (blank shown as 0)", "Accepted difference", "Extra rows in Incorta", "Missing rows",
        "Differs", "Not run")


def report_markdown(results: list[FileResult], ev: dict) -> str:
    """Per report the result counts, the emulator gaps that kept insights from running (corpus-wide, with the rules
    they block), and the evidence per rule. Counts, report file names and rule ids only."""
    from ..library.evidence import evidence_markdown
    L = ["# Corpus reconcile", "",
         "Per report: insights by their worst variant. Not run reasons are grouped by emulator gap (or run limit).", "",
         "| report | truth | minutes | " + " | ".join(COLS) + " | recorded decisions not applied | error |",
         "|" + "---|" * (len(COLS) + 5)]
    tot = {c: 0 for c in COLS}
    for r in results:
        for c in COLS:
            tot[c] += r.counts.get(c, 0)
        L.append(f"| {r.report} | {r.truth} | {r.minutes} | " + " | ".join(str(r.counts.get(c, 0)) for c in COLS)
                 + f" | {len(r.decisions_not_applied)} | {'; '.join(filter(None, [r.error] + r.rule_errors))} |")
    L.append("| **total** |  | " + str(round(sum(r.minutes for r in results), 1)) + " | "
             + " | ".join(str(tot[c]) for c in COLS) + " | "
             + str(sum(len(r.decisions_not_applied) for r in results)) + " |  |")
    gaps: dict[str, dict] = {}
    for r in results:
        for iid, rec in r.records.items():
            if rec.get("kind") == NOT_RUN:
                g = gaps.setdefault(rec["gap"], {"insights": 0, "variants": 0, "reports": set(), "rules": {}})
                g["insights"] += 1
                g["reports"].add(r.report)
                for pid in rec["rules"]:
                    g["rules"][pid] = g["rules"].get(pid, 0) + 1
        for gname, n in r.variant_gaps.items():
            gaps.setdefault(gname, {"insights": 0, "variants": 0, "reports": set(), "rules": {}})["variants"] += n
    L += ["", "## Not run, by emulator gap", "",
          "Insights: those with no variant run (their Reconciled cell); variants: every variant row not run. Rules: the "
          "rules of the insights the gap kept from running (top 6).", "",
          "| gap | insights | variants | reports | rules blocked |", "|---|---|---|---|---|"]
    for gname, g in sorted(gaps.items(), key=lambda kv: (-kv[1]["insights"], -kv[1]["variants"], kv[0])):
        top = ", ".join(f"{p} {n}" for p, n in sorted(g["rules"].items(), key=lambda x: (-x[1], x[0]))[:6])
        L.append(f"| {gname} | {g['insights']} | {g['variants']} | {len(g['reports'])} | {top} |")
    L += ["", "## Evidence per rule", "", evidence_markdown(ev)]
    return "\n".join(L)
