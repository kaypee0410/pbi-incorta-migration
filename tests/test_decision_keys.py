"""Decision keys (incorta/decisions.py): a recorded decision names its Decision Log entry by the rule id + the objects
it is about, so it still applies when the wording or the entry order (D#) changes; a recorded key that matches no
entry is reported ("recorded decision not applied: <key>") in the plan, the run warnings, the Decision Log and the
corpus reconcile; older files (topic / D# keys) migrate to the keys. Neutral model of test_reconcile_decisions."""
from __future__ import annotations

import json

import pytest

from pbi_insights.incorta.decisions import (DECIDED, NOT_APPLIED, apply, key, match, migrate, not_applied_text,
                                            warnings)
from pbi_insights.reconcile import run_reconcile
from pbi_insights.reconcile.compare import write_csv

pytest.importorskip("duckdb")
from test_reconcile_decisions import TOPIC, TRUTH, _entry, _plan, data, frames  # noqa: E402,F401

KEY = "never_blank:Sales|Store"


def _write(tmp_path, rec: dict):
    p = tmp_path / "decisions" / "nb.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(rec), encoding="utf-8")
    return p


def test_the_key_is_the_rule_and_its_objects(data):
    plan = _plan(data)
    assert _entry(plan)["key"] == KEY == key("never_blank", ["Sales", "Store"])
    assert key("additive_parts") == "additive_parts" and key("x", [" a ", ""]) == "x:a"
    keys = [d["key"] for d in plan["decisions"]]
    assert len(keys) == len(set(keys)) and all(keys)               # every entry has one, none shared


def test_a_recorded_key_survives_new_wording_and_a_new_entry_before_it(data, tmp_path, monkeypatch):
    rec = _write(tmp_path, {KEY: {"choice": "a", "owner": "Owner", "date": "2026-12-05"}})
    from pbi_insights.library import lib
    texts = lib().patterns["never_blank"]["texts"]
    monkeypatch.setitem(texts, "topic", "Reworded: {dim} values with no {fact} rows")
    plan = _plan(data)
    plan["decisions"].insert(0, {"id": "D0", "key": "other_rule", "topic": "a new entry", "status": "Proposed"})
    e = next(d for d in plan["decisions"] if d.get("accepts"))
    assert e["topic"] != TOPIC                                     # the wording changed
    assert apply(plan, rec) == 1 and e["status"] == DECIDED and plan["decisions_not_applied"] == []


def test_the_reconcile_accepts_what_a_keyed_decision_covers(data, tmp_path):
    plan = _plan(data)
    apply(plan, _write(tmp_path, {KEY: {"choice": "a"}}))
    d = tmp_path / "nb_truth"
    d.mkdir(parents=True, exist_ok=True)
    (d / "_variants.json").write_text("{}", encoding="utf-8")
    write_csv(d / "ST-01__none.csv", ["Store[Store]", "Total", "Bench"], TRUTH)
    run_reconcile(plan, data, tmp_path, "nb", mode="saved", frames=frames())
    assert plan["summary"]["reconciled"] == {"Accepted difference": 1}


def test_a_recorded_decision_that_matches_nothing_is_reported(data, tmp_path):
    plan = _plan(data)
    gone = "never_blank:Orders|Store"
    apply(plan, _write(tmp_path, {KEY: {"choice": "a"}, gone: {"choice": "a"}, "D3": {"choice": "b"}}))
    assert plan["decisions_not_applied"] == ["d3", gone.lower()]   # a D# names a row of one run: never applied
    assert plan["summary"]["decisions_not_applied"] == 2 and _entry(plan)["status"] == DECIDED
    assert warnings(plan) == [not_applied_text("d3"), not_applied_text(gone.lower())]
    assert warnings(plan)[1] == "recorded decision not applied: never_blank:orders|store"
    from openpyxl import Workbook

    from pbi_insights.incorta.sheets import add_incorta_sheets
    wb = Workbook()
    add_incorta_sheets(wb, plan)
    rows = list(wb["Decision Log"].iter_rows(values_only=True))
    head = rows[0]
    assert head[:2] == ("ID", "Key")
    miss = [r for r in rows[1:] if r[head.index("Status")] == NOT_APPLIED]
    assert [r[1] for r in miss] == ["d3", gone.lower()]
    assert miss[1][head.index("Decision")] == "recorded decision not applied: never_blank:orders|store"
    assert next(r for r in rows[1:] if r[1] == KEY)[head.index("Status")] == DECIDED


