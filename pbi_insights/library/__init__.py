"""The pattern library: the migration rules as data (library/ at the project root).

    library/functions.yaml              DAX function -> function groups, implicit aggregate, prerequisite, notes
    library/patterns/<family>.yaml      one file per pattern family: detector, context, checks, texts, known
                                        differences, sources, verified counts
    library/sql/<name>.sql              the generic SQL templates the core fills in
    library/schema.json                 JSON Schema of the YAML files (tests/test_library.py validates them)
    library/targets/<tool>/             one target's how-to, merged into the meaning by load(<tool>):
        functions.yaml                  per DAX function: the tool's formula, SQL, layers, implicit function
        capabilities.yaml               homes, tab classes, what each layer supports, sources
        implementations/<pattern>.yaml  the pattern's implementations (and its other target keys)
        sql/<name>.sql                  the target's SQL templates (MV SQL)

The engine (analyze/shapes.py, analyze/tabs.py, targets/incorta/homes.py, targets/incorta/tabs.py, incorta/plan.py,
incorta/neverblank.py) asks the library which rule applies, which home, which template and which text: `lib()` is
the library merged with Incorta, the one target today (read once per process); `load(None)` is the meaning alone.
Detectors (the shape of a DAX tree, the joins of a model) stay in Python; what they decide comes from here.
docs/PATTERN_LIBRARY.md says how to add a pattern.
"""
from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2] / "library"
LAYERS = ("physical_formula", "business_view", "insight", "result_set", "mv")


class LibraryError(ValueError):
    """The library is malformed (a missing file, key or template field)."""


def _merge(dst: dict, src: dict) -> None:
    """A target file's keys into the meaning's: dicts merge key by key, anything else is set."""
    for k, v in src.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _merge(dst[k], v)
        else:
            dst[k] = v


