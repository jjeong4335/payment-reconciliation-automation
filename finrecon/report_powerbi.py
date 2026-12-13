"""Writes the Power BI project (PBIP) that reads reporting/data/*.csv.

    python -m finrecon.report_powerbi

Open reporting/powerbi/FinRecon.pbip in Power BI Desktop (Windows), set the
DataFolder parameter to the folder holding the CSVs (Transform data > Edit
parameters), then Refresh. The model recomputes age, exposure, score and
urgency in DAX from the raw columns and exposes check measures that compare
them with the values the Python export wrote, and with the control totals.
"""
from __future__ import annotations

import json
import uuid
from pathlib import Path

from .config import ROOT

OUT = ROOT / "reporting" / "powerbi"
NS = uuid.UUID("6f2d1a4e-9b1c-4c55-8f0e-1b2c3d4e5f60")
tag = lambda name: str(uuid.uuid5(NS, name))  # noqa: E731

M_TYPES = {"string": "type text", "int64": "Int64.Type", "double": "type number", "dateTime": "type date",
           "boolean": "type logical"}

TABLES = {
    "Exceptions": ("exceptions.csv", [
        ("rank", "int64"), ("tier", "int64"), ("status", "string"), ("why_it_matters", "string"),
        ("record_type", "string"), ("source_record_id", "string"), ("client", "string"), ("location", "string"),
        ("record_date", "dateTime"), ("amount_cents", "int64"), ("diff_cents", "int64"), ("age_days", "int64"),
        ("bucket", "string"), ("exposure", "double"), ("score", "double"), ("urgency", "string"), ("reason", "string")]),
    "Reconciliation": ("reconciliation.csv", [
        ("record_type", "string"), ("source", "string"), ("source_record_id", "string"), ("client", "string"),
        ("location", "string"), ("status", "string"), ("is_exception", "int64"), ("match_method", "string"),
        ("amount_cents", "int64"), ("counterpart_amount_cents", "int64"), ("diff_cents", "int64"),
        ("currency", "string"), ("record_date", "dateTime"), ("reason", "string")]),
    "ControlTotals": ("control_totals.csv", [
        ("entity", "string"), ("source_file", "string"), ("source_n", "int64"), ("source_cents", "int64"),
        ("loaded_n", "int64"), ("loaded_cents", "int64"), ("report_n", "int64"), ("report_cents", "int64"),
        ("excluded_n", "int64"), ("excluded_cents", "int64"), ("passed", "string")]),
    "Settings": ("settings.csv", [("as_of", "dateTime"), ("age_weight_days", "int64"), ("high_score", "double"),
                                  ("medium_score", "double")]),
    "RefreshLog": ("refresh_log.csv", [
        ("refreshed_at", "string"), ("run_id", "string"), ("as_of", "string"), ("snapshot", "string"),
        ("snapshot_sha256", "string"), ("records", "int64"), ("exceptions", "int64"), ("controls_passed", "int64"),
        ("controls_total", "int64"), ("scenarios", "string")]),
}

