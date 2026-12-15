"""Incorta chart and field-role suggestions per Power BI visual, keyed on extract.layout.GENERIC_VISUAL values
(moved from analyze/planner.py)."""
# shortcut: nothing reads these yet (the developer workbook dropped the column in A3); wire them in when the
# target's package suggests charts.
from __future__ import annotations

VISUALS = {
    "KPI card (single value)": "KPI",
    "Multi-row card": "KPI (several measures)",
    "Bubble map": "Map (bubble)",
    "Filled (choropleth) map": "Map (filled)",
    "Map": "Map",
    "Clustered column chart": "Column (grouped)",
    "Stacked column chart": "Stacked column",
    "100% stacked column chart": "Percent column",
    "Clustered bar chart": "Bar (grouped)",
    "Stacked bar chart": "Stacked bar",
    "100% stacked bar chart": "Percent bar",
    "Pie chart": "Pie",
    "Donut chart": "Donut",
    "Scatter / bubble chart": "Bubble",
    "Area chart": "Area",
    "Stacked area chart": "Stacked area",
    "Line chart": "Line",
    "Line + clustered column combo": "Combo (column + line)",
    "Line + stacked column combo": "Combo (stacked column + line)",
    "Table": "Aggregated table",
    "Matrix (pivot)": "Pivot table",
    "Filter control (slicer)": "Dashboard filter / prompt",
    "Filter control (list slicer)": "Dashboard filter / prompt",
    "Filter control (button slicer)": "Dashboard filter / prompt",
    "Filter control (text slicer)": "Dashboard filter (search)",
    "Gauge": "Gauge",
    "KPI (with trend/target)": "KPI",
    "Treemap": "Treemap",
    "Waterfall": "Waterfall",
    "Funnel": "Funnel",
    "Ribbon chart": "Stacked column",
}
DEFAULT = "Closest native chart"
STATIC = "{label} object"            # .format(label=Text / Image / Static object)
ROLE_WORDS = {                   # Power BI field role -> the tool"s word for it
    "Category": "Grouping",
    "Axis": "Grouping",
    "Rows": "Grouping",
    "Columns": "Pivot column",
    "Series": "Coloring",
    "Legend": "Coloring",
    "Details": "Grouping",
    "Location": "Geo",
    "Y": "Measure",
    "Y2": "Measure (line)",
    "X": "Measure (X)",
    "Size": "Size",
    "Values": "Measure",
    "Tooltips": "Tooltip",
    "Gradient": "Coloring (gradient)",
}
SUFFIX = {                       # approach -> note after the roles; {tables}: the dimension tables
    "Custom SQL dataset (mixed grain)": " · build on an MV from the reference SQL",
    "Fixed KPI (ignores filters)": " · keep dashboard filters off this insight",
    "Dimension dataset": " · base table {tables}",
}
