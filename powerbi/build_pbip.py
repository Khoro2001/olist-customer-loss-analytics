"""Generate the Power BI Project (PBIP) for the Olist customer-loss report.

Report-as-code: this script writes the semantic model (TMDL) and the report
(PBIR JSON) so the whole Power BI report lives in Git as readable text.

"""
from __future__ import annotations

import json
import shutil
import uuid
from pathlib import Path

NAME = "OlistCustomerLoss"
ROOT = Path(__file__).resolve().parent
REPORT = ROOT / f"{NAME}.Report"
MODEL = ROOT / f"{NAME}.SemanticModel"
RAW = "https://raw.githubusercontent.com/Khoro2001/olist-customer-loss-analytics/main/data/marts/"
S = "https://developer.microsoft.com/json-schemas/fabric"
NS = uuid.UUID("3c4d5e6f-7a8b-4c9d-8e0f-1a2b3c4d5e6f")


def gid(*parts: str) -> str:
    """Stable GUID so regenerating the project produces no noise in Git diffs."""
    return str(uuid.uuid5(NS, "/".join(parts)))


def write(path: Path, content) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not isinstance(content, str):
        content = json.dumps(content, indent=2, ensure_ascii=False)
    path.write_text(content + "\n", encoding="utf-8", newline="\n")


# ---------------------------------------------------------------------------
# Semantic model (TMDL)
# ---------------------------------------------------------------------------
TABLES = {
    "fact_order": [("order_id", "string"), ("customer_unique_id", "string"), ("purchase_date", "dateTime"), ("status", "string"),
                   ("customer_state", "string"), ("customer_region", "string"), ("items", "int64"), ("sellers", "int64"),
                   ("goods_value", "double"), ("freight_value", "double"), ("order_value", "double"), ("paid_value", "double"),
                   ("is_delivered", "boolean"), ("promised_days", "int64"), ("actual_days", "double"), ("days_late", "int64"),
                   ("is_late", "boolean"), ("lateness_band", "string"), ("seller_handling_days", "double"),
                   ("courier_transit_days", "double"), ("seller_dispatched_late", "boolean"), ("review_score", "int64"),
                   ("bad_review", "boolean"), ("review_has_comment", "boolean"), ("order_seq", "int64"),
                   ("is_first_order", "boolean"), ("customer_ordered_again", "boolean"), ("days_to_next_order", "double")],
    "dim_date": [("date", "dateTime"), ("year", "int64"), ("quarter", "int64"), ("month", "int64"), ("month_start", "dateTime"),
                 ("month_label", "string"), ("weekday", "int64"), ("weekday_name", "string")],
    "seller_scorecard": [("seller_id", "string"), ("state", "string"), ("region", "string"), ("delivered_orders", "int64"),
                         ("revenue", "double"), ("late_orders", "int64"), ("late_pct", "double"), ("dispatched_late_pct", "double"),
                         ("avg_review", "double"), ("bad_review_pct", "double"), ("status", "string"), ("late_orders_rank", "int64")],
    "lateness_impact": [("lateness_band", "string"), ("sort_key", "int64"), ("delivered_orders", "int64"),
                        ("reviewed_orders", "int64"), ("avg_review", "double"), ("bad_review_pct", "double")],
    "late_root_cause": [("cause", "string"), ("late_orders", "int64"), ("pct_of_late", "double"), ("avg_seller_days", "double"),
                        ("avg_courier_days", "double"), ("avg_days_late", "double")],
    "retention_impact": [("first_experience", "string"), ("customers", "int64"), ("returned", "int64"), ("return_rate_pct", "double")],
}
PATHS = {t: f"{t}.csv" for t in TABLES}
M_TYPES = {"string": "type text", "int64": "Int64.Type", "double": "type number", "dateTime": "type date", "boolean": "type logical"}
FORMATS = {"order_value": "R$ #,0.00", "goods_value": "R$ #,0.00", "freight_value": "R$ #,0.00", "paid_value": "R$ #,0.00",
           "revenue": "R$ #,0", "purchase_date": "yyyy-mm-dd", "date": "yyyy-mm-dd", "month_start": "yyyy-mm"}
