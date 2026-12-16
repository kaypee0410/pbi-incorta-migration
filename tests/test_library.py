"""The pattern library (library/): schema, cross-references, and that the engine and the library agree."""
from __future__ import annotations

import ast
import json
import shutil
import string
from pathlib import Path

import pytest
import yaml

from pbi_insights.analyze import shapes
from pbi_insights.targets.incorta import homes
from pbi_insights.analyze.dax_translate import AGG, ITER, SIMPLE_SCALAR
from pbi_insights.library import ROOT, Library, LibraryError, lib

REPO = Path(__file__).resolve().parents[1]
CODE = REPO / "pbi_insights"


def test_library_loads_and_validates():
    pytest.importorskip("jsonschema")
    L = Library(ROOT)                                  # validates: schema.json + cross-references
    assert L.functions and L.patterns
    assert L.todo_home not in L.home_order
    assert [p["order"] for p in L.rule_patterns()] == sorted(p["order"] for p in L.rule_patterns())


def test_rule_table_matches_translator_function_sets():
    L = lib()
    assert homes.RULE_BY_ID["aggregate"].match[1] == set(AGG) | set(ITER) | {"COUNTROWS", "COUNTBLANK"}
    assert L.group("iterator") == set(ITER)
    assert set(SIMPLE_SCALAR) <= shapes.KNOWN_FNS
    assert set(shapes.PREREQ_FNS) == {"TREATAS", "CROSSFILTER", "USERELATIONSHIP"}
    assert all(isinstance(n, str) for n in L.functions)          # TRUE / FALSE quoted in functions.yaml


def test_every_shape_detector_exists_and_is_used():
    used = {p["dax_shape"]["detector"]["name"] for p in lib().rule_patterns()
            if p["dax_shape"]["detector"]["kind"] == "shape"}
    assert used == set(shapes.Shapes.SHAPES)


def test_templates_are_format_strings():
    fmt = string.Formatter()
    for pid, p in lib().patterns.items():
        for key, text in {**(p.get("checks") or {}), **(p.get("texts") or {})}.items():
            list(fmt.parse(text))                      # raises on a stray brace
    for f in (ROOT / "sql").glob("*.sql"):
        list(fmt.parse(f.read_text(encoding="utf-8")))


def test_verified_tests_exist():
    for pid, p in lib().patterns.items():
        for t in (p.get("verified") or {}).get("tests") or []:
            assert (REPO / t).is_file(), f"{pid}: {t}"


def _calls():
    """(file, line, pattern id, key) of every T("pid", "key") / lib().text / .template call in the code, and
    (file, line, None, name) of every .sql("name") call. An IfExp key gives both branches."""
    for f in CODE.rglob("*.py"):
        tree = ast.parse(f.read_text(encoding="utf-8"))
        for n in ast.walk(tree):
            if not isinstance(n, ast.Call) or not n.args:
                continue
            name = n.func.id if isinstance(n.func, ast.Name) else n.func.attr if isinstance(n.func, ast.Attribute) else ""
            a0 = n.args[0]
            if name in ("T", "text", "template") and len(n.args) >= 2 and isinstance(a0, ast.Constant):
                k = n.args[1]
                keys = [k] if not isinstance(k, ast.IfExp) else [k.body, k.orelse]
                for x in keys:
                    if isinstance(x, ast.Constant):
                        yield f, n.lineno, a0.value, x.value
                    elif isinstance(x, ast.JoinedStr):          # f"impact_pbi_{many}": the variants
                        parts = [v.value if isinstance(v, ast.Constant) else "{}" for v in x.values]
                        for v in ("one", "many"):
                            yield f, n.lineno, a0.value, "".join(parts).replace("{}", v)
            elif name == "sql" and isinstance(a0, ast.Constant) and isinstance(a0.value, str):
                yield f, n.lineno, None, a0.value


def test_every_template_the_code_names_exists():
    L, missing, n = lib(), [], 0
    for f, line, pid, key in _calls():
        n += 1
        try:
            if pid is None:
                L.sql_text(key)                    # library/sql, else library/targets/incorta/sql
            else:
                L.template(pid, key)
        except (LibraryError, AssertionError):
            missing.append(f"{f.relative_to(REPO)}:{line} {pid}.{key}")
    assert n > 200 and not missing, missing


