"""Report layout parser: pages (tabs), visuals (insights), field wells, titles, filters and sorts.

Supports the legacy single-file layout (Report/Layout) and the newer PBIR folder format
(Report/definition/pages/<page>/visuals/<visual>/visual.json). Both describe fields with the
same "semantic query" expressions ({"Column": ...}, {"Measure": ...}, {"Aggregation": ...}).
"""
from __future__ import annotations

import json
import logging
import re

from .package import Package

log = logging.getLogger(__name__)

AGG_FN = {0: "Sum", 1: "Average", 2: "CountDistinct", 3: "Min", 4: "Max", 5: "Count",
          6: "Median", 7: "StdDev", 8: "Variance"}
CMP = {0: "=", 1: ">", 2: ">=", 3: "<", 4: "<="}
SORT_DIR = {1: "ASC", 2: "DESC"}

GENERIC_VISUAL = {
    "card": "KPI card (single value)", "cardVisual": "KPI card (single value)", "multiRowCard": "Multi-row card",
    "map": "Bubble map", "filledMap": "Filled (choropleth) map", "azureMap": "Map", "shapeMap": "Shape map",
    "clusteredColumnChart": "Clustered column chart", "columnChart": "Stacked column chart",
    "hundredPercentStackedColumnChart": "100% stacked column chart",
    "clusteredBarChart": "Clustered bar chart", "barChart": "Stacked bar chart",
    "hundredPercentStackedBarChart": "100% stacked bar chart",
    "pieChart": "Pie chart", "donutChart": "Donut chart", "scatterChart": "Scatter / bubble chart",
    "areaChart": "Area chart", "stackedAreaChart": "Stacked area chart", "lineChart": "Line chart",
    "lineClusteredColumnComboChart": "Line + clustered column combo",
    "lineStackedColumnComboChart": "Line + stacked column combo", "ribbonChart": "Ribbon chart",
    "tableEx": "Table", "pivotTable": "Matrix (pivot)", "slicer": "Filter control (slicer)",
    "advancedSlicerVisual": "Filter control (button slicer)", "listSlicer": "Filter control (list slicer)",
    "textSlicer": "Filter control (text slicer)",
    "gauge": "Gauge", "kpi": "KPI (with trend/target)", "treemap": "Treemap", "waterfallChart": "Waterfall",
    "funnel": "Funnel", "decompositionTreeVisual": "Decomposition tree", "keyDriversVisual": "Key influencers",
    "textbox": "Text box (static)", "image": "Image (static)", "shape": "Shape (static)",
    "basicShape": "Shape (static)", "actionButton": "Button (navigation)", "pageNavigator": "Page navigator",
    "bookmarkNavigator": "Bookmark navigator", "visualGroup": "Visual group",
}
DECORATIVE = {"textbox", "image", "shape", "basicShape", "actionButton", "pageNavigator", "bookmarkNavigator",
              "visualGroup"}
SLICERS = {"slicer", "advancedSlicerVisual", "listSlicer", "textSlicer"}


# --------------------------------------------------------------------------- semantic-query helpers
def _num(v) -> int:
    """A position or size from the layout JSON as a whole number (missing or odd values -> 0)."""
    try:
        f = float(v)
        return round(f) if f == f else 0
    except (TypeError, ValueError):
        return 0
    
def _src_table(expr: dict | None, aliases: dict) -> str | None:
    sr = (expr or {}).get("SourceRef", {})
    if "Source" in sr:
        return aliases.get(sr["Source"], sr["Source"])
    return sr.get("Entity")


