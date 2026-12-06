"""Pattern hit report: which library pattern ids a report's measures and visuals match, and the DAX that matched no
pattern (measure name + function names only, never data values).

Input: one planner result as tools/corpus.py writes it ({"file", "status", "plan", ...}), so the report can be made
from the golden files without running the planner again. The report holds measure names: it is client material and
goes to outputs/ (git-ignored), never into git.
"""
from __future__ import annotations

import re
from collections import Counter

from . import lib

NOT_PATTERNS = {"inherits"}                       # a home taken from a dependency, not a DAX shape


_FN = re.compile(r"(?<![\w\[.'\"])([A-Z][A-Z0-9_.]*)\s*\(")
_CHAR = re.compile(r"Unexpected character (\S+)")


def _functions(dax: str) -> tuple[list[str], str]:
    """(function names, parse note). DAX the parser rejects: the names by a pattern on the text (outside [...] and
    strings, roughly) and the parser's complaint without the DAX itself."""
    from ..analyze.dax_parser import parse_dax, walk
    try:
        ast = parse_dax(dax or "")
        return sorted({n[1] for n in walk(ast) if isinstance(n, tuple) and n and n[0] == "func"}), ""
    except Exception as ex:  # noqa: BLE001 - a report line, never a stop
        text = re.sub(r"\[[^\]]*\]|\"[^\"]*\"|'[^']*'", " ", dax or "")
        m = _CHAR.search(str(ex))
        why = f"does not parse: unexpected {m.group(1)}" if m else f"does not parse ({type(ex).__name__})"
        return sorted({f.upper() for f in _FN.findall(text.upper())}), why


def _kind_ids() -> dict[str, str]:
    """MV kind text -> pattern id (each MV pattern's `kind` text)."""
    L, out = lib(), {}
    for pid in ("prior_period_mv", "additive_parts", "stack", "tab_mv"):
        out[L.text(pid, "kind")] = pid
    out[L.text("filter_reach", "filter_mv_kind")] = "filter_reach"
    out[L.text("scope_flag", "flags_mv_kind")] = "scope_flag"
    return out


def _topic_re(pid: str, key: str) -> re.Pattern:
    parts = re.split(r"\{[^}]*\}", lib().template(pid, key))
    return re.compile("^" + ".+".join(map(re.escape, parts)) + "$")


def measure_rules(plan: dict) -> tuple[dict[str, set], dict[str, str]]:
    """measure -> the pattern ids it matched (its rules, its tab's rule, the schema prerequisites and flags that name
    it; engine-only ids such as inherits left out), and measure -> its DAX."""
    by_measure: dict[str, set] = {}
    dax: dict[str, str] = {}
    tabs = (plan.get("tab_closure") or {}).get("tabs") or []
    for t in tabs:
        for m in t.get("measures") or []:
            if m.get("kind") != "measure":
                continue
            ids = set(m.get("rules_matched") or []) | {m.get("rule"), m.get("tab_rule")}
            by_measure.setdefault(m["name"], set()).update(x for x in ids if x and x not in NOT_PATTERNS)
            dax.setdefault(m["name"], m.get("dax") or "")
    for m in plan.get("measures") or []:            # measures on no tab still have a home
        if m["measure"] not in by_measure:
            by_measure[m["measure"]] = {m["rule"]} - NOT_PATTERNS
            dax[m["measure"]] = m.get("dax") or ""
    # schema prerequisites and flags name the measures that need them (implicit aggregates aside: not model measures)
    for t in tabs:
        for pr in t.get("schema_prereqs") or []:
            for mn in pr.get("measures") or []:
                if mn in by_measure:
                    by_measure[mn].add(pr["type"])
    for f in plan.get("flags") or []:
        for mn in f.get("measures") or []:
            if mn in by_measure:
                by_measure[mn].add(f["type"])
    return by_measure, dax