def test_no_report_names_in_library():
    """Neutral names only: the library never names a sample report, tab or insight id."""
    samples = [p.stem.lower() for p in (REPO / "samples").glob("*.pbi[xt]")]
    text = "\n".join(p.read_text(encoding="utf-8").lower() for p in ROOT.rglob("*") if p.is_file())
    assert not [s for s in samples if s in text]


@pytest.mark.parametrize("change, error", [
    (lambda d: d["patterns"][0].__setitem__("home", "nowhere"), "home"),
    (lambda d: d["patterns"][0]["dax_shape"]["detector"].__setitem__("groups", ["no_such_group"]), "group"),
    (lambda d: d["patterns"][0].__setitem__("sources", ["no-such-source"]), "source"),
])
def test_a_broken_library_is_refused(tmp_path, change, error):
    root = tmp_path / "library"
    shutil.copytree(ROOT, root)
    f = root / "patterns" / "aggregate.yaml"
    doc = yaml.safe_load(f.read_text(encoding="utf-8"))
    change(doc)
    f.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True), encoding="utf-8")
    with pytest.raises(LibraryError, match=error):
        Library(root)


def test_unquoted_boolean_function_name_is_refused(tmp_path):
    root = tmp_path / "library"
    shutil.copytree(ROOT, root)
    f = root / "functions.yaml"
    f.write_text(f.read_text(encoding="utf-8").replace('  "TRUE":', "  TRUE:"), encoding="utf-8")
    with pytest.raises(LibraryError, match="quote"):
        Library(root)


def test_reasons_report_counts_own_blocked_and_reads():
    """Own todo / mv by reason; the measures blocked by them and the ones reading them from their MV counted apart."""
    from pbi_insights.library.hits import reasons_markdown, reasons_report
    pick = "IF(HASONEVALUE(Store[Region]), SELECTEDVALUE(Store[Region]), \"All\")"
    rows = [{"measure": "Pick", "home": "todo", "rule": "selector", "dax": pick},
            {"measure": "Uses Pick", "home": "insight_formula", "rule": "arithmetic", "blocked_by": ["Pick"]},
            {"measure": "Uses Uses Pick", "home": "insight_formula", "rule": "arithmetic", "blocked_by": ["Pick"]},
            {"measure": "Sets", "home": "mv", "rule": "table_build",
             "dax": "COUNTROWS(EXCEPT(VALUES(A[k]), VALUES(B[k])))"},
            {"measure": "Twice Sets", "home": "insight_formula", "rule": "arithmetic", "reads": ["Sets"]},
            {"measure": "Total", "home": "insight_formula", "rule": "aggregate", "dax": "SUM(Sales[Amount])"}]
    r = reasons_report({"file": "demo.pbix", "status": "runs", "plan": {"measures": rows}})
    assert r["rows"] == [
        {"home": "mv", "rule": "table_build", "functions": "EXCEPT", "own": 1, "blocked": 0, "reads_mv": 1},
        {"home": "todo", "rule": "selector", "functions": "HASONEVALUE, SELECTEDVALUE", "own": 1, "blocked": 2,
         "reads_mv": 0}]
    assert "| 2 | todo | selector | HASONEVALUE, SELECTEDVALUE | 1 | 2 | 0 | 1 |" in reasons_markdown([r])


def test_presentation_variable_reference_is_one_setting(monkeypatch):
    """$<name> (the Incorta docs, recorded as sources); single value; result sets not covered."""
    L = lib()
    assert L.pv_ref("pv_x") == "$pv_x" and not L.pv["multi_select"] and not L.pv["result_sets"]
    assert set(L.pv["layers"]) == {"insight_formula", "insight_filter", "dashboard_filter"}
    assert {"incorta-presentation-variable", "incorta-derived-variable", "incorta-global-variable"} <= \
        set(L.capabilities["sources"]) and L.pv["sources"]
    monkeypatch.setitem(L.capabilities["presentation_variables"], "ref_syntax", "SYNTAX({name})")
    assert L.pv_ref("pv_x") == "SYNTAX(pv_x)"