def field_ref(expr: dict, aliases: dict | None = None) -> dict:
    """Semantic-query expression -> {kind, table, field, agg?}."""
    aliases = aliases or {}
    if "Column" in expr:
        c = expr["Column"]
        return {"kind": "Column", "table": _src_table(c.get("Expression"), aliases), "field": c.get("Property")}
    if "Measure" in expr:
        m = expr["Measure"]
        return {"kind": "Measure", "table": _src_table(m.get("Expression"), aliases), "field": m.get("Property")}
    if "Aggregation" in expr:
        a = expr["Aggregation"]
        inner = dict(field_ref(a.get("Expression", {}), aliases))
        inner["agg"] = AGG_FN.get(a.get("Function"), str(a.get("Function")))
        inner["kind"] = "Column"
        inner["implicit"] = True
        return inner
    if "HierarchyLevel" in expr:
        h = expr["HierarchyLevel"]
        hier = (h.get("Expression") or {}).get("Hierarchy", {})
        base = hier.get("Expression", {})
        if "PropertyVariationSource" in base:
            pvs = base["PropertyVariationSource"]
            return {"kind": "Column", "table": _src_table(pvs.get("Expression"), aliases),
                    "field": pvs.get("Property"), "date_level": h.get("Level"), "hierarchy": hier.get("Hierarchy")}
        return {"kind": "Column", "table": _src_table(base, aliases), "field": h.get("Level"),
                "hierarchy": hier.get("Hierarchy")}
    return {"kind": "Other", "table": None, "field": json.dumps(expr)[:120]}


def ref_text(r: dict) -> str:
    s = f"{r.get('table')}[{r.get('field')}]"
    return f"{r['agg']}({s})" if r.get("agg") else s


def _literal(v: str | None):
    """Semantic-query literal -> (display text, python value, type)."""
    if v is None:
        return "NULL", None, "null"
    if len(v) >= 2 and v[0] == "'" and v[-1] == "'":
        return v, v[1:-1].replace("''", "'"), "str"
    m = re.match(r"^datetime'(.+)'$", v)
    if m:
        return f"TIMESTAMP '{m.group(1).replace('T', ' ')}'", m.group(1), "datetime"
    m = re.match(r"^(-?\d+)L$", v)
    if m:
        return m.group(1), int(m.group(1)), "int"
    m = re.match(r"^(-?\d+(?:\.\d+)?(?:E[+-]?\d+)?)[DM]$", v, re.I)
    if m:
        return m.group(1), float(m.group(1)), "float"
    if v in ("true", "false"):
        return v.upper(), v == "true", "bool"
    if v == "null":
        return "NULL", None, "null"
    return v, v, "raw"


def _operand(e: dict, aliases: dict) -> tuple[str, dict]:
    """Operand of a condition -> (text, normalized node)."""
    if "Literal" in e:
        text, value, typ = _literal(e["Literal"].get("Value"))
        return text, {"lit": value, "type": typ}
    r = field_ref(e, aliases)
    return ref_text(r), {"field": [r.get("table"), r.get("field")], "kind": r.get("kind"), "agg": r.get("agg")}