class Library:
    def __init__(self, root: Path | str = ROOT, validate: bool = True, target: str | None = "incorta"):
        self.root = Path(root)
        self.target = target                    # None: the meaning only (no target files merged)
        tdir = f"targets/{target}" if target else None
        self.functions: dict[str, dict] = self._yaml("functions.yaml").get("functions") or {}
        odd = [repr(n) for n in self.functions if not isinstance(n, str)]
        if odd:                                   # YAML reads TRUE / FALSE / ON / NO as booleans unless quoted
            raise LibraryError(f"functions.yaml: quote the function name(s) {', '.join(odd)}")
        self.capabilities: dict = self._yaml(f"{tdir}/capabilities.yaml") if tdir else {}
        for name, extra in ((self._yaml(f"{tdir}/functions.yaml").get("functions") or {}) if tdir else {}).items():
            if name not in self.functions:
                raise LibraryError(f"{tdir}/functions.yaml: function {name!r} not in functions.yaml")
            _merge(self.functions[name], extra)
        self.sql_dirs = (str(self.root / "sql"),) + ((str(self.root / tdir / "sql"),) if tdir else ())
        self.families: dict[str, dict] = {}
        self.patterns: dict[str, dict] = {}
        impls = {p.stem: p for p in (self.root / tdir / "implementations").glob("*.yaml")} if tdir else {}
        for p in sorted((self.root / "patterns").glob("*.yaml")):
            doc = self._yaml(p.relative_to(self.root).as_posix())
            fam = doc.get("family") or p.stem
            self.families[fam] = doc
            for e in doc.get("patterns") or []:
                if e["id"] in self.patterns:
                    raise LibraryError(f"pattern id {e['id']!r} twice ({fam}, {self.patterns[e['id']]['family']})")
                if e["id"] in impls:
                    _merge(e, self._yaml(impls.pop(e["id"]).relative_to(self.root).as_posix()))
                self.patterns[e["id"]] = dict(e, family=fam)
        if impls:
            raise LibraryError(f"{tdir}/implementations: no pattern {sorted(impls)} in library/patterns")
        if validate:
            self.validate()
        self._groups: dict[str, frozenset] = {}

    def _yaml(self, rel: str) -> dict:
        path = self.root / rel
        try:
            return yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except FileNotFoundError as ex:
            raise LibraryError(f"library file missing: {path}") from ex

    # ---- validation -----------------------------------------------------------------------------------
    def documents(self) -> dict[str, dict]:
        """Every YAML document by its path under library/ (what schema.json validates)."""
        out = {"functions.yaml": {"version": 1, "functions": self.functions}}
        if self.target:
            out[f"targets/{self.target}/capabilities.yaml"] = self.capabilities
        for fam, doc in self.families.items():
            out[f"patterns/{fam}.yaml"] = doc
        return out

    def validate(self) -> None:
        """JSON Schema (when jsonschema is installed) plus the cross-references a schema cannot express."""
        try:
            import jsonschema
        except ImportError:                       # runtime without dev dependencies: references only
            jsonschema = None
        if jsonschema is not None:
            schema = json.loads((self.root / "schema.json").read_text(encoding="utf-8"))
            for rel, doc in self.documents().items():
                kind = ("functions" if rel == "functions.yaml" else "capabilities"
                        if rel.endswith("/capabilities.yaml") else "family")
                sub = dict(schema, **{"$ref": f"#/$defs/{kind}"})
                try:
                    jsonschema.validate(doc, sub)
                except jsonschema.ValidationError as ex:
                    raise LibraryError(f"{rel}: {ex.message} (at {'/'.join(map(str, ex.absolute_path))})") from ex
        caps = f"targets/{self.target}/capabilities.yaml"
        homes = set(self.home_order) | {self.todo_home} if self.capabilities else None   # None: the meaning alone
        groups = {g for f in self.functions.values() for g in f.get("groups") or []}
        sources = set(self.capabilities.get("sources") or {}) if self.capabilities else None
        conv = (self.capabilities.get("conversion_functions") or {}).get("source")
        if conv and conv not in sources:
            raise LibraryError(f"conversion_functions: source {conv!r} not in {caps} sources")
        for s in (self.capabilities.get("presentation_variables") or {}).get("sources") or []:
            if s not in sources:
                raise LibraryError(f"presentation_variables: source {s!r} not in {caps} sources")
        orders = {}
        for pid, p in self.patterns.items():
            if homes is not None and p.get("home") and p["home"] not in homes:
                raise LibraryError(f"pattern {pid}: home {p['home']!r} not in {caps} homes")
            det = (p.get("dax_shape") or {}).get("detector") or {}
            for g in det.get("groups") or []:
                if g not in groups:
                    raise LibraryError(f"pattern {pid}: function group {g!r} not in functions.yaml")
            for s in p.get("sources") or [] if sources is not None else []:
                if s not in sources:
                    raise LibraryError(f"pattern {pid}: source {s!r} not in {caps} sources")
            if "order" in p:
                if p["order"] in orders:
                    raise LibraryError(f"patterns {orders[p['order']]} and {pid} share order {p['order']}")
                orders[p["order"]] = pid
            both = set(p.get("checks") or {}) & set(p.get("texts") or {})
            if both:
                raise LibraryError(f"pattern {pid}: key(s) {sorted(both)} in both checks and texts")
            for impl in p.get("implementations") or []:
                tpl = impl.get("sql_template")
                if tpl and not any((Path(d) / f"{tpl}.sql").exists() for d in self.sql_dirs):
                    raise LibraryError(f"pattern {pid}: sql template {tpl!r} missing in {', '.join(self.sql_dirs)}")

    # ---- evidence ---------------------------------------------------------------------------------------
    @property
    def candidate_reports(self) -> int:
        return int((self.capabilities.get("evidence") or {}).get("candidate_reports") or 2)

    def evidence_text(self, key: str, /, **kw) -> str:
        """A text of targets/incorta/capabilities.yaml `evidence.texts`, filled in."""
        tpl = ((self.capabilities.get("evidence") or {}).get("texts") or {}).get(key)
        if tpl is None:
            raise LibraryError(f"targets/incorta/capabilities.yaml evidence has no text {key!r}")
        return tpl.format(**kw)

    def decision_text(self, key: str, /, **kw) -> str:
        """A text of targets/incorta/capabilities.yaml `decisions.texts`, filled in."""
        tpl = ((self.capabilities.get("decisions") or {}).get("texts") or {}).get(key)
        if tpl is None:
            raise LibraryError(f"targets/incorta/capabilities.yaml decisions has no text {key!r}")
        return tpl.format(**kw)

    def evidence(self, pid: str) -> dict | None:
        """The rule's corpus and reconcile counts (verified: reports_hit ... reconciled_not_run, written by
        `tools/corpus.py evidence` / `reconcile`), or None when they were never filled in."""
        from .evidence import KEYS
        v = (self.patterns.get(pid) or {}).get("verified") or {}
        return {k: v.get(k, 0) for k in KEYS} if "reports_hit" in v else None

    def rule_status(self, pid: str, ev: dict | None = None) -> str:
        """disputed (a reconciled difference no recorded decision covers), verified (a reconciled match, no
        unexplained difference), seen (candidate_reports reports or more, no reconciled match), candidate (fewer, no
        reconciled match); "engine" for an engine mechanism (inherits, blocked ...); "" without evidence."""
        det = ((self.patterns.get(pid) or {}).get("dax_shape") or {}).get("detector") or {}
        if det.get("kind") == "engine":           # inherits, blocked, cycle ...: mechanics, not a DAX rule
            return "engine"
        ev = ev if ev is not None else self.evidence(pid)
        if ev is None:
            return ""
        if ev.get("reconciled_unexplained"):
            return "disputed"
        if ev.get("reconciled_match"):
            return "verified"
        return "seen" if ev["reports_hit"] >= self.candidate_reports else "candidate"

    def candidate(self, pid: str) -> bool:
        return self.rule_status(pid) == "candidate"

    def mark_scope(self, pid: str) -> str:
        """Where a candidate rule is marked: "home" (a rule of the home rule table: the insights whose measures it
        matched), "insight" (the insight's own base / MV / Base Fields), "prereq" (its Schema Prereqs row), else ""."""
        marks = (self.capabilities.get("evidence") or {}).get("marks") or {}
        if pid in (marks.get("prereq") or []):
            return "prereq"
        if pid in (marks.get("insight") or []):
            return "insight"
        p = self.patterns.get(pid) or {}
        det = ((p.get("dax_shape") or {}).get("detector") or {}).get("kind")
        return "home" if p.get("order") is not None and det != "engine" else ""

    # ---- functions --------------------------------------------------------------------------------------
    def group(self, name: str) -> frozenset:
        """The DAX functions of a group (functions.yaml `groups`)."""
        if name not in self._groups:
            fs = frozenset(n for n, f in self.functions.items() if name in (f.get("groups") or []))
            if not fs:
                raise LibraryError(f"function group {name!r} is empty or unknown")
            self._groups[name] = fs
        return self._groups[name]

    def groups(self, *names: str) -> frozenset:
        return frozenset().union(*(self.group(n) for n in names))

    @property
    def known_functions(self) -> frozenset:
        """Functions the rule table knows (a measure with any other function is unclassified)."""
        return frozenset(n for n, f in self.functions.items() if f.get("classified", True))

    @property
    def implicit(self) -> dict:
        """Visual implicit aggregate ("Sum", "CountDistinct" ...) -> (DAX function, Incorta function)."""
        return {f["implicit"]["name"]: (n, f["implicit"]["incorta_function"])
                for n, f in self.functions.items() if f.get("implicit")}

    def incorta_function(self, dax_fn: str) -> str | None:
        """The Incorta function name of a DAX function (functions.yaml `incorta`: "average({x})" -> "average")."""
        t = (self.functions.get(dax_fn) or {}).get("incorta") or ""
        return t.split("(", 1)[0].strip() or None if "(" in t else None

    def date_parts(self) -> dict:
        """period_to_date's date_parts: DAX function -> datePart key (Month / Quarter / Year), datePart key (and
        Fiscal) -> Incorta datePart string, the calendar year-ends, the plain-English verb per DAX aggregate."""
        return self.pattern("period_to_date")["date_parts"]

    @property
    def prereqs(self) -> dict:
        """Relationship function -> (schema prerequisite type, text template)."""
        return {n: (f["prereq"]["type"], f["prereq"]["template"]) for n, f in self.functions.items() if f.get("prereq")}

    # ---- capabilities -----------------------------------------------------------------------------------
    @property
    def home_order(self) -> tuple:
        return tuple(h["id"] for h in self.capabilities["homes"] if h["id"] != self.todo_home)

    @property
    def direct_homes(self) -> frozenset:
        return frozenset(h["id"] for h in self.capabilities["homes"] if h.get("direct"))

    @property
    def todo_home(self) -> str:
        return next(h["id"] for h in self.capabilities["homes"] if h.get("decide"))

    def pv_ref(self, name: str) -> str:
        """How a formula or a filter reads presentation variable `name` (targets/incorta/capabilities.yaml
        presentation_variables.ref_syntax, from the Incorta docs: $<name>)."""
        return self.capabilities["presentation_variables"]["ref_syntax"].format(name=name)

    def convert(self, key: str, ref: str) -> str | None:
        """A presentation variable read as another type (targets/incorta/capabilities.yaml conversion_functions.pv:
        string_as_long, string_as_double, long_as_string); None when the docs give no conversion for it."""
        t = ((self.capabilities.get("conversion_functions") or {}).get("pv") or {}).get(key)
        return t.format(ref=ref) if t else None

    @property
    def pv(self) -> dict:
        """Where presentation variables may be read (layers), multi-select and result-set support, and sources."""
        return self.capabilities["presentation_variables"]

    @property
    def tab_classes(self) -> tuple:
        return tuple(c["id"] for c in self.capabilities["tab_classes"])

    # ---- patterns ---------------------------------------------------------------------------------------
    def pattern(self, pid: str) -> dict:
        try:
            return self.patterns[pid]
        except KeyError as ex:
            raise LibraryError(f"pattern {pid!r} not in library/patterns") from ex

    def rule_patterns(self) -> list[dict]:
        """The patterns of the measure / column rule table, in rule-table order (the first wins a tie)."""
        return sorted((p for p in self.patterns.values() if "order" in p), key=lambda p: p["order"])

    def default_pattern(self) -> dict:
        return next(p for p in self.patterns.values() if (p.get("dax_shape") or {}).get("detector", {}).get("kind")
                    == "default")

    def template(self, pid: str, key: str) -> str:
        p = self.pattern(pid)
        for part in ("checks", "texts"):
            if key in (p.get(part) or {}):
                return p[part][key]
        raise LibraryError(f"pattern {pid!r} has no check or text {key!r}")

    def text(self, pid: str, key: str, /, **kw) -> str:
        """A pattern's check or text template, filled in (str.format with the named fields)."""
        tpl = self.template(pid, key)
        try:
            return tpl.format(**kw)
        except (KeyError, IndexError) as ex:
            raise LibraryError(f"pattern {pid!r} text {key!r}: field {ex} not given") from ex

    def param(self, pid: str, key: str):
        """A pattern's detector parameter (`dax_shape.detector.params`)."""
        params = ((self.pattern(pid).get("dax_shape") or {}).get("detector") or {}).get("params") or {}
        if key not in params:
            raise LibraryError(f"pattern {pid!r} has no detector parameter {key!r}")
        return params[key]

    def implementation(self, pid: str, target: str) -> list[dict]:
        """The pattern's implementations in `target` (library/targets/<target>/implementations/<pid>.yaml)."""
        return list((self.pattern(pid) if target == self.target else load(target).pattern(pid))
                    .get("implementations") or [])

    def impl(self, pid: str, layer: str | None = None) -> dict:
        """The pattern's implementation on `layer` (the first one when None)."""
        impls = self.pattern(pid).get("implementations") or []
        for i in impls:
            if layer is None or i.get("layer") == layer:
                return i
        raise LibraryError(f"pattern {pid!r} has no implementation on {layer!r}")

    def sql_text(self, name: str) -> str:
        """The SQL template <name>.sql from library/sql, else the target's sql/ (its --! note lines dropped)."""
        return _read_sql(self.sql_dirs, name)

    def sql(self, name: str, /, **kw) -> str:
        """An SQL template (sql_text), filled in (str.format; the file's last newline dropped)."""
        tpl = self.sql_text(name)
        try:
            return tpl.format(**kw)
        except (KeyError, IndexError) as ex:
            raise LibraryError(f"sql template {name!r}: field {ex} not given") from ex


@lru_cache(maxsize=None)
def _read_sql(dirs: tuple[str, ...], name: str) -> str:
    path = next((Path(d) / f"{name}.sql" for d in dirs if (Path(d) / f"{name}.sql").is_file()), None)
    if path is None:
        raise LibraryError(f"sql template missing: {name}.sql in {', '.join(dirs)}")
    text = path.read_text(encoding="utf-8")
    text = "\n".join(ln for ln in text.split("\n") if not ln.startswith("--!"))      # --! lines are notes
    return text[:-1] if text.endswith("\n") else text


@lru_cache(maxsize=None)
def _load(root: str, target: str | None) -> Library:
    return Library(root, target=target)


def load(target: str | None = None) -> Library:
    """The meaning (target None), or the meaning merged with library/targets/<target>; PBI_LIBRARY_DIR overrides the
    folder, for tests of a modified library."""
    return _load(os.environ.get("PBI_LIBRARY_DIR") or str(ROOT), target)


def lib() -> Library:
    """The library the engine reads: the meaning merged with Incorta, the one target today."""
    return load("incorta")


def T(pid: str, key: str, /, **kw) -> str:
    """Shorthand: lib().text(pid, key, **kw)."""
    return lib().text(pid, key, **kw)