SORT_BY = {("dim_date", "month_label"): "month_start", ("lateness_impact", "lateness_band"): "sort_key"}
FO, DD, SC, LI, RC, RI = "fact_order", "dim_date", "seller_scorecard", "lateness_impact", "late_root_cause", "retention_impact"
DEL = "fact_order[is_delivered] = TRUE ()"
MEASURES = {
    FO: [
        ("Orders", "COUNTROWS ( fact_order )", "#,0"),
        ("Delivered Orders", f"CALCULATE ( COUNTROWS ( fact_order ), {DEL} )", "#,0"),
        ("Late Orders", f"CALCULATE ( COUNTROWS ( fact_order ), {DEL}, fact_order[is_late] = TRUE () )", "#,0"),
        ("Late %", "DIVIDE ( [Late Orders], [Delivered Orders] )", "0.0%"),
        ("Order Value", "SUM ( fact_order[order_value] )", "R$ #,0"),
        ("Avg Review", "AVERAGE ( fact_order[review_score] )", "0.00"),
        ("Bad Review %", "DIVIDE ( CALCULATE ( COUNTROWS ( fact_order ), fact_order[bad_review] = TRUE () ), "
                         "CALCULATE ( COUNTROWS ( fact_order ), NOT ISBLANK ( fact_order[review_score] ) ) )", "0.0%"),
        ("Bad Review % When Late", "CALCULATE ( [Bad Review %], fact_order[is_late] = TRUE () )", "0.0%"),
        ("Bad Review % On Time", f"CALCULATE ( [Bad Review %], fact_order[is_late] = FALSE (), {DEL} )", "0.0%"),
        ("Avg Promised Days", f"CALCULATE ( AVERAGE ( fact_order[promised_days] ), {DEL} )", "0.0"),
        ("Avg Actual Days", f"CALCULATE ( AVERAGE ( fact_order[actual_days] ), {DEL} )", "0.0"),
        ("Late Orders Dispatched Late %", f"DIVIDE ( CALCULATE ( [Late Orders], fact_order[seller_dispatched_late] = TRUE () ), [Late Orders] )", "0.0%"),
    ],
    SC: [("Sellers", "COUNTROWS ( seller_scorecard )", "#,0"),
         ("Sellers Needing Action", 'CALCULATE ( COUNTROWS ( seller_scorecard ), LEFT ( seller_scorecard[status], 6 ) = "Action" )', "#,0")],
    LI: [("Bad Review Share", "DIVIDE ( AVERAGE ( lateness_impact[bad_review_pct] ), 100 )", "0%")],
    RC: [("Late Orders by Cause", "SUM ( late_root_cause[late_orders] )", "#,0")],
    RI: [("Return Rate", "DIVIDE ( SUM ( retention_impact[returned] ), SUM ( retention_impact[customers] ) )", "0.00%")],
}
RELATIONSHIPS = [(FO, "purchase_date", DD, "date")]


def q(name: str) -> str:
    return f"'{name}'" if any(c in name for c in " %()-") else name