def condition(c: dict, aliases: dict) -> tuple[str, dict]:
    """Filter condition -> (readable text, normalized tree used later to build SQL)."""
    if "Comparison" in c:
        cc = c["Comparison"]
        lt, ln = _operand(cc["Left"], aliases)
        rt, rn = _operand(cc["Right"], aliases)
        op = CMP.get(cc.get("ComparisonKind"), "=")
        return f"{lt} {op} {rt}", {"op": "cmp", "cmp": op, "left": ln, "right": rn}
    if "In" in c:
        i = c["In"]
        cols = [_operand(x, aliases) for x in i.get("Expressions", [])]
        rows = [[_operand(x, aliases) for x in row] for row in i.get("Values", [])]
        if len(cols) == 1:
            text = f"{cols[0][0]} IN ({', '.join(r[0][0] for r in rows)})"
            return text, {"op": "in", "left": cols[0][1], "values": [r[0][1] for r in rows]}
        text = f"({', '.join(x[0] for x in cols)}) IN ({', '.join('(' + ', '.join(v[0] for v in r) + ')' for r in rows)})"
        return text, {"op": "unparsed", "raw": text}
    if "Not" in c:
        t, n = condition(c["Not"]["Expression"], aliases)
        return f"NOT ({t})", {"op": "not", "x": n}
    for key, op in (("And", "and"), ("Or", "or")):
        if key in c:
            lt, ln = condition(c[key]["Left"], aliases)
            rt, rn = condition(c[key]["Right"], aliases)
            return f"({lt} {op.upper()} {rt})", {"op": op, "left": ln, "right": rn}
    for key, op in (("Contains", "contains"), ("StartsWith", "startswith"), ("EndsWith", "endswith")):
        if key in c:
            lt, ln = _operand(c[key]["Left"], aliases)
            rt, rn = _operand(c[key]["Right"], aliases)
            return f"{lt} {op.upper()} {rt}", {"op": op, "left": ln, "right": rn}
    if "Between" in c:
        b = c["Between"]
        xt, xn = _operand(b["Expression"], aliases)
        lt, ln = _operand(b["LowerBound"], aliases)
        ut, un = _operand(b["UpperBound"], aliases)
        return f"{xt} BETWEEN {lt} AND {ut}", {"op": "between", "x": xn, "low": ln, "high": un}
    raw = json.dumps(c)[:300]
    return "UNPARSED: " + raw, {"op": "unparsed", "raw": raw}


def _topn(flt: dict) -> dict | None:
    """A Top N filter's subquery -> {n, desc, table, column, by: {kind, table, field, agg?}} (None when the shape
    is not the one Power BI writes: one selected column, one order-by, a Top count)."""
    for src in flt.get("From") or []:
        q = (((src.get("Expression") or {}).get("Subquery") or {}).get("Query")) or {}
        if not q:
            continue
        aliases = {x["Name"]: x.get("Entity") for x in q.get("From", []) if "Name" in x}
        sel, order, n = q.get("Select") or [], q.get("OrderBy") or [], q.get("Top")
        if len(sel) != 1 or len(order) != 1 or not isinstance(n, int) or n <= 0:
            return None
        col = field_ref(sel[0], aliases)
        by = field_ref(order[0].get("Expression") or {}, aliases)
        if col.get("kind") != "Column" or not col.get("table") or not col.get("field") or not by.get("field"):
            return None
        return {"n": n, "desc": order[0].get("Direction", 2) == 2, "table": str(col["table"]),
                "column": str(col["field"]), "by": {k: (str(v) if v is not None and k != "implicit" else v)
                                                    for k, v in by.items()}}
    return None


def parse_filters(filters, level: str) -> list[dict]:
    out = []
    for f in filters or []:
        expr = f.get("expression") or f.get("field")
        fld = field_ref(expr) if expr else {"table": None, "field": None, "kind": None}
        flt = f.get("filter")
        texts, trees = [], []
        topn = _topn(flt) if flt and f.get("type") == "TopN" else None
        if topn:
            by = ref_text(topn["by"]) if topn["by"].get("kind") != "Measure" else f"[{topn['by']['field']}]"
            word = "Top" if topn["desc"] else "Bottom"
            out.append({"level": level, "table": topn["table"], "field": topn["column"], "field_kind": "Column",
                        "filter_type": "TopN", "condition": f"{word} {topn['n']} {topn['table']}[{topn['column']}] by {by}",
                        "condition_tree": [], "applied": True, "topn": topn,
                        "hidden_in_view": bool(f.get("isHiddenInViewMode")), "locked": bool(f.get("isLockedInViewMode"))})
            continue
        if flt:
            aliases = {x["Name"]: x.get("Entity") for x in flt.get("From", []) if "Name" in x}
            for w in flt.get("Where", []):
                t, n = condition(w.get("Condition", {}), aliases)
                texts.append(t)
                trees.append(n)
        out.append({
            "level": level, "table": fld.get("table"), "field": fld.get("field"), "field_kind": fld.get("kind"),
            "filter_type": f.get("type"), "condition": " AND ".join(texts) if texts else None,
            "condition_tree": trees, "applied": bool(texts),
            "hidden_in_view": bool(f.get("isHiddenInViewMode")), "locked": bool(f.get("isLockedInViewMode")),
        })
    return out