def insight_rules(plan: dict, by_measure: dict[str, set] | None = None) -> dict[str, dict]:
    """visual id -> {"measures": {measure in the visual (and its dependencies): its pattern ids}, "insight": the
    insight-level ids (MV kind, result set, Base Field per measure, filter reach, what the planner recorded in
    `plan_rules`, a slicer the visual clears)}."""
    L = lib()
    default = L.default_pattern()["id"]
    if by_measure is None:
        by_measure = measure_rules(plan)[0]
    tabs = (plan.get("tab_closure") or {}).get("tabs") or []
    kinds = _kind_ids()
    mv_kind = {m["name"]: kinds.get(m.get("kind")) for m in plan.get("mvs") or []}
    schema = (plan.get("names") or {}).get("schema") or ""
    insights = {i["id"]: i for i in plan.get("insights") or []}
    reach_ids = {x.get("insight") for x in (plan.get("filter_reach") or {}).get("before") or []}
    stitched = L.text("multi_fact", "insight_note")
    out: dict[str, dict] = {}
    for t in tabs:
        for v in t.get("visuals") or []:
            ms: dict[str, set] = {}
            ins: set = set()
            for mn, rule in (v.get("measure_rules") or {}).items():      # the visual's measures and dependencies
                if mn in by_measure:                                       # a model measure: its own patterns
                    own = by_measure[mn]
                    ms[mn] = set(own - {default} if own - {default, "unclassified"} else own)
                    if rule == "ignore_filter":                           # this visual clears a slicer of the tab
                        ins.add(rule)
                elif rule not in NOT_PATTERNS:                             # an implicit aggregate
                    ms[mn] = {rule}
            if v.get("ignore_filter"):
                ins.add("ignore_filter")
            i = insights.get(v.get("id")) or {}
            base = str(i.get("base_table") or "")
            pid = mv_kind.get(base[len(schema) + 1:] if schema and base.startswith(schema + ".") else base)
            if pid:
                ins.add(pid)
            if stitched in (i.get("notes") or []) or i.get("base_fields"):
                ins.add("multi_fact")
            if v.get("id") in reach_ids:
                ins.add("filter_reach")
            ins.update(i.get("plan_rules") or [])
            out[v.get("id")] = {"measures": ms, "insight": ins}
    return out


def visual_rules(plan: dict, by_measure: dict[str, set] | None = None) -> dict[str, set]:
    """visual id -> the pattern ids of its measures in that visual plus the insight-level ones (MV, result set, Base
    Field per measure, filter reach); "(no measure)" for a visual with none."""
    out: dict[str, set] = {}
    for vid, r in insight_rules(plan, by_measure).items():
        ids = set(r["insight"]).union(*r["measures"].values()) if r["measures"] else set(r["insight"])
        out[vid] = ids or {"(no measure)"}
    return out


def measure_deps(plan: dict) -> dict[str, set]:
    """measure -> every measure it uses, directly or through others (the build plan's used_via, inverted)."""
    direct: dict[str, set] = {}
    for m in plan.get("measures") or []:
        for u in m.get("used_via") or []:
            direct.setdefault(u, set()).add(m["measure"])
    out: dict[str, set] = {}
    for mn in sorted(direct):
        seen, todo = set(), list(direct[mn])
        while todo:
            x = todo.pop()
            if x in seen or x == mn:
                continue
            seen.add(x)
            todo.extend(direct.get(x, ()))
        out[mn] = seen
    return out


def hit_report(result: dict) -> dict:
    """{"report", "status", "measures": {pattern: n}, "visuals": {pattern: n}, "unmatched": [{measure, functions,
    why}], "totals": {measures, visuals}}."""
    out = {"report": result.get("file"), "status": result.get("status"), "measures": {}, "visuals": {},
           "unmatched": [], "totals": {"measures": 0, "visuals": 0}}
    plan = result.get("plan")
    if not plan:
        out["crash"] = result.get("crash")
        return out
    L = lib()
    default = L.default_pattern()["id"]
    by_measure, dax = measure_rules(plan)
    mc = Counter()
    for mn, ids in by_measure.items():
        own = ids - {default} if ids - {default, "unclassified"} else ids
        mc.update(own or {default})
        fns, parse = _functions(dax.get(mn, ""))
        if "unclassified" in ids:
            unknown = [f for f in fns if f not in L.known_functions]
            why = parse or (f"unknown function(s) {', '.join(unknown)}" if unknown
                            else "no DAX (not in the model)" if not dax.get(mn) else "unclassified")
            out["unmatched"].append({"measure": mn, "functions": fns, "why": why})
        elif not own - {default} and fns:
            out["unmatched"].append({"measure": mn, "functions": fns, "why": "default (no rule matched)"})
    out["measures"] = dict(mc.most_common())
    out["totals"]["measures"] = len(by_measure)
    vis = visual_rules(plan, by_measure)
    vc = Counter()
    for ids in vis.values():
        vc.update(ids)
    out["visuals"] = dict(vc.most_common())
    out["totals"]["visuals"] = len(vis)
    nb = _topic_re("never_blank", "topic")
    n = sum(1 for d in plan.get("decisions") or [] if nb.match(str(d.get("topic") or "")))
    if n:
        out["decisions"] = {"never_blank": n}
    return out