def table_tmdl(table: str, cols: list[tuple[str, str]]) -> str:
    t = "\t"
    out = [f"table {table}", f"{t}lineageTag: {gid(table)}", ""]
    for mname, expr, fmt in MEASURES.get(table, []):
        out.append(f"{t}measure {q(mname)} = {expr}")
        if fmt:
            out.append(f"{t*2}formatString: {fmt}")
        out.append(f"{t*2}lineageTag: {gid(table, 'm', mname)}")
        out.append("")
    for col, dtype in cols:
        out.append(f"{t}column {col}")
        out.append(f"{t*2}dataType: {dtype}")
        if col in FORMATS:
            out.append(f"{t*2}formatString: {FORMATS[col]}")
        out.append(f"{t*2}lineageTag: {gid(table, col)}")
        out.append(f"{t*2}summarizeBy: none")
        out.append(f"{t*2}sourceColumn: {col}")
        if (table, col) in SORT_BY:
            out.append(f"{t*2}sortByColumn: {SORT_BY[(table, col)]}")
        out.append("")
        out.append(f"{t*2}annotation SummarizationSetBy = User")
        out.append("")
    names = ", ".join(f'"{c}"' for c, _ in cols)
    types = ", ".join(f'{{"{c}", {M_TYPES[d]}}}' for c, d in cols)
    m = [
        "let",
        f'    Source = Csv.Document(Web.Contents("{RAW}{PATHS[table]}"), [Delimiter = ",", Encoding = 65001, QuoteStyle = QuoteStyle.Csv]),',
        "    Promoted = Table.PromoteHeaders(Source, [PromoteAllScalars = true]),",
        f"    Selected = Table.SelectColumns(Promoted, {{{names}}}, MissingField.UseNull),",
        "    Blanks = Table.ReplaceValue(Selected, \"\", null, Replacer.ReplaceValue, Table.ColumnNames(Selected)),",
        f'    Typed = Table.TransformColumnTypes(Blanks, {{{types}}}, "en-US")',
        "in",
        "    Typed",
    ]
    out.append(f"{t}partition {table} = m")
    out.append(f"{t*2}mode: import")
    out.append(f"{t*2}source =")
    out.extend(f"{t*4}{line}" for line in m)
    out.append("")
    return "\n".join(out)


def build_model() -> None:
    write(MODEL / "definition.pbism", {
        "$schema": f"{S}/item/semanticModel/definitionProperties/1.0.0/schema.json",
        "version": "4.0", "settings": {}})
    write(MODEL / ".platform", {
        "$schema": f"{S}/gitIntegration/platformProperties/2.0.0/schema.json",
        "metadata": {"type": "SemanticModel", "displayName": NAME},
        "config": {"version": "2.0", "logicalId": gid("model")}})
    d = MODEL / "definition"
    write(d / "database.tmdl", "database\n\tcompatibilityLevel: 1567\n")
    refs = "\n".join(f"ref table {t}" for t in TABLES)
    write(d / "model.tmdl",
          "model Model\n\tculture: en-US\n\tdefaultPowerBIDataSourceVersion: powerBI_V3\n"
          "\tsourceQueryCulture: en-US\n\tdataAccessOptions\n\t\tlegacyRedirects\n\t\treturnErrorValuesAsNull\n\n"
          "annotation PBI_QueryOrder = " + json.dumps(list(TABLES)) + "\n\n"
          f"{refs}\n")
    for table, cols in TABLES.items():
        write(d / "tables" / f"{table}.tmdl", table_tmdl(table, cols))
    rels = [f"relationship {gid('rel', f, fc)}\n\tfromColumn: {f}.{fc}\n\ttoColumn: {t}.{tc}\n"
            for f, fc, t, tc in RELATIONSHIPS]
    write(d / "relationships.tmdl", "\n".join(rels))


# ---------------------------------------------------------------------------
# Report (PBIR)
# ---------------------------------------------------------------------------
def lit(v) -> dict:
    if isinstance(v, bool):
        s = "true" if v else "false"
    elif isinstance(v, (int, float)):
        s = f"{v}D"
    else:
        s = "'" + str(v).replace("'", "''") + "'"
    return {"expr": {"Literal": {"Value": s}}}


def col(table: str, column: str) -> dict:
    return {"field": {"Column": {"Expression": {"SourceRef": {"Entity": table}}, "Property": column}},
            "queryRef": f"{table}.{column}", "nativeQueryRef": column}


def measure(table: str, name: str) -> dict:
    return {"field": {"Measure": {"Expression": {"SourceRef": {"Entity": table}}, "Property": name}},
            "queryRef": f"{table}.{name}", "nativeQueryRef": name}


def title(text: str) -> dict:
    return {"title": [{"properties": {"show": lit(True), "text": lit(text)}}]}