# DAX: recomputed columns (from raw fields + Settings) and measures
CALC_COLUMNS = {
    "Exceptions": [
        ("Exposure DAX", "double", "IF ( Exceptions[status] = \"AMOUNT_MISMATCH\", ABS ( Exceptions[diff_cents] ), "
         "ABS ( Exceptions[amount_cents] ) ) / 100", "\\$#,0.00"),
        ("Age DAX", "int64", "INT ( MAX ( Settings[as_of] ) - Exceptions[record_date] )", "0"),
        ("Score DAX", "double", "ROUND ( Exceptions[Exposure DAX] * ( 1 + Exceptions[Age DAX] / "
         "MAX ( Settings[age_weight_days] ) ), 2 )", "\\$#,0.00"),
        ("Urgency DAX", "string", "SWITCH ( TRUE (), Exceptions[Score DAX] >= MAX ( Settings[high_score] ), \"High\", "
         "Exceptions[Score DAX] >= MAX ( Settings[medium_score] ), \"Medium\", \"Low\" )", None),
        ("Age bucket DAX", "string", "SWITCH ( TRUE (), Exceptions[Age DAX] <= 7, \"0-7\", Exceptions[Age DAX] <= 30, "
         "\"8-30\", Exceptions[Age DAX] <= 60, \"31-60\", \"61+\" )", None),
    ],
}
MEASURES = {
    "Exceptions": [
        ("Exception Records", "COUNTROWS ( Exceptions )", "#,0"),
        ("Total Exposure", "SUM ( Exceptions[Exposure DAX] )", "\\$#,0.00"),
        ("Tier 1 Exposure", "CALCULATE ( [Total Exposure], Exceptions[tier] = 1 )", "\\$#,0.00"),
        ("High Urgency", "CALCULATE ( [Exception Records], Exceptions[Urgency DAX] = \"High\" ) + 0", "#,0"),
        ("Oldest Exception Days", "MAX ( Exceptions[Age DAX] )", "0"),
        ("Score Check Mismatches", "COUNTROWS ( FILTER ( Exceptions, ROUND ( Exceptions[Score DAX] - Exceptions[score], 2 ) "
         "<> 0 || Exceptions[Urgency DAX] <> Exceptions[urgency] || Exceptions[Age DAX] <> Exceptions[age_days] ) ) + 0", "0"),
    ],
    "Reconciliation": [
        ("Reconciled Records", "COUNTROWS ( Reconciliation )", "#,0"),
        ("Match Rate (payments)", "DIVIDE ( CALCULATE ( [Reconciled Records], Reconciliation[status] = \"MATCHED\", "
         "Reconciliation[record_type] IN { \"stripe_payment\", \"qbo_payment\" } ), CALCULATE ( [Reconciled Records], "
         "Reconciliation[record_type] IN { \"stripe_payment\", \"qbo_payment\" } ) )", "0.0%"),
    ],
    "ControlTotals": [
        ("Controls Passing", "COUNTROWS ( FILTER ( ControlTotals, ControlTotals[source_n] = ControlTotals[loaded_n] && "
         "ControlTotals[source_cents] = ControlTotals[loaded_cents] && ControlTotals[loaded_n] = ControlTotals[report_n] + "
         "ControlTotals[excluded_n] && ControlTotals[loaded_cents] = ControlTotals[report_cents] + ControlTotals[excluded_cents] ) ) + 0", "0"),
        ("Controls Total", "COUNTROWS ( ControlTotals )", "0"),
        ("Report Ties To Detail", "VAR d = SUMX ( ControlTotals, VAR e = ControlTotals[entity] VAR n = ControlTotals[report_n] "
         "RETURN ABS ( n - CALCULATE ( COUNTROWS ( Reconciliation ), Reconciliation[record_type] = e ) ) ) "
         "RETURN IF ( d = 0, \"PASS\", \"FAIL\" )", None),
        ("Control Status", "IF ( [Controls Passing] = [Controls Total], \"PASS\", \"FAIL\" )", None),
    ],
}