def _jload(s, default=None):
    if s is None:
        return default
    if isinstance(s, (dict, list)):
        return s
    try:
        return json.loads(s)
    except (TypeError, ValueError):
        return default


def _reduction_text(binding) -> str | None:
    dr = (binding or {}).get("DataReduction") or {}
    parts = []
    for key in ("Primary", "Secondary"):
        v = dr.get(key)
        if v:
            kind = next(iter(v))
            cnt = (v.get(kind) or {}).get("Count") if isinstance(v.get(kind), dict) else None
            parts.append(f"{key}: {kind}{' ' + str(cnt) if cnt else ''}")
    return "; ".join(parts) or None


def _textbox_text(objects: dict) -> str:
    paras = (((objects or {}).get("general") or [{}])[0].get("properties") or {}).get("paragraphs", [])
    def run_text(r) -> str:                       # a dynamic value (bound to a field / measure) is a dict, not text
        v = r.get("value", "") if isinstance(r, dict) else ""
        return v if isinstance(v, str) else "{dynamic value}"
    return " / ".join("".join(run_text(r) for r in p.get("textRuns", [])) for p in paras).strip()


def _literal_prop(holder) -> str | None:
    if not holder:
        return None
    v = ((((holder[0].get("properties") or {}).get("text") or {}).get("expr") or {})
         .get("Literal", {}).get("Value"))
    return v.strip("'") if isinstance(v, str) else None


def _explicit_title(sv: dict) -> str | None:
    t = sv.get("title")
    if isinstance(t, dict) and t.get("text"):
        return t["text"]
    return (_literal_prop((sv.get("vcObjects") or {}).get("title"))
            or _literal_prop((sv.get("visualContainerObjects") or {}).get("title"))
            or _literal_prop((sv.get("objects") or {}).get("title")))


def _auto_title(vtype: str, fields: list[dict]) -> str:
    vals, cats = [], []
    for f in fields:
        name = f["display_name"]
        if name is None or name == "":                  # a field the file stores no name for
            continue
        name = str(name)
        if f["role"] in ("Y", "X", "Size", "Values", "Y2", "Tooltips") and f["kind"] == "Measure":
            if name not in vals and f["role"] != "Tooltips":
                vals.append(name)
        elif f["role"] in ("Category", "Series", "Details", "Rows", "Columns", "Location", "Values", "Legend", "Axis"):
            if f.get("active") is False and any(x["role"] == f["role"] and x.get("active") for x in fields):
                continue
            if name not in cats:
                cats.append(name)
    if vtype in SLICERS:
        return ", ".join(cats)

    def join(xs):
        return ", ".join(xs[:-1]) + (" and " if len(xs) > 1 else "") + xs[-1] if xs else ""

    if not cats:
        return join(vals)
    return f"{join(vals)} by {join(cats)}" if vals else join(cats)


def _slicer_mode(objects: dict) -> str | None:
    v = ((((objects or {}).get("data") or [{}])[0].get("properties") or {}).get("mode", {})
         .get("expr", {}).get("Literal", {}).get("Value"))
    return v.strip("'") if isinstance(v, str) else None


def _slicer_single(objects: dict) -> bool:
    """The slicer's Single select setting (objects.selection.singleSelect); off (several values) when not saved."""
    v = ((((objects or {}).get("selection") or [{}])[0].get("properties") or {}).get("singleSelect", {})
         .get("expr", {}).get("Literal", {}).get("Value"))
    return str(v).strip("'").lower() == "true"


