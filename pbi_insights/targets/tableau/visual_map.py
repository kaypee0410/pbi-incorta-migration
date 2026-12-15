# [DRAFT – NOT VERIFIED]
"""Tableau chart and field-role suggestions per Power BI visual, keyed on extract.layout.GENERIC_VISUAL values
(moved from analyze/planner.py)."""
# shortcut: nothing reads these yet (the developer workbook dropped the column in A3); wire them in when the
# target's package suggests charts.
from __future__ import annotations

VISUALS = {
    "KPI card (single value)": "Text (BAN)",
    "Multi-row card": "Text table",
    "Bubble map": "Symbol map",
    "Filled (choropleth) map": "Filled map",
    "Map": "Symbol map",
    "Clustered column chart": "Side-by-side bars",
    "Stacked column chart": "Stacked bars",
    "100% stacked column chart": "Stacked bars, % of total",
    "Clustered bar chart": "Side-by-side bars, horizontal",
    "Stacked bar chart": "Stacked bars, horizontal",
    "100% stacked bar chart": "Stacked bars, % of total",
    "Pie chart": "Pie",
    "Donut chart": "Pie (donut)",
    "Scatter / bubble chart": "Scatter (circles)",
    "Area chart": "Area, not stacked",
    "Stacked area chart": "Area, stacked",
    "Line chart": "Line",
    "Line + clustered column combo": "Dual axis (bars + line)",
    "Line + stacked column combo": "Dual axis (stacked bars + line)",
    "Table": "Text table",
    "Matrix (pivot)": "Crosstab",
    "Filter control (slicer)": "Quick filter",
    "Filter control (list slicer)": "Quick filter",
    "Filter control (button slicer)": "Quick filter",
    "Filter control (text slicer)": "Quick filter (wildcard)",
    "Gauge": "Bullet chart",
    "KPI (with trend/target)": "BAN with trend line",
    "Treemap": "Treemap",
    "Waterfall": "Waterfall (Gantt bars)",
    "Funnel": "Funnel (bars)",
    "Ribbon chart": "Stacked bars",
}
DEFAULT = "Closest native chart"
STATIC = "{label} object"            # .format(label=Text / Image / Static object)
ROLE_WORDS = {                   # Power BI field role -> the tool"s word for it
    "Category": "Columns",
    "Axis": "Columns",
    "Rows": "Rows",
    "Columns": "Columns",
    "Series": "Color",
    "Legend": "Color",
    "Details": "Detail",
    "Location": "Geographic role",
    "Y": "Rows",
    "Y2": "Rows (dual axis)",
    "X": "Columns",
    "Size": "Size",
    "Values": "Rows",
    "Tooltips": "Tooltip",
    "Gradient": "Color",
}
SUFFIX = {                       # approach -> note after the roles; {tables}: the dimension tables
    "Custom SQL dataset (mixed grain)": " · relationships (not joins) or the reference SQL",
    "Fixed KPI (ignores filters)": " · use a FIXED LOD calculation",
    "Dimension dataset": " · measure from the {tables} logical table",
}