def test_an_older_file_keyed_by_topic_still_applies_and_migrates(data, tmp_path):
    plan = _plan(data)
    e = _entry(plan)
    other = next(d for d in plan["decisions"] if d is not e)
    old = {TOPIC: {"choice": "a", "owner": "Owner"}, other["id"]: {"choice": "b"}, "nothing like it": {"choice": "a"}}
    assert apply(plan, _write(tmp_path, old)) == 1                 # the topic still reads; D# does not
    new, renamed, missed = migrate(old, plan["decisions"])
    assert dict(renamed) == {TOPIC: KEY, other["id"]: other["key"]} and missed == ["nothing like it"]
    assert new == {KEY: old[TOPIC], other["key"]: {"choice": "b"}, "nothing like it": {"choice": "a"}}
    plan2 = _plan(data)
    assert apply(plan2, _write(tmp_path, new)) == 2 and plan2["decisions_not_applied"] == ["nothing like it"]
    assert match(KEY.upper(), plan2["decisions"])[1] == "key"      # keys match case-insensitively


def test_migrate_file_writes_the_keys_and_keeps_a_backup(data, tmp_path):
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
    from migrate_decisions import migrate_file
    samples = tmp_path / "samples"
    samples.mkdir()
    (samples / "nb.pbit").write_bytes(b"")                         # only its name is looked up; plan_of is given
    rec = _write(tmp_path, {TOPIC: {"choice": "a"}})
    r = migrate_file(rec, samples, plan_of=lambda p: _plan(data))
    assert r["written"] and r["renamed"] == [(TOPIC, KEY)] and r["missed"] == []
    assert json.loads(rec.read_text(encoding="utf-8")) == {KEY: {"choice": "a"}}
    assert json.loads(rec.with_suffix(".json.bak").read_text(encoding="utf-8")) == {TOPIC: {"choice": "a"}}
    assert migrate_file(rec, samples, plan_of=lambda p: _plan(data))["written"] is False     # already keys


def test_the_corpus_reconcile_applies_the_recorded_decisions(data, tmp_path):
    """reconcile/corpus.py prepare(): the plan carries decisions/<stem>.json, as the pipeline's does."""
    import zipfile

    from test_reconcile_decisions import layout, tmsl

    from pbi_insights.reconcile.corpus import prepare
    path = tmp_path / "nb.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    _write(tmp_path, {KEY: {"choice": "a"}, "never_blank:Gone|Store": {"choice": "a"}})
    plan = prepare(path, tmp_path / "decisions")["plan"]
    e = next(d for d in plan["decisions"] if d["key"] == KEY)
    assert e["status"] == DECIDED and plan["decisions_not_applied"] == ["never_blank:gone|store"]


# ---- regressions: a Power Query decision through the planner; a rule guard that fires is never silent -----------
def _pq_plan(tmp_path, monkeypatch):
    """test_reconcile's model with a Store query whose Table.Distinct on a key needs a decision (first row loaded)."""
    import zipfile

    import test_reconcile as R

    from pbi_insights.incorta.plan import build_plan
    from pbi_insights.pipeline import Options, analyze
    orig = R._m
    monkeypatch.setattr(R, "_m", lambda t: [
        "let", '    Source = Odbc.Query("dsn=X", "SELECT Store, Region FROM T"),',
        '    Up = Table.TransformColumns(Source, {{"Region", Text.Upper, type text}}),',
        '    One = Table.Distinct(Up, {"Store"})', "in", "    One"] if t == "Store" else orig(t))
    path = tmp_path / "pq.pbit"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("DataModelSchema", json.dumps(R.tmsl()).encode("utf-16-le"))
        z.writestr("Report/Layout", json.dumps(R.layout()).encode("utf-16-le"))
        z.writestr("Version", "1.28".encode("utf-16-le"))
    return build_plan(analyze(path, Options()), report_name="pq", check_data=False)


def test_a_power_query_decision_plans_with_its_key(tmp_path, monkeypatch):
    """The planner reads m2sql's PQDecision by field name (a positional unpack broke planning when the record grew)."""
    from pbi_insights.incorta.m2sql import PQDecision
    plan = _pq_plan(tmp_path, monkeypatch)
    e = next(d for d in plan["decisions"] if d["key"].startswith("power_query."))
    assert e["key"] == "power_query.first_row_per:Store|Store" and e["topic"] == "Store: one row per Store"
    assert plan["rule_errors"] == []
    d = PQDecision("t", "q", "header_rows")
    assert d.objects == () and d.topic == "t"                     # one record type, read by name


def test_a_rule_that_fails_is_reported_not_silent(data, monkeypatch, caplog):
    """The never-blank rule's guard (it once caught a TypeError from a decision() signature change): on this model it
    does not fire; when it does, the failure is in plan["rule_errors"] and the pipeline's warnings."""
    plan = _plan(data)
    assert plan["rule_errors"] == [] and any(d.get("accepts") for d in plan["decisions"])
    import pbi_insights.incorta.neverblank as nb

    def broken(planner):
        raise TypeError("decision() got an unexpected keyword argument")
    monkeypatch.setattr(nb, "add_decisions", broken)
    plan = _plan(data)
    assert plan["rule_errors"] == ["rule never_blank not applied (TypeError: decision() got an unexpected keyword "
                                   "argument)"]
    assert not any(d.get("accepts") for d in plan["decisions"])