def _slicer_selection(objects: dict, fields: list[dict]) -> dict | None:
    """A slicer saved with a selection filters its page; return that selection as a filter."""
    props = (((objects or {}).get("general") or [{}])[0].get("properties") or {})
    flt = (props.get("filter") or {}).get("filter") if isinstance(props.get("filter"), dict) else None
    if not flt or not flt.get("Where"):
        return None
    aliases = {x["Name"]: x.get("Entity") for x in flt.get("From", []) if "Name" in x}
    texts, trees = [], []
    for w in flt.get("Where", []):
        t, n = condition(w.get("Condition", {}), aliases)
        texts.append(t)
        trees.append(n)
    f0 = fields[0] if fields else {"table": None, "field": None}
    return {"level": "Slicer", "table": f0.get("table"), "field": f0.get("field"), "field_kind": "Column",
            "filter_type": "Categorical", "condition": " AND ".join(texts), "condition_tree": trees, "applied": True,
            "hidden_in_view": False, "locked": False}


def _image_name(objects: dict) -> str | None:
    return (((objects or {}).get("general") or [{}])[0].get("properties", {}).get("imageUrl", {})
            .get("expr", {}).get("ResourcePackageItem", {}).get("ItemName"))


def _finish_visual(v: dict, objects: dict | None = None) -> dict:
    v["slicer_selection"] = _slicer_selection(objects, v["fields"]) if v["visual_type"] in SLICERS else None
    v["slicer_single"] = _slicer_single(objects) if v["visual_type"] in SLICERS else None
    v["generic_type"] = GENERIC_VISUAL.get(v["visual_type"], f"Custom visual ({v['visual_type']})")
    v["decorative"] = v["visual_type"] in DECORATIVE
    v["is_slicer"] = v["visual_type"] in SLICERS
    v["is_custom"] = v["visual_type"] not in GENERIC_VISUAL
    if not v["title"] and v["visual_type"] == "image":
        v["title"] = "Image: " + (v.get("image") or "")
        v["title_source"] = "image"
    if not v["title"] and not v["decorative"]:
        v["title"] = _auto_title(v["visual_type"], v["fields"])
        v["title_source"] = "auto"
    return v


def _unreadable(page: dict, container, ex: Exception, warnings: list) -> dict:
    """A visual whose definition cannot be read: kept in the list, named in the warnings, to be rebuilt by hand."""
    log.exception("visual %s on page %s could not be read", container, page.get("name"))
    warnings.append(f"A visual on page {page.get('name')!r} could not be read ({type(ex).__name__}: {ex}): it is listed as "
                    f"'Unreadable visual', rebuild it by hand")
    return _finish_visual({"page": page["name"], "page_ordinal": page["ordinal"], "container": container,
                           "visual_type": "unknown", "x": 0, "y": 0, "w": 0, "h": 0, "title": "Unreadable visual",
                           "title_source": "auto", "text": None, "fields": [], "sort": [], "sort_spec": [],
                           "rendered_sort": [], "visual_filters": [], "data_reduction": None, "slicer_mode": None,
                           "image": None}, {})