def visual(name, vtype, x, y, w, h, roles: dict, heading=None, objects=None, z=0):
    v = {"visualType": vtype,
         "query": {"queryState": {role: {"projections": projs} for role, projs in roles.items()}},
         "drillFilterOtherVisuals": True}
    if objects:
        v["objects"] = objects
    if heading:
        v["visualContainerObjects"] = title(heading)
    return name, {
        "$schema": f"{S}/item/report/definition/visualContainer/1.0.0/schema.json",
        "name": name,
        "position": {"x": x, "y": y, "z": z, "width": w, "height": h, "tabOrder": z},
        "visual": v,
    }


def slicer(name, x, y, w, h, table, column, heading):
    return visual(name, "slicer", x, y, w, h, {"Values": [col(table, column)]}, heading,
                  objects={"data": [{"properties": {"mode": lit("Dropdown")}}]})


def card(name, x, y, w, h, table, m, heading):
    return visual(name, "card", x, y, w, h, {"Values": [measure(table, m)]}, heading)


def colour_rule(table, colour_measure, prop="fill", obj="dataPoint", metadata=None):
    sel = {"data": [{"dataViewWildcard": {"matchingOption": 1}}]}
    if metadata:
        sel["metadata"] = metadata
    return {obj: [{"properties": {prop: {"solid": {"color": {"expr": {"Measure": {
        "Expression": {"SourceRef": {"Entity": table}}, "Property": colour_measure}}}}}}, "selector": sel}]}


PAGES = {
    "overview": ("Overview", [
        slicer("slicerRegion", 20, 16, 240, 64, FO, "customer_region", "Customer region"),
        card("cardLate", 276, 16, 190, 64, FO, "Late %", "Delivered late"),
        card("cardBadLate", 482, 16, 190, 64, FO, "Bad Review % When Late", "Bad reviews when late"),
        card("cardBadOn", 688, 16, 190, 64, FO, "Bad Review % On Time", "Bad reviews on time"),
        card("cardOrders", 894, 16, 180, 64, FO, "Orders", "Orders"),
        card("cardValue", 1090, 16, 170, 64, FO, "Order Value", "Order value"),
        visual("colBand", "clusteredColumnChart", 20, 96, 610, 300,
               {"Category": [col(LI, "lateness_band")], "Y": [measure(LI, "Bad Review Share")]},
               "Bad reviews by how late the order arrived"),
        visual("colReturn", "clusteredColumnChart", 650, 96, 610, 300,
               {"Category": [col(RI, "first_experience")], "Y": [measure(RI, "Return Rate")]},
               "Customers who ordered again, by first-order experience"),
        visual("lineTrend", "lineChart", 20, 412, 1240, 288,
               {"Category": [col(DD, "month_label")], "Y": [measure(FO, "Late %"), measure(FO, "Bad Review %")]},
               "Late deliveries and bad reviews by month"),
    ]),
    "delivery": ("Delivery", [
        slicer("slicerYear", 20, 16, 240, 64, DD, "year", "Year"),
        card("cardPromised", 276, 16, 320, 64, FO, "Avg Promised Days", "Average days promised"),
        card("cardActual", 612, 16, 320, 64, FO, "Avg Actual Days", "Average days to deliver"),
        card("cardDispatch", 948, 16, 312, 64, FO, "Late Orders Dispatched Late %", "Late orders where the seller dispatched late"),
        visual("barState", "clusteredBarChart", 20, 96, 610, 604,
               {"Category": [col(FO, "customer_state")], "Y": [measure(FO, "Late %")]}, "Late deliveries by customer state"),
        visual("donutCause", "donutChart", 650, 96, 610, 604,
               {"Category": [col(RC, "cause")], "Y": [measure(RC, "Late Orders by Cause")]}, "Why late orders were late"),
    ]),
    "sellers": ("Sellers", [
        slicer("slicerStatus", 20, 16, 300, 64, SC, "status", "Status"),
        card("cardSellers", 336, 16, 300, 64, SC, "Sellers", "Sellers rated (30+ orders)"),
        card("cardAction", 652, 16, 300, 64, SC, "Sellers Needing Action", "Sellers needing action"),
        visual("tableSellers", "tableEx", 20, 96, 1240, 604, {"Values": [
            col(SC, "seller_id"), col(SC, "state"), col(SC, "delivered_orders"), col(SC, "revenue"), col(SC, "late_pct"),
            col(SC, "dispatched_late_pct"), col(SC, "avg_review"), col(SC, "bad_review_pct"), col(SC, "status")]},
            "Seller scorecard"),
    ]),
}