def table_tmdl(name: str) -> str:
    file, cols = TABLES[name]
    out = [f"table {name}", f"\tlineageTag: {tag(name)}", ""]
    for m, expr, fmt in MEASURES.get(name, []):
        out += [f"\tmeasure '{m}' = {expr}"] + ([f"\t\tformatString: {fmt}"] if fmt else []) + \
               [f"\t\tlineageTag: {tag(name + m)}", ""]
    for c, dt in cols:
        out += [f"\tcolumn {c}", f"\t\tdataType: {dt}"] + (["\t\tformatString: Short Date"] if dt == "dateTime" else []) + \
               [f"\t\tlineageTag: {tag(name + c)}", "\t\tsummarizeBy: none", f"\t\tsourceColumn: {c}", ""]
    for c, dt, expr, fmt in CALC_COLUMNS.get(name, []):
        out += [f"\tcolumn '{c}' = {expr}", f"\t\tdataType: {dt}"] + ([f"\t\tformatString: {fmt}"] if fmt else []) + \
               [f"\t\tlineageTag: {tag(name + c)}", "\t\tsummarizeBy: none", ""]
    typed = ", ".join(f'{{"{c}", {M_TYPES[dt]}}}' for c, dt in cols)
    out += [f"\tpartition {name} = m", "\t\tmode: import", "\t\tsource =",
            "\t\t\t\tlet",
            f"\t\t\t\t    Source = Csv.Document(File.Contents(DataFolder & \"{file}\"), [Delimiter = \",\", Encoding = 65001, QuoteStyle = QuoteStyle.Csv]),",
            "\t\t\t\t    Headers = Table.PromoteHeaders(Source, [PromoteAllScalars = true]),",
            f"\t\t\t\t    Typed = Table.TransformColumnTypes(Headers, {{{typed}}}, \"en-US\")",
            "\t\t\t\tin",
            "\t\t\t\t    Typed", ""]
    return "\n".join(out) + "\n"


def visual(name, vtype, x, y, w, h, projections: dict, title: str) -> dict:
    sel, proj, froms = [], {}, {}
    for role, fields in projections.items():
        proj[role] = []
        for f in fields:
            table, prop, kind = f
            alias = froms.setdefault(table, table[0].lower() + str(len(froms)))
            ref = f"{table}.{prop}"
            body = {"Expression": {"SourceRef": {"Source": alias}}, "Property": prop}
            sel.append({kind: body, "Name": ref})
            proj[role].append({"queryRef": ref})
    cfg = {"name": name, "layouts": [{"id": 0, "position": {"x": x, "y": y, "z": 0, "width": w, "height": h}}],
           "singleVisual": {"visualType": vtype, "projections": proj,
                            "prototypeQuery": {"Version": 2, "From": [{"Name": a, "Entity": t, "Type": 0} for t, a in froms.items()],
                                               "Select": sel},
                            "vcObjects": {"title": [{"properties": {"show": {"expr": {"Literal": {"Value": "true"}}},
                                                                    "text": {"expr": {"Literal": {"Value": f"'{title}'"}}}}}]}}}
    return {"x": x, "y": y, "z": 0, "width": w, "height": h, "config": json.dumps(cfg), "filters": "[]"}