# --------------------------------------------------------------------------- legacy Report/Layout
def _legacy_visual(vc: dict, c: dict, pos: dict, page: dict) -> dict:
    sv = c.get("singleVisual") or {}
    vtype = sv.get("visualType") or "unknown"
    proto = sv.get("prototypeQuery") or {}
    aliases = {f["Name"]: f.get("Entity") for f in proto.get("From", []) if "Name" in f}
    selects = {x.get("Name"): x for x in proto.get("Select", [])}
    dt = _jload(vc.get("dataTransforms"), {}) or {}
    disp = {x.get("queryName"): x for x in dt.get("selects", [])}
    q = _jload(vc.get("query"), {}) or {}
    cmd = ((q.get("Commands") or [{}])[0].get("SemanticQueryDataShapeCommand") or {})
    fields = []
    for role, items in (sv.get("projections") or {}).items():
        for it in items:
            qref = it.get("queryRef")
            sel = selects.get(qref)
            if not sel:
                continue
            ref = field_ref({k: v for k, v in sel.items() if k != "Name"}, aliases)
            d = disp.get(qref, {})
            fields.append({"role": role, "kind": ref["kind"], "table": ref["table"], "field": ref["field"],
                           "agg": ref.get("agg"), "implicit": bool(ref.get("implicit")),
                           "display_name": d.get("displayName") or ref["field"], "format": d.get("format"),
                           "active": bool(it.get("active"))})
    saved, saved_spec = [], []
    for o in proto.get("OrderBy") or []:
        ref = field_ref(o["Expression"], aliases)
        direction = SORT_DIR.get(o.get("Direction"), "ASC")
        saved.append(f"{ref_text(ref)} {direction}")
        saved_spec.append(dict(ref, direction=direction))
    rendered, rendered_spec = [], []
    q_aliases = {f["Name"]: f.get("Entity") for f in (cmd.get("Query") or {}).get("From", []) if "Name" in f}
    for o in (cmd.get("Query") or {}).get("OrderBy") or []:
        ref = field_ref(o["Expression"], q_aliases)
        direction = SORT_DIR.get(o.get("Direction"), "ASC")
        rendered.append(f"{ref_text(ref)} {direction}")
        rendered_spec.append(dict(ref, direction=direction))
    objects = sv.get("objects") or {}
    title = _explicit_title(sv)
    text = _textbox_text(objects) if vtype == "textbox" else None
    v = {"page": page["name"], "page_ordinal": page["ordinal"], "container": c.get("name"),
         "visual_type": vtype, "x": _num(pos.get("x", 0) or 0), "y": _num(pos.get("y", 0) or 0),
         "w": _num(pos.get("width", 0) or 0), "h": _num(pos.get("height", 0) or 0),
         "title": title or text, "title_source": "explicit" if title else ("text box" if text else "auto"),
         "text": text, "fields": fields, "sort": saved or rendered,
         "sort_spec": saved_spec or rendered_spec,
         "rendered_sort": rendered if saved and rendered and saved != rendered else [],
         "visual_filters": parse_filters(_jload(vc.get("filters"), []), "Visual"),
         "data_reduction": _reduction_text(cmd.get("Binding")), "slicer_mode": _slicer_mode(objects),
         "image": _image_name(objects)}
    return _finish_visual(v, objects)


def parse_legacy(lay: dict) -> dict:
    report_filters = parse_filters(_jload(lay.get("filters"), []), "Report")
    pages, visuals, warnings = [], [], []
    for s in sorted(lay.get("sections", []), key=lambda x: x.get("ordinal") if isinstance(x.get("ordinal"), (int, float)) else 0):
        cfg = _jload(s.get("config"), {}) or {}
        page = {"ordinal": s.get("ordinal", 0), "id": s.get("name"), "name": s.get("displayName") or s.get("name"),
                "width": s.get("width"), "height": s.get("height"),
                "filters": parse_filters(_jload(s.get("filters"), []), "Page"),
                "hidden": cfg.get("visibility") == 1}
        containers = []
        for vc in s.get("visualContainers", []):
            c = _jload(vc.get("config"), {}) or {}
            try:
                pos = (c.get("layouts") or [{}])[0].get("position", {}) or {}
                pos.get("x")
            except (AttributeError, IndexError, KeyError, TypeError):      # a damaged position: top left
                pos = {}
            containers.append((_num(pos.get("y", vc.get("y", 0)) or 0), _num(pos.get("x", vc.get("x", 0)) or 0), vc, c, pos))
        containers.sort(key=lambda t: (t[0], t[1]))
        page_visuals = []
        for vc_tuple in containers:
            _, _, vc, c, pos = vc_tuple
            if c.get("singleVisualGroup"):
                continue                       # grouping container, its children are listed separately
            try:
                page_visuals.append(_legacy_visual(vc, c, pos, page))
            except Exception as ex:  # noqa: BLE001 - one damaged visual must not stop the report
                page_visuals.append(_unreadable(page, c.get("name"), ex, warnings))
        for i, v in enumerate(page_visuals, start=1):
            v["seq"] = i
        page["visual_count"] = len(page_visuals)
        page["data_visual_count"] = sum(1 for v in page_visuals if not v["decorative"])
        pages.append(page)
        visuals.extend(page_visuals)
    return {"format": "legacy (Report/Layout)", "pages": pages, "visuals": visuals,
            "report_filters": report_filters, "warnings": warnings}


