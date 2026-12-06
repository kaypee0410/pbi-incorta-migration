"""Corpus reconcile orchestration (pbi_insights/reconcile/corpus.py): a fake Desktop launcher and a fake MCP client;
one file at a time, wait for the instance, the truth CSVs, close what was started, resume, limits, Not run reasons
grouped by emulator gap. Neutral dict model (tests/test_reconcile.py)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from pbi_insights.reconcile import run_reconcile
from pbi_insights.reconcile.corpus import (DONE, PARTIAL, READY_QUERY, Settings, load_results, report_markdown,
                                           run_corpus, wait_ready)
from pbi_insights.reconcile.gaps import gap

pytest.importorskip("duckdb")
from test_reconcile import FakeMcp, _plan, frames  # noqa: E402


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    import zipfile

    from test_reconcile import layout, tmsl

    from pbi_insights.pipeline import Options, analyze
    path = tmp_path_factory.mktemp("crec") / "rec.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return path, analyze(path, Options())


class Clock:
    """A fake clock: sleep() moves it; each query moves it `per_query` seconds."""

    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.t += s


class SlowMcp(FakeMcp):
    """The fake MCP server of test_reconcile, with Desktop opening the file after `appears` polls, a ready query,
    a Disconnect, the open files and a clock that each query moves."""

    def __init__(self, clock=None, appears=0, per_query=0.0, open_files=None):
        super().__init__()
        self.clock, self.appears, self.per_query = clock, appears, per_query
        self.open_files = set(open_files or ())
        self.polls, self.disconnects = 0, 0

    def call(self, tool, request):
        op = request["operation"]
        if op == "ListLocalInstances":
            self.polls += 1
            if self.polls <= self.appears:
                return {"data": []}
            return {"data": [{"parentWindowTitle": t, "parentProcessId": 4242,
                              "connectionString": "data source=localhost:1"} for t in sorted(self.open_files)]}
        if op == "Disconnect":
            self.disconnects += 1
            return {}
        if op == "Execute" and request["query"] == READY_QUERY:
            return {"data": {"columns": [{"name": "[ready]"}], "rows": [{"[ready]": 1}]}}
        if op == "Execute" and self.clock is not None:
            self.clock.t += self.per_query
        return super().call(tool, request)


class FakeLauncher:
    def __init__(self, mcp: SlowMcp):
        self.mcp, self.calls = mcp, []

    def start(self, path):
        self.calls.append(("start", Path(path).name))
        self.mcp.open_files.add(Path(path).stem)
        return "handle"

    def close(self, handle, instance, stem, timeout):
        self.calls.append(("close", stem, (instance or {}).get("parentProcessId")))
        self.mcp.open_files.discard(stem)
        return "closed"


def _ran(counts: dict) -> bool:
    """Both insights compared (whatever the result), none Not run."""
    return sum(counts.values()) == 2 and "Not run" not in counts


def _prep(data):
    return lambda path: {"plan": _plan(data), "data": data, "frames": frames()}


def _settings(**kw):
    return Settings(**{"exe": "fake.exe", "open_timeout": 60, "poll": 5, "max_variants": 0, "query_timeout": 30,
                       "report_minutes": 0, **kw})


def test_one_file_start_wait_query_close(built, tmp_path):
    path, data = built
    clock = Clock()
    mcp = SlowMcp(clock, appears=3)
    launcher = FakeLauncher(mcp)
    res = run_corpus([path], tmp_path, _settings(), mcp, launcher, prep=_prep(data), clock=clock, sleep=clock.sleep,
                     say=lambda s: None, results_dir=tmp_path / "res")
    r = res[0]
    assert not r.error and r.truth == "Power BI Desktop"
    assert launcher.calls == [("start", "rec.pbit"), ("close", "rec", 4242)]
    assert mcp.polls >= 4 and clock.t == 10                       # the first poll before the start, two more empty
    assert _ran(r.counts)
    folder = tmp_path / "rec_truth"
    assert (folder / DONE).is_file() and (folder / "OV-03__Store_Region.csv").is_file()
    assert load_results(tmp_path / "res")["rec.pbit"].counts == r.counts
    assert set(r.records) == {"OV-03", "OV-04"} and r.records["OV-03"]["rules"]


def test_resume_skips_a_finished_file_unless_refresh(built, tmp_path):
    path, data = built
    mcp = SlowMcp()
    launcher = FakeLauncher(mcp)
    kw = dict(prep=_prep(data), say=lambda s: None)
    first = run_corpus([path], tmp_path, _settings(), mcp, launcher, **kw)[0]
    n = len(mcp.queries)
    r = run_corpus([path], tmp_path, _settings(), mcp, launcher, **kw)[0]
    assert len(mcp.queries) == n and r.truth == "saved truth CSVs" and r.counts == first.counts
    assert [c[0] for c in launcher.calls] == ["start", "close"]
    run_corpus([path], tmp_path, _settings(), mcp, launcher, refresh=True, **kw)
    assert len(mcp.queries) > n and [c[0] for c in launcher.calls] == ["start", "close", "start", "close"]
    r = run_corpus([path], tmp_path, _settings(), None, None, saved=True, **kw)[0]     # no Desktop at all
    assert r.counts == first.counts


def test_a_file_already_open_is_used_and_left_open(built, tmp_path):
    path, data = built
    mcp = SlowMcp(open_files={"rec"})
    launcher = FakeLauncher(mcp)
    r = run_corpus([path], tmp_path, _settings(), mcp, launcher, prep=_prep(data), say=lambda s: None)[0]
    assert launcher.calls == [] and _ran(r.counts) and "rec" in mcp.open_files


def test_desktop_never_opens_the_file(built, tmp_path):
    path, data = built
    clock = Clock()
    mcp = SlowMcp(clock, appears=10 ** 6)
    launcher = FakeLauncher(mcp)
    r = run_corpus([path], tmp_path, _settings(open_timeout=30), mcp, launcher, prep=_prep(data), clock=clock,
                   sleep=clock.sleep, say=lambda s: None)[0]
    assert r.counts == {"Not run": 2} and [c[0] for c in launcher.calls] == ["start", "close"]
    assert r.records["OV-03"]["cell"] == "Not run: Power BI Desktop did not open rec.pbit within 30 s"
    assert r.records["OV-03"]["gap"] == "truth: Power BI Desktop"
    assert not (tmp_path / "rec_truth" / DONE).exists()            # asked again next run


def test_a_run_that_stopped_half_way_is_asked_again(built, tmp_path):
    path, data = built
    mcp = SlowMcp()
    launcher = FakeLauncher(mcp)
    kw = dict(prep=_prep(data), say=lambda s: None)
    run_corpus([path], tmp_path, _settings(), mcp, launcher, **kw)
    folder = tmp_path / "rec_truth"
    (folder / DONE).unlink()                                       # an earlier --reconcile run: _variants.json only
    run_corpus([path], tmp_path, _settings(), mcp, launcher, **kw)
    assert [c[0] for c in launcher.calls] == ["start", "close"]
    (folder / PARTIAL).write_text("")                              # a corpus run that stopped half-way
    run_corpus([path], tmp_path, _settings(), mcp, launcher, **kw)
    assert [c[0] for c in launcher.calls] == ["start", "close", "start", "close"] and not (folder / PARTIAL).exists()


def test_no_mcp_server_is_not_run_not_a_crash(built, tmp_path):
    path, data = built
    r = run_corpus([path], tmp_path, _settings(), None, None, prep=_prep(data), say=lambda s: None)[0]
    assert not r.error and r.counts == {"Not run": 2}


def test_variant_limit_and_saved_reason(built, tmp_path):
    path, data = built
    mcp = SlowMcp()
    r = run_corpus([path], tmp_path, _settings(max_variants=1), mcp, FakeLauncher(mcp), prep=_prep(data),
                   say=lambda s: None)[0]
    assert not any("East" in q for q in mcp.queries if "SUMMARIZECOLUMNS" in q)   # the variant was not asked
    plan = _plan(data)
    run_reconcile(plan, data, tmp_path, "rec", mode="saved", frames=frames())       # no limit: the saved reason
    rows = [x for x in plan["reconciliation"] if x["insight"] == "OV-03"]
    assert [x["variant"] for x in rows] == ["none", "Store_Region"]
    assert rows[1]["result"] == "Not run: variant limit (1 per insight)"
    assert _ran(r.counts) and r.variant_gaps == {"limit: variants per insight": 2}


def test_report_time_limit_is_saved_and_said_again(built, tmp_path):
    path, data = built
    clock = Clock()
    mcp = SlowMcp(clock, per_query=40.0)                           # 40 s a query, 1 minute per report
    r = run_corpus([path], tmp_path, _settings(report_minutes=1), mcp, FakeLauncher(mcp), prep=_prep(data),
                   clock=clock, sleep=clock.sleep, say=lambda s: None)[0]
    assert r.variant_gaps.get("limit: report time")
    marks = sorted(p.name for p in (tmp_path / "rec_truth").glob("*.notrun"))
    assert marks and (tmp_path / "rec_truth" / DONE).is_file()
    plan = _plan(data)
    run_reconcile(plan, data, tmp_path, "rec", mode="saved", frames=frames())
    said = {f"{x['insight']}__{x['variant']}.notrun": x["result"] for x in plan["reconciliation"]}
    assert all(said[m] == "Not run: report time limit (1 min)" for m in marks)


def test_query_timeout_is_not_run():
    class Slow:
        timeout = 5

        def call(self, tool, request):
            raise TimeoutError("no answer to tools/call")

    from pbi_insights.reconcile.formula import NotRun
    from pbi_insights.reconcile.truth import Desktop
    d = Desktop(Slow(), "c", owns=False)
    with pytest.raises(NotRun, match=r"query timeout \(30 s\)"):
        d.query("EVALUATE x", 30)
    assert d.client.timeout == 5
    assert gap("Not run: query timeout (30 s)") == "limit: query timeout"


def test_wait_ready_gives_up_after_the_open_timeout():
    clock = Clock()
    mcp = SlowMcp(clock, appears=10 ** 6)
    assert wait_ready(mcp, "rec", _settings(open_timeout=20, poll=5), clock, clock.sleep) is None
    assert clock.t >= 20 and mcp.polls == 5


@pytest.mark.parametrize("reason, group", [
    ("Not run: ago() not emulated (date column, offset, date part expected)", "emulator: ago()"),
    ("Not run: formula not emulated (toDate)", "emulator: toDate()"),
    ("Not run: formula not emulated (unexpected text at '$Year')", "emulator: presentation variable"),
    ("Not run: based on a tab MV that is designed by hand (Needs design)", "emulator: tab MV (by hand)"),
    ("Not run: a Top N filter on a Base Field per measure insight is not emulated", "emulator: Top N filter"),
    ("Not run: M has no Incorta formula yet (Needs design)", "plan: Needs design"),
    ("Not run: grouping column T[c] is not reachable from S.F", "emulator: join path / result set"),
    ("Not run: report time limit (60 min)", "limit: report time"),
    ("Not run: something new", "other"),
])
def test_gap_groups(reason, group):
    assert gap(reason) == group


def test_report_lists_counts_gaps_and_rules(built, tmp_path):
    path, data = built
    r = run_corpus([path], tmp_path, _settings(), None, None, prep=_prep(data), say=lambda s: None)[0]
    from pbi_insights.library.evidence import collect
    text = report_markdown([r], collect({}, {r.report: r.records}))
    assert "| rec.pbit |" in text and "| truth: Power BI Desktop | 2 | 2 | 1 |" in text
    assert "## Not run, by emulator gap" in text and "## Evidence per rule" in text
    assert "S1" not in text and "East" not in text                 # counts and names of rules only