def hits_markdown(reports: list[dict]) -> str:
    """The hit report as Markdown: one table of pattern ids by report (measures / visuals), then the unmatched DAX."""
    ids = sorted({p for r in reports for p in list(r["measures"]) + list(r["visuals"])},
                 key=lambda p: (-sum(r["measures"].get(p, 0) + r["visuals"].get(p, 0) for r in reports), p))
    L = ["# Pattern hit report", "",
         "Cells: measures / visuals that matched the pattern id. A measure counts once per pattern it matches; a "
         "visual counts the patterns of its measures in that visual plus the insight-level ones (MV, result set, "
         "Base Field per measure, filter reach).", ""]
    head = ["pattern"] + [r["report"] for r in reports]
    L += ["| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for p in ids:
        L.append("| " + " | ".join([p] + [f"{r['measures'].get(p, 0)} / {r['visuals'].get(p, 0)}" for r in reports])
                 + " |")
    L.append("| (totals) | " + " | ".join(f"{r['totals']['measures']} / {r['totals']['visuals']}" for r in reports)
             + " |")
    L += ["", "## DAX that matched no pattern", "",
          "Measure name and the DAX functions it calls. `unclassified`: a function the library does not know, DAX that "
          "does not parse, or a measure missing from the model; `default`: known functions but no rule (arithmetic).",
          ""]
    for r in reports:
        if r.get("crash"):
            L += [f"### {r['report']}", "", f"crash: {r['crash'].get('type')} in {r['crash'].get('step')}", ""]
            continue
        if not r["unmatched"]:
            continue
        L += [f"### {r['report']} ({len(r['unmatched'])})", ""]
        L += [f"- {u['measure']}: {', '.join(u['functions']) or '(no function)'} ({u['why']})"
              for u in sorted(r["unmatched"], key=lambda u: (u["why"], u["measure"]))]
        L.append("")
    fn = Counter(f for r in reports for u in r["unmatched"] for f in u["functions"])
    if fn:
        L += ["## Functions in unmatched DAX (all reports)", "",
              ", ".join(f"{f} {n}" for f, n in fn.most_common()), ""]
    return "\n".join(L)


# ------------------------------------------------------------------------------------- why todo / why MV
REASON_HOMES = ("todo", "mv")
_SHAPE_FUNCTION_GROUPS = ("aggregate", "iterator", "row_count", "distinct_count")


def _measures(plan: dict) -> dict[str, dict]:
    """Each model measure once (a measure sits in several tabs): its tab entry, else its build-plan row."""
    out: dict[str, dict] = {}
    for t in (plan.get("tab_closure") or {}).get("tabs") or []:
        for m in t.get("measures") or []:
            if m.get("kind") == "measure":
                out.setdefault(m["name"], {"home": m.get("home"), "rule": m.get("rule"), "dax": m.get("dax") or "",
                                           "from": m.get("inherited_from") or ""})
    for m in plan.get("measures") or []:
        out.setdefault(m["measure"], {"home": m.get("home"), "rule": m.get("rule"), "dax": m.get("dax") or "",
                                      "from": ""})
    return out


def _trigger(rule: str, dax: str) -> str:
    """The DAX functions behind a rule: the measure's functions in the rule's groups (a function rule), its
    aggregates (a rule on the aggregated table's shape), the relationship functions, or the unknown ones."""
    L = lib()
    fns, parse = _functions(dax)
    if parse:
        return "(does not parse)"
    p = L.patterns.get(rule) or {}
    det = (p.get("dax_shape") or {}).get("detector") or {}
    if det.get("kind") == "functions":
        want = L.groups(*det.get("groups") or [])
    elif rule == "selector" or rule.startswith("selector_"):
        want = L.group("selector")
    elif rule == "unclassified":
        want = {f for f in fns if f not in L.known_functions}
    elif rule == "relationship_unmapped":
        want = set(L.prereqs)
    else:
        want = L.groups(*_SHAPE_FUNCTION_GROUPS)
    got = [f for f in fns if f in want]
    return ", ".join(got) if got else "(none)"


def reasons_report(result: dict) -> dict:
    """Own todo and own MV measures of the report's build plan grouped by reason: (home, rule id, trigger functions)
    -> own (the rule decided), blocked (measures that use one of them, directly or through others, and wait for its
    decision) and reads_mv (measures that read one of them from its MV). Each measure counts once as own; a measure
    blocked by (or reading) measures of several reasons counts under each."""
    out = {"report": result["file"], "status": result["status"], "rows": []}
    plan = result.get("plan") or {}
    ms = _measures(plan)
    groups: dict[tuple, dict] = {}
    owner: dict[str, tuple] = {}
    rows = plan.get("measures") or []
    for row in rows:                                # the build plan's measures (its measures_by_home counts them)
        name, home = row["measure"], row.get("home")
        if home not in REASON_HOMES:
            continue
        m = {**ms.get(name, {}), **{k: row[k] for k in ("rule", "dax") if row.get(k)}}
        rule = m.get("rule") or "unclassified"
        key = (home, rule, _trigger(rule, m.get("dax") or ""))
        groups.setdefault(key, {"own": set(), "blocked": set(), "reads": set()})["own"].add(name)
        owner[name] = key
    for row in rows:
        for b in row.get("blocked_by") or []:
            if b in owner:
                groups[owner[b]]["blocked"].add(row["measure"])
        for r in row.get("reads") or []:
            if r in owner:
                groups[owner[r]]["reads"].add(row["measure"])
    out["rows"] = [{"home": h, "rule": r, "functions": f, "own": len(g["own"]), "blocked": len(g["blocked"]),
                    "reads_mv": len(g["reads"])}
                   for (h, r, f), g in sorted(groups.items(), key=lambda kv: (-len(kv[1]["own"]), kv[0]))]
    return out


def reasons_markdown(reports: list[dict], top: int = 20) -> str:
    """Per report: own todo and own MV measures by reason, with the measures each blocks and the measures that read
    it from its MV; then the corpus-wide top reasons. Rule ids and function names."""
    lines = ["# Why todo / why MV", "",
             "Measures whose own home is `todo` or `mv` (a measure keeps its own home), grouped by the rule that decided "
             "and the DAX functions behind it. `own`: measures the rule matched; `blocked`: measures that use one of "
             "them and wait for its decision; `reads MV`: measures that read one of them from its MV.", ""]
    total: dict[tuple, list] = {}
    head = "| home | rule | functions | own | blocked | reads MV |"
    for r in reports:
        n = sum(x["own"] for x in r["rows"])
        lines += [f"## {r['report']} ({n} own todo / mv)", ""]
        if r["status"] != "runs":
            lines += ["(the planner crashed on this file)", ""]
            continue
        if not r["rows"]:
            lines += ["none", ""]
            continue
        lines += [head, "|---|---|---|---|---|---|"]
        for x in r["rows"]:
            lines.append(f"| {x['home']} | {x['rule']} | {x['functions']} | {x['own']} | {x['blocked']} | "
                         f"{x['reads_mv']} |")
            t = total.setdefault((x["home"], x["rule"], x["functions"]), [0, 0, 0, set()])
            t[0] += x["own"]
            t[1] += x["blocked"]
            t[2] += x["reads_mv"]
            t[3].add(r["report"])
        lines.append("")
    lines += [f"## Top {top} reasons (all reports)", "",
              "| # | home | rule | functions | own | blocked | reads MV | reports |", "|---|---|---|---|---|---|---|---|"]
    ranked = sorted(total.items(), key=lambda kv: (-kv[1][0], kv[0]))[:top]
    for i, ((h, rule, f), (a, b, c, reps)) in enumerate(ranked, 1):
        lines.append(f"| {i} | {h} | {rule} | {f} | {a} | {b} | {c} | {len(reps)} |")
    return "\n".join(lines) + "\n"