# --------------------------------------------------------------------------- PBIR (Report/definition)
def _pbir_visual(vj: dict, page: dict) -> dict:
    sv = vj.get("visual") or {}
    pos = vj.get("position") or {}
    vtype = sv.get("visualType") or "unknown"
    query = sv.get("query") or {}
    fields = []
    for role, rdata in (query.get("queryState") or {}).items():
        for pr in (rdata or {}).get("projections", []):
            ref = field_ref(pr.get("field", {}))
            fields.append({"role": role, "kind": ref["kind"], "table": ref["table"], "field": ref["field"],
                           "agg": ref.get("agg"), "implicit": bool(ref.get("implicit")),
                           "display_name": pr.get("displayName") or ref["field"], "format": None,
                           "active": bool(pr.get("active"))})
    sorts, sort_spec = [], []
    for srt in ((query.get("sortDefinition") or {}).get("sort") or []):
        direction = "DESC" if str(srt.get("direction", "Ascending")).lower().startswith("desc") else "ASC"
        ref = field_ref(srt.get("field", {}))
        sorts.append(f"{ref_text(ref)} {direction}")
        sort_spec.append(dict(ref, direction=direction))
    objects = sv.get("objects") or {}
    title = _explicit_title(sv)
    text = _textbox_text(objects) if vtype == "textbox" else None
    v = {"page": page["name"], "page_ordinal": page["ordinal"], "container": vj.get("name"),
                 "visual_type": vtype, "x": _num(pos.get("x", 0) or 0), "y": _num(pos.get("y", 0) or 0),
                 "w": _num(pos.get("width", 0) or 0), "h": _num(pos.get("height", 0) or 0),
                 "title": title or text, "title_source": "explicit" if title else ("text box" if text else "auto"),
                 "text": text, "fields": fields, "sort": sorts, "sort_spec": sort_spec, "rendered_sort": [],
                 "visual_filters": parse_filters((vj.get("filterConfig") or {}).get("filters"), "Visual"),
                 "data_reduction": None, "slicer_mode": _slicer_mode(objects), "image": _image_name(objects),
                 "_objects": objects}
    objects = v.pop("_objects", None)
    return _finish_visual(v, objects)


