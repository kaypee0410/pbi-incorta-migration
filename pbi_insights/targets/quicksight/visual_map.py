# [DRAFT – NOT VERIFIED]
"""QuickSight chart and field-role suggestions per Power BI visual, keyed on extract.layout.GENERIC_VISUAL values
(moved from analyze/planner.py)."""
# shortcut: nothing reads these yet (the developer workbook dropped the column in A3); wire them in when the
# target's package suggests charts.
from __future__ import annotations

VISUALS = {
    "KPI card (single value)": "KPI",
    "Multi-row card": "KPI",
    "Bubble map": "Points on map",
    "Filled (choropleth) map": "Filled map",
    "Map": "Points on map",
    "Clustered column chart": "Vertical bar, clustered",
    "Stacked column chart": "Vertical stacked bar",
    "100% stacked column chart": "Vertical 100% stacked bar",
    "Clustered bar chart": "Horizontal bar, clustered",
    "Stacked bar chart": "Horizontal stacked bar",
    "100% stacked bar chart": "Horizontal 100% stacked bar",
    "Pie chart": "Pie",
    "Donut chart": "Donut",
    "Scatter / bubble chart": "Scatter plot",
    "Area chart": "Area line",
    "Stacked area chart": "Stacked area",
    "Line chart": "Line",
    "Line + clustered column combo": "Bar and line combo",
    "Line + stacked column combo": "Bar and line combo",
    "Table": "Table",
    "Matrix (pivot)": "Pivot table",
    "Filter control (slicer)": "Filter control",
    "Filter control (list slicer)": "Filter control",
    "Filter control (button slicer)": "Filter control",
    "Filter control (text slicer)": "Filter control (text)",
    "Gauge": "Gauge",
    "KPI (with trend/target)": "KPI with comparison",
    "Treemap": "Tree map",
    "Waterfall": "Waterfall",
    "Funnel": "Funnel",
    "Ribbon chart": "Vertical stacked bar",
}
DEFAULT = "Closest native chart"
STATIC = "{label} block"            # .format(label=Text / Image / Static object)
ROLE_WORDS = {                   # Power BI field role -> the tool"s word for it
    "Category": "X axis",
    "Axis": "X axis",
    "Rows": "Rows",
    "Columns": "Columns",
    "Series": "Color",
    "Legend": "Color",
    "Details": "Group/Color",
    "Location": "Geospatial",
    "Y": "Value",
    "Y2": "Lines",
    "X": "X axis",
    "Size": "Size",
    "Values": "Value",
    "Tooltips": "Tooltip",
    "Gradient": "Color",
}
SUFFIX = {                       # approach -> note after the roles; {tables}: the dimension tables
    "Custom SQL dataset (mixed grain)": " · custom SQL dataset from the reference SQL",
    "Fixed KPI (ignores filters)": " · exclude this visual from filter scope",
    "Dimension dataset": " · separate {tables}-grain dataset",
}