TARGET_FUNCTION_KEYS = {"incorta", "spark_sql", "layers"}
MV_TEMPLATES = {"calendar_column", "filter_values_mv", "flag_column", "flag_wrap", "flags_mv_base",
                "period_copy_block", "prior_period_block", "tab_mv_header"}


def test_neutral_library_validates_without_target_keys():
    """load(None) is the meaning only: no Incorta keys, implementations, capabilities or MV templates, and it
    validates (schema and cross-references) without them."""
    pytest.importorskip("jsonschema")
    from pbi_insights.library import load
    L = load(None)
    assert L.functions and L.patterns and not L.capabilities
    assert not [n for n, f in L.functions.items()
                if TARGET_FUNCTION_KEYS & set(f) or "incorta_function" in (f.get("implicit") or {})]
    assert not [pid for pid, p in L.patterns.items()
                if "implementations" in p or "incorta" in (p.get("date_parts") or {})]
    assert not MV_TEMPLATES & {p.stem for p in (ROOT / "sql").glob("*.sql")}
    with pytest.raises(LibraryError):
        L.sql("flag_column")


GOLDEN_LIBRARY = REPO / "tests" / "corpus" / "_golden" / "library_incorta.json"   # made on main, git-ignored


def test_incorta_merge_equals_today():
    """load("incorta") (meaning + library/targets/incorta) is the library as loaded before the split: documents,
    patterns, SQL templates and every accessor the engine reads."""
    if not GOLDEN_LIBRARY.is_file():
        pytest.skip("no snapshot of the library before the split (tests/corpus/_golden/library_incorta.json)")
    import pbi_insights.library as lm
    golden = json.loads(GOLDEN_LIBRARY.read_text(encoding="utf-8"))
    L = lm.load("incorta")
    assert L is lm.lib()
    now = {
        "functions": L.functions, "capabilities": L.capabilities, "families": L.families, "patterns": L.patterns,
        "sql": {n: L.sql_text(n) for n in golden["sql"]},
        "accessors": {
            "LAYERS": list(lm.LAYERS), "home_order": list(L.home_order), "todo_home": L.todo_home,
            "direct_homes": sorted(L.direct_homes), "tab_classes": list(L.tab_classes), "pv": L.pv,
            "pv_ref": L.pv_ref("x"),
            "convert": {k: L.convert(k, "$x") for k in ("string_as_long", "string_as_double", "long_as_string")},
            "implicit": {k: list(v) for k, v in L.implicit.items()},
            "prereqs": {k: list(v) for k, v in L.prereqs.items()},
            "known_functions": sorted(L.known_functions), "date_parts": L.date_parts(),
            "rule_patterns": [p["id"] for p in L.rule_patterns()], "default_pattern": L.default_pattern()["id"],
            "candidate_reports": L.candidate_reports, "mark_scope": {p: L.mark_scope(p) for p in sorted(L.patterns)},
            "rule_status": {p: L.rule_status(p) for p in sorted(L.patterns)},
            "incorta_function": {f: L.incorta_function(f) for f in sorted(L.functions)},
            "groups": {g: sorted(L.group(g)) for g in sorted({g for f in L.functions.values()
                                                             for g in f.get("groups") or []})},
            "impl_first": {p: L.impl(p) for p in sorted(L.patterns) if L.patterns[p].get("implementations")},
        },
    }
    now = json.loads(json.dumps(now, sort_keys=True, default=list))
    for part in golden:
        assert now[part] == golden[part], part
    assert {p.stem for p in (ROOT / "sql").glob("*.sql")} | {p.stem for p in (ROOT / "targets" / "incorta" / "sql").glob("*.sql")} \
        == set(golden["sql"])
    for pid in golden["patterns"]:                     # each implementation lives in the target, under the pattern id
        assert L.implementation(pid, "incorta") == golden["patterns"][pid]["implementations"], pid