def parse_pbir(pkg: Package) -> dict:
    base = "Report/definition/"
    warnings = ["Report uses the PBIR folder format; parsed on a best-effort basis."]
    report_filters = []
    if pkg.exists(base + "report.json"):
        rj = pkg.read_json(base + "report.json")
        report_filters = parse_filters((rj.get("filterConfig") or {}).get("filters"), "Report")
    order = []
    if pkg.exists(base + "pages/pages.json"):
        order = pkg.read_json(base + "pages/pages.json").get("pageOrder", [])
    page_dirs = []
    for n in pkg.files_under(base + "pages/"):
        parts = n.split("/")
        if len(parts) >= 5 and parts[4] == "page.json" and parts[3] not in page_dirs:
            page_dirs.append(parts[3])
    ordered = [p for p in order if p in page_dirs] + [p for p in page_dirs if p not in order]
    pages, visuals = [], []
    for ordinal, pname in enumerate(ordered):
        pj = pkg.read_json(f"{base}pages/{pname}/page.json")
        page = {"ordinal": ordinal, "id": pj.get("name", pname), "name": pj.get("displayName", pname),
                "width": pj.get("width"), "height": pj.get("height"),
                "filters": parse_filters((pj.get("filterConfig") or {}).get("filters"), "Page"),
                "hidden": pj.get("visibility") == "HiddenInViewMode"}
        rows = []
        for n in pkg.files_under(f"{base}pages/{pname}/visuals/"):
            if not n.endswith("/visual.json"):
                continue
            vj = pkg.read_json(n)
            if vj.get("visualGroup"):
                continue
            try:
                rows.append(_pbir_visual(vj, page))
            except Exception as ex:  # noqa: BLE001 - one damaged visual must not stop the report
                rows.append(_unreadable(page, vj.get("name"), ex, warnings))
        rows.sort(key=lambda v: (v["y"], v["x"]))
        for i, v in enumerate(rows, start=1):
            v["seq"] = i
            visuals.append(v)
        page["visual_count"] = len(rows)
        page["data_visual_count"] = sum(1 for v in rows if not v["decorative"])
        pages.append(page)
    return {"format": "PBIR (Report/definition)", "pages": pages, "visuals": visuals,
            "report_filters": report_filters, "warnings": warnings}


def page_prefixes(pages: list[dict]) -> dict:
    """Short, unique insight-ID prefixes per page: 'District Monthly Sales' -> DMS, 'Overview' -> OV."""
    out, used = {}, set()
    for p in pages:
        words = re.findall(r"[A-Za-z0-9]+", p["name"] or "") or ["P"]
        base = "".join(w[0] for w in words[:4]).upper() if len(words) > 1 else words[0][:2].upper()
        cand, n = base, 2
        while cand in used:
            cand = f"{base}{n}"
            n += 1
        used.add(cand)
        out[p["name"]] = cand
    return out


def parse_report(pkg: Package) -> dict:
    if pkg.has_legacy_layout:
        rep = parse_legacy(pkg.read_json("Report/Layout"))
    elif pkg.has_pbir:
        rep = parse_pbir(pkg)
    else:
        return {"format": None, "pages": [], "visuals": [], "report_filters": [],
                "warnings": ["No report pages found: this file holds a model only."]}
    normalize_report(rep)
    prefixes = page_prefixes(rep["pages"])
    for p in rep["pages"]:
        p["prefix"] = prefixes[p["name"]]
    for v in rep["visuals"]:
        v["id"] = f"{prefixes[v['page']]}-{v['seq']:02d}"
    return rep

def normalize_report(rep: dict) -> dict:
    """One shape for every layout: pages have a unique text name and a whole-number ordinal; visual fields have
    text table / field names or None (a field without a name is kept as 'Other')."""
    renamed = {}
    seen = set()
    for i, p in enumerate(rep.get("pages") or []):
        if not isinstance(p.get("ordinal"), int):
            try:
                p["ordinal"] = int(p.get("ordinal"))
            except (TypeError, ValueError):
                p["ordinal"] = i
        old = p.get("name")
        name = str(old).strip() if old is not None and str(old).strip() else f"Page {i + 1}"
        base, n = name, 2
        while name in seen:
            name, n = f"{base} ({n})", n + 1
        seen.add(name)
        renamed[old] = name
        p["name"] = name
    for j, v in enumerate(rep.get("visuals") or []):
        if v.get("page") in renamed:
            v["page"] = renamed[v["page"]]
        if not isinstance(v.get("page_ordinal"), int):
            v["page_ordinal"] = next((p["ordinal"] for p in rep["pages"] if p["name"] == v.get("page")), 0)
        if not isinstance(v.get("seq"), int):
            v["seq"] = j + 1
        for f in v.get("fields") or []:
            for k in ("table", "field"):
                if f.get(k) is not None and not isinstance(f[k], str):
                    f[k] = str(f[k])
    return rep