def report_json() -> dict:
    M, C = "Measure", "Column"
    overview = [
        visual("card1", "card", 20, 20, 290, 110, {"Values": [("Exceptions", "Exception Records", M)]}, "Exception records"),
        visual("card2", "card", 330, 20, 290, 110, {"Values": [("Exceptions", "Total Exposure", M)]}, "Total exposure"),
        visual("card3", "card", 640, 20, 290, 110, {"Values": [("Exceptions", "Tier 1 Exposure", M)]}, "Tier 1: books wrong now"),
        visual("card4", "card", 950, 20, 310, 110, {"Values": [("ControlTotals", "Control Status", M)]}, "Control totals"),
        visual("matrix1", "pivotTable", 20, 150, 600, 220, {"Rows": [("Exceptions", "tier", C)],
               "Columns": [("Exceptions", "Age bucket DAX", C)], "Values": [("Exceptions", "Total Exposure", M)]},
               "Exposure by tier and age"),
        visual("bar1", "clusteredBarChart", 640, 150, 620, 220, {"Category": [("Exceptions", "client", C)],
               "Y": [("Exceptions", "Total Exposure", M)]}, "Exposure by client"),
        visual("table1", "tableEx", 20, 390, 1240, 310, {"Values": [
            ("Exceptions", "rank", C), ("Exceptions", "tier", C), ("Exceptions", "Urgency DAX", C), ("Exceptions", "status", C),
            ("Exceptions", "client", C), ("Exceptions", "location", C), ("Exceptions", "Exposure DAX", C),
            ("Exceptions", "Age DAX", C), ("Exceptions", "Score DAX", C), ("Exceptions", "why_it_matters", C)]},
            "Exception queue (sort by rank)"),
    ]
    controls = [
        visual("ctable", "tableEx", 20, 20, 1240, 260, {"Values": [
            ("ControlTotals", "entity", C), ("ControlTotals", "source_n", C), ("ControlTotals", "loaded_n", C),
            ("ControlTotals", "report_n", C), ("ControlTotals", "excluded_n", C), ("ControlTotals", "source_cents", C),
            ("ControlTotals", "loaded_cents", C), ("ControlTotals", "report_cents", C), ("ControlTotals", "excluded_cents", C),
            ("ControlTotals", "passed", C)]}, "Control totals (cents): source = loaded = report + excluded"),
        visual("cc1", "card", 20, 300, 400, 110, {"Values": [("ControlTotals", "Report Ties To Detail", M)]},
               "Report counts tie to the detail table"),
        visual("cc2", "card", 440, 300, 400, 110, {"Values": [("Exceptions", "Score Check Mismatches", M)]},
               "DAX vs export: score/urgency/age mismatches"),
        visual("cc3", "card", 860, 300, 400, 110, {"Values": [("Reconciliation", "Match Rate (payments)", M)]},
               "Payment records reconciled"),
        visual("log", "tableEx", 20, 430, 1240, 270, {"Values": [
            ("RefreshLog", "refreshed_at", C), ("RefreshLog", "run_id", C), ("RefreshLog", "snapshot_sha256", C),
            ("RefreshLog", "records", C), ("RefreshLog", "exceptions", C), ("RefreshLog", "controls_passed", C),
            ("RefreshLog", "scenarios", C)]}, "Refresh log"),
    ]
    page = lambda n, d, vcs: {"name": n, "displayName": d, "displayOption": 1, "width": 1280, "height": 720,  # noqa: E731
                               "visualContainers": vcs, "config": "{}", "filters": "[]"}
    return {"config": json.dumps({"version": "5.43", "themeCollection": {}, "activeSectionIndex": 0}),
            "layoutOptimization": 0, "resourcePackages": [], "filters": "[]",
            "sections": [page("overview", "Exceptions", overview), page("controls", "Controls and refresh", controls)]}


def write(out: Path = OUT, data_folder: str = "C:\\finrecon\\reporting\\data\\") -> Path:
    sm, rp = out / "FinRecon.SemanticModel", out / "FinRecon.Report"
    (sm / "definition" / "tables").mkdir(parents=True, exist_ok=True)
    rp.mkdir(parents=True, exist_ok=True)
    (out / "FinRecon.pbip").write_text(json.dumps({
        "version": "1.0", "artifacts": [{"report": {"path": "FinRecon.Report"}}], "settings": {"enableAutoRecovery": True}}, indent=2))
    (sm / "definition.pbism").write_text(json.dumps({"version": "4.0", "settings": {}}, indent=2))
    (sm / "definition" / "database.tmdl").write_text("database\n\tcompatibilityLevel: 1600\n")
    (sm / "definition" / "model.tmdl").write_text(
        "model Model\n\tculture: en-US\n\tdefaultPowerBIDataSourceVersion: powerBI_V3\n\tsourceQueryCulture: en-US\n\n"
        + "".join(f"ref table {t}\n" for t in TABLES))
    (sm / "definition" / "expressions.tmdl").write_text(
        f'expression DataFolder = "{data_folder}" meta [IsParameterQuery = true, Type = "Text", IsParameterQueryRequired = true]\n'
        f"\tlineageTag: {tag('DataFolder')}\n")
    for t in TABLES:
        (sm / "definition" / "tables" / f"{t}.tmdl").write_text(table_tmdl(t))
    (rp / "definition.pbir").write_text(json.dumps(
        {"version": "4.0", "datasetReference": {"byPath": {"path": "../FinRecon.SemanticModel"}}}, indent=2))
    (rp / "report.json").write_text(json.dumps(report_json(), indent=2))
    return out / "FinRecon.pbip"


if __name__ == "__main__":
    print(f"Wrote {write()}")