def build_report() -> None:
    write(REPORT / "definition.pbir", {
        "$schema": f"{S}/item/report/definitionProperties/2.0.0/schema.json",
        "version": "4.0", "datasetReference": {"byPath": {"path": f"../{NAME}.SemanticModel"}}})
    write(REPORT / ".platform", {
        "$schema": f"{S}/gitIntegration/platformProperties/2.0.0/schema.json",
        "metadata": {"type": "Report", "displayName": NAME},
        "config": {"version": "2.0", "logicalId": gid("report")}})
    d = REPORT / "definition"
    write(d / "version.json", {"$schema": f"{S}/item/report/definition/versionMetadata/1.0.0/schema.json",
                               "version": "2.0.0"})
    theme = json.loads((ROOT / "theme.json").read_text())
    write(REPORT / "StaticResources" / "RegisteredResources" / "OlistCustomerLoss.json", theme)
    write(REPORT / "StaticResources" / "SharedResources" / "BaseThemes" / "CY24SU10.json",
          {"name": "CY24SU10", "dataColors": theme["dataColors"], "foreground": "#252423",
           "background": "#FFFFFF", "tableAccent": theme["tableAccent"]})
    write(d / "report.json", {
        "$schema": f"{S}/item/report/definition/report/1.0.0/schema.json",
        "themeCollection": {
            "baseTheme": {"name": "CY24SU10", "reportVersionAtImport": "5.61", "type": "SharedResources"},
            "customTheme": {"name": "OlistCustomerLoss.json", "reportVersionAtImport": "5.61",
                            "type": "RegisteredResources"}},
        "layoutOptimization": "None",
        "resourcePackages": [
            {"name": "SharedResources", "type": "SharedResources",
             "items": [{"name": "CY24SU10", "path": "BaseThemes/CY24SU10.json", "type": "BaseTheme"}]},
            {"name": "RegisteredResources", "type": "RegisteredResources",
             "items": [{"name": "OlistCustomerLoss.json", "path": "OlistCustomerLoss.json", "type": "CustomTheme"}]}],
        "settings": {"useStylableVisualContainerHeader": True, "exportDataMode": "AllowSummarized",
                     "defaultDrillFilterOtherVisuals": True, "allowChangeFilterTypes": True,
                     "useEnhancedTooltips": True, "useDefaultAggregateDisplayName": True},
    })
    write(d / "pages" / "pages.json", {"$schema": f"{S}/item/report/definition/pagesMetadata/1.0.0/schema.json",
                                       "pageOrder": list(PAGES), "activePageName": "overview"})
    for page, (display, visuals) in PAGES.items():
        write(d / "pages" / page / "page.json", {
            "$schema": f"{S}/item/report/definition/page/1.0.0/schema.json",
            "name": page, "displayName": display, "displayOption": "FitToPage", "height": 720, "width": 1280})
        for i, (vname, body) in enumerate(visuals):
            body["position"]["z"] = i * 1000
            body["position"]["tabOrder"] = i * 1000
            write(d / "pages" / page / "visuals" / vname / "visual.json", body)


def main() -> None:
    for folder in (REPORT, MODEL):
        if folder.exists():
            shutil.rmtree(folder)
    build_model()
    build_report()
    write(ROOT / f"{NAME}.pbip", {
        "$schema": f"{S}/pbip/pbipProperties/1.0.0/schema.json",
        "version": "1.0",
        "artifacts": [{"report": {"path": f"{NAME}.Report"}}],
        "settings": {"enableAutoRecovery": True}})
    write(ROOT / ".gitignore", "**/.pbi/localSettings.json\n**/.pbi/cache.abf\n")
    print("Power BI project written to", ROOT / f"{NAME}.pbip")


if __name__ == "__main__":
    main()
